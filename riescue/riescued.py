# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import shlex
import shutil
import sys
import logging
import argparse
from pathlib import Path
from typing import Optional, Union
import re


import riescue.lib.logger as RiescueLogger
from riescue.lib.rand import RandNum, initial_random_seed
from riescue.lib.enums import Xlen
from riescue.dtest_framework.artifacts import GeneratedFiles
from riescue.dtest_framework.parser import Parser
from riescue.dtest_framework.config import FeatMgr, FeatMgrBuilder, Conf
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.generator import Generator
from riescue.dtest_framework.lib.discrete_test import DiscreteTest
from riescue.lib.cli_base import CliBase
from riescue.lib.toolchain import Toolchain, Spike, Whisper, elf_symbols
from riescue.lib.csr_manager.csr_manager_interface import CsrManagerInterface


log = logging.getLogger("riescue")  # special case because riescued can be a main module


class RunnerError(Exception):
    pass


class RiescueD(CliBase):
    """
    RiescueD is the main class for the RiescueD framework. Used to generate and compile tests.

    Constructor makes run_dir if it doesn't exist and picks a random seed if unset.


    :param testfile: RiescueD Assembly File (.rasm) ; to be suffixed with ``.rasm`` in the future.
    :param cpuconfig: CPU Config file with memory map and features
    :param run_dir: The directory to run the test in. Defaults to current directory
    :param seed: The seed to use for the random number generator. Defaults to a random number in range 0 to 2^32
    :param toolchain: The ``Toolchain`` to use for the test. Defaults to a default ``Toolchain`` object if not provided
    """

    package_path = Path(__file__).parent

    def __init__(
        self,
        testfile: Path,
        cpuconfig: Path = Path("dtest_framework/lib/config.json"),
        run_dir: Path = Path("."),
        seed: Optional[int] = None,
        toolchain: Optional[Toolchain] = None,
    ):
        self.run_dir = run_dir.resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.testfile = self._resolve_path(testfile)
        self.testname = self.testfile.stem
        self.cpuconfig = self._resolve_path(cpuconfig if cpuconfig is not None else Path("dtest_framework/lib/config.json"))
        self.generated_files = GeneratedFiles.from_testname(self.testname, self.run_dir)

        if seed is None:
            seed = initial_random_seed()
        self.rng = RandNum(seed)

        if toolchain is None:
            self.toolchain = Toolchain()
        else:
            self.toolchain = toolchain

        log.info(f"Initialized RiescueD with seed: {self.rng.get_seed()}")
        log.debug("Initializing pool")
        self.pool = Pool()
        self.pool.testname = self.testname
        parser = Parser(self.testfile, pool=self.pool)

        self.parsed_data = parser

        # This internally passes data to Pool, which makes Parser harder to test. It should be changed to return a ParsedData dataclass and passed to Pool constructor or a pool class method
        # Pool is only required for generator. With assumption that 1 RiescueD object corresponds to a single test:
        # 1. Parse test header here, create self.parsed_data: ParsedData
        # 2. Pass self.parsed_data to FeatMgrBuilder in configure()
        # 3. Pass self.parsed_data to Pool constructor / pool class method in generate()

        parser.parse()

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        """
        Adds group arguments to the parser. Includes arguments for FeatMgr, RiescueLogger, Compiler, Disassembler, Spike, and Whisper.
        """
        parser.add_argument(
            "--testfile",
            "-t",
            type=Path,
            help="Testname with path to be compiled with RiESCUE-D",
        )
        parser.add_argument(
            "--testname",
            type=Path,
            help="Legacy switch to be deprecated, use --testfile instead.",
        )
        parser.add_argument(
            "--run_dir",
            "-rd",
            type=Path,
            default="./",
            help="Run directory where the test will be run",
        )
        parser.add_argument("--seed", type=int, help="Seed for the test")
        parser.add_argument(
            "--cpuconfig",
            type=Path,
            default=None,
            help="Path to cpu feature configuration. Defaults to dtest_framework/lib/config.json",
        )
        # --csr_config is defined in dtest_framework/config/cmdline.py (pulled in here via
        # FeatMgrBuilder.add_arguments) so it is shared by RiescueD, RiescueC and other front ends.

        run_args = parser.add_argument_group(
            "Run Control",
            "Arguments that modify the run flow - runnning simulators, compilers, excluding OS code",
        )
        run_args.add_argument(
            "--elaborate_only",
            action="store_true",
            default=None,
            help="Only elaborate the test but dont attempt to call external compiler or simulator",
        )
        run_args.add_argument(
            "--run_iss",
            action="store_true",
            default=None,
            help="Run ISS with the test. Default ISS is Whisper, but can be run with any other ISS using --iss <iss>",
        )
        run_args.add_argument(
            "--disassemble_test",
            "-disassemble_test",
            action="store_true",
            default=False,
            help="Disassemble the compiled ELF into a .dis file. Off by default; disassembly costs CPU time and disk space and is only needed when inspecting the test",
        )

        FeatMgrBuilder.add_arguments(parser)
        RiescueLogger.add_arguments(parser)
        Toolchain.add_arguments(parser)

    @classmethod
    def run_cli(cls, args=None, **kwargs):
        """
        Main entry point for the RiescueD command line interface. Called when running ``python3 -m riescued``

        :param args: Command line arguments. Passed to argparse, if not provided, sys.argv is used.
        """

        parser = argparse.ArgumentParser()
        cls.add_arguments(parser)
        cl_args = parser.parse_args(args)

        rd = cls.from_clargs(cl_args, **kwargs)

        # Print command for debug
        if args is not None:
            cmd_str = "riescued.py " + " ".join(args)
        else:
            cmd_str = " ".join(sys.argv)
        print(cmd_str)

        # Print reproducible command (argv already has all args; append seed if auto-generated)
        argv = sys.argv[1:] if args is None else list(args)
        seed_suffix = ["--seed", str(rd.rng.get_seed())] if cl_args.seed is None else []
        print("# Reproducible: riescued.py " + shlex.join(argv + seed_suffix))
        rd.run(
            cl_args,
            elaborate_only=cl_args.elaborate_only,
            run_iss=cl_args.run_iss,
        )
        return rd

    @classmethod
    def from_clargs(cls, cl_args, **kwargs):
        """
        Create a RiescueD instance from command line arguments.
        """
        testname = cl_args.testname
        testfile = cl_args.testfile
        if testname and testfile:
            raise ValueError("Cannot use both --testname and --testfile; just use --testfile")
        if testname:
            print("Warning: --testname is deprecated, use --testfile instead")  # FIXME: move to logger
            testfile = testname
        if testfile is None:
            raise ValueError("Testfile is required when running from CLI")

        return cls(
            testfile=testfile,
            cpuconfig=cl_args.cpuconfig,
            run_dir=cl_args.run_dir,
            seed=cl_args.seed,
            toolchain=Toolchain.from_clargs(cl_args),
        )

    def run(
        self,
        cl_args: argparse.Namespace,
        elaborate_only: bool = False,
        run_iss: bool = False,
        conf: Optional[list[Conf]] = None,
    ) -> GeneratedFiles:
        """
        Run RiescueD configuration, generation, and compilation. Simulate if requested.

        :param cl_args: Command line arguments
        :param elaborate_only: Generate assembly file, don't compile or simulate
        :param run_iss: Run ISS with the test. Default ISS is Whisper, but can be run with any other ISS using --iss <iss>
        :param selfcheck: Dump selfcheck_data region to disk after ISS run (requires --run_iss with Whisper)
        :param conf: Optional ``Conf`` object to modify ``FeatMgr``. CLI-passed ``Conf`` takes priority over ``Conf`` passed into this method

        :return: Generated files; structure containing all generated files
        """

        # Ideally this is done in constructor
        test_logfile = self.run_dir / f"{self.testname}.testlog"
        RiescueLogger.from_clargs(args=cl_args, default_logger_file=test_logfile)

        _csr_config = getattr(cl_args, "csr_config", None)
        if _csr_config is not None:
            _csr_config = self._resolve_path(_csr_config)
        CsrManagerInterface.set_csr_config_path(_csr_config)

        featmgr = self.configure(args=cl_args, conf=conf)
        self.generate(featmgr)
        if elaborate_only:
            log.info("Elaboration complete. Exiting...")
            return self.generated_files

        disassemble = getattr(cl_args, "disassemble_test", False)
        self.build(featmgr, disassemble=disassemble)
        run_selfcheck = featmgr.selfcheck
        if run_selfcheck:
            if self.toolchain.whisper is None:
                raise ValueError("Whisper is required for selfcheck mode. Provide Whisper in toolchain configuration")
            self.simulate(
                featmgr,
                iss=self.toolchain.whisper,
                whisper_config_json_override=cl_args.whisper_config_json,
                dump_selfcheck=True,
            )

            self.build(featmgr, relink_selfcheck=True, disassemble=disassemble)

        if run_iss:
            if self.toolchain.simulator is None:
                raise ValueError("No ISS selected. Provide ISS in toolchain configuration")
            self.simulate(
                featmgr,
                iss=self.toolchain.simulator,
                whisper_config_json_override=cl_args.whisper_config_json,
            )

        return self.generated_files

    def configure(self, args: Optional[argparse.Namespace] = None, conf: Optional[list[Conf]] = None) -> FeatMgr:
        """
        Configure ``FeatMgr`` object for generation. ``FeatMgr`` can be modified before generation.

        :param args: optional ``argparse.Namespace`` object used to build ``FeatMgr``. If not provided, ``FeatMgr`` is built with test header and cpu config.
        :param conf: optional ``Conf`` object to modify ``FeatMgr``. CLI-passed ``Conf`` takes priority over ``Conf`` passed into this method

        :return: Constructed ``FeatMgr`` object
        """

        log.debug("Initializing FeatMgr")
        featmgr_builder = FeatMgrBuilder()
        if conf is not None:
            featmgr_builder.conf.extend(conf)
        featmgr_builder.with_test_header(self.parsed_data.test_header)
        featmgr_builder.with_cpu_json(self.cpuconfig)
        if args is not None:
            featmgr_builder.with_args(args)
        featmgr_builder.with_vector_delegations(self.pool.parsed_vector_delegations)
        return featmgr_builder.build(rng=self.rng)

    def generate(self, featmgr: FeatMgr) -> GeneratedFiles:
        """

        Generate the test code into an assembly file, linker script, and any additional files.

        Uses :class:`FeatMgr` object to generate the test code. Modifies
        :returns: The internal :attr:`generated_files` instance, a :class:`GeneratedFiles` object containing paths to generated files.
        """
        # Copy test s file to current directory
        try:
            shutil.copy(self.testfile, self.run_dir)
        except shutil.SameFileError:
            pass

        # review this part (is it necessary? Should this be done in FeatMgr or inside pool?)
        for test in self.pool.parsed_discrete_tests.keys():
            dtest = DiscreteTest(name=test, priv=featmgr.priv_mode)
            self.pool.add_discrete_test(dtest)

        log.info(f"test_config: env: {featmgr.env}")
        log.info(f"test_config: secure_mode: {featmgr.secure_mode}")
        log.info(f"test_config: priv: {featmgr.priv_mode}")
        log.info(f"test_config: paging: {featmgr.paging_mode}")
        log.info(f"test_config: paging_g: {featmgr.paging_g_mode}")

        # Resolve rvmodel_macros path; default to built-in HTIF macros
        if featmgr.rvmodel_macros is not None:
            featmgr.rvmodel_macros = self._resolve_path(featmgr.rvmodel_macros)
        else:
            featmgr.rvmodel_macros = self.package_path / "dtest_framework/lib/rvmodel_macros/rvmodel_macros_htif.h"
            log.warning(
                f"--rvmodel_macros not provided; falling back to default {featmgr.rvmodel_macros.name}. "
                f"Other variants in dtest_framework/lib/rvmodel_macros/ (e.g. rvmodel_macros_uart.h) are NOT being used."
            )

        if featmgr.link_objs:
            featmgr.link_objs = [self._resolve_path(p) for p in featmgr.link_objs]
            seen: set[Path] = set()
            for obj_path in featmgr.link_objs:
                resolved = obj_path.resolve()
                if resolved in seen:
                    raise ValueError(f"--link_obj {obj_path} was given more than once")
                seen.add(resolved)
            for path in [*featmgr.link_objs, self.run_dir]:
                if '"' in str(path):
                    raise ValueError(f"path {path} contains a double quote, which cannot be written into the linker script")

        # Call various generators
        test_gen = Generator(rng=self.rng, pool=self.pool, featmgr=featmgr, run_dir=self.run_dir)
        test_gen.generate(file_in=self.testfile, generated_files=self.generated_files)
        return self.generated_files

    def build(self, featmgr: FeatMgr, relink_selfcheck: bool = False, generator: Optional[Generator] = None, disassemble: bool = False) -> GeneratedFiles:
        """
        Compile the test code. Optionally disassemble the resulting ELF.

        :param featmgr: ``FeatMgr`` object
        :param relink_selfcheck: If true, don't compile test and relink test with selfcheck data from previous ISS run
        :param generator: [Deprecated] ``Generator`` object, currently ignored
        :param disassemble: If true, disassemble the ELF into ``generated_files.dis``
        :returns: The internal :attr:`generated_files` instance, a :class:`GeneratedFiles` object containing paths to generated files.
        """

        if generator is not None:
            log.warning("generator parameter is deprecated and will be removed in a future version.")

        compiler = self.toolchain.compiler
        # -march/-mabi come from the cpuconfig's enabled features unless the user passed one
        xlen_args: list[str] = []
        if not compiler.march_overridden:
            xlen_args = [f"-march={featmgr.get_compiler_march_string()}"]
            mabi = featmgr.get_compiler_mabi_string()
            if mabi is not None and not compiler.mabi_overridden:
                xlen_args.append(f"-mabi={mabi}")
        linker_script = self.generated_files.linker_script

        # fmt: off
        compiler_args = [
            "-I", str(self.run_dir),
            "-c",
        ] + xlen_args
        if featmgr.compiler_include_dir is not None:
            compiler_args.extend(["-I", str(featmgr.compiler_include_dir)])
        if relink_selfcheck:
            self.generated_files.selfcheck_asm = self.run_dir / f"{self.testname}_selfcheck_dump.s"
            self.generated_files.selfcheck_obj = self.run_dir / f"{self.testname}_selfcheck_dump.o"

            if self.generated_files.selfcheck_dump is None:
                raise ValueError("selfcheck_dump path is not set. Run simulate() with dump_selfcheck=True first")

            with open(self.generated_files.selfcheck_dump, "r") as selfcheck_dump:
                line = selfcheck_dump.readline()
                assert line.startswith("@"), "Expected first line in selfcheck dump to be address line starting with @"

                with open(self.generated_files.selfcheck_asm, "w") as selfcheck_asm:
                    selfcheck_asm.write(".section .selfcheck_data, \"aw\"\n")

                    for line in selfcheck_dump:
                        assert not line.startswith("@"), "Expected no address lines in selfcheck dump after first line"
                        for byte_str in line.strip().split():
                            byte = int(byte_str, 16)
                            selfcheck_asm.write(f".byte 0x{byte:02x}\n")

            compiler_args.extend([
                "-o", str(self.generated_files.selfcheck_obj),
                str(self.generated_files.selfcheck_asm),
            ])
        else:
            compiler_args.extend([
                str(self.generated_files.assembly),
            ])

        if featmgr.big_endian:
            compiler_args.append("-mbig-endian")

        compiler.run(cwd=self.run_dir, args=compiler_args)

        linker_args = xlen_args + [
            "-T", str(linker_script),
            "-o", str(self.generated_files.elf),
            str(self.generated_files.obj),
            # skip_page_map sections (M-mode runtime/code) are fetched untranslated at
            # their physical address, so their VMA is that PA (an identity label). A
            # mapped section's VMA is a virtual address in a page-table space that
            # resolves to a *different* PA. The two live in different translation
            # regimes but share one flat VMA namespace in the ELF, so their VMAs can
            # coincide numerically while their bytes load to distinct LMAs -- harmless.
            # ld's overlap check models only the flat VMA namespace and cannot tell the
            # two regimes apart, so it rejects the benign coincidence; disable it.
            "-Wl,--no-check-sections",
        ]
        if relink_selfcheck:
            linker_args.append(str(self.generated_files.selfcheck_obj))

        if featmgr.big_endian:
            linker_args.append("-F")
            linker_args.append("elf32-bigriscv" if featmgr.xlen == Xlen.XLEN32 else "elf64-bigriscv")
            linker_args.append("-mbig-endian")

        if featmgr.uses_link_sections():
            assert self.generated_files.obj is not None
            test_obj_resolved = self.generated_files.obj.resolve()
            for obj_path in featmgr.link_objs:
                if obj_path.resolve() == test_obj_resolved:
                    raise ValueError(f"linked object {obj_path} collides with generated test object {self.generated_files.obj}")
            linker_args.append("-Wl,--start-group")
            linker_args.extend(str(p) for p in featmgr.link_objs)
            linker_args.extend(f"-l{lib}" for lib in featmgr.link_libs)
            linker_args.append("-Wl,--end-group")

        compiler.run(cwd=self.run_dir, args=linker_args)

        # Generate Disassembly. Opt-in: objdump on a large test is slow and produces a large
        # file nobody reads.
        if disassemble:
            disassembler = self.toolchain.disassembler
            disassembler_args = ["-D", str(self.generated_files.elf), "-M", "numeric"]
            disassembler.run(
                output_file=self.generated_files.dis,
                cwd=self.run_dir,
                args=disassembler_args,
                timeout=300,
            )

        return self.generated_files

    def _warn_pmp_grain_mismatch(self, whisper_config_json: Path) -> None:
        """Warn when a requested PMP region is finer than the whisper config's PMP grain."""
        try:
            text = whisper_config_json.read_text()
        except OSError:
            return
        match = re.search(r'"physical_memory_protection_grain"\s*:\s*"?(0x[0-9a-fA-F]+|\d+)"?', text)
        grain = int(match.group(1), 0) if match else 4
        finest = min((info.pmp_size for info in self.pool.pmp_regions.requested), default=None)
        if finest is not None and finest < grain:
            log.warning(f"{whisper_config_json.name} has physical_memory_protection_grain={grain}, but the test requests a {finest}-byte PMP region; set test_generation.pmp_granule to match the ISS")

    def simulate(
        self,
        featmgr: FeatMgr,
        iss: Union[Spike, Whisper],
        whisper_config_json_override: Optional[Path] = None,
        dump_selfcheck: bool = False,
    ) -> Path:
        """
        Run test code through ISS

        :param featmgr: ``FeatMgr`` object
        :param iss: ``Spike`` or ``Whisper`` object
        :param whisper_config_json_override: Optional path to whisper config json file to override default
        :param dump_selfcheck: Dump selfcheck_data region to disk after ISS run (requires Whisper)
        :return: Path to ISS log file
        """

        if dump_selfcheck and not isinstance(iss, Whisper):
            raise ValueError("Selfcheck dump is only supported with Whisper ISS")

        # In wysiwyg mode, we use a different end-of-test mechanism where we look for x31=0xc001c0de to be written
        # This is not supported by whisper, so we are using --endpc to the end of the test in whisper
        # To do this, we need to find the pc of label "failed" in the ELF symbol table and send it to --endpc
        # Later we parse whisper log to find out what was the last value written to the x31 to indicate pass|fail
        failed_pc = None
        if featmgr.wysiwyg:
            failed_sym = elf_symbols(self.generated_files.elf).get("failed")
            if failed_sym is None:
                log.warning("WYSIWYG mode failed to find the `failed` symbol in the ELF")
            else:
                # FIXME: need to document this a bit better
                # why is it +4 instructions from failed? Why is eot there and not just <end>: ?
                failed_pc = failed_sym + 0x10
                log.info(f"Setting end-of-sim pc to: {failed_pc:016x}")

        # Spike ISS path and args
        iss_args = []
        if isinstance(iss, Spike):

            iss.set_isa_from_features(featmgr.get_spike_isa_string(), vector=featmgr.is_feature_enabled("v"))
            iss_args.append("--priv=msu")
            iss_args.append(f"--pc=0x{featmgr.reset_pc:x}")
            iss_log = self.run_dir / f"{self.testname}_spike.log"
            if not featmgr.force_alignment:
                iss_args.append("--misaligned")

            if featmgr.mp_mode_on():
                iss_args.append(f"-p{featmgr.num_cpus}")

            if featmgr.tohost_nonzero_terminate or featmgr.fe_tb:
                iss_args.append("--tt-tohost-nonzero-terminate")
            if featmgr.big_endian:
                iss_args.append("--big-endian")

            if featmgr.wysiwyg and failed_pc is not None:
                iss_args += ["--end-pc", str(hex(failed_pc))]

        elif isinstance(iss, Whisper):
            iss_log = self.run_dir / f"{self.testname}_whisper.log"
            if whisper_config_json_override is not None:
                whisper_config_json = whisper_config_json_override
            elif featmgr.secure_mode:
                whisper_config_json = self.package_path / "dtest_framework/lib/whisper_secure_config.json"
            elif featmgr.xlen == Xlen.XLEN32:
                whisper_config_json = self.package_path / "dtest_framework/lib/whisper_rv32_config.json"
            elif featmgr.big_endian:
                whisper_config_json = self.package_path / "dtest_framework/lib/whisper_big_endian_config.json"
            else:
                whisper_config_json = self.package_path / "dtest_framework/lib/whisper_config.json"
            iss.whisper_config_json = whisper_config_json
            self._warn_pmp_grain_mismatch(Path(whisper_config_json))

            if not featmgr.linux_mode:
                # Non-linux RiescueD tests own their own trap handlers and ecalls; pass --raw
                # unconditionally so Whisper never auto-enables newlib/Linux syscall emulation
                # when linked objects or libraries happen to define libc symbols. --raw starts
                # at Whisper's configured reset PC, not the ELF entry, so pass the test's
                # reset_pc unless --whisper_startpc already did.
                iss_args += ["--raw"]
                if "--startpc" not in iss.args:
                    iss_args += [f"--startpc=0x{featmgr.reset_pc:x}"]
            if featmgr.mp_mode_on():
                iss_args += ["--quitany"]
                # Emit --harts for the contiguous case (including an explicit 0..N-1 list). For
                # discontiguous hart IDs, configuring Whisper's hart topology (cores/harts/
                # core_hart_id_offset, e.g. via --whisper_config_json) is the user's responsibility.
                if not featmgr.discontiguous_hartids():
                    iss_args += ["--harts", str(featmgr.num_cpus)]
                iss_args += ["--deterministic", "16", "--seed", str(self.rng.get_seed())]
            if featmgr.wysiwyg and failed_pc is not None:
                iss_args += ["--endpc", str(hex(failed_pc))]

            if dump_selfcheck:
                self.generated_files.selfcheck_dump = self.run_dir / f"{self.testname}_selfcheck_dump.hex"
                # Whisper dumps physical memory: the section's PA, not its VMA (a GPA under a bare VS-stage).
                selfcheck_dumpmem = f"{self.generated_files.selfcheck_dump}:@selfcheck_data_pa:@selfcheck_data_pa+@selfcheck_per_hart_size*@NUM_CPUS"
                resolved_dumpmem = iss.process_dumpmem_arg(self.generated_files.elf, selfcheck_dumpmem)
                iss_args += ["--dumpmem", resolved_dumpmem]
        else:
            raise ValueError("No ISS selected. Provide ISS in toolchain configuration")

        iss.run_iss(
            output_file=iss_log,
            elf_file=self.generated_files.elf,
            cwd=self.run_dir,
            timeout=120,
            args=iss_args,
        )

        # In wysiwyg mode, we need to parse the log file to find out what was the last value written to the x31
        if featmgr.wysiwyg:
            correct_wysiwyg_exit = False
            with open(iss_log, "r") as f:
                iss_lines = f.readlines()
            line = ""
            for line in iss_lines:
                if "x31" in line and "c001c0de" in line:
                    correct_wysiwyg_exit = True
            if not correct_wysiwyg_exit:
                raise RunnerError(f"WYSIWYG mode failed to find the correct exit value - last line {line}")

        log.info("\tTest \x1b[0;30;42m PASSED \x1b[0m successfully on ISS\n")
        return iss_log

    def _resolve_path(self, file: Union[str, Path]) -> Path:
        """
        Helper function to resolve config/test file paths. Tries relative to cwd, then package/install dir, then run_dir.

          relative to install directory.
        """
        if isinstance(file, str):
            filepath = Path(file).resolve()
        else:
            filepath = file.resolve()
        if not filepath.exists():
            filepath = (self.package_path / file).resolve()
        if not filepath.exists():
            filepath = (self.run_dir / file).resolve()
        if not filepath.exists():
            # temp until cpuconfig paths are fixed, check relative to install directory as last resort
            filepath = (self.package_path.parent / file).resolve()
        if not filepath.exists():
            raise FileNotFoundError(f"Couldn't resolve path to file - tried {Path(file).resolve()} and relative to install directory {filepath}")
        return filepath


def main():
    RiescueD.run_cli()


if __name__ == "__main__":
    main()
