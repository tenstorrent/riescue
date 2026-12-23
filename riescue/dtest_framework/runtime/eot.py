# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# pyright: strict

from typing import Any

import riescue.lib.enums as RV
from riescue.dtest_framework.runtime.assembly_generator import AssemblyGenerator


class Eot(AssemblyGenerator):
    """
    Handles end of test routines for the test.
    Tests either pass or fail, and this uses the default behavior of the tohost and fromhost registers.

    .. note::

        This code was written with the assumption that only one hart will write to tohost and writing to tohost will end execution.
        There's currently no mechanism to stop other tests from executing.
        This only waits for eot_wait_for_others_timeout loops before writing to tohost.


    By default the test will wait for all other harts to finish before writing to tohost.
    Only one hart will write to tohost. All other harts will wait for the first hart to write.

    .. note::

        Using seperate pass and fail labels so that custom code doesn't need to check if test passed or failed.

    """

    EOT_DEFAULT_WAIT_FOR_OTHERS_TIMEOUT = 5_000_000  # FIXME: RVTOOLS-4187 reduce to 500_000 once fixed

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.num_harts_ended = self.variable_manager.register_shared_variable("num_harts_ended", 0x0)
        self.num_hard_fails = self.variable_manager.register_shared_variable("num_hard_fails", 0x0)

        self.halt_label = "eot__halt"

        self.eot_wait_for_others_timeout = self.EOT_DEFAULT_WAIT_FOR_OTHERS_TIMEOUT  #: Number of loops to wait for other harts to finish before writing to tohost.

    def generate(self) -> str:
        code = f"""

.section .runtime, "ax"
# End of test data
.balign 8
tohost_mutex:
    .dword 0;
tohost_addr_mem:
    .dword tohost

# End of Test
eot__end_test:
    {self.end_test()}

eot__passed:
    {self.passed()}

eot__failed:
    {self.failed()}

# Halt the test, all harts enter here into a wfi j loop.
{self.halt_label}:
    {self.halt()}

.section .io_htif, "aw"
.balign 64; .global tohost; tohost: .dword 0;
.balign 64; .global fromhost; fromhost: .dword 0;
        """

        return code

    def end_test(self) -> str:
        """
        Generates end of test code.
        Code should be in handler_mode when jumping here.

        Uses gp as a boolean for pass/fail. If gp is 1 it passed, otherwise failed.

        Since only one hart will write to tohost.
        """
        code = ""

        if self.mp_active:
            code += self._mp_end_test()
            return code

        # TODO: FIX UP OS_END_TEST to use correct prefix and not use gp to tell if test passed or failed.

        code += """
    li t0, 0x1
    beq t0, gp, eot__passed
    j eot__failed
        """

        return code

    def _mp_end_test(self) -> str:
        """
        Generates code to end the test in multiprocessor mode.

        Called by syscalls, scheduler. If not in M mode, need to return to M mode.
        I think this means that any system calls will need to make sure we are in M mode?
        """

        # nonzero gp means test failed, so increment number of hard fails
        code = f"""
        li t0, 0x1
        beq t0, gp, 1f
        {self.num_hard_fails.increment("t0", "a0")}
    1:
        {self.featmgr.call_hook(RV.HookPoint.PRE_MP_DONE)}
        # each hart increments num_harts_ended so that the first one waits till all harts have finished before writing to tohost
        eot__mark_done:
            {self.num_harts_ended.increment("t0", "t3")}

        # MP Specific, check if gp[31]==1
        # If so, then we detected a core bailed early. We should not write to tohost
        li t0, 0x80000000
        beq t0, gp, {self.halt_label}

        # Try to obtain tohost_mutex
        la a0, tohost_mutex
        j eot__tohost_try_lock

        eot__tohost_try_lock:
            li t0, 1                    # Initialize swap value.
            ld           t1, (a0)       # Check if lock is held.
            bnez         t1,  {self.halt_label}        # fail if held.
            amoswap.d.aq t1, t0, (a0)   # Attempt to acquire lock.
            bnez         t1,  {self.halt_label}        # fail if held

            # obtained lock, no need to release this one since we are ending the simulation.
            li t2, {self.featmgr.num_cpus}
            li t1, num_hard_fails_pa
            li t4, {self.eot_wait_for_others_timeout} # Timeout for eot waiting

        eot__wait_for_others:
            bltz t4, eot__failed # This is a timeout, other harts didn't finish
            addi t4, t4, -1
            lw t0, (t1)
            bnez t0, eot__failed # Write immediately if there was a hard fail
            lw t0, (t3)
            bne t0, t2, eot__wait_for_others

        """
        return code

    def passed(self) -> str:
        """
        Generate code to indicate that test has passed.
        Spike/Whisper use tohost with a value of 1 to indicate a pass.
        Only one hart will write to tohost in multiprocessor mode.

        This loads value into register and writes to host

        Platforms may have other ways to indicate a pass, so additional code can be appeneded here.
        """

        code = ""
        code += self.featmgr.call_hook(RV.HookPoint.PRE_PASS)
        code += f"""
    fence iorw, iorw
    ld t0, tohost_addr_mem
    li t1, 0x{self.featmgr.eot_pass_value:x}
    {self._tohost_store()}
        """
        code += self.featmgr.call_hook(RV.HookPoint.POST_PASS)
        code += "\n    j eot__halt \n"
        return code

    def failed(self) -> str:
        """
        Generate code to indicate that test has failed.
        Spike/Whisper use tohost with a value of 1 to indicate a fail.
        Only one hart will write to tohost in multiprocessor mode.

        This loads value into register and writes to host

        Platforms may have other ways to indicate a fail, so additional code can be appeneded here.
        """

        code = ""
        # Print RVCP FAIL message if enabled (only for discrete tests, not setup/cleanup)
        if self.featmgr.print_rvcp_failed:
            code += """
    # RVCP fail message (only for discrete tests)
    li a0, 1  # 1 = FAIL
    call rvcp_print_test_result
"""
        code += self.featmgr.call_hook(RV.HookPoint.PRE_FAIL)
        code += f"""
    fence iorw, iorw
    ld t0, tohost_addr_mem
    li t1, 0x{self.featmgr.eot_fail_value:x}
    {self._tohost_store()}
        """
        code += self.featmgr.call_hook(RV.HookPoint.POST_FAIL)
        code += "\n    j eot__halt \n"
        return code

    def _tohost_store(self) -> str:
        "Store t1 to tohost at t0. RV32 HTIF latches tohost+4 from earlier console writes, so clear it first"
        if self.featmgr.xlen == RV.Xlen.XLEN32:
            return "sw x0, 4(t0)\n    sw t1, 0(t0)"
        return "sd t1, 0(t0)" if self.featmgr.big_endian else "sw t1, 0(t0)"

    def halt(self) -> str:
        """
        Generates halt code.
        Harts enter here if they aren't writing to tohost.

        If linux mode, do exit syscall.

        Additional code can be appended here if needed using hooks.
        """
        code = ""
        if self.featmgr.linux_mode:
            code = """
    li a7, 93  # __NR_exit
    li a0, 0   # exit code
    ecall \n"""

        # if hooks enabled, add them here.
        code += self.featmgr.call_hook(RV.HookPoint.PRE_HALT)
        if self.featmgr.eot_private_halt and self.featmgr.num_cpus > 1:
            code += self._private_halt()
        code += """
eot__halt_loop:
    wfi
    j eot__halt_loop
        """
        return code

    def _private_halt(self) -> str:
        """
        Route each hart to its own halt loop so parked harts never share an I$ line.

        With coherent I$, harts spinning in one shared line keep snooping each other's fills and
        never quiesce. Each loop starts a 128B-aligned slot: the loop line plus a
        padding line, so neither the fetch group nor a next-line prefetch reaches another hart.
        Unmatched mhartids fall through to the shared ``eot__halt_loop``.
        """
        hart_ids = self.featmgr.get_hart_ids()
        code = "\n    csrr t0, mhartid\n"
        for idx, hart_id in enumerate(hart_ids):
            code += f"    li t1, {hart_id}\n    beq t0, t1, eot__halt_loop_hart{idx}\n"
        code += "    j eot__halt_loop\n"
        for idx in range(len(hart_ids)):
            code += f"""
.balign 128
eot__halt_loop_hart{idx}:
    wfi
    j eot__halt_loop_hart{idx}
"""
        code += "\n.balign 128\n"
        return code
