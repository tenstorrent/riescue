# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import argparse
import subprocess
import logging
from typing import Optional
from pathlib import Path
import re

from riescue.lib.toolchain.tool import Tool, elf_symbols
from riescue.lib.toolchain.exceptions import ToolchainError, ToolFailureType

log = logging.getLogger(__name__)


class Whisper(Tool):
    default_whisper_config_json: Path = Tool.package_path / "dtest_framework/lib/whisper_config.json"

    def __init__(
        self,
        whisper_path: Optional[Path] = None,
        whisper_args: Optional[list[str]] = None,
        whisper_config_json: Optional[Path] = None,
        whisper_max_instr: int = 2000000,
        whisper_memory_size: str = "",
        whisper_dumpmem: Optional[str] = None,
        whisper_startpc: Optional[int] = None,
    ):
        if whisper_args is None:
            whisper_args = []

        if whisper_config_json is None:
            whisper_config_json = self.default_whisper_config_json

        self.whisper_config_json = whisper_config_json  # resolve before running in case set by caller after constructor

        args = whisper_args + [
            "--traceptw",
            "--loglabel",
            f"--maxinst={whisper_max_instr}:f",  # must include :f suffix for max instructions to cause a failure
        ]
        if whisper_memory_size:
            args += ["--memorysize", whisper_memory_size]
        if whisper_startpc:
            args += ["--startpc", whisper_startpc]
        self.dumpmem_arg = whisper_dumpmem
        super().__init__(path=whisper_path, env_name="WHISPER_PATH", tool_name="whisper", args=args)

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        whisper_parser = parser.add_argument_group("Whisper", description="Arguments that affect Whisper ISS behavior. If not provided, will use SPIKE_PATH environment variable")
        # fmt: off
        whisper_parser.add_argument("--whisper_path", type=Path, default=Tool.package_path.parent / "whisper/whisper", help="Path to Whisper executable. If not provided, will use WHISPER_PATH environment variable")  # noqa: E501
        whisper_parser.add_argument("--whisper_args", nargs="*", default=[], help="Additional spike args to pass to the simulator")
        whisper_parser.add_argument("--whisper_config_json", type=Path, default=None, help="Relative path to the whisper config json file")  # noqa: E501
        whisper_parser.add_argument("--whisper_max_instr", type=int, default=2000000, help="Max instructions to simulate on whisper")
        whisper_parser.add_argument("--whisper_memory_size", type=str, default="0x10000000000000000", help="Size of whisper memory")
        whisper_parser.add_argument("--whisper_dumpmem", required=False, type=str, default=None, help="Dump memory command to pass to the simulator. Use @ to reference symbols in elf file")
        whisper_parser.add_argument("--whisper_startpc", required=False, type=int, default=None, help="Start pc to pass to the simulator")
        # fmt: on

    @classmethod
    def from_clargs(cls, args: argparse.Namespace, default_whisper_config_json: Optional[Path] = None):
        if args.whisper_config_json is None:
            if default_whisper_config_json is None:
                whisper_config_json = cls.default_whisper_config_json
            else:
                whisper_config_json = default_whisper_config_json
        else:
            whisper_config_json = args.whisper_config_json
        return cls(
            whisper_path=args.whisper_path,
            whisper_args=args.whisper_args,
            whisper_config_json=whisper_config_json,
            whisper_max_instr=args.whisper_max_instr,
            whisper_memory_size=args.whisper_memory_size,
            whisper_dumpmem=args.whisper_dumpmem,
            whisper_startpc=args.whisper_startpc,
        )

    def process_dumpmem_arg(self, elf_file: Path, dumpmem_arg: str) -> str:
        """
        Replaces occurrences of @symbol in the input string with their values from nm output of the ELF file.
        Also performs basic arithmetic operations using eval.

        Args:
        elf_file (str or Path): Path to the ELF file.
        dumpmem_arg (str): The dumpmem argument string to process.

        Returns:
        str: String with all @variables replaced with their nm values (hex strings).
        """

        # 1. Collect all @xxx variables in the string
        varnames = set(re.findall(r"@([A-Za-z0-9_]+)", dumpmem_arg))
        if not varnames:
            return dumpmem_arg

        # 2. Read the ELF symbol table
        symvals = elf_symbols(elf_file)
        if not symvals:
            return dumpmem_arg

        # 3. Replace @var in the string
        def repl(match):
            var = match.group(1)
            sym = symvals.get(var)
            return hex(sym) if sym is not None else var

        result = re.sub(r"@([A-Za-z0-9_]+)", repl, dumpmem_arg)

        # process any arithmetic operations in the string
        terms = result.split(":")
        for idx, term in enumerate(terms):
            try:
                terms[idx] = hex(eval(term))
            except Exception as e:
                pass
        return ":".join(terms)

    def run(self, output_file=None, cwd=None, timeout=90, args: Optional[list[str]] = None, stdin_text: Optional[str] = None):
        raise NotImplementedError("Use run_iss() instead of run() for this tool.")

    def run_iss(
        self,
        elf_file: Path,
        output_file,
        cwd=None,
        timeout=60,
        args: Optional[list[str]] = None,
        interactive_commands: Optional[list[str]] = None,
    ) -> subprocess.CompletedProcess:
        """
        Whisper is a special run case since output file is an argument for command instead of pipe

        :param interactive_commands: run Whisper in interactive mode and feed these commands (``until``,
            ``enter_debug``, ``step``, ``run``, ``quit``, ...) on standard input. Interactive Whisper always
            exits 0, so the console output decides pass/fail.
        """
        if args is not None:
            extra_args = list(args)
        else:
            extra_args = []
        stdin_text = None
        if interactive_commands:
            extra_args.append("--interactive")
            stdin_text = "\n".join(interactive_commands) + "\n"

        if self.dumpmem_arg:
            extra_args.extend(["--dumpmem", self.process_dumpmem_arg(elf_file, self.dumpmem_arg)])

        extra_args.extend([str(elf_file)])
        self.log_file = output_file
        extra_args.extend(["--logfile", str(self.log_file)])
        # Capture console output (HTIF and UART) by piping process stdout to file
        self.console_file = output_file.parent / (output_file.stem + "_stdout.log")
        whisper_config_json_path = str(self.check_filepath(self.whisper_config_json))  # resolve relative path
        extra_args.extend(["--configfile", whisper_config_json_path])
        process = super().run(output_file=self.console_file, cwd=cwd, timeout=timeout, args=extra_args, stdin_text=stdin_text)
        if interactive_commands:
            self._check_interactive_stop(process)
        return process

    def _check_interactive_stop(self, process: subprocess.CompletedProcess) -> None:
        """Interactive Whisper exits 0 whatever happened: the run passed only if the console reports a successful stop."""
        console = self.console_file.read_text() if self.console_file and self.console_file.exists() else ""
        if "Successful stop" in console and "Failed stop" not in console:
            return
        if "Reached instruction limit" in console:
            self._raise_toolchain_error(process, ToolFailureType.MAX_INSTRUCTION_LIMIT, console)
        if "consecutive illegal instructions" in console:
            self._raise_toolchain_error(process, ToolFailureType.ILLEGAL_INSTRUCTIONS, "consecutive illegal instructions", log_path=self.log_file)
        log_lines = self.log_file.read_text().splitlines() if self.log_file.exists() else []
        if log_lines:
            try:
                tohost_value = int(self._find_tohost_write(log_lines).split()[7], 16)
            except (IndexError, ValueError):
                tohost_value = None
            if tohost_value is not None:
                self._raise_toolchain_error(process, ToolFailureType.TOHOST_FAIL, console, fail_code=tohost_value, log_path=self.log_file)
        self._raise_toolchain_error(process, ToolFailureType.NONZERO_EXIT, console or "interactive run did not report a successful stop")

    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        # stdout+stderr are merged into console_file; read it back for error classification
        stderr = process.stderr or ""
        if not stderr and self.console_file and self.console_file.exists():
            stderr = self.console_file.read_text()
        print(f"process.stderr={stderr}")

        if process.returncode != 0:
            if "Reached instruction limit" in stderr:
                raise ToolchainError(tool_name=self.__class__.__name__, cmd=process.args, kind=ToolFailureType.MAX_INSTRUCTION_LIMIT, returncode=process.returncode, error_text=stderr)
            elif "Failed to load ELF" in stderr:
                failed_to_load_message = stderr.split("Error:")[-1].strip()
                self._raise_toolchain_error(process, ToolFailureType.ELF_FAILURE, failed_to_load_message)
            elif "No program file specified" in stderr:
                self._raise_toolchain_error(process, ToolFailureType.ELF_FAILURE, "No program file specified", log_path=self.log_file)
            elif "consecutive illegal instructions" in stderr:
                error_line = "consecutive illegal instructions"
                for line in stderr.split("\n"):
                    if "consecutive illegal instructions" in line:
                        error_line = line
                        break
                self._raise_toolchain_error(process, ToolFailureType.ILLEGAL_INSTRUCTIONS, error_line, log_path=self.log_file)

            elif self.log_file.exists():
                with open(self.log_file, "r") as f:
                    log_lines = f.readlines()
                if log_lines == []:
                    self._raise_toolchain_error(process, ToolFailureType.BAD_CONFIG, "\t" + stderr.replace("\n", "\n\t"))
                else:
                    last_write = self._find_tohost_write(log_lines)
                    tohost_value = int(last_write.split()[7], 16)
                    self._raise_toolchain_error(process, ToolFailureType.TOHOST_FAIL, stderr, fail_code=tohost_value, log_path=self.log_file)
            else:
                log.error(f"Couldn't find a log file at {self.log_file}")
            self._raise_toolchain_error(process, ToolFailureType.NONZERO_EXIT, stderr)

    def _find_tohost_write(self, log_lines: list[str]):
        "Assumes the last line is a write to the tohost address, doesn't check what the tohost address is"
        i = -1
        last_line = log_lines[i]
        while not last_line.startswith("#"):
            i -= 1
            last_line = log_lines[i]
        return last_line.strip()
