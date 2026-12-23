#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""
Centralized feature discovery module for Riescue.

This module provides a unified API for discovering and querying features from config.json files.
It consolidates feature discovery logic that was previously scattered across dtest_framework modules.

Usage:
    .. code-block:: python

        from riescue.lib.feature_discovery import FeatureDiscovery, Features

        # Load features from config.json
        fd = FeatureDiscovery.from_config("path/to/config.json")

        # Query features
        enabled_features = fd.get_enabled_features()
        march_string = fd.get_compiler_march_string()
        is_supported = fd.is_feature_supported("v")

        # Use feature constants
        @features(enabled=[Features.V, Features.F])
"""

import json
import logging
from pathlib import Path
from typing import Dict, List, Any, Optional, Union

# Multi-letter extensions the toolchain accepts in -march. Single-letter extensions come from
# the "imafdcvh" features; other feature names (profile features, non-ISA keys) never reach an ISA string.
MARCH_EXTENSIONS = frozenset(
    {
        "smaia",
        "smstateen",
        "ssaia",
        "sscofpmf",
        "ssstateen",
        "sstc",
        "svinval",
        "svnapot",
        "svpbmt",
        "svvptc",
        "za64rs",
        "zabha",
        "zacas",
        "zawrs",
        "zba",
        "zbb",
        "zbc",
        "zbkb",
        "zbkc",
        "zbkx",
        "zbs",
        "zcb",
        "zcmop",
        "zfa",
        "zfbfmin",
        "zfh",
        "zfhmin",
        "zic64b",
        "zicbom",
        "zicbop",
        "zicboz",
        "ziccamoa",
        "ziccif",
        "zicclsm",
        "ziccrse",
        "zicntr",
        "zicond",
        "zicsr",
        "zifencei",
        "zihintntl",
        "zihintpause",
        "zihpm",
        "zimop",
        "zk",
        "zkn",
        "zknd",
        "zkne",
        "zknh",
        "zkr",
        "zks",
        "zksed",
        "zksh",
        "zkt",
        "zvbb",
        "zvbc",
        "zvfbfmin",
        "zvfbfwma",
        "zvfh",
        "zvfhmin",
        "zvkb",
        "zvkg",
        "zvkn",
        "zvkned",
        "zvkng",
        "zvknha",
        "zvknhb",
        "zvksed",
        "zvksg",
        "zvksh",
        "zvkt",
    }
)

# Multi-letter extensions that go in an ISS ISA string: the -march set plus extensions the toolchain doesn't know yet.
ISA_EXTENSIONS = MARCH_EXTENSIONS | frozenset(
    {
        "sdtrig",
        "smcsrind",
        "smdbltrp",
        "smmpm",
        "smnpm",
        "smrnmi",
        "sscsrind",
        "ssnpm",
        "ssqosid",
        "svade",
        "svadu",
        "zama16b",
        "zibi",
        "ziccamoc",
        "zjpm",
        "zvabd",
        "zvdot4a8i",
        "zvqdotq",
        "zvzip",
    }
)


class Features:
    """
    Constants for RISC-V features. Provides IDE support and type safety.

    This class centralizes all RISC-V feature string constants to avoid magic strings
    and provide IDE autocomplete support across the entire codebase.

    TODO: Can this be an enum?

    Usage:

    .. code-block:: python
        from riescue.lib.feature_discovery import Features

        # In decorators
        @features(enabled=[Features.V, Features.F], excluded=[Features.C])

        # In code
        if fd.is_feature_enabled(Features.V):
            # Vector extension is enabled

        # You can also mix constants with strings for experimental features
        @features(enabled=[Features.V, "experimental_vendor_ext"])
    """

    # Base ISA Extensions
    I = "i"  # Integer base ISA  # noqa: E741
    M = "m"  # Integer multiplication/division
    A = "a"  # Atomic instructions
    F = "f"  # Single-precision floating-point
    D = "d"  # Double-precision floating-point
    C = "c"  # Compressed instructions
    V = "v"  # Vector extension
    H = "h"  # Hypervisor extension
    U = "u"  # User-level ISA
    S = "s"  # Supervisor-level ISA

    # Bit manipulation extensions
    ZBA = "zba"  # Address generation
    ZBB = "zbb"  # Basic bit manipulation
    ZBC = "zbc"  # Carry-less multiplication
    ZBS = "zbs"  # Single-bit operations

    # Floating-point extensions
    ZFA = "zfa"  # Additional floating-point
    ZFH = "zfh"  # Half-precision floating-point
    ZFHMIN = "zfhmin"  # Minimal half-precision floating-point
    ZFBFMIN = "zfbfmin"  # Brain floating-point minimal

    # Vector extensions
    ZVFH = "zvfh"  # Vector half-precision floating-point
    ZVFHMIN = "zvfhmin"  # Vector half-precision floating-point minimal
    ZVBB = "zvbb"  # Vector bit manipulation
    ZVBC = "zvbc"  # Vector carry-less multiplication
    ZVFBFMIN = "zvfbfmin"  # Vector brain floating-point minimal
    ZVFBFWMA = "zvfbfwma"  # Vector brain floating-point widening multiply-add

    # Cryptographic extensions
    ZVKG = "zvkg"  # Vector cryptographic - GCM
    ZVKNED = "zvkned"  # Vector cryptographic - AES/DES
    ZVKNHB = "zvknhb"  # Vector cryptographic - NIST hash functions
    ZBKB = "zbkb"  # Bitmanip for cryptography
    ZBKX = "zbkx"  # Crossbar permutation
    ZKND = "zknd"  # NIST AES decryption
    ZKNE = "zkne"  # NIST AES encryption
    ZKSED = "zksed"  # ShangMi Suite: SM4 block cipher
    ZKSH = "zksh"  # ShangMi Suite: SM3 hash function
    ZKT = "zkt"  # Data-independent execution latency
    ZVKT = "zvkt"  # Vector data-independent execution latency

    # Cache management
    ZICBOM = "zicbom"  # Cache block management
    ZICBOP = "zicbop"  # Cache block prefetch
    ZICBOZ = "zicboz"  # Cache block zero

    # Control and status
    ZICSR = "zicsr"  # Control and status register access
    ZICNTR = "zicntr"  # Base counters
    ZIHPM = "zihpm"  # Hardware performance counters
    ZIHINTPAUSE = "zihintpause"  # Pause hint
    ZIHINTNTL = "zihintntl"  # Non-temporal locality hints
    ZIFENCEI = "zifencei"  # Instruction fetch fence

    # Conditional operations
    ZICOND = "zicond"  # Conditional operations

    # Memory ordering
    ZICCIF = "ziccif"  # Main memory regions with both cacheable and integrity attributes
    ZICCRSE = "ziccrse"  # Main memory regions with both cacheable, coherent, and reservation set attributes
    ZICCAMOA = "ziccamoa"  # Main memory regions with both cacheable and atomic attributes
    ZICCLSM = "zicclsm"  # Main memory regions with both cacheable and load/store atomicity attributes

    # Supervisor extensions
    SVPBMT = "svpbmt"  # Page-based memory types
    SVADU = "svadu"  # Hardware A/D bit updates
    SVINVAL = "svinval"  # Fine-grained address translation cache invalidation
    SSTC = "sstc"  # Supervisor-mode timer interrupts
    SSTATEEN = "sstateen"  # Supervisor-mode access to xstateen CSRs

    # Architecture test extensions
    ZA64RS = "za64rs"  # 64-byte reservation sets
    ZIC64B = "zic64b"  # 64-byte cache blocks

    # More extensions...
    ZAWRS = "zawrs"  # Wait-on-reservation-set
    ZIMOP = "zimop"  # Main memory operations
    ZCMOP = "zcmop"  # Compressed main memory operations
    ZVDOT4A8I = "zvdot4a8i"  # Vector quad-widening integer dot product
    ZJPM = "zjpm"  # Pointer masking (pre-ratification name for Ssnpm / Smnpm / Smmpm)

    # Compliance extensions
    SUPM = "supm"  # User-mode pointer masking
    SS1P13 = "ss1p13"  # Supervisor-mode address translation and protection version 1.13
    SVBARE = "svbare"  # Supervisor-mode bare metal
    SV39 = "sv39"  # Supervisor-mode virtual memory (39-bit)
    SVADE = "svade"  # Supervisor-mode address translation and protection with A/D bits

    # Secure extensions
    SSCCPTR = "ssccptr"  # Supervisor-mode secure code control pointer
    SSTVECD = "sstvecd"  # Supervisor-mode secure trap vector
    SSTVALA = "sstvala"  # Supervisor-mode secure trap value
    SSCOUNTERENW = "sscounterenw"  # Supervisor-mode secure counter enable write
    SSSTATEEN = "ssstateen"  # Supervisor-mode secure state enable

    # Hypervisor secure extensions
    SHCOUNTERENW = "shcounterenw"  # Hypervisor-mode secure counter enable write
    SHVSTVALA = "shvstvala"  # Hypervisor-mode secure virtual supervisor trap value
    SHTVALA = "shtvala"  # Hypervisor-mode secure trap value
    SHVSTVECD = "shvstvecd"  # Hypervisor-mode secure virtual supervisor trap vector
    SHVSATPA = "shvsatpa"  # Hypervisor-mode secure virtual supervisor address translation
    SHGATPA = "shgatpa"  # Hypervisor-mode secure guest address translation

    # Newer cryptographic extensions
    ZVKNG = "zvkng"  # Vector cryptographic - NIST suite (no GCM)
    ZVKSG = "zvksg"  # Vector cryptographic - ShangMi suite
    ZABHA = "zabha"  # Address computation with half-word atomics
    ZACAS = "zacas"  # Atomic compare-and-swap
    ZICCAMOC = "ziccamoc"  # Main memory regions with cacheable and atomic attributes with operation combining
    ZAMA16B = "zama16b"  # Atomic memory operations on 16-byte naturally aligned data

    # Debug and trace
    SDTRIG = "sdtrig"  # Debug triggers
    SSSTRICT = "ssstrict"  # Supervisor-mode strict ordering
    SVVPTC = "svvptc"  # Supervisor-mode virtual machine virtualization protection translation cache
    SSPM = "sspm"  # Supervisor-mode pointer masking

    # Special features
    BIG_ENDIAN = "big_endian"  # Big endian mode

    # Compressed extensions
    ZCB = "zcb"  # Compressed basic

    # Privileged architecture extensions
    SDEXT = "sdext"  # Debug Mode
    SMRNMI = "smrnmi"  # Resumable non-maskable interrupts
    SMSTATEEN = "smstateen"  # State enable
    SMAIA = "smaia"  # Advanced Interrupt Architecture, machine level
    SSAIA = "ssaia"  # Advanced Interrupt Architecture, supervisor level
    SSCOFPMF = "sscofpmf"  # Count overflow and mode-based filtering
    SSDBLTRP = "ssdbltrp"  # Supervisor double trap
    SMDBLTRP = "smdbltrp"  # Machine double trap
    SMCSRIND = "smcsrind"  # Machine indirect CSR access
    SSCSRIND = "sscsrind"  # Supervisor indirect CSR access
    SMCDELEG = "smcdeleg"  # Counter delegation
    SSCCFG = "ssccfg"  # Supervisor counter configuration
    SMCNTRPMF = "smcntrpmf"  # Cycle and instret privilege-mode filtering
    SMCTR = "smctr"  # Control transfer records, machine level
    SSCTR = "ssctr"  # Control transfer records, supervisor level

    # Control-flow integrity
    ZICFILP = "zicfilp"  # Landing pads
    ZICFISS = "zicfiss"  # Shadow stack

    # Other unprivileged extensions
    ZALASR = "zalasr"  # Load-acquire / store-release
    ZVKSED = "zvksed"  # Vector ShangMi SM4
    ZVKSH = "zvksh"  # Vector ShangMi SM3


# Create a set of all known features for validation
KNOWN_FEATURES = {getattr(Features, attr) for attr in dir(Features) if not attr.startswith("_") and isinstance(getattr(Features, attr), str)}


log = logging.getLogger(__name__)


class FeatureDiscovery:
    """
    Centralized feature discovery and querying class.

    This class provides a clean API for loading features from config.json files
    and querying their status (enabled, supported, randomization percentage).

    Example:
        .. code-block:: python

            # Load features from config file
            fd = FeatureDiscovery.from_config("config.json")

            # Check if vector extension is enabled
            if fd.is_feature_enabled("v"):
                print("Vector extension is enabled")

            # Get all enabled features
            enabled = fd.list_enabled_features()
            print(f"Enabled features: {enabled}")
    """

    def __init__(self, features: Dict[str, Any]):
        """
        Initialize with a features dictionary.

        Args:
            features: Dictionary of features with their configurations

        Example:
            .. code-block:: python

                features = {
                    "v": {"supported": True, "enabled": True, "randomize": 50},
                    "f": {"supported": True, "enabled": False, "randomize": 0}
                }
                fd = FeatureDiscovery(features)
        """
        self.features = features

    @classmethod
    def from_config(cls, config_path: Union[str, Path]) -> "FeatureDiscovery":
        """
        Create FeatureDiscovery instance from a config.json file.

        Args:
            config_path: Path to config.json file

        Returns:
            FeatureDiscovery instance with loaded features

        Raises:
            FileNotFoundError: If config file doesn't exist
            json.JSONDecodeError: If config file is invalid JSON

        Example:
            .. code-block:: python

                # Load from config.json file
                fd = FeatureDiscovery.from_config("path/to/config.json")

                # Check features
                if fd.is_feature_enabled("v"):
                    print("Vector extension enabled")
        """
        config_path = Path(config_path)
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(config_path, "r") as f:
            config = json.load(f)
        return cls.from_dict(config)

    @classmethod
    def from_dict(cls, config: dict[str, Any]) -> "FeatureDiscovery":
        """
        Create FeatureDiscovery instance from a dictionary.

        :param config: dictionary containing features
        """
        features = {}

        # Load features from config.json
        if "features" in config:
            features = config["features"]
        elif "isa" in config:
            # If only ISA is specified, initialize features based on ISA
            features = cls._load_features_from_isa(config["isa"])

        return cls(features)

    @classmethod
    def from_config_with_overrides(cls, config_path: Union[str, Path], test_features: Optional[str] = None) -> "FeatureDiscovery":
        """
        Create FeatureDiscovery instance from config.json with test header overrides.

        Args:
            config_path: Path to config.json file
            test_features: Test header features string (e.g., "ext_v.enable ext_fp.disable")

        Returns:
            FeatureDiscovery instance with merged features

        Example:
            .. code-block:: python

                # Load with test header overrides
                test_features = "ext_v.enable ext_f.disable"
                fd = FeatureDiscovery.from_config_with_overrides("config.json", test_features)

                # Vector will be enabled, FP will be disabled
                assert fd.is_feature_enabled("v")
                assert not fd.is_feature_enabled("f")
        """
        fd = cls.from_config(config_path)

        if test_features:
            fd._apply_test_feature_overrides(test_features)

        return fd

    @classmethod
    def from_dict_with_overrides(cls, config: dict[str, Any], test_features: Optional[str] = None) -> "FeatureDiscovery":
        """
        Create FeatureDiscovery instance from a dictionary with test header overrides.

        :param config: dictionary containing features
        :param test_features: test header features string (e.g., "ext_v.enable ext_fp.disable")
        """
        fd = cls.from_dict(config)

        if test_features:
            fd._apply_test_feature_overrides(test_features)

        return fd

    def is_feature_supported(self, feature_name: str) -> bool:
        """
        Check if a feature is supported.

        Args:
            feature_name: Name of the feature to check

        Returns:
            True if the feature is supported, False otherwise

        Example:
            .. code-block:: python

                if fd.is_feature_supported("v"):
                    print("Vector extension is supported")
                else:
                    print("Vector extension is not supported")
        """
        feature_config = self.features.get(feature_name, {})
        if isinstance(feature_config, dict):
            return feature_config.get("supported", False)
        else:
            return bool(feature_config)

    def is_feature_enabled(self, feature_name: str) -> bool:
        """
        Check if a feature is enabled.

        Args:
            feature_name: Name of the feature to check

        Returns:
            True if the feature is enabled, False otherwise

        Example:
            .. code-block:: python

                if fd.is_feature_enabled("v"):
                    print("Vector extension is enabled")
                else:
                    print("Vector extension is disabled")
        """
        feature_config = self.features.get(feature_name, {})
        if isinstance(feature_config, dict):
            return feature_config.get("enabled", False)
        else:
            return bool(feature_config)

    def get_feature_randomize(self, feature_name: str) -> int:
        """
        Get the randomization percentage for a feature.

        Args:
            feature_name: Name of the feature to check

        Returns:
            Randomization percentage (0-100) for the feature

        Example:
            .. code-block:: python

                randomize_pct = fd.get_feature_randomize("v")
                print(f"Vector extension has {randomize_pct}% randomization")
        """
        feature_config = self.features.get(feature_name, {})
        if isinstance(feature_config, dict):
            return feature_config.get("randomize", 0)
        else:
            return 0

    def get_feature_config(self, feature_name: str) -> Dict[str, Any]:
        """
        Get the complete configuration for a feature.

        Args:
            feature_name: Name of the feature to check

        Returns:
            Dictionary containing 'supported', 'enabled', and 'randomize' values

        Example:
            .. code-block:: python

                config = fd.get_feature_config("v")
                print(f"Vector config: {config}")
                # Output: {'supported': True, 'enabled': True, 'randomize': 50}
        """
        feature_config = self.features.get(feature_name, {})
        if isinstance(feature_config, dict):
            return feature_config.copy()
        else:
            # Handle simple boolean features
            return {"supported": bool(feature_config), "enabled": bool(feature_config), "randomize": 0}

    def list_features(self) -> List[str]:
        """
        Get a list of all feature names.

        Returns:
            List of feature names

        Example:
            .. code-block:: python

                all_features = fd.list_features()
                print(f"All features: {all_features}")
                # Output: ['rv64', 'i', 'm', 'a', 'f', 'd', 'c', 'v', 'zba', ...]
        """
        return list(self.features.keys())

    def list_enabled_features(self) -> List[str]:
        """
        Get a list of all enabled feature names.

        Returns:
            List of enabled feature names

        Example:
            .. code-block:: python

                enabled = fd.list_enabled_features()
                print(f"Enabled features: {enabled}")
                # Output: ['rv64', 'i', 'm', 'a', 'f', 'd', 'c', 'v']
        """
        return [name for name in self.features.keys() if self.is_feature_enabled(name)]

    def list_supported_features(self) -> List[str]:
        """
        Get a list of all supported feature names.

        Returns:
            List of supported feature names

        Example:
            .. code-block:: python

                supported = fd.list_supported_features()
                print(f"Supported features: {supported}")
                # Output: ['rv64', 'i', 'm', 'a', 'f', 'd', 'c', 'v', 'zba']
        """
        return [name for name in self.features.keys() if self.is_feature_supported(name)]

    def _is_rv32(self, rv32: Optional[bool]) -> bool:
        """``rv32`` overrides the base ISA (e.g. a test header's arch); otherwise it comes from the rv32/rv64 features."""
        if rv32 is not None:
            return rv32
        return self.is_feature_enabled("rv32") and not self.is_feature_enabled("rv64")

    def _require_base_isa(self) -> None:
        """The ISA strings are derived from enabled features, so a cpuconfig must enable at least the base ``i``."""
        if not self.is_feature_enabled("i"):
            raise ValueError("cpuconfig enables no base ISA ('i'); -march and the ISS ISA are derived from its 'features' block, so it needs one")

    def get_compiler_march_string(self, rv32: Optional[bool] = None) -> str:
        """
        Generate a compiler march string from enabled features.

        Returns:
            String suitable for use with gcc's -march parameter

        Only single-letter extensions and :data:`MARCH_EXTENSIONS` are included.
        ``zicsr`` and ``zifencei`` are always included since the runtime uses CSR instructions and ``fence.i``.

        Example:
            .. code-block:: python

                march = fd.get_compiler_march_string()
                print(f"Compiler march: {march}")
                # Output: rv64imafdcvh_zba_zbb_zbs_zicsr_zifencei
        """
        self._require_base_isa()
        base = "rv32" if self._is_rv32(rv32) else "rv64"
        base += "".join(ext for ext in "imafdcvh" if self.is_feature_enabled(ext))

        multi_letter = {name for name in MARCH_EXTENSIONS if self.is_feature_enabled(name)} | {"zicsr", "zifencei"}
        z_extensions = sorted(name for name in multi_letter if name.startswith("z"))
        other_extensions = sorted(name for name in multi_letter if not name.startswith("z"))
        return "_".join([base] + z_extensions + other_extensions)

    def get_spike_isa_string(self, rv32: Optional[bool] = None) -> str:
        """
        Spike ``--isa`` string from enabled features in :data:`ISA_EXTENSIONS`. The cpuconfig must only enable extensions Spike models.
        """
        self._require_base_isa()
        base = "RV32" if self._is_rv32(rv32) else "RV64"
        base += "".join(ext.upper() for ext in "imafdcvh" if self.is_feature_enabled(ext))
        multi_letter = {name for name in ISA_EXTENSIONS if self.is_feature_enabled(name)} | {"zicsr", "zifencei"}
        return "_".join([base] + sorted(multi_letter))

    def get_compiler_mabi_string(self, rv32: Optional[bool] = None) -> Optional[str]:
        """
        ABI to pair with :meth:`get_compiler_march_string`, or ``None`` to keep the compiler default (``lp64d``).
        """
        if self._is_rv32(rv32):
            return "ilp32"
        if not self.is_feature_enabled("d"):
            return "lp64"
        return None

    def enable_features_by_randomization(self, rng=None) -> None:
        """
        Enable features based on their randomization percentages.

        Args:
            rng: Random number generator (optional). If not provided, uses random.random()

        Example:
            .. code-block:: python

                import random

                # Enable features based on randomization percentages
                fd.enable_features_by_randomization(random.Random(42))

                # Check which features were randomly enabled
                enabled = fd.list_enabled_features()
                print(f"Randomly enabled: {enabled}")
        """
        import random

        if rng is None:
            rng = random

        for feature_name, feature_config in self.features.items():
            if isinstance(feature_config, dict):
                randomize_percent = feature_config.get("randomize", 0)
                if randomize_percent > 0:
                    # Generate random number and enable if within percentage
                    if rng.random() * 100 < randomize_percent:
                        feature_config["enabled"] = True
                        log.info(f"Randomly enabled feature: {feature_name}")

    def _apply_test_feature_overrides(self, test_features: str) -> None:
        """
        Apply test header feature overrides to current features.

        Args:
            test_features: Test header features string (e.g., "ext_v.enable ext_fp.disable")

        Example:
            .. code-block:: python

                # Apply test header overrides
                fd._apply_test_feature_overrides("ext_v.enable ext_f.disable")

                # Vector will be enabled, FP will be disabled
                assert fd.is_feature_enabled("v")
                assert not fd.is_feature_enabled("f")
        """
        if not test_features:
            return

        feature_tokens = test_features.strip().split()
        for token in feature_tokens:
            if "." in token:
                feature_name, action = token.split(".", 1)
                # Remove common prefixes to get the core feature name
                if feature_name.startswith("ext_"):
                    feature_name = feature_name[4:]  # Remove "ext_" prefix

                # Initialize feature if not exists
                if feature_name not in self.features:
                    self.features[feature_name] = {"supported": True, "enabled": False, "randomize": 0}

                # Apply the action
                if action == "enable":
                    self.features[feature_name]["enabled"] = True
                    self.features[feature_name]["supported"] = True
                elif action == "disable":
                    self.features[feature_name]["enabled"] = False
            elif token == "wysiwyg":
                # Handle wysiwyg as a special boolean feature
                self.features["wysiwyg"] = True

    @staticmethod
    def _load_features_from_isa(isa_str: Union[str, List[str]]) -> Dict[str, Any]:
        """
        Load features from ISA string in config.json.

        Args:
            isa_str: ISA string or list of extensions

        Returns:
            Dictionary of features initialized from ISA

        Example:
            .. code-block:: python

                # From ISA string
                features = FeatureDiscovery._load_features_from_isa("rv64imafdcv")

                # From list
                features = FeatureDiscovery._load_features_from_isa(["rv64", "i", "m", "a", "f", "d", "c", "v"])
        """
        features = {}

        # Handle both string and list inputs
        if isinstance(isa_str, list):
            extensions = isa_str
        else:
            extensions = isa_str.split("_")

        # Parse base ISA
        if "rv64" in extensions:
            features["rv64"] = {"supported": True, "enabled": True, "randomize": 100}
        elif "rv32" in extensions:
            features["rv32"] = {"supported": True, "enabled": True, "randomize": 100}

        # Parse base extensions
        base_extensions = ["i", "m", "a", "f", "d", "c", "v"]
        for ext in base_extensions:
            if ext in extensions:
                features[ext] = {"supported": True, "enabled": True, "randomize": 100}

        # Parse additional extensions
        for ext in extensions:
            if ext.startswith("z"):
                features[ext] = {"supported": True, "enabled": True, "randomize": 0}

        return features

    def is_enabled(self, feature_name: str) -> bool:
        """
        Backward compatibility: alias for is_feature_enabled

        Example:
            .. code-block:: python

                # Legacy API
                if fd.is_enabled("v"):
                    print("Vector extension is enabled")
        """
        return self.is_feature_enabled(feature_name)

    def is_supported(self, feature_name: str) -> bool:
        """
        Backward compatibility: alias for is_feature_supported

        Example:
            .. code-block:: python

                # Legacy API
                if fd.is_supported("v"):
                    print("Vector extension is supported")
        """
        return self.is_feature_supported(feature_name)


# Convenience functions for backward compatibility and simple use cases
def load_config_features(config_path: Union[str, Path]) -> Dict[str, Any]:
    """
    Load features from config.json file.

    Args:
        config_path: Path to config.json file

    Returns:
        Dictionary of features from config.json

    Example:
        .. code-block:: python

            features = load_config_features("config.json")
            print(f"Loaded features: {features}")
    """
    return FeatureDiscovery.from_config(config_path).features


def get_enabled_features(config_path: Union[str, Path]) -> List[str]:
    """
    Get list of enabled features from config.json.

    Args:
        config_path: Path to config.json file

    Returns:
        List of enabled feature names

    Example:
        .. code-block:: python

            enabled = get_enabled_features("config.json")
            print(f"Enabled features: {enabled}")
    """
    return FeatureDiscovery.from_config(config_path).list_enabled_features()


def get_supported_features(config_path: Union[str, Path]) -> List[str]:
    """
    Get list of supported features from config.json.

    Args:
        config_path: Path to config.json file

    Returns:
        List of supported feature names

    Example:
        .. code-block:: python

            supported = get_supported_features("config.json")
            print(f"Supported features: {supported}")
    """
    return FeatureDiscovery.from_config(config_path).list_supported_features()


def generate_compiler_march_from_config(config_path: Union[str, Path]) -> str:
    """
    Generate a compiler march string from config.json features.

    Args:
        config_path: Path to config.json file

    Returns:
        String suitable for use with gcc's -march parameter

    Example:
        .. code-block:: python

            march = generate_compiler_march_from_config("config.json")
            print(f"Compiler march: {march}")
    """
    return FeatureDiscovery.from_config(config_path).get_compiler_march_string()
