# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import json
import logging
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional, List, Set

import riescue.lib.enums as RV
from riescue.lib.feature_discovery import FeatureDiscovery
from riescue.dtest_framework.config import Memory
from riescue.dtest_framework.config.pma_config import PmaConfig
from riescue.dtest_framework.lib.sdtrig import DEFAULT_TRIGGER_POINTS_OFFSET
from riescue.riemap.memory import IoRange

log = logging.getLogger(__name__)


def _allocated_pages_from_dict(cls, block_name: str, cfg: dict):
    known = {f.name for f in fields(cls)}
    unknown = set(cfg) - known
    if unknown:
        raise ValueError(f"{block_name} does not support field(s) {sorted(unknown)}")
    kwargs = {}
    for name in known:
        if name not in cfg:
            continue
        value = cfg[name]
        if value is not None and not isinstance(value, int):
            raise ValueError(f"{block_name}.{name} must be an integer, got {value!r}")
        if value is not None and value < 0:
            raise ValueError(f"{block_name}.{name} must be >= 0, got {value}")
        kwargs[name] = value
    return cls(**kwargs)


@dataclass(frozen=True)
class AllocatedCodePages:
    """Page counts for code/runtime sections in :meth:`Generator.handle_sections`."""

    runtime: int = 16
    runtime_user: Optional[int] = None  # ``None``: 1 when test priv is U, else 0
    runtime_s: Optional[int] = None  # ``None``: 4 when S mode is supported, else 0
    code: int = 128
    code_more_os: int = 500  # ``--more_os_pages`` selects this instead of ``code``
    link_text: int = 512  # 2 MiB RX budget for ``--link_obj``
    super_code: int = 128
    user_code: int = 128
    machine_code: int = 128
    machine_csr: int = 1
    super_csr: int = 1
    machine_pte: int = 0

    @classmethod
    def from_dict(cls, cfg: dict) -> "AllocatedCodePages":
        return _allocated_pages_from_dict(cls, "allocated_code_pages", cfg)

    def resolve_runtime_user(self, priv_mode: RV.RiscvPrivileges) -> int:
        if self.runtime_user is not None:
            return self.runtime_user
        return 1 if priv_mode == RV.RiscvPrivileges.USER else 0

    def resolve_runtime_s(self, supported_priv_modes: Set[RV.RiscvPrivileges]) -> int:
        if self.runtime_s is not None:
            return self.runtime_s
        return 4 if RV.RiscvPrivileges.SUPER in supported_priv_modes else 0


@dataclass(frozen=True)
class AllocatedDataPages:
    """Page counts for ``data`` / ``os_data`` and linked data sections in :meth:`Generator.handle_sections`."""

    data: int = 2  # ``data`` / ``os_data`` (2 × 4 KiB)
    link_rodata: int = 512  # 2 MiB read-only budget for ``--link_obj``
    link_data: int = 512  # 2 MiB RW budget for ``--link_obj``

    @classmethod
    def from_dict(cls, cfg: dict) -> "AllocatedDataPages":
        return _allocated_pages_from_dict(cls, "allocated_data_pages", cfg)


