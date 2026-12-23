# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
from typing import TYPE_CHECKING, Union, Sequence
from pathlib import Path
from argparse import Namespace

import riescue.lib.enums as RV
from .adapter import Adapter
from ..candidate import Candidate
from ..pma_config import MAX_PMA_REGIONS
from riescue.dtest_framework.lib.sdtrig import EXEC_TRIGGER_SLOTS, LOAD_STORE_TRIGGER_SLOTS, SET_TRIGGER_TYPES, TRIGGER_POINTS_BLOCK_BYTES

if TYPE_CHECKING:
    from ..builder import FeatMgrBuilder

log = logging.getLogger(__name__)


class CliAdapter(Adapter):
    """
    Adapater for test environment configuration from command line arguments.

    Expects command line arguments to be an argparse.Namespace object and all fields are expected to be ``Optional`` typed.
    """

    def apply(self, builder: FeatMgrBuilder, src: Namespace) -> FeatMgrBuilder:
        cmdline = src
        featmgr = builder.featmgr

        if cmdline.tohost_nonzero_terminate is not None:
            featmgr.tohost_nonzero_terminate = cmdline.tohost_nonzero_terminate

        if cmdline.single_assembly_file is not None:
            featmgr.single_assembly_file = cmdline.single_assembly_file
        if cmdline.force_alignment is not None:
            featmgr.force_alignment = cmdline.force_alignment
        if cmdline.link_obj is not None:
            for obj_path in cmdline.link_obj:
                if obj_path.suffix not in (".o", ".a"):
                    raise ValueError(f"--link_obj accepts only .o objects and .a archives, got {obj_path}")
            featmgr.link_objs = list(cmdline.link_obj)
        if cmdline.link_lib is not None:
            featmgr.link_libs = list(cmdline.link_lib)
        if cmdline.selfcheck is not None:
            featmgr.selfcheck = cmdline.selfcheck
        if featmgr.selfcheck or featmgr.uses_link_sections():
            featmgr.save_restore_gprs = True
        if cmdline.compiler_include_dir is not None:
            featmgr.compiler_include_dir = cmdline.compiler_include_dir
        if cmdline.big_endian is not None:
            featmgr.big_endian = cmdline.big_endian

        if cmdline.more_os_pages is not None:
            featmgr.more_os_pages = cmdline.more_os_pages
        if cmdline.addrgen_limit_indices is not None:
            featmgr.addrgen_limit_indices = cmdline.addrgen_limit_indices
        if cmdline.randomize_code_location is not None:
            featmgr.randomize_code_location = cmdline.randomize_code_location
        if cmdline.identity_map_code is not None:
            featmgr.identity_map_code = cmdline.identity_map_code
        if cmdline.map_imsic_pages is not None:
            featmgr.map_imsic_pages = cmdline.map_imsic_pages
        if cmdline.map_aclint_pages is not None:
            featmgr.map_aclint_pages = cmdline.map_aclint_pages
        if cmdline.repeat_times is not None:
            featmgr.repeat_times = cmdline.repeat_times
        if cmdline.log_test_execution is not None:
            featmgr.log_test_execution = cmdline.log_test_execution

        if cmdline.fe_tb is not None:
            featmgr.fe_tb = cmdline.fe_tb

        if cmdline.linux_mode is not None:
            featmgr.linux_mode = cmdline.linux_mode
        if cmdline.enable_machine_paging is not None:
            featmgr.enable_machine_paging = cmdline.enable_machine_paging
        if cmdline.bringup_pagetables is not None:
            featmgr.bringup_pagetables = cmdline.bringup_pagetables

        if cmdline.reserve_partial_phys_memory is not None:
            featmgr.reserve_partial_phys_memory = cmdline.reserve_partial_phys_memory
        if cmdline.all_4kb_pages is not None:
            featmgr.all_4kb_pages = cmdline.all_4kb_pages
        if cmdline.disallow_mmio is not None:
            featmgr.disallow_mmio = cmdline.disallow_mmio
        if cmdline.addrgen_limit_way_predictor_multihit is not None:
            featmgr.addrgen_limit_way_predictor_multihit = cmdline.addrgen_limit_way_predictor_multihit

        if cmdline.excp_hooks is not None:
            featmgr.excp_hooks = cmdline.excp_hooks
        if cmdline.save_restore_gprs is not None:
            featmgr.save_restore_gprs = True
        if cmdline.interrupts_enabled is not None:
            log.warning("(--interrupts_enabled is deprecated. Use --interrupts_disabled instead.)")
            featmgr.interrupts_enabled = cmdline.interrupts_enabled
        if cmdline.interrupts_disabled is not None:
            featmgr.interrupts_enabled = False
        if cmdline.skip_instruction_for_unexpected is not None:
            featmgr.skip_instruction_for_unexpected = cmdline.skip_instruction_for_unexpected
        if cmdline.check_xtinst is not None:
            featmgr.check_xtinst = cmdline.check_xtinst

        if cmdline.rand_mem_breakpoint_pct is not None:
            featmgr.rand_mem_breakpoint_pct = cmdline.rand_mem_breakpoint_pct
        if cmdline.rand_mem_n_triggers is not None:
            featmgr.rand_mem_n_triggers = cmdline.rand_mem_n_triggers
        if cmdline.rand_mem_max_fires is not None:
            featmgr.rand_mem_max_fires = cmdline.rand_mem_max_fires
        if cmdline.set_trigger_types is not None:
            types = tuple(tok.strip() for tok in cmdline.set_trigger_types.split(",") if tok.strip())
            unknown = [tok for tok in types if tok not in SET_TRIGGER_TYPES]
            if unknown or not types:
                raise ValueError(f"--set_trigger_types {cmdline.set_trigger_types!r}: expected a comma-separated list of {', '.join(SET_TRIGGER_TYPES)}")
            featmgr.set_trigger_types = types
            if not cmdline.set_trigger:
                log.warning("--set_trigger_types has no effect without --set_trigger N (N > 0)")
        if cmdline.tb_trigger_pcs is not None:
            featmgr.tb_trigger_pcs = cmdline.tb_trigger_pcs
        if cmdline.tb_trigger_loads is not None:
            featmgr.tb_trigger_loads = cmdline.tb_trigger_loads
        if cmdline.tb_trigger_stores is not None:
            featmgr.tb_trigger_stores = cmdline.tb_trigger_stores
        tb_points = {"--tb_trigger_pcs": featmgr.tb_trigger_pcs, "--tb_trigger_loads": featmgr.tb_trigger_loads, "--tb_trigger_stores": featmgr.tb_trigger_stores}
        for flag, value in tb_points.items():
            if value < 0:
                raise ValueError(f"{flag} {value} must not be negative")
        if featmgr.tb_trigger_pcs > len(EXEC_TRIGGER_SLOTS):
            raise ValueError(f"--tb_trigger_pcs {featmgr.tb_trigger_pcs}: at most {len(EXEC_TRIGGER_SLOTS)} (the execute trigger slots)")
        if featmgr.tb_trigger_loads + featmgr.tb_trigger_stores > len(LOAD_STORE_TRIGGER_SLOTS):
            raise ValueError(
                f"--tb_trigger_loads {featmgr.tb_trigger_loads} + --tb_trigger_stores {featmgr.tb_trigger_stores}: at most {len(LOAD_STORE_TRIGGER_SLOTS)} together (the load/store trigger slots)"
            )
        if cmdline.tb_trigger_points_addr is not None:
            if cmdline.tb_trigger_points_addr <= 0 or cmdline.tb_trigger_points_addr % 8:
                raise ValueError(f"--tb_trigger_points_addr 0x{cmdline.tb_trigger_points_addr:x}: must be a non-zero, doubleword-aligned address")
            featmgr.tb_trigger_points_addr_override = cmdline.tb_trigger_points_addr
        if cmdline.tb_trigger_points_stride is not None:
            stride = cmdline.tb_trigger_points_stride
            if stride < TRIGGER_POINTS_BLOCK_BYTES or stride & (stride - 1):
                raise ValueError(f"--tb_trigger_points_stride 0x{stride:x}: must be a power of two of at least one block (0x{TRIGGER_POINTS_BLOCK_BYTES:x} bytes)")
            featmgr.tb_trigger_points_stride = stride
        if not any(value > 0 for value in tb_points.values()) and (cmdline.tb_trigger_points_addr is not None or cmdline.tb_trigger_points_stride is not None):
            log.warning("--tb_trigger_points_addr / --tb_trigger_points_stride have no effect without --tb_trigger_pcs / _loads / _stores")
        if any(value > 0 for value in tb_points.values()):
            # A provided trigger point fires in the middle of arbitrary code: the trap must not clobber t0/t1
            featmgr.save_restore_gprs = True
        if cmdline.set_trigger_expect_all_fired:
            featmgr.set_trigger_expect_all_fired = True
            if not cmdline.set_trigger:
                log.warning("--set_trigger_expect_all_fired has no effect without --set_trigger N (N > 0)")
        if cmdline.set_trigger is not None:
            if cmdline.set_trigger < 0:
                raise ValueError(f"--set_trigger {cmdline.set_trigger} must not be negative")
            featmgr.set_trigger = cmdline.set_trigger
            if featmgr.set_trigger > 0:
                # Injected triggers fire in the middle of arbitrary code: the trap must not clobber t0/t1
                featmgr.save_restore_gprs = True

        if cmdline.rand_mem_inject_icount_pct is not None:
            featmgr.rand_mem_inject_icount_pct = cmdline.rand_mem_inject_icount_pct
        if cmdline.rand_mem_icount_density is not None:
            featmgr.rand_mem_icount_density = RV.RandMemIcountDensity.str_to_enum(cmdline.rand_mem_icount_density)
        if cmdline.rand_mem_icount_park_pct is not None:
            featmgr.rand_mem_icount_park_pct = cmdline.rand_mem_icount_park_pct

        if cmdline.setup_pmp is not None:
            featmgr.setup_pmp = cmdline.setup_pmp
        if cmdline.pmp_catchall is not None:
            featmgr.pmp_catchall = cmdline.pmp_catchall
        if cmdline.debug_blocks_policy is not None:
            featmgr.debug_blocks_policy = cmdline.debug_blocks_policy
        if cmdline.needs_pma is not None:
            featmgr.needs_pma = cmdline.needs_pma
        if cmdline.num_pmas is not None:
            if not 2 <= cmdline.num_pmas <= MAX_PMA_REGIONS:
                raise ValueError(f"--num_pmas must be between 2 and {MAX_PMA_REGIONS}, got {cmdline.num_pmas}")
            featmgr.num_pmas = cmdline.num_pmas
        if cmdline.enable_pma_randomization is not None:
            featmgr.enable_pma_randomization = cmdline.enable_pma_randomization
        if cmdline.pma_random_regions is not None:
            if cmdline.pma_random_regions < 0:
                raise ValueError(f"--pma_random_regions must be >= 0, got {cmdline.pma_random_regions}")
            featmgr.pma_random_regions = cmdline.pma_random_regions
        if cmdline.pma_random_mask_pct is not None:
            if not 0 <= cmdline.pma_random_mask_pct <= 100:
                raise ValueError(f"--pma_random_mask_pct must be 0-100, got {cmdline.pma_random_mask_pct}")
            featmgr.pma_random_mask_pct = cmdline.pma_random_mask_pct
        if cmdline.pma_carveout_mask_pct is not None:
            if not 0 <= cmdline.pma_carveout_mask_pct <= 100:
                raise ValueError(f"--pma_carveout_mask_pct must be 0-100, got {cmdline.pma_carveout_mask_pct}")
            featmgr.pma_carveout_mask_pct = cmdline.pma_carveout_mask_pct
        if cmdline.pte_in_pma_pct is not None:
            if not 0 <= cmdline.pte_in_pma_pct <= 100:
                raise ValueError(f"--pte_in_pma_pct must be 0-100, got {cmdline.pte_in_pma_pct}")
            featmgr.pte_in_pma_pct = cmdline.pte_in_pma_pct
        if cmdline.pma_indirect_access_pct is not None:
            if not 0 <= cmdline.pma_indirect_access_pct <= 100:
                raise ValueError(f"--pma_indirect_access_pct must be 0-100, got {cmdline.pma_indirect_access_pct}")
            featmgr.pma_indirect_access_pct = cmdline.pma_indirect_access_pct
        # Bounds mirror PmaConfig.__post_init__, but against the resolved featmgr.num_pmas so --num_pmas above is honoured
        if cmdline.user_programmable_pmacfg is not None:
            if cmdline.user_programmable_pmacfg < 0:
                raise ValueError(f"--user_programmable_pmacfg must be >= 0, got {cmdline.user_programmable_pmacfg}")
            if cmdline.user_programmable_pmacfg > featmgr.num_pmas - 2:
                raise ValueError(f"--user_programmable_pmacfg must leave room for the 2 catchall entries: " f"max is num_pmas - 2 ({featmgr.num_pmas - 2}), got {cmdline.user_programmable_pmacfg}")
            # ;#test.user_programmable_pmacfg is a floor, so FeatMgrBuilder.build() may still raise this in a max()
            featmgr.user_programmable_pmacfg = cmdline.user_programmable_pmacfg
        if cmdline.shift_pma_on_load is not None:
            if cmdline.shift_pma_on_load < 0:
                raise ValueError(f"--shift_pma_on_load must be >= 0, got {cmdline.shift_pma_on_load}")
            # The moved block packs under the 2 catchalls and must not overlap its own [0, N) sources
            if 2 * cmdline.shift_pma_on_load + 2 > featmgr.num_pmas:
                raise ValueError(
                    f"--shift_pma_on_load must leave room for the moved block and 2 catchall entries: " f"max is (num_pmas - 2) / 2 ({(featmgr.num_pmas - 2) // 2}), got {cmdline.shift_pma_on_load}"
                )
            featmgr.shift_pma_on_load = cmdline.shift_pma_on_load
            if featmgr.shift_pma_on_load:
                featmgr.needs_pma = True  # the loader must run setup_pma to perform the move
        if cmdline.legacy_pma is not None:
            featmgr.legacy_pma = cmdline.legacy_pma
        if cmdline.legacy_pbmt is not None:
            featmgr.legacy_pbmt = cmdline.legacy_pbmt
        if featmgr.enable_pma_randomization:
            featmgr.needs_pma = True

        if cmdline.no_random_csr_reads is not None:
            featmgr.no_random_csr_reads = cmdline.no_random_csr_reads

        if cmdline.eot_pass_value is not None:
            featmgr.eot_pass_value = cmdline.eot_pass_value
        if cmdline.eot_fail_value is not None:
            featmgr.eot_fail_value = cmdline.eot_fail_value
        if cmdline.print_rvcp_failed is not None:
            featmgr.print_rvcp_failed = cmdline.print_rvcp_failed
        if cmdline.print_rvcp_passed is not None:
            featmgr.print_rvcp_passed = cmdline.print_rvcp_passed
        if cmdline.rvmodel_macros is not None:
            featmgr.rvmodel_macros = cmdline.rvmodel_macros
        if cmdline.switch_to_user_page is not None:
            featmgr.switch_to_user_page = cmdline.switch_to_user_page
        if cmdline.switch_to_super_page is not None:
            featmgr.switch_to_super_page = cmdline.switch_to_super_page
        if cmdline.switch_to_machine_page is not None:
            featmgr.switch_to_machine_page = cmdline.switch_to_machine_page

        if cmdline.menvcfg is not None:
            featmgr.menvcfg = cmdline.menvcfg
        if cmdline.henvcfg is not None:
            featmgr.henvcfg = cmdline.henvcfg
        if cmdline.senvcfg is not None:
            featmgr.senvcfg = cmdline.senvcfg
        if cmdline.mstateen is not None:
            featmgr.mstateen = cmdline.mstateen
        if cmdline.hstateen is not None:
            featmgr.hstateen = cmdline.hstateen
        if cmdline.sstateen is not None:
            featmgr.sstateen = cmdline.sstateen

        if cmdline.deleg_excp_to is not None:
            builder.medeleg = 0 if cmdline.deleg_excp_to == "machine" else 0xFFFFFFFFFFFFF0FF
            builder.mideleg = 0 if cmdline.deleg_excp_to == "machine" else (1 << 9) | (1 << 5) | (1 << 1) | (1 << 11) | (1 << 7) | (1 << 3)  # Enables SEI, STI, SSI and MEI, MTI, MSI
            builder.hedeleg = 0
            featmgr.hideleg = 0
            featmgr.medeleg_forced = True

        if cmdline.medeleg is not None:
            if cmdline.deleg_excp_to is not None:
                raise ValueError("Cannot use both --medeleg and --deleg_excp_to.")

            # Don't allow user to override ecall delegation
            # Ecalls are never delegated (bits 8-11 must be 0)
            effective_medeleg = cmdline.medeleg & ~(0xF << 8)
            if effective_medeleg != cmdline.medeleg:
                log.warning("Overriding provided medeleg to never delegate any ecall exceptions (bits 8-11 cleared)")
                log.warning(f"Original medeleg: {cmdline.medeleg:#x}, effective medeleg: {effective_medeleg:#x}")
            builder.medeleg = effective_medeleg
            featmgr.medeleg_forced = True

        if cmdline.mideleg is not None:
            if cmdline.deleg_excp_to is not None:
                raise ValueError("Cannot use both --mideleg and --deleg_excp_to.")

            builder.mideleg = cmdline.mideleg

        if cmdline.hedeleg is not None:
            if cmdline.deleg_excp_to is not None:
                raise ValueError("Cannot use both --hedeleg and --deleg_excp_to.")

            # Don't allow user to override ecall delegation
            # Ecalls are never delegated (bits 8-11 must be 0)
            effective_hedeleg = cmdline.hedeleg & ~(0xF << 8)
            if effective_hedeleg != cmdline.hedeleg:
                log.warning("Overriding provided hedeleg to never delegate any ecall exceptions (bits 8-11 cleared)")
                log.warning(f"Original hedeleg: {cmdline.hedeleg:#x}, effective hedeleg: {effective_hedeleg:#x}")
            builder.hedeleg = effective_hedeleg

        if cmdline.hideleg is not None:
            if cmdline.deleg_excp_to is not None:
                raise ValueError("Cannot use both --hideleg and --deleg_excp_to.")

            featmgr.hideleg = cmdline.hideleg

        if cmdline.csr_init is not None:
            featmgr.csr_init = cmdline.csr_init
        if cmdline.csr_init_mask is not None:
            featmgr.csr_init_mask = cmdline.csr_init_mask
        if cmdline.random_user_csr_list is not None:
            featmgr.random_user_csr_list = cmdline.random_user_csr_list

        # Add missing fields that need None checks
        if cmdline.max_logger_file_gb is not None:
            featmgr.max_logger_file_gb = cmdline.max_logger_file_gb
        if cmdline.code_offset is not None:
            if cmdline.code_offset & 0xF != 0:
                raise ValueError("--code_offset must be 16 byte aligned")
            featmgr.code_offset = cmdline.code_offset
        if cmdline.max_random_csr_reads is not None:
            featmgr.max_random_csr_reads = cmdline.max_random_csr_reads
        if cmdline.random_machine_csr_list is not None:
            featmgr.random_machine_csr_list = cmdline.random_machine_csr_list
        if cmdline.random_supervisor_csr_list is not None:
            featmgr.random_supervisor_csr_list = cmdline.random_supervisor_csr_list

        # Check command line for overrides that can be set by test header
        if cmdline.wysiwyg is not None:
            featmgr.wysiwyg = cmdline.wysiwyg
        if cmdline.a_d_bit_randomization is not None:
            featmgr.a_d_bit_randomization = cmdline.a_d_bit_randomization
        if cmdline.secure_access_probability is not None:
            featmgr.secure_access_probability = cmdline.secure_access_probability
        if cmdline.secure_pt_probability is not None:
            featmgr.secure_pt_probability = cmdline.secure_pt_probability
        if cmdline.pbmt_ncio_randomization is not None:
            featmgr.pbmt_ncio_randomization = cmdline.pbmt_ncio_randomization
        if cmdline.fs_randomization is not None:
            featmgr.fs_randomization = cmdline.fs_randomization
        if cmdline.fs_randomization_values is not None:
            vals = [int(x.strip()) for x in cmdline.fs_randomization_values.split(",")]
            if any(v < 0 or v > 3 for v in vals):
                raise ValueError("--fs_randomization_values: each value must be 0-3")
            featmgr.fs_randomization_values = vals
        if cmdline.vs_randomization is not None:
            featmgr.vs_randomization = cmdline.vs_randomization
        if cmdline.vs_randomization_values is not None:
            vals = [int(x.strip()) for x in cmdline.vs_randomization_values.split(",")]
            if any(v < 0 or v > 3 for v in vals):
                raise ValueError("--vs_randomization_values: each value must be 0-3")
            featmgr.vs_randomization_values = vals
        if cmdline.num_cpus is not None:
            featmgr.num_cpus = cmdline.num_cpus

        if cmdline.hart_ids is not None:
            featmgr.hart_ids = cmdline.hart_ids
            if cmdline.num_cpus is None:
                # An explicit hart-id list defines the number of harts.
                featmgr.num_cpus = len(cmdline.hart_ids)
            elif len(cmdline.hart_ids) != cmdline.num_cpus:
                raise ValueError(f"--hart_ids has {len(cmdline.hart_ids)} entries but --num_cpus is {cmdline.num_cpus}; they must match")

        if cmdline.private_maps is not None:
            featmgr.private_maps = cmdline.private_maps

        # overwritting random Candidates
        def to_candidate(enum: Union[RV.MyEnum, Sequence[RV.MyEnum]]) -> Candidate:
            "Helper function to convert enum to candidate"
            if isinstance(enum, list):
                return Candidate(*enum)
            else:
                return Candidate(enum)

        if cmdline.mp:
            builder.mp = to_candidate(RV.RiscvMPEnablement.str_to_enum(cmdline.mp))
        elif featmgr.num_cpus > 1:
            builder.mp = to_candidate(RV.RiscvMPEnablement.MP_ON)

        if cmdline.mp_mode:
            builder.mp_mode = to_candidate(RV.RiscvMPMode.str_to_enum(cmdline.mp_mode))
        if cmdline.parallel_scheduling_mode:
            log.warning("(--parallel_scheduling_mode is deprecated. Only one parallel mode is supported now.")

        # FIXME: Old behavior was to only allow virtualized if --test_env_any is specified. Should remove --test_env_any when changes are stable
        # --test_env should always win, otherwise only use virtualized if --test_env_any is specified
        if cmdline.test_env:
            builder.env = to_candidate(RV.RiscvTestEnv.str_to_enum(cmdline.test_env))
        elif cmdline.test_env_any:
            builder.env = to_candidate([RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED, RV.RiscvTestEnv.TEST_ENV_BARE_METAL])

        if cmdline.supported_priv_modes:
            # cmdline restricts choices to MSU, M, MS, MU
            supported_priv_modes = set()
            if "M" in cmdline.supported_priv_modes:
                supported_priv_modes.add(RV.RiscvPrivileges.MACHINE)
            if "S" in cmdline.supported_priv_modes:
                supported_priv_modes.add(RV.RiscvPrivileges.SUPER)
            if "U" in cmdline.supported_priv_modes:
                supported_priv_modes.add(RV.RiscvPrivileges.USER)
            featmgr.supported_priv_modes = supported_priv_modes
        else:
            supported_priv_modes = set()
            if featmgr.feature.is_enabled("m"):
                supported_priv_modes.add(RV.RiscvPrivileges.MACHINE)
            if featmgr.feature.is_enabled("s"):
                supported_priv_modes.add(RV.RiscvPrivileges.SUPER)
            if featmgr.feature.is_enabled("u"):
                supported_priv_modes.add(RV.RiscvPrivileges.USER)
            featmgr.supported_priv_modes = supported_priv_modes

        if cmdline.test_arch:
            builder.arch = to_candidate(RV.RiscvBaseArch(cmdline.test_arch))

        if cmdline.test_priv_mode:
            builder.priv_mode = to_candidate(RV.RiscvPrivileges[cmdline.test_priv_mode.upper()])
            # if self.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            #     #FIXME: We currently do not support USER mode in virtualized mode
            #     self.priv_mode = RV.RiscvPrivileges.PRIV_SUPER

        if cmdline.test_secure_mode == "on":
            builder.secure_mode = to_candidate(RV.RiscvSecureModes.SECURE)
            featmgr.setup_pmp = True
        elif cmdline.test_secure_mode == "off":
            builder.secure_mode = to_candidate(RV.RiscvSecureModes.NON_SECURE)
        elif cmdline.test_secure_mode in ["random", "any"]:
            # Use weighted approach for 20% chance of secure mode
            builder.secure_mode = Candidate.with_weights([(RV.RiscvSecureModes.SECURE, 0.2), (RV.RiscvSecureModes.NON_SECURE, 0.8)])

        if cmdline.swid_init == "random":
            builder.swid_init = Candidate(RV.RiscvSwid.SWID0, RV.RiscvSwid.SWID1)
        elif cmdline.swid_init is not None:
            builder.swid_init = to_candidate(RV.RiscvSwid(int(cmdline.swid_init)))

        # Machine mode only allows PAGING_DISABLE and takes priority over paging/paging_g mode from commandline
        if cmdline.fe_tb:
            if builder.priv_mode == RV.RiscvPrivileges.MACHINE:
                log.warning("FE_TB does not support paging mode, forcing paging and paging_g to disable")
                builder.paging_mode = to_candidate(RV.RiscvPagingModes.DISABLE)
                builder.paging_g_mode = to_candidate(RV.RiscvPagingModes.DISABLE)
        else:
            if cmdline.test_paging_mode:
                if cmdline.test_paging_mode.upper() == "ANY" or cmdline.test_paging_mode.upper() == "ENABLE":
                    pass
                else:
                    builder.paging_mode = to_candidate(RV.RiscvPagingModes[cmdline.test_paging_mode.upper()])
            # Also force g-stage paging mode from commandline

            if cmdline.test_paging_g_mode:
                if cmdline.test_paging_g_mode.upper() == "ANY" or cmdline.test_paging_g_mode.upper() == "ENABLE":
                    pass
                else:
                    builder.paging_g_mode = to_candidate(RV.RiscvPagingModes[cmdline.test_paging_g_mode.upper()])
            elif builder.priv_mode == RV.RiscvPrivileges.MACHINE:
                # Disable guest stage paging mode if in machine, unless explicitly set (this will probably not work if manually set)
                # FIXME: This setup should be revisited with an improved configuration system
                builder.paging_g_mode = to_candidate(RV.RiscvPagingModes.DISABLE)

        if cmdline.counter_event_path:
            featmgr.counter_event_path = Path(cmdline.counter_event_path)

        if cmdline.tohost:
            if cmdline.tohost == "auto":
                log.warning("Using auto for htif address. This will cause htif to be allocated in dram.")
                featmgr.io_htif_addr = None
            else:
                featmgr.io_htif_addr = int(cmdline.tohost, 0)

        return builder
