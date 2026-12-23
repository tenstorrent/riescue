# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
import json
from typing import TYPE_CHECKING
from pathlib import Path

import riescue.lib.enums as RV
from riescue.dtest_framework.parser import ParsedTestHeader
from .adapter import Adapter
from ..cpu_config import CpuConfig

if TYPE_CHECKING:
    from ..builder import FeatMgrBuilder

log = logging.getLogger(__name__)


class CpuConfigAdapter(Adapter):
    """
    Adapater for test environment configuration from the ``cpu_config.json`` file.

    Currently just sets the ``cpu_config``, ``memory``, and ``reset_pc`` fields of the ``FeatMgrBuilder``.
    Any additional fields are ignored.
    """

    def apply(self, builder: FeatMgrBuilder, src: Path) -> FeatMgrBuilder:
        featmgr = builder.featmgr

        with open(src, "r") as f:
            cfg = json.load(f)

        cpu_config = CpuConfig.from_dict(cfg, feature_overrides=" ".join(builder.features))

        # legacy support for htif in memmap. This should probably be an explict field to make it clear where it's coming from
        try:
            featmgr.io_htif_addr = int(cfg["mmap"]["io"]["htif"]["address"], 0)
        except KeyError:
            log.warning("Unable to find htif address in cpu_config at cfg['mmap']['io']['htif']['address']. Using any available address")
            featmgr.io_htif_addr = None

        try:
            featmgr.io_imsic_mfile_addr = int(cfg["mmap"]["io"]["imsic_mfile"]["address"], 0)
            featmgr.io_imsic_mfile_stride = int(cfg["mmap"]["io"]["imsic_mfile"]["stride"], 0)
        except KeyError:
            featmgr.io_imsic_mfile_addr = None
            featmgr.io_imsic_mfile_stride = None
        try:
            featmgr.io_imsic_sfile_addr = int(cfg["mmap"]["io"]["imsic_sfile"]["address"], 0)
            featmgr.io_imsic_sfile_stride = int(cfg["mmap"]["io"]["imsic_sfile"]["stride"], 0)
        except KeyError:
            featmgr.io_imsic_sfile_addr = None
            featmgr.io_imsic_sfile_stride = None
        try:
            featmgr.io_imsic_vsfile_addr = int(cfg["mmap"]["io"]["imsic_vsfile"]["address"], 0)
            featmgr.io_imsic_vsfile_stride = int(cfg["mmap"]["io"]["imsic_vsfile"]["stride"], 0)
        except KeyError:
            featmgr.io_imsic_vsfile_addr = None
            featmgr.io_imsic_vsfile_stride = None
        try:
            featmgr.io_maplic_addr = int(cfg["mmap"]["io"]["maplic"]["address"], 0)
            featmgr.io_maplic_size = int(cfg["mmap"]["io"]["maplic"]["size"], 0)
        except KeyError:
            featmgr.io_maplic_addr = None
            featmgr.io_maplic_size = None
        try:
            featmgr.io_saplic_addr = int(cfg["mmap"]["io"]["saplic"]["address"], 0)
            featmgr.io_saplic_size = int(cfg["mmap"]["io"]["saplic"]["size"], 0)
        except KeyError:
            featmgr.io_saplic_addr = None
            featmgr.io_saplic_size = None

        featmgr.cpu_config = cpu_config
        featmgr.memory = cpu_config.memory
        featmgr.reset_pc = cpu_config.reset_pc
        featmgr.feature = cpu_config.features
        featmgr.wysiwyg = cpu_config.features.is_feature_enabled("wysiwyg")

        # Test Generation configuration
        if cpu_config.test_gen.repeat_times is not None:
            featmgr.repeat_times = cpu_config.test_gen.repeat_times
        if cpu_config.test_gen.big_endian is not None:
            featmgr.big_endian = cpu_config.test_gen.big_endian
        if cpu_config.test_gen.counter_event_path is not None:
            featmgr.counter_event_path = cpu_config.test_gen.counter_event_path
        if cpu_config.test_gen.secure_access_probability is not None:
            featmgr.secure_access_probability = cpu_config.test_gen.secure_access_probability
        if cpu_config.test_gen.secure_pt_probability is not None:
            featmgr.secure_pt_probability = cpu_config.test_gen.secure_pt_probability
        if cpu_config.test_gen.a_d_bit_randomization is not None:
            featmgr.a_d_bit_randomization = cpu_config.test_gen.a_d_bit_randomization
        if cpu_config.test_gen.pbmt_ncio_randomization is not None:
            featmgr.pbmt_ncio_randomization = cpu_config.test_gen.pbmt_ncio_randomization
        if cpu_config.test_gen.fs_randomization is not None:
            featmgr.fs_randomization = cpu_config.test_gen.fs_randomization
        if cpu_config.test_gen.fs_randomization_values is not None:
            vals = cpu_config.test_gen.fs_randomization_values
            if any(v < 0 or v > 3 for v in vals):
                raise ValueError("fs_randomization_values: each value must be 0-3 (0=Off 1=Initial 2=Clean 3=Dirty)")
            featmgr.fs_randomization_values = vals
        if cpu_config.test_gen.vs_randomization is not None:
            featmgr.vs_randomization = cpu_config.test_gen.vs_randomization
        if cpu_config.test_gen.vs_randomization_values is not None:
            vals = cpu_config.test_gen.vs_randomization_values
            if any(v < 0 or v > 3 for v in vals):
                raise ValueError("vs_randomization_values: each value must be 0-3 (0=Off 1=Initial 2=Clean 3=Dirty)")
            featmgr.vs_randomization_values = vals
        if cpu_config.test_gen.pmp_catchall is not None:
            featmgr.pmp_catchall = cpu_config.test_gen.pmp_catchall
        if cpu_config.test_gen.setup_pmp is not None:
            featmgr.setup_pmp = cpu_config.test_gen.setup_pmp
        if cpu_config.test_gen.num_pmp_entries is not None:
            if not 0 <= cpu_config.test_gen.num_pmp_entries <= 64:
                raise ValueError(f"test_generation.num_pmp_entries must be 0-64, got {cpu_config.test_gen.num_pmp_entries}")
            featmgr.num_pmp_entries = cpu_config.test_gen.num_pmp_entries
        if cpu_config.test_gen.pmp_granule is not None:
            granule = cpu_config.test_gen.pmp_granule
            if isinstance(granule, str):
                granule = int(granule, 0)
            if granule < 4 or granule & (granule - 1):
                raise ValueError(f"test_generation.pmp_granule must be a power of two >= 4, got {cpu_config.test_gen.pmp_granule}")
            featmgr.pmp_granule = granule
        if cpu_config.test_gen.allocated_code_pages is not None:
            featmgr.allocated_code_pages = cpu_config.test_gen.allocated_code_pages
        if cpu_config.test_gen.allocated_data_pages is not None:
            featmgr.allocated_data_pages = cpu_config.test_gen.allocated_data_pages
        if cpu_config.pma_config is not None:
            featmgr.user_programmable_pmacfg = cpu_config.pma_config.user_programmable_pmacfg
            if cpu_config.pma_config.num_pmas is not None:
                featmgr.num_pmas = cpu_config.pma_config.num_pmas
            featmgr.shift_pma_on_load = cpu_config.pma_config.shift_pma_on_load
            if featmgr.shift_pma_on_load:
                featmgr.needs_pma = True  # the loader must run setup_pma to perform the move
            featmgr.legacy_pma = cpu_config.pma_config.legacy_pma
            featmgr.legacy_pbmt = cpu_config.pma_config.legacy_pbmt
            featmgr.allow_amos_in_pma_ncio = cpu_config.pma_config.allow_amos_in_pma_ncio

        # Debug mode (from features.debug) and debug ROM (from mmap.io.debug_rom)
        featmgr.debug_mode = cpu_config.debug_mode
        if cpu_config.debug_rom_address is not None:
            featmgr.debug_rom_address = cpu_config.debug_rom_address
        if cpu_config.debug_rom_size is not None:
            featmgr.debug_rom_size = cpu_config.debug_rom_size
        if cpu_config.debug_rom_vectors is not None:
            featmgr.debug_rom_vectors = cpu_config.debug_rom_vectors
        featmgr.tb_trigger_points_address = cpu_config.tb_trigger_points_address
        if cpu_config.debug_rom_data_address is not None:
            featmgr.debug_rom_data_address = cpu_config.debug_rom_data_address
            featmgr.debug_rom_data_size = cpu_config.debug_rom_data_size

        return builder
