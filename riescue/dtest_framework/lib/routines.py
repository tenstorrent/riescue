# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Assembly code routine helper functions that are used in multiple places, such as both OS and test macros.
"""

from typing import Optional, Union

import riescue.lib.enums as RV


class Routines:
    def __init__(self):
        pass

    # Used in the place barrier routine
    @classmethod
    def place_acquire_lock(
        cls,
        name: str,
        lock_addr_reg: str,
        swap_val_reg: str,
        work_reg: str,
        end_test_label: str,
        max_tries: int = 500,
        use_zawrs: bool = False,
        bare: bool = False,
        lock_reg_prelaoded: bool = False,
        lock_sym: Optional[str] = None,
        ended_sym: Optional[str] = None,
    ) -> str:
        # Build load and wait code based on ZAWRS availability
        # When using ZAWRS, use lr.w to establish reservation so wrs.nto can wait on it
        if use_zawrs:
            load_lock = f"lr.w {work_reg}, ({lock_addr_reg})"
            wait_code = "wrs.nto                              # Wait until reservation invalidated"
        else:
            load_lock = f"lw {work_reg}, ({lock_addr_reg})"
            wait_code = ""

        # Algorithm:
        # 1. Check if any other hart has bailed for an acceptable reason.
        # 2. Check if the timeout has been reached.
        # 3. Try to acquire the lock.
        # 4. If the lock is not acquired, wait for the reservation to be invalidated.
        # 5. If the lock is acquired, return success.
        # 6. If the timeout has been reached, call os_failed.
        # 7. If the other hart has bailed for an acceptable reason, call end_test_label.

        _pa = "_pa" if bare else ""
        # When no explicit symbol is provided, fall back to the global barrier equates
        # (preserves existing behavior for all current callers). When a symbol/expression
        # is supplied (e.g. "\\__shared_space + 0"), it is used verbatim with no _pa suffix.
        if lock_sym is None:
            lock_sym = f"barrier_lock{_pa}"
        if ended_sym is None:
            ended_sym = f"num_harts_ended{_pa}"
        return f"""
        {f"li {lock_addr_reg}, {lock_sym}" if not lock_reg_prelaoded else ""}
        li {swap_val_reg}, {max_tries}        # Initialize swap value.

        {name}_retry_acquire_lock:
        {name}_check_any_hart_ended:
            # Always check if any other hart has bailed for an acceptable reason.
            li {work_reg}, {ended_sym}
            lw {work_reg}, 0({work_reg})
            bnez {work_reg}, {name}_other_hart_ended
        {name}_check_timeout:
            # decrement swap value
            addi {swap_val_reg}, {swap_val_reg}, -1
            # jump to fail if {swap_val_reg} is zero or less
            blez {swap_val_reg}, {name}_self_bail
        {name}_try_lock:
            {load_lock}     # Check if lock is held
            bnez         {work_reg}, {name}_wait    # Retry if held.
            amoswap.w.aq {work_reg}, {swap_val_reg}, ({lock_addr_reg})
            bnez         {work_reg}, {name}_wait     # Retry if held.
            j {name}_acquired_lock
        {name}_wait:
            {wait_code}
            j {name}_retry_acquire_lock
        {name}_other_hart_ended:
            # Another hart may have bailed for an acceptable reason, so end nominally.
            # report pass and stop trying to lock
            li a0, {end_test_label}
            ld a1, 0(a0)
            jalr ra, 0(a1)
        {name}_self_bail:
            # Looks like we are stuck and no other hart has apparently bailed, so end in a fail.
            li a0, os_failed_addr{_pa}
            ld a1, 0(a0)
            jalr ra, 0(a1)
        {name}_acquired_lock:
            fence
        """

    # Used in the place barrier routine
    @classmethod
    def place_release_lock(cls, name: str, lock_addr_reg: str) -> str:
        return f"""
        amoswap.d.rl x0, x0, ({lock_addr_reg}) # Release lock by storing 0.
        {name}_released_lock:

        """

    # Based on example from: http://15418.courses.cs.cmu.edu/spring2013/article/43 Implementing Barriers By Laine, nkindberg, xs33, and dyc
    @classmethod
    def place_barrier(
        cls,
        name: str,
        lock_addr_reg: str,
        arrive_counter_addr_reg: str,
        depart_counter_addr_reg: str,
        flag_addr_reg: str,
        swap_val_reg: str,
        work_reg_1: str,
        work_reg_2: str,
        num_cpus: Union[int, str],
        end_test_label: str,
        max_tries: int,
        use_zawrs: bool,
        bare: bool = False,
        lock_sym: Optional[str] = None,
        arrive_sym: Optional[str] = None,
        depart_sym: Optional[str] = None,
        flag_sym: Optional[str] = None,
        ended_sym: Optional[str] = None,
    ) -> str:
        """
        Barrier routine.

        :param name: Name of the barrier. Used for labels in routine.
        :param lock_addr_reg: Register to hold the lock address.
        :param arrive_counter_addr_reg: Register to hold the arrive counter address.
        :param depart_counter_addr_reg: Register to hold the depart counter address.
        :param flag_addr_reg: Register to hold the flag address.
        :param swap_val_reg: Register to hold the swap value.
        :param work_reg_1: Register to hold the work register 1.
        :param work_reg_2: Register to hold the work register 2.
        :param num_cpus: Number of harts that must rendezvous. Usually an ``int``; may be a
            string assembly expression (e.g. ``"\\__num_harts"``) when emitted inside a macro
            that resolves the count at assembly time.
        :param end_test_label: Label to end the test when the other hart has bailed for an acceptable reason.
        :param max_tries: Maximum number of tries to acquire the lock.
        :param use_zawrs: Whether to use ZAWRS extension (wrs.nto instruction) for waiting.
        :param bare: If True, use PA-based equate names (``_pa`` suffix) for M-mode bare addressing.
        :param lock_sym: Override symbol/expression for the barrier lock address. Defaults to
            ``barrier_lock`` (``barrier_lock_pa`` when ``bare``). When provided (e.g. a
            caller-supplied shared-region expression like ``"\\__shared_space + 0"``) it is used
            verbatim with no ``_pa`` suffix. ``arrive_sym``/``depart_sym``/``flag_sym``/``ended_sym``
            behave the same for the arrive counter, depart counter, flag, and early-bail variable.

        Requires these symbols to be defined in the assembly:
        - ``barrier_lock``: Word-sized lock variable (init 0)
        - ``barrier_arrive_counter``: Word-sized counter (init 0)
        - ``barrier_depart_counter``: Word-sized counter (init num_cpus)
        - ``barrier_flag``: Word-sized flag (init 0)
        - ``num_harts_ended``: Word-sized early-exit indicator

        .. warning::
        All 7 register parameters are clobbered. On failure/early-bail paths,
        ``gp``, ``a0``, ``a1``, and ``ra`` are also clobbered.

        """
        _pa = "_pa" if bare else ""
        # Default each address to the global barrier equate (preserves existing behavior).
        # A caller-supplied symbol/expression is used verbatim (no _pa suffix appended).
        if lock_sym is None:
            lock_sym = f"barrier_lock{_pa}"
        if arrive_sym is None:
            arrive_sym = f"barrier_arrive_counter{_pa}"
        if depart_sym is None:
            depart_sym = f"barrier_depart_counter{_pa}"
        if flag_sym is None:
            flag_sym = f"barrier_flag{_pa}"
        if ended_sym is None:
            ended_sym = f"num_harts_ended{_pa}"
        return f"""
        li {lock_addr_reg}, {lock_sym}
        li {arrive_counter_addr_reg}, {arrive_sym}
        li {depart_counter_addr_reg}, {depart_sym}
        li {flag_addr_reg}, {flag_sym}

        {cls.place_acquire_lock(
            name = name + "_0",
            lock_addr_reg = lock_addr_reg,
            swap_val_reg = swap_val_reg,
            work_reg = work_reg_1,
            end_test_label=end_test_label,
            max_tries=max_tries,
            use_zawrs=use_zawrs,
            bare=bare,
            lock_sym=lock_sym,
            ended_sym=ended_sym,
        )}
        # Branch if arrive_counter not equal to zero
        lw {work_reg_1}, 0({arrive_counter_addr_reg})
        bnez {work_reg_1}, {name}_arrive_count_not_zero
            # Branch if depart_counter not equal to num_harts
            lw {work_reg_1}, 0({depart_counter_addr_reg})
            li {work_reg_2}, {num_cpus}
            bne {work_reg_1}, {work_reg_2}, {name}_depart_count_not_num_harts
                # Set flag to zero
                amoswap.w x0, x0, ({flag_addr_reg})
                j {name}_arrive_count_not_zero
            {name}_depart_count_not_num_harts:
                {cls.place_release_lock(name = name + "_0", lock_addr_reg = lock_addr_reg)}
                {name}_wait_while_depart_count_not_num_harts:
                    {'lr.w' if use_zawrs else 'lw'} {work_reg_1}, ({depart_counter_addr_reg})
                    beq {work_reg_1}, {work_reg_2}, {name}_depart_count_reached
                    {'wrs.nto' if use_zawrs else ''}
                    j {name}_wait_while_depart_count_not_num_harts
                {name}_depart_count_reached:
                {cls.place_acquire_lock(
                    name = name + "_1",
                    lock_addr_reg = lock_addr_reg,
                    swap_val_reg = swap_val_reg,
                    work_reg = work_reg_1,
                    end_test_label=end_test_label,
                    max_tries=max_tries,
                    use_zawrs=use_zawrs,
                    bare=bare,
                    lock_sym=lock_sym,
                    ended_sym=ended_sym,
                )}
                # Set flag to zero
                amoswap.w x0, x0, ({flag_addr_reg})

        {name}_arrive_count_not_zero:
            li {work_reg_2}, 1
            amoadd.w {work_reg_1}, {work_reg_2}, ({arrive_counter_addr_reg})
            addi {work_reg_1}, {work_reg_1}, 1
            {cls.place_release_lock(name = name + "_1", lock_addr_reg = lock_addr_reg)}

            li {arrive_counter_addr_reg}, {arrive_sym}

            # Branch if arrive_count not equal to num_harts
            li {work_reg_2}, {num_cpus}
            bne {work_reg_1}, {work_reg_2}, {name}_arrive_count_not_num_harts # Last to arrive must reset variables
                # Set arrive_count to zero
                amoswap.w x0, x0, ({arrive_counter_addr_reg})
                # Set depart_counter to 1
                li {work_reg_1}, 1
                amoswap.w x0, {work_reg_1}, ({depart_counter_addr_reg})
                # Set flag to one
                amoswap.w x0, {work_reg_1}, ({flag_addr_reg})
                j {name}_barrier_complete
            {name}_arrive_count_not_num_harts:
                {name}_wait_while_flag_zero:
                    # Check again if num_harts_ended is non-zero
                    li {arrive_counter_addr_reg}, {ended_sym}
                    lw {work_reg_2}, 0({arrive_counter_addr_reg})
                    beqz {work_reg_2}, {name}_no_early_bail
                    {name}_yes_other_bailed:
                        li gp, 0x80000000
                        li a0, {end_test_label} # End test
                        ld a1, 0(a0)
                        jalr ra, 0(a1)
                    {name}_no_early_bail:
                    {'lr.w' if use_zawrs else 'lw'} {work_reg_1}, ({flag_addr_reg})
                    bnez {work_reg_1}, {name}_flag_set
                    {'wrs.nto' if use_zawrs else ''}
                    j {name}_wait_while_flag_zero
                {name}_flag_set:
                {cls.place_acquire_lock(
                    name = name + "_2",
                    lock_addr_reg = lock_addr_reg,
                    swap_val_reg = swap_val_reg,
                    work_reg = work_reg_1,
                    end_test_label=end_test_label,
                    max_tries=max_tries,
                    use_zawrs=use_zawrs,
                    bare=bare,
                    lock_sym=lock_sym,
                    ended_sym=ended_sym,
                )}
                li {work_reg_1}, 1
                amoadd.w {work_reg_2}, {work_reg_1}, ({depart_counter_addr_reg})
                {cls.place_release_lock(name = name + "_2", lock_addr_reg = lock_addr_reg)}
        {name}_barrier_complete:
            fence

        """

    # Set retry to true and this will loop until the lock is acquired.
    # If false this will mean that only one attempt is made to acquire the lock, if you want only one hart to succeed.
    @classmethod
    def place_acquire_lock_lr_sc(cls, name: str, lock_addr_reg: str, expected_val_reg: str, desired_val_reg: str, return_val_reg: str, work_reg: str, retry: bool) -> str:
        return f"""
            {name}_cas_acquire:
                lr.d {work_reg}, ({lock_addr_reg}) # Load original value.
                bne {work_reg}, {expected_val_reg}, {f'{name}_cas_acquire' if retry else f'{name}_cas_acquire_fail'}# Doesn't match, retry
                sc.d {work_reg}, {desired_val_reg}, ({lock_addr_reg}) # Try to update.
                bnez {work_reg}, {name}_cas_acquire # Retry if store-conditional failed.
                li {return_val_reg}, 0 # Set return to success.
                j {name}_cas_acquired_lock

            {name}_cas_acquire_fail:
                li {return_val_reg}, 1 # Set return to failure.
            {name}_cas_acquired_lock:
                fence
        """

    @classmethod
    def place_release_lock_lr_sc(cls, name: str, lock_addr_reg: str, expected_val_reg: str, desired_val_reg: str, return_val_reg: str, work_reg: str, retry: bool) -> str:
        return f"""
            fence
            {name}_cas_release:
                lr.d {work_reg}, ({lock_addr_reg}) # Load original value.
                bne {work_reg}, {expected_val_reg}, {f'{name}_cas_release' if retry else f'{name}_cas_release_fail'}# Doesn't match, retry
                sc.d {work_reg}, {desired_val_reg}, ({lock_addr_reg}) # Try to update.
                bnez {work_reg}, {name}_cas_release # Retry if store-conditional failed.
                li {return_val_reg}, 0 # Set return to success.
                j {name}_cas_released_lock

            {name}_cas_release_fail:
                li {return_val_reg}, 1
                j failed
            {name}_cas_released_lock:
        """

    @classmethod
    def place_semaphore_acquire_ticket(
        cls, name: str, semaphore_addr_reg: str, lock_addr_reg: str, swap_val_reg: str, return_val_reg: str, work_reg: str, retry: bool, end_test_label: str, use_zawrs: bool
    ) -> str:
        return f"""
            {name}_acquire_ticket:
                {cls.place_acquire_lock(
                    name = name + "_acquire_semaphore",
                    lock_addr_reg = lock_addr_reg,
                    swap_val_reg = swap_val_reg,
                    work_reg = work_reg,
                    end_test_label=end_test_label,
                    use_zawrs=use_zawrs
                )}
                ld {work_reg}, ({semaphore_addr_reg})
                bge x0, {work_reg}, {f'{name}_acquire_ticket' if retry else f'{name}_acquire_ticket_fail'}

                # Decrement semaphore
                addi {work_reg}, {work_reg}, -1
                sd {work_reg}, ({semaphore_addr_reg})
                j {name}_acquired_ticket

            {name}_acquire_ticket_fail:
                li {return_val_reg}, 1
                j {name}_semaphore_release_lock

            {name}_acquired_ticket:
                li {return_val_reg}, 0

            {name}_semaphore_release_lock:
            {cls.place_release_lock(name = name + "_acquire_semaphore", lock_addr_reg = lock_addr_reg)}
            fence
        """

    @classmethod
    def place_semaphore_release_ticket(cls, name: str, semaphore_addr_reg: str, lock_addr_reg: str, swap_val_reg: str, return_val_reg: str, work_reg: str, use_zawrs: bool) -> str:
        return f"""
            fence
            {name}_release_ticket:
                {cls.place_acquire_lock(
                    name = name + "_release_semaphore",
                    lock_addr_reg = lock_addr_reg,
                    swap_val_reg = swap_val_reg,
                    work_reg = work_reg,
                    end_test_label="end_test_addr",
                    use_zawrs=use_zawrs
                )}
                ld {work_reg}, ({semaphore_addr_reg})
                addi {work_reg}, {work_reg}, 1
                sd {work_reg}, ({semaphore_addr_reg})

            {name}_released_ticket:
                li {return_val_reg}, 0

            {cls.place_release_lock(name = name + "_release_semaphore", lock_addr_reg = lock_addr_reg)}
        """

    # Place routine required to be called before any access to arrays the offsets for are dependent on the ID number of the hart.
    @classmethod
    def place_get_unique_id(cls, name: str, hartid_counter: str, num_cpus: int) -> str:
        return f"""
            li a0, {hartid_counter}
            li t0, 1
            amoadd.w.aq t1, t0, (a0) # FIXME What happens when overflow occurs?
            li t2, {num_cpus}
            remu a0, t1, t2
        """

    # If this seed address is shared this is not a threadsafe routine, okay for non-sharing or for critical section.
    @classmethod
    def place_rng_unsafe_reg(
        cls,
        seed_addr_reg: str,
        modulus_reg: str,
        seed_offset_scale_reg: str,
        target_offset_scale_reg: str,
        num_ignore_reg: str,
        hart_index_code: str,
    ) -> str:
        # ``hart_index_code`` must load this hart's sequential index (0..N-1) into t2; it indexes
        # the per-hart seed array below.
        return f"""
                # simple XORshift random number generator
                # https://www.javamex.com/tutorials/random_numbers/xorshift.shtml#.VlcaYzKwEV8
                {hart_index_code}

                # Calculate seed addr offset
                mv t1, {seed_offset_scale_reg}
                mul t2, t2, t1

                # Load seed element for this hart
                mv t1, {seed_addr_reg}
                add t1, t1, t2
                ld t0, (t1)

                # Generate new seed
                .if XLEN == 64
                slli t1, t0, 21
                xor t0, t0, t1
                srli t1, t0, 35
                xor t0, t0, t1
                slli t1, t0, 4
                xor t0, t0, t1
                .else
                slli t1, t0, 13
                xor t0, t0, t1
                srli t1, t0, 17
                xor t0, t0, t1
                slli t1, t0, 5
                xor t0, t0, t1
                .endif

                # Store updated seed element for this hart
                mv t1, {seed_addr_reg}
                add t1, t1, t2
                sd t0, (t1)

                # Obtain random number
                mv t1, {modulus_reg}
                remu t0, t0, t1
                # Ignore * elements at the beginning of the array
                #mv t1, {num_ignore_reg}
                #add t0, t0, t1
                # Offset scale is the number of bytes per element for indexing into an array
                #mv t1, {target_offset_scale_reg}
                #mul t0, t0, t1

                # Store in return register
                mv a0, t0
        """

    @classmethod
    def place_hartid_to_index(cls, hartid_reg: str, ptr_reg: str, val_reg: str, xlen: RV.Xlen, label_suffix: str) -> str:
        """
        Convert an ``mhartid`` value into its sequential hart index (0..N-1), in place.

        On entry ``hartid_reg`` holds an ``mhartid`` value; on exit it holds the index of that
        value in the ``hart_id_table``. ``ptr_reg`` and ``val_reg`` are clobbered.

        ``label_suffix`` must be unique per emission within a generated file (named labels are
        used rather than numeric locals to avoid clashing with surrounding ``1f``/``1b`` refs).

        The mhartid is assumed to be present in the table (validated once at boot by the
        loader), so the loop needs no bounds check. This is only needed when hart IDs are
        discontiguous; contiguous 0..N-1 has index == mhartid.
        """
        label = "hart_id_table"
        if xlen == RV.Xlen.XLEN32:
            load, step, shift = "lw", 4, 2
        else:
            load, step, shift = "ld", 8, 3
        loop_label = f".L_hartid_to_index_loop_{label_suffix}"
        done_label = f".L_hartid_to_index_done_{label_suffix}"
        return f"""
            # Map mhartid ({hartid_reg}) -> sequential hart index via {label}
            la {ptr_reg}, {label}
        {loop_label}:
            {load} {val_reg}, 0({ptr_reg})
            beq {val_reg}, {hartid_reg}, {done_label}
            addi {ptr_reg}, {ptr_reg}, {step}
            j {loop_label}
        {done_label}:
            la {val_reg}, {label}
            sub {hartid_reg}, {ptr_reg}, {val_reg}
            srli {hartid_reg}, {hartid_reg}, {shift}
        """

    @classmethod
    def place_offset_address_by_scaled_hartid(cls, address_reg: str, dest_reg: str, hartid_reg: str, work_reg: str, scale: int) -> str:
        return f"""
            li {work_reg}, {scale}
            mul {work_reg}, {hartid_reg}, {work_reg}
            add {dest_reg}, {address_reg}, {work_reg}
        """

    @classmethod
    def read_tval(cls, dest_reg: str, priv_mode: str) -> str:
        if priv_mode == "M":
            return f"csrr {dest_reg}, mtval"
        elif priv_mode == "S":
            return f"csrr {dest_reg}, stval"
        else:
            return ""
