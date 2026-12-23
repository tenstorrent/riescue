# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
from dataclasses import dataclass, field, fields
from typing import Any, Mapping, Optional

from riescue.dtest_framework.lib.pma.legacy import translate_keys

log = logging.getLogger(__name__)

#: Maximum number of PMA regions supported by PmaConfig
MAX_PMA_REGIONS = 64  # TT 64-entry scheme; entries 62/63 re-used for runtime catchalls


@dataclass
class PmaRegionConfig:
    """
    Configuration for a specific PMA region.

    :param name: Unique name for the region
    :param base: Base address (optional, auto-generated if not specified)
    :param size: Size in bytes (optional, defaults to 16MB if not specified)
    :param attributes: the region's attributes, in the vocabulary of a memory-map range's ``pma`` key
    :param adjacent_to: Name of adjacent region (optional)
    """

    name: str
    base: Optional[int] = None
    size: Optional[int] = None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    adjacent_to: Optional[str] = None

    def __post_init__(self):
        """Validate region configuration"""
        if not self.name:
            raise ValueError("PMA region name cannot be empty")

        if self.size is not None and self.size <= 0:
            raise ValueError(f"PMA region size must be positive, got {self.size}")

        if self.base is not None and self.base < 0:
            raise ValueError(f"PMA region base must be non-negative, got {self.base}")

    @classmethod
    def from_dict(cls, cfg: dict) -> PmaRegionConfig:
        """
        Create PmaRegionConfig from dictionary.

        :param cfg: Dictionary containing region configuration
        :return: PmaRegionConfig instance
        :raises ValueError: if configuration is invalid
        """
        if "name" not in cfg:
            raise ValueError("PMA region configuration must have 'name' field")

        # Parse base address
        base = None
        if "base" in cfg:
            base_value = cfg["base"]
            if isinstance(base_value, str):
                base = int(base_value, 0)  # Supports hex strings
            else:
                base = int(base_value)

        # Parse size
        size = None
        if "size" in cfg:
            size_value = cfg["size"]
            if isinstance(size_value, str):
                size = int(size_value, 0)  # Supports hex strings
            else:
                size = int(size_value)

        # Parse attributes
        attributes = cfg.get("attributes", {})
        if not isinstance(attributes, Mapping):
            raise ValueError(f"PMA region '{cfg['name']}' attributes must be a mapping of attribute to value, got {attributes!r}")

        return cls(name=cfg["name"], base=base, size=size, attributes=translate_keys(attributes), adjacent_to=cfg.get("adjacent_to"))


