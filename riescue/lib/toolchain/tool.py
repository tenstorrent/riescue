# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import os
import re
import argparse
import subprocess
import shutil
import logging
from abc import ABC, abstractmethod
from typing import Optional
from pathlib import Path

from riescue.lib.toolchain.exceptions import ToolchainError, ToolFailureType

log = logging.getLogger(__name__)

# Typical nm line: 0000000010020000 D breadcrumbs_phys
_NM_LINE = re.compile(r"^([0-9a-fA-F]+)\s+\w\s+(.+)$")


def elf_symbols(elf_file: Path) -> dict[str, int]:
    """
    Read the symbol table of ``elf_file`` with ``nm``.

    :param elf_file: Path to the ELF file
    :return: Mapping of symbol name to address. Empty if ``nm`` fails.
    """
    try:
        nm_out = subprocess.check_output(["nm", str(elf_file)], encoding="utf-8")
    except (subprocess.CalledProcessError, OSError) as e:
        log.error(f"Error running nm on {elf_file}: {e}")
        return {}

    symbols = {}
    for line in nm_out.splitlines():
        match = _NM_LINE.match(line.strip())
        if match:
            addr, sym = match.groups()
            symbols[sym] = int(addr, 16)
    return symbols


class Tool(ABC):
    """
    Class for running executable tools.
    Attempts to use provided path, otherwise uses environment variable, otherwise searches for path.

    :param args: arguments to run with executable
    :param path: path to executable
    :param env_name: name of executable (e.g. "RV_GCC")
    :param tool_name: executable name to search for in PATH (e.g. "riscv64-unknown-elf-gcc")
    """

    package_path = Path(__file__).parents[2].resolve()

    def __init__(self, path, env_name, tool_name, args=None):
        self.args = args if args else []
        self.executable = self.find_executable(path, env_name, tool_name).resolve()
        log.debug(f"Built {self.__class__.__name__} with executable: {self.executable}")

    def find_executable(self, tool_path: Optional[Path], env_name: str, tool_name: str) -> Path:
        """
        Searches for executable. Checks for Path tool_path if provided
        if no tool_path, checks for env_name environment variable
        if no env_name, checks for tool_name in PATH
        """
        log.debug("Searching for executable")
        if tool_path is not None and tool_path.exists():
            return tool_path
        if env_name:
            env_path = os.environ.get(env_name)
            if env_path:
                env_tool_path = Path(env_path)
                if env_tool_path.exists():
                    return env_tool_path
        which_executable = shutil.which(tool_name)
        if which_executable is None:
            raise FileNotFoundError(f"Could not find {tool_name} in PATH. Add it to your PATH or set {env_name} environment variable")
        else:
            return Path(which_executable)

    def check_filepath(self, filepath: Path) -> Path:
        """
        To support repo and python package installs, data files should be relative to install directory `riescue/`
        Returns path if path is absolute, otherwise checks file relative to cwd, then to riescue library.
        Raises FileNotFoundError if data file isn't found.
        """
        if filepath.is_absolute():
            if not filepath.exists():
                raise FileNotFoundError(f"Couldn't find file at absolute path {filepath}")
            return filepath
        if filepath.exists():
            return filepath
        riescue_relative = self.package_path / filepath
        if riescue_relative.exists():
            return riescue_relative
        raise FileNotFoundError(f"Couldn't find filepath {riescue_relative} Tried relative to current directory and library [{riescue_relative}]")

    def run(self, output_file=None, cwd=None, timeout=90, args: Optional[list[str]] = None, stdin_text: Optional[str] = None) -> subprocess.CompletedProcess:
        """
        Run the executable with args, returns CompletedProcess.
        Use output_file to pipe all stdout to a file. stderr piped to terminal

        :param output_file: file to pipe output to
        :param cwd: working directory to run the command in
        :param timeout: timeout for the command
        :param stdin_text: text fed to the tool's standard input (e.g. interactive ISS commands)

        :raises ToolchainError if tool failed to run
        """
        if args is None:
            args = []
        cmd = [self.executable] + self.args + args
        run_str = f"Running \n\t{' '.join(str(c) for c in cmd)}"

        if output_file is not None:
            if not isinstance(output_file, Path):
                raise TypeError(f"Expected output_file to be a Path, got {type(output_file)}. Cannot pipe to output file")
            log.info(f"{run_str} > {str(output_file)}")
            with output_file.open("w") as f:
                process = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, text=True, cwd=cwd, timeout=timeout, input=stdin_text)
        else:
            log.info(run_str)
            process = subprocess.run(cmd, text=True, cwd=cwd, timeout=timeout, stderr=subprocess.PIPE, input=stdin_text)

        if process.returncode == 139:
            self._raise_toolchain_error(process, kind=ToolFailureType.SEGFAULT, error_text=process.stderr)

        self._classify(process, output_file)
        if process.stderr is not None:
            for line in process.stderr.split("\n"):
                if line:
                    log.warning(line)
        return process

    def _raise_toolchain_error(self, process: subprocess.CompletedProcess, kind: ToolFailureType, error_text: Optional[str] = None, **kwargs):
        """
        Helper method to raise ToolchainError with standardized parameters. Use instead of raising directly.
        """
        raise ToolchainError(tool_name=self.__class__.__name__, cmd=process.args, kind=kind, returncode=process.returncode, error_text=error_text, **kwargs)

    @abstractmethod
    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        """
        Check the return code of the subprocess run, raises meaningful ToolchainError if tool failed to run.

        :param process: subprocess.CompletedProcess
        :param output_file: optional output file tool piped to
        :raises ToolchainError if tool failed to run
        """
        pass


