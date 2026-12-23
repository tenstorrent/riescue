# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import argparse
import os
from pathlib import Path
from riescue.lib.toolchain import Toolchain, Compiler, Disassembler


def experimental_toolchain_from_args(args: argparse.Namespace) -> Toolchain:
    """
    Create experimental toolchain from command line arguments.
    No state, just logic to use a different toolchain (clang) if using some vector / fp extensions.

    This might be better as a toolchain extension or in a riescuec-specific toolchain
    """
    # Use build_both=True so a missing ISS tool degrades gracefully instead
    # of raising FileNotFoundError before the caller's fallback logic runs.
    _tc = Toolchain.from_clargs(args, build_both=True)
    whisper = _tc.whisper
    spike = _tc.spike

    experimental_enabled = any(
        [
            args.rv_zvknhb_experimental,
            args.rv_zvkg_experimental,
            args.rv_zvbc_experimental,
            args.rv_zvfbfwma_experimental,
            args.rv_zvfbfmin_experimental,
            args.rv_zfbfmin_experimental,
            args.rv_zvbb_experimental,
        ]
    )

    # FIXME: this should probably be part of the toolchain package, as experimental_tool.py
    if experimental_enabled:
        # legacy experimental features support
        compiler_march = ["rv64imafdcvh_zfh_zba_zbb_zbc_zbs"]
        disassembler_opts = []
        if args.rv_zfbfmin_experimental:
            compiler_march.append("_zfbfmin0p6")
            disassembler_opts.append("zfbfmin")
        if args.rv_zvfbfmin_experimental:
            compiler_march.append("_zvfbfmin0p6")
            disassembler_opts.append("zvfbfmin")
        if args.rv_zvbb_experimental:
            compiler_march.append("_zvbb1")
            disassembler_opts.append("zvbb")
        if args.rv_zvfbfwma_experimental:
            compiler_march.append("_zvfbfwma0p6")
            disassembler_opts.append("zvfbfwma")
        if args.rv_zvbc_experimental:
            compiler_march.append("_zvbc1")
            disassembler_opts.append("zvbc")
        if args.rv_zvkg_experimental:
            compiler_march.append("_zvkg1")
            disassembler_opts.append("zvkg")
        if args.rv_zvknhb_experimental:
            compiler_march.append("_zvknhb1")
            disassembler_opts.append("zvknhb")
        compiler_march.extend(["_zifencei_zicsr"])

        compiler_path = args.experimental_compiler or args.compiler_path or os.getenv("EXPERIMENTAL_COMPILER")
        if not compiler_path:
            raise ValueError("Experimental compiler path is not set. Explicitly set --compiler_path or --experimental_compiler, or define EXPERIMENTAL_COMPILER environment variable.")
        compiler_opts = args.compiler_opts + ["-menable-experimental-extensions"]
        compiler = Compiler(
            compiler_path=Path(compiler_path),
            compiler_opts=compiler_opts,
            compiler_march="".join(compiler_march),
            test_equates=args.test_equates,
        )

        diassembler_path = args.experimental_objdump or args.disassembler_path or os.getenv("EXPERIMENTAL_OBJDUMP")
        if not diassembler_path:
            raise ValueError("Experimental objdump path is not set. Explicitly set --disassembler_path or --experimental_objdump, or define EXPERIMENTAL_OBJDUMP environment variable.")
        disassembler = Disassembler(
            disassembler_path=Path(diassembler_path),
            disassembler_opts=disassembler_opts,
        )
    else:
        compiler = Compiler.from_clargs(args)
        disassembler = Disassembler.from_clargs(args)
    tc = Toolchain(compiler=compiler, disassembler=disassembler, spike=spike, whisper=whisper)

    # Toolchain.__init__ prefers spike when both are present, but
    # --iss (default "whisper") should control the primary simulator.
    iss_choice = args.iss
    if iss_choice == "whisper" and whisper is not None:
        tc.simulator = whisper
        tc.tool_name = "whisper"
    elif iss_choice == "spike" and spike is not None:
        tc.simulator = spike
        tc.tool_name = "spike"

    return tc