@dataclass
class PmaConfig:
    """
    Top-level PMA configuration.

    :param regions: List of explicitly configured PMA regions
    :param max_regions: Maximum number of PMA regions (defaults to MAX_PMA_REGIONS)
    :param default_region: Configuration for default catch-all region
    :param user_programmable_pmacfg: Reserve pmacfg entries [0..N) for user runtime programming
    :param num_pmas: Number of implemented PMA CSR entries (None keeps the FeatMgr default; needs a matching whisper config)
    :param shift_pma_on_load: Relocate the first N bootrom-programmed pmacfg/pmamask entries to just below the catch-alls
    :param legacy_pma: With no conf supplying entries: the legacy Tenstorrent pmacfg entries
    :param legacy_pbmt: With no conf supplying entries: a PBMT=NC/IO leaf removes AMO and LR/SC from the memory it maps
    :param allow_amos_in_pma_ncio: With no conf supplying entries: non-cacheable memory and I/O may carry atomics
    """

    regions: list[PmaRegionConfig] = field(default_factory=list)
    max_regions: int = MAX_PMA_REGIONS
    default_region: Optional[dict] = None
    user_programmable_pmacfg: int = 0
    num_pmas: Optional[int] = None
    shift_pma_on_load: int = 0
    legacy_pma: bool = False
    legacy_pbmt: bool = True
    allow_amos_in_pma_ncio: bool = False

    def __post_init__(self):
        """Validate PMA configuration"""
        if self.max_regions < 1 or self.max_regions > MAX_PMA_REGIONS:
            raise ValueError(f"max_regions must be between 1 and {MAX_PMA_REGIONS}, got {self.max_regions}")

        # Lower bound leaves room for the two loader catchall entries; whisper models at most 64 entries
        if self.num_pmas is not None and not (2 <= self.num_pmas <= MAX_PMA_REGIONS):
            raise ValueError(f"num_pmas must be between 2 and {MAX_PMA_REGIONS}, got {self.num_pmas}")

        if self.user_programmable_pmacfg < 0:
            raise ValueError(f"user_programmable_pmacfg must be >= 0, got {self.user_programmable_pmacfg}")
        if self.user_programmable_pmacfg > 0 and self.user_programmable_pmacfg > self.max_regions - 2:
            raise ValueError(f"user_programmable_pmacfg must leave room for catchall entries: " f"max is max_regions - 2 ({self.max_regions - 2}), got {self.user_programmable_pmacfg}")

        # The moved block packs under the 2 catchalls at num_pmas-2-s..num_pmas-2 and must not overlap its [0, s) sources
        if self.shift_pma_on_load < 0:
            raise ValueError(f"shift_pma_on_load must be >= 0, got {self.shift_pma_on_load}")
        shift_limit = self.num_pmas if self.num_pmas is not None else MAX_PMA_REGIONS
        if 2 * self.shift_pma_on_load + 2 > shift_limit:
            raise ValueError(f"shift_pma_on_load must leave room for the moved block and 2 catchall entries: " f"max is (num_pmas - 2) / 2 ({(shift_limit - 2) // 2}), got {self.shift_pma_on_load}")

        # Check for duplicate region names
        region_names = [r.name for r in self.regions]
        if len(region_names) != len(set(region_names)):
            raise ValueError(f"Duplicate PMA region names found: {region_names}")

    @classmethod
    def from_dict(cls, cfg: dict) -> PmaConfig:
        """
        Load PMA config from JSON dictionary.

        :param cfg: Dictionary containing PMA configuration
        :return: PmaConfig instance
        :raises ValueError: if configuration is invalid
        """
        known = {f.name for f in fields(cls)}
        unknown = sorted(key for key in cfg if key not in known and not key.startswith("_"))
        if unknown:
            raise ValueError(f"mmap.pma: unknown key(s) {', '.join(unknown)}; expected one of {', '.join(sorted(known))}")
        regions = []
        if "regions" in cfg:
            regions_data = cfg["regions"]
            # Support both list and dict formats
            if isinstance(regions_data, dict):
                # Convert dict to list, using key as name if name not present
                regions_list = []
                for key, region_cfg in regions_data.items():
                    if not isinstance(region_cfg, dict):
                        raise ValueError(f"PMA region '{key}' must be a dictionary")
                    # Add name from key if not present in config
                    if "name" not in region_cfg:
                        region_cfg = {**region_cfg, "name": key}
                    regions_list.append(region_cfg)
                regions_data = regions_list
            elif not isinstance(regions_data, list):
                raise ValueError("PMA 'regions' must be a list or dictionary")

            for idx, region_cfg in enumerate(regions_data):
                try:
                    regions.append(PmaRegionConfig.from_dict(region_cfg))
                except Exception as e:
                    raise ValueError(f"Error parsing PMA region at index {idx}: {e}") from e

        max_regions = cfg.get("max_regions", MAX_PMA_REGIONS)
        if isinstance(max_regions, str):
            max_regions = int(max_regions, 0)
        else:
            max_regions = int(max_regions)

        user_programmable_pmacfg = cfg.get("user_programmable_pmacfg", 0)
        if isinstance(user_programmable_pmacfg, str):
            user_programmable_pmacfg = int(user_programmable_pmacfg, 0)
        else:
            user_programmable_pmacfg = int(user_programmable_pmacfg)

        num_pmas = cfg.get("num_pmas")
        if num_pmas is not None:
            num_pmas = int(num_pmas, 0) if isinstance(num_pmas, str) else int(num_pmas)

        shift_pma_on_load = cfg.get("shift_pma_on_load", 0)
        if isinstance(shift_pma_on_load, str):
            shift_pma_on_load = int(shift_pma_on_load, 0)
        else:
            shift_pma_on_load = int(shift_pma_on_load)

        policy = {key: cfg[key] for key in ("legacy_pma", "legacy_pbmt", "allow_amos_in_pma_ncio") if key in cfg}
        for key, value in policy.items():
            if not isinstance(value, bool):
                raise ValueError(f"mmap.pma.{key} must be a JSON boolean (true/false), got {value!r}")

        return cls(
            regions=regions,
            max_regions=max_regions,
            default_region=cfg.get("default_region"),
            user_programmable_pmacfg=user_programmable_pmacfg,
            num_pmas=num_pmas,
            shift_pma_on_load=shift_pma_on_load,
            **policy,
        )