class Compiler(Tool):
    """
    GCC-style compiler. ``-march`` is only passed when ``compiler_march`` is set; otherwise callers derive it
    from the cpuconfig's enabled features (:meth:`FeatureDiscovery.get_compiler_march_string`).
    """

    def __init__(
        self,
        compiler_path: Optional[Path] = None,
        compiler_opts: Optional[list[str]] = None,
        compiler_march: str = "",
        test_equates: Optional[list[str]] = None,
        abi: Optional[str] = None,
        timeout: int = 90,
    ):
        self.timeout = timeout
        if compiler_opts is None:
            compiler_opts = []
        if test_equates is None:
            test_equates = []

        self.march_overridden = bool(compiler_march) or any(opt.startswith("-march") for opt in compiler_opts)
        self.mabi_overridden = abi is not None or any(opt.startswith("-mabi") for opt in compiler_opts)

        args = [
            "-static",
            "-mcmodel=medany",
            "-fvisibility=hidden",
            "-nostdlib",
            "-nostartfiles",
            # The tests have no GOT, so `la` must use PC-relative addressing. GCC already
            # defaults to this; clang defaults to PIC, where `la` becomes a GOT load and
            # every one fails with "relocation truncated to fit: R_RISCV_GOT_HI20".
            "-fno-pic",
        ]
        if compiler_march:
            args.append(f"-march={compiler_march}")
        args += compiler_opts

        if abi is not None:
            args.append(f"-mabi={abi}")
        for define in test_equates or []:
            if "=" not in define:
                raise ValueError(f"Invalid define: {define}. Expected format is <name>=<value>")
            args.append(f"-D{define}")
        super().__init__(path=compiler_path, env_name="RV_GCC", tool_name="riscv64-unknown-elf-gcc", args=args)

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        compiler_parser = parser.add_argument_group("Compiler", description="Arguments that affect compiling behavior")
        # fmt: off
        compiler_parser.add_argument("--compiler_path", type=Path, default=None, help="Path to compiler executable. If not provided, will use RV_GCC environment variable")
        compiler_parser.add_argument("--compiler_opts", nargs="*", default=[], help="Additional args to pass to the compiler")
        compiler_parser.add_argument("--compiler_march", type=str, default=None, help="march to pass to compiler. If not provided, generated from the cpuconfig's enabled features")   # noqa: E501
        compiler_parser.add_argument("--compiler_mabi", type=str, default=None, help="ABI to use for compiler. Leave unset to use compiler default")   # noqa: E501
        compiler_parser.add_argument("--compile_timeout", type=int, default=90, help="Seconds each compile or link step may run before it is killed. Raise it for very large tests")   # noqa: E501
        compiler_parser.add_argument("--test_equates", "-teq", action="append", help="Variables to have compiler define with -Dkey=value. e.g \n\t--test_equates EQUATE1=0x1 \nCan use multiple times, e.g. \n\t-teq A=1 -teq B=2.")  # noqa: E501
        # fmt: on

    @classmethod
    def from_clargs(cls, args: argparse.Namespace, march_override: Optional[str] = None):
        """
        Overrides march if provided.
        """
        return cls(
            compiler_path=args.compiler_path,
            compiler_opts=args.compiler_opts,
            compiler_march=march_override or args.compiler_march,
            test_equates=args.test_equates,
            abi=args.compiler_mabi,
            timeout=args.compile_timeout,
        )

    def run(self, output_file=None, cwd=None, timeout: Optional[int] = None, args: Optional[list[str]] = None, stdin_text: Optional[str] = None) -> subprocess.CompletedProcess:
        """Run the compiler; ``timeout`` defaults to this compiler's ``timeout``."""
        return super().run(output_file=output_file, cwd=cwd, timeout=self.timeout if timeout is None else timeout, args=args, stdin_text=stdin_text)

    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        if process.returncode != 0:
            output_text = None
            if output_file is not None:
                with open(output_file, "r") as f:
                    output_text = f.read()
            else:
                output_text = process.stderr
            if output_text is None:
                self._raise_toolchain_error(process, ToolFailureType.COMPILE_FAILURE, "No output from compiler")
            else:
                self._raise_toolchain_error(process, ToolFailureType.COMPILE_FAILURE, output_text)


