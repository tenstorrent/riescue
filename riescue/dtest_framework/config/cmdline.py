# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import argparse
from pathlib import Path


def parse_hart_ids(value: str) -> list:
    "argparse type for --hart_ids: parse a comma-separated list of mhartid values into a list of ints"
    ids = []
    for tok in value.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            ids.append(int(tok, 0))
        except ValueError:
            raise argparse.ArgumentTypeError(f"Invalid hart id '{tok}' in --hart_ids; expected integers")
    if not ids:
        raise argparse.ArgumentTypeError("--hart_ids must contain at least one hart id")
    if len(set(ids)) != len(ids):
        raise argparse.ArgumentTypeError(f"--hart_ids must be unique, got {ids}")
    return ids


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """
    Command line arguments for ``FeatMgr``.  Runtime arguments for ``RiescueD`` are in ``riescued.py``

    All arguments should default to None, so the CLI adapter can set them to the default values.

    """

    parser.add_argument(
        "--tohost_nonzero_terminate",
        "-tnt",
        action="store_true",
        help="Spike option to be forwarded. Ends simulation immediately when tohost becomes nonzero.",
    )
    parser.add_argument(
        "--counter_event_path",
        type=Path,
        help="path to counter event file, used to randomize events in counter files",
    )
    parser.add_argument(
        "--csr_config",
        type=Path,
        default=None,
        help="Path to CSR config JSON. Defaults to riescue/lib/csr_manager/csr_config.json.",
    )

    logger_args = parser.add_argument_group("Logger", "Arguments to pass to logger")
    logger_args.add_argument(
        "--max_logger_file_gb",
        default=None,
        help="Max size of testlog file in GB",
        type=float,
    )

    test_env_args = parser.add_argument_group(
        "Test Environment", "Arguments that control test environment. Will override Riescue Directives in test file \ne.g.\t--test_priv_mode user \nwill take precedence over \n\t;#test.priv any"
    )
    test_env_args.add_argument(
        "--test_priv_mode",
        default=None,
        help="Specify privilege mode for the test to be forced. e.g. \n\t--test_priv_mode user. Legal values are: user, super, machine",
        type=str,
    )
    test_env_args.add_argument(
        "--test_arch",
        default=None,
        choices=["rv32", "rv64"],
        help="Specify base arch (XLEN) for the test to be forced. e.g. \n\t--test_arch rv32",
        type=str,
    )
    test_env_args.add_argument(
        "--test_paging_mode",
        default=None,
        help="Specify paging mode for the test to be forced. e.g. \n\t--test_paging_mode sv57",
        type=str,
    )
    test_env_args.add_argument(
        "--test_paging_g_mode",
        default=None,
        help="Specify g-stage paging mode for the test to be forced. e.g. \n\t--test_paging_g_mode sv57",
        type=str,
    )
    test_env_args.add_argument(
        "--test_env",
        default=None,
        help="Specify environment for the test to be forced. e.g. \n\t--test_env bare_metal",
        choices=["bare_metal", "virtualized"],
        type=str,
    )
    test_env_args.add_argument(
        "--test_env_any",
        action="store_true",
        default=None,
        help="Allow test environment to be randomly selected between bare_metal and virtualized if any is specified",
    )
    test_env_args.add_argument(
        "--test_secure_mode",
        default=None,
        choices=["on", "off", "random", "any"],
        help="Specify secure mode for the test to be forced. e.g. \n\t--test_secure_mode random \nIf random or any is selected then the probability of secure mode is 20%%",
        type=str,
    )
    test_env_args.add_argument(
        "--swid_init",
        default=None,
        choices=["0", "1", "random"],
        help="Initial matp.SWID the loader writes in secure mode. random (the default) picks 0 or 1 with equal probability. Ignored when secure mode is off.",
        type=str,
    )
    test_env_args.add_argument(
        "--supported_priv_modes",
        default=None,
        help="Specify privilege modes supported by the platform. e.g. \n\t--supported_priv_modes MSU. Default to MSU if not specified",
        choices=["MSU", "MS", "MU", "M"],
        type=str,
    )

    eot_args = parser.add_argument_group("End of Test", "Arguments that affect the end of test")
    eot_args.add_argument(
        "--tohost",
        default=None,
        help="Hardcoded address for tohost and HTIF IO section; Leaving blank uses value in memap, if none in memmap puts as variables at end of os_code",
        type=str,
    )
    eot_args.add_argument(
        "--eot_pass_value",
        default=None,
        help="Sets the end of test pass value; defaults to 1",
        type=lambda x: int(x, 0),
    )
    eot_args.add_argument(
        "--eot_fail_value",
        default=None,
        help="Sets the end of test fail value; defaults to 1",
        type=lambda x: int(x, 0),
    )
    eot_args.add_argument(
        "--print_rvcp_failed",
        action="store_true",
        default=None,
        help="Print RVCP FAILED message when discrete test fails",
    )
    eot_args.add_argument(
        "--print_rvcp_passed",
        action="store_true",
        default=None,
        help="Print RVCP PASSED message when discrete test passes",
    )
    eot_args.add_argument("--rvmodel_macros", type=Path, default=None, help="Path to rvmodel_macros.h")

    mp_args = parser.add_argument_group("Multiprocessor", "Arguments for multiprocessor tests")
    mp_args.add_argument(
        "--mp",
        default=None,
        help="Overrides MP enablement in cpuconfig file or overridden in test file. Legal values are: 'on', 'off'",
        type=str,
    )
    mp_args.add_argument(
        "--mp_mode",
        default=None,
        help="Overrides MP mode provided in cpuconfig file or overridden in test file. Legal values are: 'simultaneous', 'parallel'",
        type=str,
    )
    mp_args.add_argument(
        "--parallel_scheduling_mode",
        default=None,
        help="Ignored. Kept for legacy command-line compatibility.",
        type=str,
    )
    mp_args.add_argument(
        "--num_cpus",
        default=None,
        help="Overrides number of CPUs provided in cpuconfig file or overridden in test file. Legal values are positive integers",
        type=int,
    )
    mp_args.add_argument(
        "--hart_ids",
        default=None,
        help=(
            "Comma-separated list of mhartid values to generate the test for (e.g. '0,2,4'). "
            "Need not be contiguous. If omitted, hart IDs default to 0..num_cpus-1. "
            "Configuring the ISS to present these mhartid values is the user's responsibility."
        ),
        type=parse_hart_ids,
    )

    test_generation_args = parser.add_argument_group("Test Generation", "Arguments that affect test generation")
    test_generation_args.add_argument(
        "--single_assembly_file",
        "-saf",
        action="store_true",
        default=None,
        help="Indicates that all assembly is written to a single file. Ignoring this option means writing to a handful of .inc files",
    )
    test_generation_args.add_argument(
        "--force_alignment",
        action="store_true",
        default=None,
        help="Forces all data and code to be byte-aligned; Removes --misaligned from spike run_iss's args",
    )
    test_generation_args.add_argument(
        "--big_endian",
        "-big_e",
        action="store_true",
        default=None,
        help="Mode for enabling big-endian for cross-compilers and ISS",
    )
    test_generation_args.add_argument(
        "--more_os_pages",
        action="store_true",
        default=None,
        help="Ask riescued to generate more code and os_stack pages for long tests",
    )
    test_generation_args.add_argument(
        "--addrgen_limit_indices",
        action="store_true",
        default=None,
        help="Limit addrgen to not generate more than 4 addresses with the same index",
    )
    test_generation_args.add_argument(
        "--code_offset",
        default=None,
        help="Specify code offset where the test code should start. Must be 16-byte aligned. Default: Randomized 0-140h",
        type=int,
    )
    test_generation_args.add_argument(
        "--randomize_code_location",
        action="store_true",
        default=None,
        help="Randomize the code location in the test. Default: follows .runtime section",
    )
    test_generation_args.add_argument(
        "--identity_map_code",
        action="store_true",
        default=None,
        help="Identity map all contiguously allocated code sections. Forces VA == PA for these sections.",
    )
    test_generation_args.add_argument(
        "--map_imsic_pages",
        action="store_true",
        default=None,
        help="Identity map IMSIC peripheral pages.",
    )
    test_generation_args.add_argument(
        "--map_aclint_pages",
        action="store_true",
        default=None,
        help="Identity map ACLINT peripheral pages.",
    )
    test_generation_args.add_argument(
        "--repeat_times",
        "-rt",
        default=None,
        help="Number of times each discrete test should be run",
        type=int,
    )
    test_generation_args.add_argument(
        "--selfcheck",
        action="store_true",
        default=None,
        help="Enable selfchecking at the end of each discrete test by compiling in golden data from a run of the test in Whisper",
    )
    test_generation_args.add_argument(
        "--compiler-include-dir",
        type=Path,
        default=None,
        help="Directory to add to compiler include search path. Passed through to the compiler with -I.",
    )
    test_generation_args.add_argument(
        "--log_test_execution",
        action="store_true",
        default=None,
        help="Enable runtime logging of test execution",
    )

    new_args = parser.add_argument_group("New Arguments", "Arguments that are not yet fully enabled in FeatMgr")
    new_args.add_argument("--private_maps", action="store_true", default=None, help="Setup isolated page map address spaces")
    new_args.add_argument(
        "--link_obj",
        type=Path,
        action="append",
        default=None,
        help=(
            "Prebuilt ELF object (.o) or static archive (.a) to link into the test. Can be specified multiple times. "
            "RiescueD provides no stack or per-hart state for linked code; the test must set up a stack (one per hart if several harts call it) before calling into it."
        ),
    )
    new_args.add_argument(
        "--link_lib",
        type=str,
        action="append",
        default=None,
        help="Library name to link alongside --link_obj (passed as -l<name>, e.g. stdc++, c, m, gcc). Can be specified multiple times.",
    )

    new_args.add_argument(
        "--enable_machine_paging",
        action="store_true",
        default=None,
        help="Enable Machine privilege + paging mode for the test. Guest paging mode disabled",
    )

    bringup_args = parser.add_argument_group("Bringup", "Arguments for bringing up tests with minimal OS code")
    bringup_args.add_argument(
        "--fe_tb",
        "-fe_tb",
        action="store_true",
        default=None,
        help="Special considerations for FE testbench. They really can't know taken vs not-taken branches. So, jump to passed|failed is same for them. So, making passed=failed label",
    )
    bringup_args.add_argument(
        "--wysiwyg",
        action="store_true",
        default=None,
        help="'What You See Is What You Get mode; no OS code is added, only the test code is executed as it is. Intended for environments not monitoring tohost writes",
    )
    bringup_args.add_argument(
        "--linux_mode",
        action="store_true",
        default=None,
        help="Generate riescued OS code and prepare test to run it in the Linux environment. Runs endlessly",
    )
    bringup_args.add_argument(
        "--bringup_pagetables",
        action="store_true",
        default=None,
        help="Implies --wysiwyg and --addrgen_limit_indices, but enables switch to super and paging in the loader code",
    )

    addrgen_args = parser.add_argument_group("Address Generation", "Arguments that affect address generation")
    addrgen_args.add_argument(
        "--reserve_partial_phys_memory",
        action="store_true",
        default=None,
        help="\n".join(
            [
                "By default, Riescue-D will only reserve full physical address size specified by ;page_mapping(pagesize) or ;random_addr(size).",
                "If you want Riescued to only reserve 4kb size for all the addresses, use this option",
            ]
        ),
    )
    addrgen_args.add_argument(
        "--all_4kb_pages",
        action="store_true",
        default=None,
        help="Ask riescued to generate all 4KB pages",
    )
    addrgen_args.add_argument(
        "--disallow_mmio",
        action="store_true",
        default=None,
        help="Disallow MMIO in the test",
    )
    addrgen_args.add_argument(
        "--addrgen_limit_way_predictor_multihit",
        "-ag_limit_wp_multihit",
        action="store_true",
        default=None,
        help="Limit addrgen to not generate address with multi-hit in the way predictor",
    )

    trap_handler_args = parser.add_argument_group("Test OS Code", "Argumnets that affect Test OS code generation")
    trap_handler_args.add_argument(
        "--deleg_excp_to",
        "-deleg_excp_to",
        default=None,
        choices=["machine", "super"],
        help="\n".join(
            [
                "Specify privilege where all traps are handled. Can not be specified with any of --medeleg --mideleg --hedeleg --hideleg.",
                '"machine" specifies all traps should be handled in machine mode.',
                '"super" delegates all exceptions except ecalls to (hypervisor) supervisor mode.',
            ]
        ),
        type=str,
    )
    trap_handler_args.add_argument(
        "--switch_to_machine_page",
        "-switch_to_machine_page",
        default=None,
        help="Specify the page where the handler will return control after using ecall function 0xf0010001",
        type=str,
    )
    trap_handler_args.add_argument(
        "--switch_to_super_page",
        "-switch_to_super_page",
        default=None,
        help="Specify the page where the handler will return control after using ecall function 0xf0010002",
        type=str,
    )
    trap_handler_args.add_argument(
        "--switch_to_user_page",
        "-switch_to_user_page",
        default=None,
        help="Specify the page where the handler will return control after using ecall function 0xf0010003",
        type=str,
    )
    trap_handler_args.add_argument(
        "--excp_hooks",
        "-excp_hooks",
        action="store_true",
        default=None,
        help="\n".join(
            [
                "Insert exception handler hooks. RiescueD will call excp_handler_pre: and excp_handler_post:",
                "functions right before entering the exception hndler and after before returning from exception handler respectively",
            ]
        ),
    )
    trap_handler_args.add_argument(
        "--save_restore_gprs",
        "-save_restore_gprs",
        action="store_true",
        default=None,
        help="Force save/restore of all GPRs across the trap handler so user state is preserved when the handler clobbers scratch registers.",
    )

    # FIXME: Interrupts disabled by default. This should be removed in the future.
    trap_handler_args.add_argument(
        "--interrupts_enabled",
        "-ie",
        action="store_true",
        default=None,
        help="(deprecated) Interrupts are enabled by default. Disable with --interrupts_disabled",
    )
    trap_handler_args.add_argument(
        "--interrupts_disabled",
        action="store_true",
        default=None,
        help="Disable interrupts. By default interrupts are enabled in the handler.",
    )
    trap_handler_args.add_argument(
        "--skip_instruction_for_unexpected",
        action="store_true",
        default=None,
        help="Ambigious name - this should be something like 'ignore unexpected exceptions'.",
    )
    trap_handler_args.add_argument(
        "--check_xtinst",
        action="store_true",
        default=None,
        help=(
            "On every trap into M or HS mode, check that the value the hardware wrote to mtinst/htinst is one the "
            "RISC-V spec permits for the reported cause, and that a transformed value describes the instruction that "
            "actually trapped. Off by default. Requires "
            "the H extension, since the CSRs only exist with it."
        ),
    )

    rand_mem_bp_args = parser.add_argument_group(
        "Random Memory Breakpoint",
        "sdtrig load/store watchpoints randomly armed on a pool of memory addresses supplied via "
        ";#rand_mem_breakpoint_pool(addresses=[...]) directive(s) in the test. Multiple directives accumulate "
        "into one pool. The default BREAKPOINT (cause=3) handler round-robin re-arms the firing trigger's "
        "tdata2 to the next pool address (preserves program order via re-execute), bounded by max_fires.",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_breakpoint_pct",
        default=None,
        type=int,
        help="Probability (0-100) of arming the random-memory BP feature this run. 0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_n_triggers",
        default=None,
        type=int,
        help="Number of distinct watchpoints to arm at startup (default 1, capped at 4: the load/store-capable trigger slots 4-7).",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_max_fires",
        default=None,
        type=int,
        help="Max number of BP fires that re-arm (the trigger moves to a spare pool address). With --rand_mem_breakpoint_pct the "
        "(max_fires+1)-th fire disables every trigger; with --set_trigger a fire past the budget disables only the trigger that fired. Default 0.",
    )
    rand_mem_bp_args.add_argument(
        "--set_trigger",
        default=None,
        type=int,
        help="Arm N sdtrig triggers at startup (no probability roll), drawn over --set_trigger_types: up to 4 load/store "
        "watchpoints on the ;#rand_mem_breakpoint_pool addresses, up to 4 execute breakpoints on the "
        ";#rand_code_breakpoint_pool labels and 1 icount trigger. The icount trigger counts in S/U/VS/VU only, so it is not "
        "armed in a machine-mode test, which runs no code in those modes. Fewer than N are armed, with a warning, when the "
        "slots or pools do not allow N; generation fails when no trigger at all can be armed. Each fire is serviced by "
        "the default BREAKPOINT handler and the instruction re-executes; a trigger is disabled after it fired unless "
        "--rand_mem_max_fires gives a re-arm budget. Turns on --save_restore_gprs. --rand_mem_breakpoint_pct, "
        "--rand_mem_n_triggers and --rand_mem_inject_icount_pct are ignored with it. 0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--set_trigger_types",
        default=None,
        type=str,
        help="Comma-separated trigger types --set_trigger draws from: execute, load, store, load_store, icount. " "Default: load,store,load_store,icount.",
    )
    rand_mem_bp_args.add_argument(
        "--tb_trigger_pcs",
        default=None,
        type=int,
        help="Number of testbench-provided PCs to arm triggers on: execute breakpoints on slots 0-3 (at most 4). "
        "The M-mode loader reads this hart's block (rv_tester +iss_select_*): --tb_trigger_points_addr (default cpuconfig mmap.io.trickbox + 0x70000) "
        "+ mhartid * --tb_trigger_points_stride, header 'TRGP' v1, 4 PC, 4 load and 4 store positions of VA + tag. "
        "It arms a single-shot breakpoint trigger on each point, in the privilege mode of its tag; the test fails at the end unless each armed one fired. "
        "No header: nothing is armed (the testbench's standalone pass). Single-hart tests. 0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--tb_trigger_loads",
        default=None,
        type=int,
        help="Number of testbench-provided load addresses to arm triggers on: load watchpoints on slots 4-7 (loads + stores at most 4). "
        "The M-mode loader reads this hart's block (rv_tester +iss_select_*): --tb_trigger_points_addr (default cpuconfig mmap.io.trickbox + 0x70000) "
        "+ mhartid * --tb_trigger_points_stride, header 'TRGP' v1, 4 PC, 4 load and 4 store positions of VA + tag. "
        "It arms a single-shot breakpoint trigger on each point, in the privilege mode of its tag; the test fails at the end unless each armed one fired. "
        "No header: nothing is armed (the testbench's standalone pass). Single-hart tests. 0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--tb_trigger_stores",
        default=None,
        type=int,
        help="Number of testbench-provided store addresses to arm triggers on: store watchpoints on the slots after the load ones. "
        "The M-mode loader reads this hart's block (rv_tester +iss_select_*): --tb_trigger_points_addr (default cpuconfig mmap.io.trickbox + 0x70000) "
        "+ mhartid * --tb_trigger_points_stride, header 'TRGP' v1, 4 PC, 4 load and 4 store positions of VA + tag. "
        "It arms a single-shot breakpoint trigger on each point, in the privilege mode of its tag; the test fails at the end unless each armed one fired. "
        "No header: nothing is armed (the testbench's standalone pass). Single-hart tests. 0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--tb_trigger_points_addr",
        default=None,
        type=lambda value: int(value, 0),
        help="Base address of the testbench's per-hart trigger point blocks (rv_tester +trigger_points_addr). "
        "Default: cpuconfig mmap.io.trickbox address + trigger_points_offset (0x70000), i.e. 0x9070000.",
    )
    rand_mem_bp_args.add_argument(
        "--tb_trigger_points_stride",
        default=None,
        type=lambda value: int(value, 0),
        help="Bytes between two harts' trigger point blocks, block = base + mhartid * stride (rv_tester +trigger_points_stride). Power of two, default 0x200.",
    )
    rand_mem_bp_args.add_argument(
        "--set_trigger_expect_all_fired",
        action="store_true",
        default=None,
        help="With --set_trigger: the test fails at the end unless every armed trigger fired, the load/store watchpoints "
        "included (same as the ;#set_trigger_expect_all_fired directive). Without it only the execute breakpoints must fire: "
        "the watchpoints match the first byte of a pool address, which random code may never access, and a short test may not reach the icount count.",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_inject_icount_pct",
        default=None,
        type=int,
        help="Inner gate (rolled only when --rand_mem_breakpoint_pct rolls true): probability "
        "(0-100) of additionally arming an icount trigger on slot 8 with a random count. "
        "Shares the --rand_mem_max_fires re-arm budget with the mcontrol6 watchpoints; on "
        "each re-arm the icount count is freshly randomized from the density-selected range. "
        "0 = off (default).",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_icount_density",
        default=None,
        choices=["often", "moderate", "sparse"],
        help="Random count range used for the injected icount trigger: "
        "often = [1,100], moderate = [1,1000] (default), sparse = [1,10000]. "
        "Only meaningful when --rand_mem_inject_icount_pct > 0.",
    )
    rand_mem_bp_args.add_argument(
        "--rand_mem_icount_park_pct",
        default=None,
        type=int,
        help="Probability (0-100) of parking a non-firing icount trigger on slot 8 and leaving it "
        "selected in tselect for the whole test. Independent of --rand_mem_breakpoint_pct: needs no "
        "address pool and registers no handler. The action is drawn from the trace actions only "
        "(trace_on/trace_off/trace_notify) so a fire raises no exception; count/hit/pending/priv_mode "
        "are randomized. Exists so architectural coverage of icount-gated state is sampled by ordinary "
        "random tests instead of only by directed sdtrig tests. 0 = off (default).",
    )

    debug_args = parser.add_argument_group("Debug Mode", "Arguments for ;#debug_block() tests (RISC-V Debug Spec Ch.4)")
    debug_args.add_argument(
        "--debug_blocks_policy",
        default=None,
        choices=["in_order", "random_order", "pick_one"],
        help="Order the debug ROM dispatcher cycles through the ;#debug_block()s on successive debug-mode entries: "
        "in_order (default, file order), random_order (seed-drawn permutation of all blocks) or pick_one (one seed-drawn block).",
    )

    pma_pmp_args = parser.add_argument_group("PMA/PMP", "Arguments for PMA/PMP tests")
    pma_pmp_args.add_argument(
        "--setup_pmp",
        action="store_true",
        default=None,
        help="Ask riescued to setup PMP registers (on by default; cpu_config test_generation.num_pmp_entries=0 disables it)",
    )
    pma_pmp_args.add_argument(
        "--pmp_catchall",
        action="store_true",
        default=None,
        help="Add RWX catchall PMP entries covering all memory at the last two entries (on by default)",
    )
    pma_pmp_args.add_argument(
        "--needs_pma",
        action="store_true",
        default=None,
        help="Indicates if the test wants to enable PMA functionality of Riescue-D",
    )
    pma_pmp_args.add_argument(
        "--num_pmas",
        default=None,
        help="Number of PMACFG registers implemented. Changing this number requires a matching whisper config",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--enable_pma_randomization",
        action="store_true",
        default=None,
        help="Program randomized decoy PMA regions with legal random pmacfg/pmamask values (implies --needs_pma)",
    )
    pma_pmp_args.add_argument(
        "--pma_random_regions",
        default=None,
        help="Number of randomized decoy PMA regions when --enable_pma_randomization is set",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--pma_random_mask_pct",
        default=None,
        help="Percent [0-100] of randomized decoy PMA regions that get a nonzero pmamask",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--pma_carveout_mask_pct",
        default=None,
        help="Percent [0-100] of named pma_* carve-out regions that get a random pmamask (requires --enable_pma_randomization)",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--pte_in_pma_pct",
        default=None,
        help="Percent [0-100] chance that a page-table frame without a page_mapping pma_* key is placed in an existing walk-legal test PMA region "
        "(drawn per mapping and table level; each address space's root once)",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--pma_indirect_access_pct",
        default=None,
        help="Percent [0-100] of direct pmacfg entries (0-15) programmed via miselect/mireg/mireg2 instead. " "Default: 50 when --enable_pma_randomization is set, 0 otherwise",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--user_programmable_pmacfg",
        default=None,
        help="Reserve pmacfg entries [0..N) for the test to program at runtime; RiescueD writes no region into them. "
        "Overrides mmap.pma.user_programmable_pmacfg; ;#test.user_programmable_pmacfg is a floor, so the larger of the two wins",
        type=int,
    )
    pma_pmp_args.add_argument(
        "--shift_pma_on_load",
        default=None,
        help="Relocate the first N bootrom-programmed pmacfg/pmamask entries to the N slots just below the catchalls, "
        "before any other PMA write. Overrides mmap.pma.shift_pma_on_load (implies --needs_pma)",
        type=int,
    )
    # Tri-state: absent leaves the cpuconfig's mmap.pma value in charge
    pma_pmp_args.add_argument(
        "--legacy_pma",
        action="store_true",
        default=None,
        help="With no --conf supplying PMA entries: the legacy Tenstorrent pmacfg entries, as --conf riescue/dtest_framework/lib/pma/confs/tt_legacy.py. Overrides mmap.pma.legacy_pma",
    )
    pma_pmp_args.add_argument("--no_legacy_pma", action="store_false", dest="legacy_pma", default=None, help="Force legacy_pma off, overriding mmap.pma.legacy_pma")
    pma_pmp_args.add_argument(
        "--legacy_pbmt",
        action="store_true",
        default=None,
        help="With no --conf supplying PMA entries: a PBMT=NC/IO leaf removes AMO and LR/SC from the memory it maps (the default). Overrides mmap.pma.legacy_pbmt",
    )
    pma_pmp_args.add_argument("--no_legacy_pbmt", action="store_false", dest="legacy_pbmt", default=None, help="Force legacy_pbmt off, overriding mmap.pma.legacy_pbmt")

    csr_init_args = parser.add_argument_group("CSR Initialization", "")
    csr_init_args.add_argument(
        "--csr_init",
        action="append",
        default=None,
        help="Initialize a CSR with a value. Format: 'csr_name=value' or 'csr_number=value'. Can be specified multiple times. Example: --csr_init mstatus=0x8000 --csr_init 0x300=0x1",
        type=str,
    )
    csr_init_args.add_argument(
        "--csr_init_mask",
        action="append",
        default=None,
        help="\n".join(
            [
                "Initialize a CSR using read-modify-write with a mask. Format: 'csr_name=mask=value' or 'csr_number=mask=value'. Can be specified multiple times.",
                "Example: --csr_init_mask mstatus=0x8000=0x8000",
            ]
        ),
        type=str,
    )
    csr_init_args.add_argument(
        "--no_random_csr_reads",
        "-no_random_csr_reads",
        action="store_true",
        default=None,
        help="Disable random CSR read randomization that happens in the OS scheduler code",
    )
    csr_init_args.add_argument(
        "--max_random_csr_reads",
        "-max_random_csr_read",
        default=None,
        help="Maximum number of CSRs read to inject for the randomization. Default: 16. Minimum: 3.",
        type=int,
    )
    csr_init_args.add_argument(
        "--random_machine_csr_list",
        "-random_machine_csr_list",
        default=None,
        help="List csr name that the CSR read randomization logic must include when OS is in machine mode. Specify list this: --random_machine_csr_list mstatus,mcause FIXME: use choices",
        type=str,
    )
    csr_init_args.add_argument(
        "--random_supervisor_csr_list",
        "-random_supervisor_csr_list",
        default=None,
        help="List csr name that the CSR read randomization logic must include when OS is in supervisor/machine mode. Specify list this: --random_supervisor_csr_list sstatus,scause",
        type=str,
    )
    csr_init_args.add_argument(
        "--random_user_csr_list",
        "-random_user_csr_list",
        default=None,
        help="List csr name that the CSR read randomization logic must include when OS is in user/supervisor/machine mode. Specify list this: --random_supervisor_csr_list fcsr,time",
        type=str,
    )

    csr_init_args.add_argument(
        "--medeleg",
        default=None,
        help="Override medeleg when --test_env supervisor/user",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--mideleg",
        default=None,
        help="Override mideleg when --test_env supervisor/user",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--hedeleg",
        default=None,
        help="Override hedeleg when '--test_env supervisor/user' and '--test_env virtualized' in VS mode OS",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--hideleg",
        default=None,
        help="Override hideleg when '--test_env supervisor/user' and '--test_env virtualized' in VS mode OS",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--menvcfg",
        default=None,
        help="Override menvcfg value to write in loader",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--henvcfg",
        default=None,
        help="Override henvcfg value to write in loader",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--senvcfg",
        default=None,
        help="Override senvcfg value to write in loader. Default 0x0.",
        type=lambda x: int(x, 16),
    )
    csr_init_args.add_argument(
        "--mstateen",
        default=None,
        help="Override mstateen0 value to write in loader. Default is -1 (all bits set).",
        type=lambda x: int(x, 0),
    )
    csr_init_args.add_argument(
        "--hstateen",
        default=None,
        help="Override hstateen0 value to write in loader. Default is -1 (all bits set).",
        type=lambda x: int(x, 0),
    )
    csr_init_args.add_argument(
        "--sstateen",
        default=None,
        help="Override sstateen0 value to write in loader. Default is -1 (all bits set).",
        type=lambda x: int(x, 0),
    )

    test_probability_args = parser.add_argument_group("Test Probability", "Arguments that affect test probability")
    test_probability_args.add_argument(
        "--secure_access_probability",
        "-sap",
        default=None,
        help="Probability of secure access in the test. Default is 30%%",
        type=int,
    )
    test_probability_args.add_argument(
        "--secure_pt_probability",
        default=None,
        help="Probability of secure pagetable in the test",
        type=int,
    )
    test_probability_args.add_argument(
        "--a_d_bit_randomization",
        default=None,
        help="Probability of randomizing A and D bits in page table entries (0-100)",
        type=int,
    )
    test_probability_args.add_argument(
        "--pbmt_ncio_randomization",
        default=None,
        help="Probability of randomizing PBMT NC vs IO bits in page table entries (0-100)",
        type=int,
    )
    test_probability_args.add_argument(
        "--fs_randomization",
        default=None,
        help="Probability of randomizing mstatus/sstatus/vsstatus FS field (0-100). Only when F/D extension is supported.",
        type=int,
    )
    test_probability_args.add_argument(
        "--fs_randomization_values",
        default=None,
        help="Comma-separated list of FS values to randomize (0-3). 0=Off, 1=Initial, 2=Clean, 3=Dirty. Default: 2. E.g. 1,2 for Initial and Clean.",
    )
    test_probability_args.add_argument(
        "--vs_randomization",
        default=None,
        help="Probability of randomizing mstatus/sstatus/vsstatus VS field (0-100). Only when V extension is supported.",
        type=int,
    )
    test_probability_args.add_argument(
        "--vs_randomization_values",
        default=None,
        help="Comma-separated list of VS values to randomize (0-3). 0=Off, 1=Initial, 2=Clean, 3=Dirty. Default: 2.",
    )