@dataclass(frozen=True)
class TestGeneration:
    "Making all these optional since defaults are defined in ``FeatMgr``"

    repeat_times: Optional[int] = None
    big_endian: Optional[bool] = None
    counter_event_path: Optional[Path] = None
    secure_access_probability: Optional[int] = None
    secure_pt_probability: Optional[int] = None
    a_d_bit_randomization: Optional[int] = None
    pbmt_ncio_randomization: Optional[int] = None
    fs_randomization: Optional[int] = None
    fs_randomization_values: Optional[List[int]] = None
    vs_randomization: Optional[int] = None
    vs_randomization_values: Optional[List[int]] = None
    pmp_catchall: Optional[bool] = None  # Enable PMP catchall entries for S/U mode tests
    setup_pmp: Optional[bool] = None  # Program PMP entries in the loader
    num_pmp_entries: Optional[int] = None  # Writable PMP entries, lowest-numbered first (0-64)
    pmp_granule: Optional[int] = None  # PMP grain in bytes, 2^(G+2); must match the ISS physical_memory_protection_grain
    allocated_code_pages: Optional[AllocatedCodePages] = None
    allocated_data_pages: Optional[AllocatedDataPages] = None

    @classmethod
    def from_dict(cls, cfg: dict) -> TestGeneration:
        """
        Construct TestGeneration object from a JSON dictionary. Ignores fields starting with underscore.
        """
        nested_blocks = {
            "allocated_code_pages": AllocatedCodePages,
            "allocated_data_pages": AllocatedDataPages,
        }
        field_names = set(f.name for f in fields(cls) if not f.name.startswith("_"))
        valid_fields = {}
        for k, v in cfg.items():
            if k.startswith("_"):
                continue
            if k not in field_names:
                raise ValueError(f"TestGeneration object does not support field {k}")
            if k in nested_blocks:
                if v is None:
                    valid_fields[k] = None
                elif not isinstance(v, dict):
                    raise ValueError(f"test_generation.{k} must be an object")
                else:
                    valid_fields[k] = nested_blocks[k].from_dict(v)
            else:
                valid_fields[k] = v
        return cls(**valid_fields)


@dataclass(frozen=True)
class InterruptsSupported:
    """
    Per-cause flags declaring which standard RISC-V interrupt causes the target
    supports. Names are the lowercased ``InterruptCause`` enum members from
    coretp (MSI/MEI/MTI/SSI/SEI/STI). RiescueC and other generators read this to filter
    unsupported causes out of delegation/enable/disable/clear bitmasks and to
    NOP unsupported TriggerInterrupt/AssertInterrupt steps.

    All fields default to ``True`` so cpuconfigs without the block keep the
    existing behavior.
    """

    msi: bool = True
    mei: bool = True
    mti: bool = True
    ssi: bool = True
    sei: bool = True
    sti: bool = True

    @classmethod
    def from_dict(cls, cfg: dict) -> InterruptsSupported:
        known = {f.name for f in fields(cls)}
        unknown = set(cfg) - known
        if unknown:
            raise ValueError(f"InterruptsSupported does not support field(s) {sorted(unknown)}")
        return cls(**{k: bool(v) for k, v in cfg.items()})

    def is_cause_supported(self, cause_name: str) -> bool:
        """Causes outside the six-bit set (e.g. COI, PLATFORM) pass through as supported."""
        return getattr(self, cause_name.lower(), True)


@dataclass(frozen=True)
class VectorConfig:
    """
    Vector unit parameters from the cpuconfig ``vector_config`` block. VLEN and ELEN are in bits.

    cpuconfig schema::

        {
          "vector_config": { "vlen": 256, "elen": 64 }
        }
    """

    vlen: int = 256
    elen: int = 64

    @classmethod
    def from_dict(cls, cfg: dict) -> VectorConfig:
        known = {f.name for f in fields(cls)}
        unknown = set(cfg) - known
        if unknown:
            raise ValueError(f"VectorConfig does not support field(s) {sorted(unknown)}")
        return cls(**{k: int(v) for k, v in cfg.items()})