class Disassembler(Tool):
    def __init__(
        self,
        disassembler_path: Optional[Path] = None,
        disassembler_opts: Optional[list[str]] = None,
    ):
        if disassembler_opts is None:
            disassembler_opts = []
        super().__init__(path=disassembler_path, env_name="RV_OBJDUMP", tool_name="riscv64-unknown-elf-objdump")

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        disassembler_parser = parser.add_argument_group("Disassembler", description="Arguments for disassembler")
        # fmt: off
        disassembler_parser.add_argument("--disassembler_path", type=Path, default=None, help="Path to disassembler executable. If not provided, will use RV_OBJDUMP environment variable")
        disassembler_parser.add_argument("--disassembler_opts", nargs="*", default=[], help="Additional args to pass to the disassembler")
        # fmt: on

    @classmethod
    def from_clargs(cls, args: argparse.Namespace):
        if args.disassembler_opts:
            # FIXME: not passing disassembler_opts to disassembler. Legacy flows are using `--dissasembler_opts=zvbb`
            # Before removing need to fix legacy flows calling with --disassembler_opts
            log.warning(f"--disassembler_opts={', --disassembler_opts='.join(args.disassembler_opts)} are ignored for disassembler")
        return cls(disassembler_path=args.disassembler_path, disassembler_opts=args.disassembler_opts)

    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        if process.returncode != 0:
            if process.stderr is None:
                if output_file is None:
                    stdout = "No output file was produced"
                else:
                    with open(output_file, "r") as f:
                        stdout = f.read().strip()
                self._raise_toolchain_error(process, ToolFailureType.COMPILE_FAILURE, stdout)
            else:
                self._raise_toolchain_error(process, ToolFailureType.COMPILE_FAILURE, process.stderr)


class Objcopy(Tool):
    def __init__(
        self,
        objcopy_path: Optional[Path] = None,
        objcopy_opts: Optional[list[str]] = None,
    ):
        if objcopy_opts is None:
            objcopy_opts = []
        super().__init__(path=objcopy_path, env_name="RV_OBJCOPY", tool_name="riscv64-unknown-elf-objcopy", args=objcopy_opts)

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        objcopy_parser = parser.add_argument_group("Objcopy", description="Arguments for objcopy")
        # fmt: off
        objcopy_parser.add_argument("--objcopy_path", type=Path, default=None, help="Path to objcopy executable. If not provided, will use RV_OBJCOPY environment variable")
        objcopy_parser.add_argument("--objcopy_opts", nargs="*", default=[], help="Additional args to pass to the objcopy")
        # fmt: on

    @classmethod
    def from_clargs(cls, args: argparse.Namespace):
        return cls(objcopy_path=args.objcopy_path, objcopy_opts=args.objcopy_opts)

    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        if process.returncode != 0:
            log.error(f"Objcopy failed - stderr: {process.stderr}, stdout: {process.stdout}, returncode: {process.returncode}")
            self._raise_toolchain_error(process, ToolFailureType.COMPILE_FAILURE, process.stderr)


