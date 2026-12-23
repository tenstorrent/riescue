# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: strict

from typing import Any, Generator, Callable

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator, RuntimeContext
from riescue.dtest_framework.runtime.aia import Aia
from riescue.dtest_framework.runtime.loader import Loader
from riescue.dtest_framework.runtime.opsys import OpSys
from riescue.dtest_framework.runtime.test_scheduler import TestScheduler
from riescue.dtest_framework.runtime.syscalls import SysCalls
from riescue.dtest_framework.runtime.trap_handler import TrapHandler
from riescue.dtest_framework.runtime.macros import Macros
from riescue.dtest_framework.runtime.eot import Eot
from riescue.dtest_framework.runtime.debug_rom import DebugRom
from riescue.dtest_framework.runtime.selfcheck import Selfcheck

from riescue.dtest_framework.runtime.test_execution_logger import TestExecutionLogger
from riescue.dtest_framework.runtime.variable import VariableManager
from riescue.dtest_framework.config import FeatMgr


Formatter = Callable[[str], str]


class Runtime:
    """
    Generates Test Runtime Environment code.
    Runtime code consists of Loader, TestScheduler, OpSys, Macros, and Equates.

    Most code is generated for .runtime sections, with some exceptions for user jump tables.

    Yields name of module and a generator for each module's code. Name can be used by consumers as file name, or comment for inline code.

    :param rng: Random number generator
    :param pool: Test pool
    :param featmgr: Feature manager
    """

    def __init__(self, rng: RandNum, pool: Pool, featmgr: FeatMgr):
        self.rng = rng
        self.pool = pool
        self.featmgr = featmgr

        self.variable_manager = VariableManager(
            data_section_name="hart_context",
            xlen=self.featmgr.xlen,
            hart_count=self.featmgr.num_cpus,
            amo_enabled=self.featmgr.feature.is_enabled("a"),
            hart_ids=self.featmgr.get_hart_ids(),
        )

        self.variable_manager.register_hart_variable("check_excp", 0x1, size=1)
        self.variable_manager.register_hart_variable("check_excp_expected_pc", -1)
        self.variable_manager.register_hart_variable("check_excp_actual_pc", -1)
        self.variable_manager.register_hart_variable("check_excp_return_pc", -1)
        self.variable_manager.register_hart_variable("check_excp_skip_pc_check", 0)
        self.variable_manager.register_hart_variable("check_excp_expected_tval", 0)
        self.variable_manager.register_hart_variable("check_excp_expected_htval", 0)
        self.variable_manager.register_hart_variable("check_excp_expected_cause", 0xFF)
        self.variable_manager.register_hart_variable("check_excp_actual_cause", 0xFF)
        self.variable_manager.register_hart_variable("check_excp_gva_check", 0)
        self.variable_manager.register_hart_variable("check_excp_expected_mode", 0)
        # Trap-entry privilege-state checks, set by OS_SETUP_CHECK_EXCP. The value
        # is the expected bit itself -- 0 or 1 -- and any negative value means "do
        # not check"; CHECK_EXCP_FIELD_IGNORE (-1) is the macro default. The trap
        # handler restores the sentinel after reading rather than clearing to zero,
        # which under this encoding would mean "expect 0".
        # SPP is read from sstatus, which is vsstatus when the handler runs at V=1,
        # so it covers both the HS and the VS trap-entry rules. SPV and SPVP live in
        # hstatus and are only readable at V=0, so they are checkable only in the
        # HS-mode handler; the other handlers fail the test rather than silently
        # ignoring the request.
        self.variable_manager.register_hart_variable("check_excp_expected_spp", -1)
        self.variable_manager.register_hart_variable("check_excp_expected_spv", -1)
        self.variable_manager.register_hart_variable("check_excp_expected_spvp", -1)
        # When set by OS_SETUP_CHECK_EXCP, the OS trap handler leaves xepc untouched so
        # mret/sret returns to the same PC that faulted (sdtrig icount/mcontrol6 use cases).
        self.variable_manager.register_hart_variable("check_excp_re_execute", 0)
        # When set by OS_SETUP_CHECK_EXCP, the OS trap handler walks every
        # implemented sdtrig trigger and clears its priv-enable bits before
        # returning to user code. Only fires when the cause is NOT BREAKPOINT
        # (a BREAKPOINT is the trigger firing as expected). Use case: an
        # AssertException for ILLEGAL_INSTRUCTION etc. running with a still-
        # armed icount trigger that would fire on the very next user instr
        # after xret, masking the test's actual readback / next step.
        self.variable_manager.register_hart_variable("check_excp_disable_triggers", 0)

        # Runtime-installed exception handler slot (OS_INSTALL_EXCP_HANDLER /
        # OS_UNINSTALL_EXCP_HANDLER). excp_handler_cause == -1 means no handler armed.
        # The trap dispatch compares xcause against excp_handler_cause, gates on
        # excp_handler_mode (0 = any; CHECK_EXCP_MODE_* otherwise), and on match
        # jumps to excp_handler_addr. Cleared at every scheduler dispatch so arming
        # is scoped to a single discrete test by default.
        self.variable_manager.register_hart_variable("excp_handler_cause", -1)
        self.variable_manager.register_hart_variable("excp_handler_addr", 0)
        self.variable_manager.register_hart_variable("excp_handler_mode", 0)

        # Interrupt assertion checking variables (analogous to check_excp for exceptions)
        self.variable_manager.register_hart_variable("check_intr", 0x0, size=1)
        self.variable_manager.register_hart_variable("check_intr_expected_cause", 0xFF)
        self.variable_manager.register_hart_variable("check_intr_return_pc", -1)
        self.variable_manager.register_hart_variable("check_intr_expected_mode", 0)

        # GPR save area for trap handler (32 registers)
        self.variable_manager.register_hart_variable("gpr_save_area", value=0, element_count=32)

        # Scratch for the two dispatch temporaries (t0/t1) that the trap handler
        # prologue clobbers while classifying interrupt-vs-exception *before* the
        # full GPR spill. Stashed at trap entry and patched back into
        # gpr_save_area[5]/[6] in save_context() so an asynchronous trap (e.g. an
        # icount/sdtrig breakpoint that lands mid instruction-sequence) is
        # transparent to the interrupted code.
        self.variable_manager.register_hart_variable("trap_dispatch_save", value=0, element_count=2)

        # CSR jump-table flags are hart-local (each hart stashes its CSR id in its
        # own context, so MP harts don't race). Registered here -- NOT in OpSys --
        # because the interrupt-control macros (DISABLE_MIE, etc.) reference them at
        # generation time even in WYSIWYG mode, where OpSys is never constructed.
        self.variable_manager.register_hart_variable("machine_csr_jump_table_flags", 0x0)
        self.variable_manager.register_hart_variable("super_csr_jump_table_flags", 0x0)

        self.variable_manager.register_shared_variable("excp_ignored_count", 0x0)
        self.variable_manager.register_shared_variable("machine_area", 0x0)
        self.variable_manager.register_shared_variable("user_area", 0x0)
        self.variable_manager.register_shared_variable("super_area", 0x0)

        self.test_priv = self.featmgr.priv_mode  #: Privilege mode of the test

        mp_active = self.featmgr.mp == RV.RiscvMPEnablement.MP_ON
        mp_parallel = self.featmgr.mp_mode == RV.RiscvMPMode.MP_PARALLEL and mp_active
        mp_simultaneous = self.featmgr.mp_mode == RV.RiscvMPMode.MP_SIMULTANEOUS and mp_active

        # ctx is a helper data class to reduce repeated arguments
        ctx = RuntimeContext(
            rng=self.rng,
            pool=self.pool,
            featmgr=self.featmgr,
            variable_manager=self.variable_manager,
            test_priv=self.test_priv,
            mp_active=mp_active,
            mp_parallel=mp_parallel,
            mp_simultaneous=mp_simultaneous,
        )

        # Save registered Runtime modules here
        self._modules: dict[str, AssemblyGenerator] = dict()  # name -> module_instance

        # only need trap handling if not in linux mode.
        # linux mode only needs macros, loader, os, and scheduler
        trap_handlers: dict[str, TrapHandler] = dict()
        if not self.featmgr.wysiwyg and not self.featmgr.linux_mode:
            trap_handlers["trap_handler_m"] = TrapHandler(ctx=ctx, deleg_mode=RV.RiscvPrivileges.MACHINE)
            if RV.RiscvPrivileges.SUPER in self.featmgr.supported_priv_modes:
                # Note, the non-hypervisor handler is the same as the virtualized handler
                trap_handlers["trap_handler_s"] = TrapHandler(ctx=ctx, deleg_mode=RV.RiscvPrivileges.SUPER, deleg_virtualized=True)
                if self.featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
                    trap_handlers["trap_handler_hs"] = TrapHandler(ctx=ctx, deleg_mode=RV.RiscvPrivileges.SUPER)

        self._modules["macros"] = Macros(ctx=ctx)
        aia = Aia(ctx=ctx, isr_tables=self._aia_isr_tables(trap_handlers)) if self.pool.aia.enabled else None
        self._modules["loader"] = Loader(ctx=ctx, aia=aia)
        if aia is not None:
            self._modules["aia"] = aia

        # WYSIWYG mode only needs macros, loader, and equates
        if self.featmgr.wysiwyg:
            return

        if not self.featmgr.linux_mode:
            self._modules["syscalls"] = SysCalls(ctx=ctx, deleg_mode=RV.RiscvPrivileges.MACHINE)
        self._modules.update(trap_handlers)

        self._modules["os"] = OpSys(ctx=ctx)
        self._modules["eot"] = Eot(ctx=ctx)
        self._modules["scheduler"] = TestScheduler(ctx=ctx)
        # Fixed part of the debug ROM (vectors, prologue, epilogue, fail path); the ;#debug_block() bodies are
        # appended to its section by the AssemblyWriter
        if self.featmgr.debug_mode and self.pool.get_parsed_debug_blocks():
            self._modules["debug_rom"] = DebugRom(ctx=ctx)
        if self.featmgr.selfcheck:
            self._modules["selfcheck"] = Selfcheck(ctx=ctx)
        if self.featmgr.log_test_execution:
            self._modules["test_execution_logger"] = TestExecutionLogger(ctx=ctx)

    @staticmethod
    def _aia_isr_tables(trap_handlers: dict[str, TrapHandler]) -> dict[str, str]:
        "IMSIC interrupt file (m, s, v) -> ISR table pointer equate of the trap handler that takes its interrupts"
        tables: dict[str, str] = dict()
        for handler in trap_handlers.values():
            tables.update(handler.aplic_isr_tables)
        return tables

    @property
    def modules(self) -> dict[str, AssemblyGenerator]:
        """Public access to runtime modules (e.g. for AssemblyWriter to get OpSys csr_manager)."""
        return self._modules

    def test_passed(self) -> list[str]:
        """
        Generate code for test passed.
        Used by AssemblyWriter to replace ;#test_passed() with the correct code.
        """
        if self.test_priv != RV.RiscvPrivileges.MACHINE:
            return [
                "li x31, 0xf0000001  # Test Passed; Schedule test",
                "ecall",
            ]
        return [
            "li t0, os_passed_addr",
            "ld t1, 0(t0)",
            "jr t1",
        ]

    def test_failed(self) -> list[str]:
        """
        Generate code for test failed.
        Used by AssemblyWriter to replace ;#test_failed() with the correct code.
        """
        if self.test_priv != RV.RiscvPrivileges.MACHINE:
            return [
                "li x31, 0xf0000002  # Test Failed; End test with fail",
                "ecall",
            ]
        return [
            "li t0, os_failed_addr",
            "ld t1, 0(t0)",
            "jr t1",
        ]

    def generate(self) -> Generator[tuple[str, Generator[str, Any, None]], Any, None]:
        """
        Generate code for each of the modules. Yields name of module and a generator for each module's code.
        """

        for module_name, module in self._modules.items():
            yield module_name, self._format_code(s for s in module.generate().split("\n"))

    def generate_equates(self) -> str:
        retstr = ""
        for mod in self._modules.values():
            equates = mod.generate_equates()
            if equates:
                retstr += f"\n# {mod.__class__.__name__} equates\n"
                retstr += equates + "\n"
        return retstr

    def _format_code(self, code_generator: Generator[str, Any, None]) -> Generator[str, Any, None]:
        """
        Basic formatting for emitted code. Tries to reduce tabs, empty new lines, etc
        """

        prev_lines_blank = 0
        for line in code_generator:
            parsed_line = line.strip()

            if parsed_line == "":
                prev_lines_blank += 1
                # yield ""
                if prev_lines_blank <= 2:
                    yield ""
            elif any([parsed_line.startswith(x) for x in [".align", ".section", ".macro", ".endm", "#", ";"]]) or parsed_line.endswith(":"):
                prev_lines_blank = 0
                yield f"{parsed_line}"
            else:
                prev_lines_blank = 0
                yield f"\t{parsed_line}"