@dataclass(frozen=True)
class ClusterTopology:
    """
    Defines the mapping of hart IDs to clusters for multi-processor test generation.

    The cluster topology is the source of truth for which harts belong to which
    physical cluster. This allows MP generators to pin sequences to specific harts
    while automatically resolving their cluster membership.

    cpuconfig schema::

        {
          "cluster_topology": {
            "clusters": {
              "0": { "hart_ids": [0, 1, 2, 3] },
              "1": { "hart_ids": [8, 9, 10, 11] }
            }
          }
        }

    Validation rules:
    - Every listed hart_id must be unique across all clusters
    - Empty clusters are rejected
    - Cluster IDs are stored as integers (string keys in JSON are converted)
    """

    # cluster_id -> list of hart_ids in that cluster
    clusters: dict[int, list[int]] = field(default_factory=dict)
    # Reverse mapping: hart_id -> cluster_id (built from clusters)
    hart_to_cluster: dict[int, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, cfg: dict) -> ClusterTopology:
        """
        Construct ClusterTopology from a JSON dictionary.

        :param cfg: dictionary containing the cluster_topology configuration
        :raises ValueError: on validation errors (duplicates, empty clusters)
        """
        clusters_raw = cfg.get("clusters", {})
        clusters: dict[int, list[int]] = {}
        hart_to_cluster: dict[int, int] = {}
        seen_harts: set[int] = set()

        for cluster_id_str, cluster_data in clusters_raw.items():
            # Convert cluster_id to int (JSON keys are strings)
            try:
                cluster_id = int(cluster_id_str)
            except ValueError:
                raise ValueError(f"Cluster ID must be an integer, got: {cluster_id_str}")

            # Get hart_ids list
            if isinstance(cluster_data, dict):
                hart_ids = cluster_data.get("hart_ids", [])
            elif isinstance(cluster_data, list):
                # Allow shorthand: "0": [0, 1, 2, 3]
                hart_ids = cluster_data
            else:
                raise ValueError(f"Cluster {cluster_id} must be a dict with 'hart_ids' or a list, " f"got: {type(cluster_data).__name__}")

            # Validate non-empty
            if not hart_ids:
                raise ValueError(f"Cluster {cluster_id} has no hart_ids (empty clusters not allowed)")

            # Validate uniqueness
            for hart_id in hart_ids:
                if not isinstance(hart_id, int):
                    raise ValueError(f"hart_id must be an integer, got: {hart_id} in cluster {cluster_id}")
                if hart_id in seen_harts:
                    raise ValueError(f"hart_id {hart_id} appears in multiple clusters")
                seen_harts.add(hart_id)
                hart_to_cluster[hart_id] = cluster_id

            clusters[cluster_id] = list(hart_ids)

        return cls(clusters=clusters, hart_to_cluster=hart_to_cluster)

    def get_cluster_id(self, hart_id: int) -> Optional[int]:
        """Return the cluster_id for a given hart_id, or None if not found."""
        return self.hart_to_cluster.get(hart_id)

    def get_harts_in_cluster(self, cluster_id: int) -> list[int]:
        """Return list of hart_ids in the given cluster, or empty list if not found."""
        return self.clusters.get(cluster_id, [])