class Spike(Tool):
    def __init__(
        self,
        spike_path: Optional[Path] = None,
        spike_args: Optional[list[str]] = None,
        spike_isa: str = "",
        third_party_spike: bool = False,
        spike_max_instr: int = 2000000,
    ):
        if spike_args is None:
            spike_args = []

        args = spike_args + ["-l", "--log-commits"]
        tool_name = "spike" if third_party_spike else "tt_spike"

        # Without --spike_isa, callers set spike_isa from the cpuconfig (set_isa_from_features)
        self.isa_overridden = bool(spike_isa)
        self.spike_isa = spike_isa
        self.third_party_spike = third_party_spike

        if not third_party_spike:
            self.varch = {"vlen": 256, "elen": 64}
            args.append(f"--max-instrs={spike_max_instr}")
        else:
            self.varch = None

        super().__init__(path=spike_path, env_name="SPIKE_PATH", tool_name=tool_name, args=args)

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        spike_parser = parser.add_argument_group("Spike", description="Arguments that affect Spike ISS behavior")
        spike_parser.add_argument("--spike_path", type=Path, default=None, help="Path to spike executable")
        spike_parser.add_argument("--spike_args", nargs="*", default=[], help="Additional spike args to pass to the simulator")
        spike_parser.add_argument("--spike_isa", type=str, default=None, help="ISA string to pass to ISS --isa")
        spike_parser.add_argument("--third_party_spike", action="store_true", help="Use public version of spike. Default is internal spike")
        spike_parser.add_argument("--spike_max_instr", type=int, default=2000000, help="Max instructions to simulate on spike")

    @classmethod
    def from_clargs(cls, args: argparse.Namespace):
        return cls(spike_path=args.spike_path, spike_args=args.spike_args, spike_isa=args.spike_isa, third_party_spike=args.third_party_spike, spike_max_instr=args.spike_max_instr)

    def _classify(self, process: subprocess.CompletedProcess, output_file: Optional[Path]):
        if process.returncode != 0:
            self._raise_toolchain_error(process, ToolFailureType.NONZERO_EXIT)

    def run(self, output_file=None, cwd=None, timeout=90, args: Optional[list[str]] = None, stdin_text: Optional[str] = None):
        raise NotImplementedError("Use run_iss() instead of run() for this tool.")

    def set_isa_from_features(self, spike_isa: str, vector: bool) -> None:
        """
        Use a cpuconfig-derived ``--isa`` unless ``--spike_isa`` was given. Upstream spike has no ``--varch``, so its vector length goes in the ISA.
        """
        if self.isa_overridden:
            return
        self.spike_isa = spike_isa
        if self.third_party_spike and vector:
            self.spike_isa += "_zvl256b_zve64d"

    @staticmethod
    def _spike_supports_misaligned(spike_executable) -> bool:
        """Check if the spike executable supports the --misaligned flag."""
        try:
            result = subprocess.run(
                [spike_executable, "--help"],
                text=True,
                capture_output=True,
                timeout=10,
            )
            combined_output = (result.stdout or "") + (result.stderr or "")
            return "--misaligned" in combined_output
        except (subprocess.TimeoutExpired, OSError):
            return False

    def run_iss(self, elf_file: Path, output_file, cwd=None, timeout=60, args: Optional[list[str]] = None) -> subprocess.CompletedProcess:
        if args is not None:
            extra_args = args
        else:
            extra_args = []

        isa = self.spike_isa

        # Handle --misaligned: pass through if spike supports it,
        # otherwise replace with _zicclsm ISA extension.
        if "--misaligned" in extra_args:
            if not self._spike_supports_misaligned(self.executable):
                extra_args = [a for a in extra_args if a != "--misaligned"]
                if isa and "_zicclsm" not in isa.lower():
                    isa = f"{isa}_zicclsm"

        if isa:
            extra_args.append(f"--isa={isa}")
        if self.varch:
            extra_args.append(f"--varch=vlen:{self.varch['vlen']},elen:{self.varch['elen']}")
        extra_args.extend([str(elf_file)])
        return super().run(output_file=output_file, cwd=cwd, timeout=timeout, args=extra_args)