@dataclass(frozen=True)
class CpuConfig:
    """
    Data class containing infomration about the CPU and memory map.
    """

    DEFAULT_RESET_PC = 0x8000_0000

    memory: Memory = field(default_factory=Memory)
    features: FeatureDiscovery = field(default_factory=lambda: FeatureDiscovery({}))
    interrupts_supported: InterruptsSupported = field(default_factory=InterruptsSupported)
    vector_config: VectorConfig = field(default_factory=VectorConfig)
    test_gen: TestGeneration = field(default_factory=TestGeneration)
    cluster_topology: Optional[ClusterTopology] = None
    isa: list[str] = field(default_factory=list)
    reset_pc: int = DEFAULT_RESET_PC
    pma_config: Optional[PmaConfig] = None
    mmrs: dict = field(default_factory=dict)

    # Debug mode (RISC-V Debug): from features.debug
    debug_mode: bool = False
    # Debug ROM region: from mmap.io.debug_rom (address, size and optional vector offsets)
    debug_rom_address: Optional[int] = None
    debug_rom_size: Optional[int] = None
    debug_rom_vectors: Optional[dict[str, int]] = None
    # Base of the per-hart trigger point blocks the testbench fills: mmap.io.trickbox.address + trigger_points_offset
    tb_trigger_points_address: Optional[int] = None
    # Physical window for the ROM's data: from mmap.io.debug_rom.data (address, size); None keeps it in .os_data
    debug_rom_data_address: Optional[int] = None
    debug_rom_data_size: Optional[int] = None

    # Memory ranges an MMR offset may be relative to, in priority order
    MMR_BASE_RANGE_NAMES = ("trace_cfg", "mmr_base")
    #: ``mmap.io`` key: a ``test_access: false`` range random draws never land in, but ``custom_region=`` may target.
    ALLOW_EXPLICIT_PLACEMENT = "allow_explicit_placement"

    @staticmethod
    def mmr_equate(name: str) -> str:
        "Assembly equate RiescueD emits for MMR ``name``"
        return f"MMR_{name}"

    def mmr_base_range(self):
        "First of ``MMR_BASE_RANGE_NAMES`` present in the memory map, or None"
        ranges = {r.name: r for r in list(self.memory.reserved_ranges) + list(self.memory.io_ranges)}
        return next((ranges[n] for n in CpuConfig.MMR_BASE_RANGE_NAMES if n in ranges), None)

    def mmr_addresses(self) -> dict[str, int]:
        "Absolute address of each ``mmrs`` entry (base range + offset); empty if there is no base range"
        base_range = self.mmr_base_range()
        if base_range is None:
            return {}
        return {name: base_range.start + (int(offset, 0) if isinstance(offset, str) else int(offset)) for name, offset in self.mmrs.items()}

    @classmethod
    def _memory_from_mmap(cls, mmap: dict) -> Memory:
        """
        :meth:`Memory.from_dict`, plus an ``mmap.custom`` entry overlaying each io range marked ``allow_explicit_placement``.

        The io range stays reserved (io PMA, out of every random draw); the overlay makes it reachable by
        name or tag through ``custom_region=`` and gives it a PMP entry, as for any ``mmap.custom`` range.
        """
        io = mmap.get("io", {})
        custom = mmap.get("custom", {})
        if not isinstance(io, dict) or not isinstance(custom, dict):
            return Memory.from_dict(mmap)  # malformed section; from_dict raises
        overlays = {}
        for name, entry in io.items():
            if not IoRange.get_bool(entry, cls.ALLOW_EXPLICIT_PLACEMENT, False):
                continue
            if IoRange.get_bool(entry, "test_access", False):
                raise ValueError(f"io range {name!r}: {cls.ALLOW_EXPLICIT_PLACEMENT} only applies to test_access=false ranges")
            if name in custom:
                raise ValueError(f"io range {name!r}: {cls.ALLOW_EXPLICIT_PLACEMENT} clashes with another targetable range of the same name")
            overlays[name] = {key: entry[key] for key in ("address", "size", "tags") if key in entry}
        if not overlays:
            return Memory.from_dict(mmap)
        memory = Memory.from_dict({**mmap, "custom": {**custom, **overlays}})
        for name in overlays:
            if sum(rng.name == name for rng in memory.targetable_ranges()) > 1:
                raise ValueError(f"io range {name!r}: {cls.ALLOW_EXPLICIT_PLACEMENT} clashes with another targetable range of the same name")
        return memory

    @classmethod
    def from_json(cls, path: Path, feature_overrides: Optional[str] = None) -> CpuConfig:
        """
        Load a CpuConfig from a json file.

        :param path: path to the json file
        :param disallow_mmio: if True, raise an error if mmio is found in the memory map
        :raises ValueError: on schema violations
        """

        with path.open() as f:
            cfg = json.load(f)
        return cls.from_dict(cfg, feature_overrides)

    @classmethod
    def from_dict(cls, cfg: dict, feature_overrides: Optional[str] = None) -> CpuConfig:
        """
        Construct from a dictionary.

        :param cfg: dictionary containing the configuration
        :param feature_overrides: optional string containing feature overrides. E.g. ``ext_v.enable ext_f.disable``
        """

        memory = cls._memory_from_mmap(cfg.get("mmap", {}))
        features = FeatureDiscovery.from_dict_with_overrides(cfg, feature_overrides)
        interrupts_supported = InterruptsSupported.from_dict(cfg.get("interrupts_supported", {}))
        vector_config = VectorConfig.from_dict(cfg.get("vector_config", {}))
        tg = TestGeneration.from_dict(cfg.get("test_generation", {}))

        # reset PC might be encoded as a string ``0x8000_0000`` or direct integer ``0`` ; need to support both
        # Parse reset_pc
        reset_pc = cfg.get("reset_pc", cls.DEFAULT_RESET_PC)
        if isinstance(reset_pc, str):
            try:
                reset_pc = int(reset_pc, 0)
            except TypeError:
                raise TypeError(f"Invalid reset_pc: {reset_pc}. Supported formatting types are int and hex string, e.g. 0x80000000")
        elif not isinstance(reset_pc, int):
            raise ValueError(f"Invalid reset_pc: {reset_pc}. Supported formatting types are int and hex string, e.g. 0x80000000")

        # Load PMA config from mmap.pma if present
        pma_config = None
        if "mmap" in cfg and "pma" in cfg["mmap"]:
            try:
                pma_config = PmaConfig.from_dict(cfg["mmap"]["pma"])
            except Exception as e:
                raise ValueError(f"Invalid mmap.pma configuration: {e}") from e
            log.debug(f"Loaded PMA config with {len(pma_config.regions)} regions")

        # Load cluster topology if present
        cluster_topology = None
        if "cluster_topology" in cfg:
            try:
                cluster_topology = ClusterTopology.from_dict(cfg["cluster_topology"])
                log.debug(f"Loaded cluster topology with {len(cluster_topology.clusters)} clusters")
            except Exception as e:
                raise ValueError(f"Invalid cluster_topology configuration: {e}") from e

        # Debug mode (RISC-V Debug): from features (standard extension)
        debug_mode = features.is_feature_enabled("debug")
        # Debug ROM region: from mmap.io.debug_rom (address, size, vector offsets)
        debug_rom_address = None
        debug_rom_size = None
        debug_rom_vectors = None
        debug_rom_data_address = None
        debug_rom_data_size = None
        mmap_io = cfg.get("mmap", {}).get("io", {})
        debug_rom = mmap_io.get("debug_rom", {})
        if debug_rom:
            raw_addr = debug_rom.get("address")
            if raw_addr is not None:
                debug_rom_address = int(raw_addr, 0) if isinstance(raw_addr, str) else int(raw_addr)
            raw_size = debug_rom.get("size")
            if raw_size is not None:
                debug_rom_size = int(raw_size, 0) if isinstance(raw_size, str) else int(raw_size)
            raw_vectors = debug_rom.get("vectors")
            if raw_vectors is not None:
                debug_rom_vectors = {name: (int(offset, 0) if isinstance(offset, str) else int(offset)) for name, offset in raw_vectors.items()}
            raw_data = debug_rom.get("data")
            if raw_data is not None:
                if "address" not in raw_data:
                    raise ValueError("mmap.io.debug_rom.data needs an address")
                debug_rom_data_address = int(str(raw_data["address"]), 0)
                debug_rom_data_size = int(str(raw_data.get("size", "0x1000")), 0)
                if debug_rom_data_address % 0x1000 or debug_rom_data_size <= 0 or debug_rom_data_size % 0x1000:
                    raise ValueError(f"mmap.io.debug_rom.data must be page aligned, got address 0x{debug_rom_data_address:x} size 0x{debug_rom_data_size:x}")

        # Testbench-provided trigger points live in the trickbox (rv_tester +trigger_points_addr default = +0x70000)
        tb_trigger_points_address = None
        trickbox = mmap_io.get("trickbox", {})
        if trickbox.get("address") is not None:
            raw_base, raw_offset = trickbox["address"], trickbox.get("trigger_points_offset", DEFAULT_TRIGGER_POINTS_OFFSET)
            base = int(raw_base, 0) if isinstance(raw_base, str) else int(raw_base)
            offset = int(raw_offset, 0) if isinstance(raw_offset, str) else int(raw_offset)
            tb_trigger_points_address = base + offset

        return cls(
            memory=memory,
            features=features,
            interrupts_supported=interrupts_supported,
            vector_config=vector_config,
            cluster_topology=cluster_topology,
            isa=cfg.get("isa", []),
            reset_pc=reset_pc,
            test_gen=tg,
            pma_config=pma_config,
            debug_mode=debug_mode,
            debug_rom_address=debug_rom_address,
            debug_rom_size=debug_rom_size,
            debug_rom_vectors=debug_rom_vectors,
            tb_trigger_points_address=tb_trigger_points_address,
            debug_rom_data_address=debug_rom_data_address,
            debug_rom_data_size=debug_rom_data_size,
            mmrs=cfg.get("mmrs", {}),
        )
