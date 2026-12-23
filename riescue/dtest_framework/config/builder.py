# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations
import logging
import argparse
from pathlib import Path
from argparse import Namespace
from dataclasses import dataclass, field, replace
from typing import Optional

import riescue.lib.enums as RV
from riescue.lib.rand import RandNum
from riescue.dtest_framework.parser import ParsedTestHeader
from .candidate import Candidate
from .adapaters import TestConfigAdapter, CpuConfigAdapter, CliAdapter
from .cpu_config import CpuConfig
from riescue.riemap.memory import Memory
from .featmanager import FeatMgr
from .conf import Conf
from riescue.dtest_framework.lib.pma.resolve import resolve_entries
import riescue.dtest_framework.config.cmdline as cmdline
from riescue.lib.feature_discovery import FeatureDiscovery

log = logging.getLogger(__name__)


@dataclass
class FeatMgrBuilder:
    """
    Constructs :class:`FeatMgr` from multiple sources.

    This leads to a lot of repeated code, but it's the only way to get the type checking and traceability of the builder pattern to work

    To add new fields:

        1. add them to the ``FeatMgr`` class
        2. Add Candidate fields to the ``FeatMgrBuilder`` class.
        3. Add a line to the :func:`FeatMgr.build` method that calls ``.choose()`` on the Candidate field.

    .. note::

        Only add fields here that are set by the builder or have a set of possible values.
        Values that are hardcoded should only be added to the ``FeatMgr`` class.

    Usage:

    .. code-block:: python

        from riescue import FeatMgrBuilder
        from riescue.lib.rand import RandNum

        rng = RandNum(seed=42)
        builder = FeatMgrBuilder()
        builder.with_test_header(header)
        builder.with_cpu_json(path)
        builder.with_args(args)
        featmgr = builder.build(rng=rng)

    """

    featmgr: FeatMgr = field(default_factory=FeatMgr)
    conf: list[Conf] = field(default_factory=list)  #: ``Conf`` class applied to FeatMgrBuilder right before building the ``FeatMgr``
    conf_paths: list[Path] = field(default_factory=list)  #: ``--conf`` files, loaded in ``build()`` so ``setup()`` gets the rng
    features: list[str] = field(default_factory=list)
    cpu_json: Optional[Path] = None  #: cpu config applied with :meth:`with_cpu_json`, if any
    medeleg: Optional[int] = None
    mideleg: Optional[int] = None
    hedeleg: Optional[int] = None
    _mideleg_bit_overrides: list = field(default_factory=list)  #: per-vector bit overrides from ;#vector_delegation

    # randomized fields
    # Test options
    priv_mode: Candidate[RV.RiscvPrivileges] = field(default_factory=lambda: Candidate.from_enum(RV.RiscvPrivileges))
    paging_mode: Candidate[RV.RiscvPagingModes] = field(
        default_factory=lambda: Candidate(
            RV.RiscvPagingModes.DISABLE,
            RV.RiscvPagingModes.SV32,
            RV.RiscvPagingModes.SV39,
            RV.RiscvPagingModes.SV48,
            RV.RiscvPagingModes.SV57,
        )
    )
    paging_g_mode: Candidate[RV.RiscvPagingModes] = field(default_factory=lambda: Candidate(RV.RiscvPagingModes.DISABLE))
    env: Candidate[RV.RiscvTestEnv] = field(default_factory=lambda: Candidate(RV.RiscvTestEnv.TEST_ENV_BARE_METAL))
    arch: Candidate[RV.RiscvBaseArch] = field(default_factory=lambda: Candidate(RV.RiscvBaseArch.ARCH_RV64I))
    secure_mode: Candidate[RV.RiscvSecureModes] = field(default_factory=lambda: Candidate(RV.RiscvSecureModes.NON_SECURE))
    swid_init: Candidate[RV.RiscvSwid] = field(default_factory=lambda: Candidate(RV.RiscvSwid.SWID0, RV.RiscvSwid.SWID1))

    # MP mode
    mp: Candidate[RV.RiscvMPEnablement] = field(default_factory=lambda: Candidate(RV.RiscvMPEnablement.MP_OFF))
    mp_mode: Candidate[RV.RiscvMPMode] = field(default_factory=lambda: Candidate(RV.RiscvMPMode.MP_PARALLEL))

    @staticmethod
    def add_arguments(parser: argparse.ArgumentParser):
        parser.add_argument(
            "--conf",
            action="append",
            type=Path,
            default=[],
            help="Path to conf.py file(s) for additional config and hooks. Accepts a comma-separated list (--conf a.py,b.py) and may also be repeated; conf files are applied in the order listed.",
        )
        cmdline.add_arguments(parser)

    def with_test_header(self, header: ParsedTestHeader) -> FeatMgrBuilder:
        """
        Update builder with test header contents

        :param header: The test header to update the builder with

        .. seealso:: :doc:`/reference/riescue_test_file/test_headers_reference` for the support Test Header format.

        """

        return TestConfigAdapter().apply(self, header)

    def with_cpu_json(self, path: Path) -> FeatMgrBuilder:
        """
        Update builder with cpu config contents

        :param path: The path to the cpu config file

        .. seealso:: :doc:`/reference/config/configuration_schema` for the required JSON format.

        """
        self.cpu_json = path
        return CpuConfigAdapter().apply(self, path)

    def with_args(self, args: Namespace) -> FeatMgrBuilder:
        """
        Update builder with command line arguments.
        ``--conf`` paths are loaded in :py:meth:`build` and take precedence over conf passed in to builder.

        :param args: The command line arguments to update the builder with

        .. seealso:: :doc:`/reference/config/cli` for the command line interface.

        """
        if args.conf:
            self.conf_paths = Conf.split_conf_paths(args.conf)
        return CliAdapter().apply(self, args)

    def with_vector_delegations(self, delegations) -> FeatMgrBuilder:
        """
        Register per-vector mideleg bit overrides from ;#vector_delegation directives.

        Each entry is a ``ParsedVectorDelegation`` with ``vector_num`` and
        ``delegate_to_supervisor`` fields.  The overrides are applied after the
        base mideleg value is chosen in :meth:`build`, so they take precedence
        over both the randomized default and any ``--mideleg`` CLI argument.
        """
        self._mideleg_bit_overrides = list(delegations)
        return self

    def build(self, rng: RandNum) -> FeatMgr:
        """
        Where randomization happens. Verbose, but allows for easier debugging

        :param rng: The ``RandNum`` generator should be using randomization.

        :returns: A ``FeatMgr`` object with the randomization applied
        """

        if self.conf_paths:
            self.conf = [Conf.load_conf_from_path(path, rng) for path in self.conf_paths]
        featmgr = self.featmgr.duplicate()
        featmgr.extension_controls = self._merge_extension_controls()

        for conf in self.conf:
            conf.pre_build(self)
            conf.add_hooks(featmgr)

        if featmgr.wysiwyg:
            self.priv_mode = Candidate(RV.RiscvPrivileges.MACHINE)  # Always run in Machine mode for wysiwyg mode

        # validate priv_mode, only use priv_modes supported by platform
        priv_mode_candiadtes: list[RV.RiscvPrivileges] = []
        for priv_mode in self.priv_mode:
            if priv_mode in featmgr.supported_priv_modes:
                priv_mode_candiadtes.append(priv_mode)
        if len(priv_mode_candiadtes) == 0:
            platform_supported_modes = ", ".join(str(priv_mode) for priv_mode in featmgr.supported_priv_modes)
            config_chosen_modes = ", ".join(str(priv_mode) for priv_mode in self.priv_mode)
            raise ValueError(f"No privilege mode supported by the platform (platform supports {platform_supported_modes} but user requested {config_chosen_modes})")
        self.priv_mode = Candidate(*priv_mode_candiadtes)

        # Handle pbmt randomization using feature system
        feature_discovery = featmgr.cpu_config.features
        if feature_discovery.is_feature_enabled("svpbmt"):
            for rate in (feature_discovery.get_feature_randomize("svpbmt"), featmgr.pbmt_ncio_randomization):
                if rate > 0 and rng.with_probability_of(rate):
                    featmgr.pbmt_ncio = True
        if feature_discovery.is_feature_supported("svadu") and feature_discovery.get_feature_randomize("svadu") > 0:
            if rng.with_probability_of(feature_discovery.get_feature_randomize("svadu")):
                featmgr.svadu = True

        # Randomization
        featmgr.priv_mode = self.priv_mode.choose(rng)

        # Machine mode cannot be virtualized — constrain env candidates before choosing
        valid_envs = self.env
        if featmgr.priv_mode == RV.RiscvPrivileges.MACHINE:
            filtered = [e for e in self.env if e != RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED]
            if filtered:
                valid_envs = Candidate(*filtered)

        featmgr.arch = self.arch.choose(rng)
        featmgr.paging_mode = self._paging_for_arch(self.paging_mode, featmgr.arch).choose(rng)
        featmgr.paging_g_mode = self._paging_for_arch(self.paging_g_mode, featmgr.arch).choose(rng)
        featmgr.env = valid_envs.choose(rng)
        featmgr.secure_mode = self.secure_mode.choose(rng)
        # SWID is drawn only in secure mode (non-secure seeds are unchanged), and only when there is a
        # choice to make: a forced --swid_init 0|1 consumes no RNG bits.
        if not featmgr.secure_mode:
            featmgr.swid_init = RV.RiscvSwid.SWID0  # loader never writes matp; SWID stays at reset 0
        elif len(self.swid_init) > 1:
            featmgr.swid_init = self.swid_init.choose(rng)
        else:
            featmgr.swid_init = next(iter(self.swid_init))
        if featmgr.xlen == RV.Xlen.XLEN32:
            # Each relies on 64-bit layouts: big-endian tohost/pointer slots, PA bit 55, 64-bit pmacfg
            if featmgr.big_endian:
                raise ValueError("Big-endian is not supported on RV32")
            if featmgr.secure_mode == RV.RiscvSecureModes.SECURE:
                raise ValueError("Secure mode is not supported on RV32")
            if featmgr.needs_pma:
                raise ValueError("PMA setup is not supported on RV32")
        featmgr.mp = self.mp.choose(rng)
        featmgr.mp_mode = self.mp_mode.choose(rng)

        if self.medeleg is None:
            random_medeleg = rng.random_nbit(64)
            # Constraints: clear bits 8-11 (no ecall delegation for U/VS/HS/M)
            featmgr.medeleg = random_medeleg & ~(0xF << 8)
        else:
            featmgr.medeleg = self.medeleg

        if self.hedeleg is None:
            random_hedeleg = rng.random_nbit(64)
            # Constraint: clear bits 8-11 (no ecall delegation)
            featmgr.hedeleg = random_hedeleg & ~(0xF << 8)
        else:
            featmgr.hedeleg = self.hedeleg

        # Randomize interrupt delegation bits: SEI, STI, SSI, MEI, MTI, MSI
        # Only these bits can be set, all others are 0
        if self.mideleg is None:
            interrupt_bits = (1 << 9) | (1 << 5) | (1 << 1) | (1 << 11) | (1 << 7) | (1 << 3)
            featmgr.mideleg = rng.random_nbit(64) & interrupt_bits
        else:
            featmgr.mideleg = self.mideleg
        # Apply per-vector overrides from ;#vector_delegation directives (take precedence over base)
        for d in self._mideleg_bit_overrides:
            if d.delegate_to_supervisor:
                featmgr.mideleg |= 1 << d.vector_num
            else:
                featmgr.mideleg &= ~(1 << d.vector_num)

        if featmgr.secure_mode:
            featmgr.setup_pmp = True
        if featmgr.num_pmp_entries == 0:
            if featmgr.secure_mode:
                raise ValueError("secure mode needs PMP but num_pmp_entries is 0")
            featmgr.setup_pmp = False

        # ;#test.user_programmable_pmacfg is what the test needs, cpu_config/CLI is what the platform offers.
        # A test hand-programs a fixed set of entries and cannot scale down, so the requirement wins when higher.
        if featmgr.user_programmable_pmacfg_required > featmgr.user_programmable_pmacfg:
            if featmgr.user_programmable_pmacfg:
                log.info(f"Test requires {featmgr.user_programmable_pmacfg_required} user-programmable pmacfg entries; " f"raising configured value {featmgr.user_programmable_pmacfg}")
            featmgr.user_programmable_pmacfg = featmgr.user_programmable_pmacfg_required

        # Disable paging mode if in machine mode and not explicitly set
        if featmgr.priv_mode == RV.RiscvPrivileges.MACHINE and not featmgr.enable_machine_paging:
            featmgr.paging_mode = RV.RiscvPagingModes.DISABLE

        # G-stage (guest) paging only means anything under a hypervisor guest
        # (env == TEST_ENV_VIRTUALIZED). paging_g_mode is chosen independently
        # of env above, so a non-virtualized env can otherwise end up with a
        # non-DISABLE paging_g_mode and crash later looking for a map_hyp that
        # was never set up.
        if featmgr.env != RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            featmgr.paging_g_mode = RV.RiscvPagingModes.DISABLE

        if featmgr.linux_mode:
            featmgr.priv_mode = RV.RiscvPrivileges.MACHINE
            featmgr.paging_mode = RV.RiscvPagingModes.DISABLE

        # exception delegation
        if featmgr.env == RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED:
            # if test env virtualized, should not be running machine mode tests
            if featmgr.priv_mode == RV.RiscvPrivileges.MACHINE:
                featmgr.priv_mode = RV.RiscvPrivileges.SUPER

        for conf in self.conf:
            conf.post_build(featmgr)
        featmgr.pma_entries, featmgr.pma_entries_from_conf = resolve_entries(self.conf, featmgr, rng)

        return featmgr

    @staticmethod
    def _paging_for_arch(modes: Candidate[RV.RiscvPagingModes], arch: RV.RiscvBaseArch) -> Candidate[RV.RiscvPagingModes]:
        "Drop requested paging modes the arch does not support; fail if none remain"
        xlen = RV.Xlen.XLEN32 if arch == RV.RiscvBaseArch.ARCH_RV32I else RV.Xlen.XLEN64
        supported = [m for m in modes if RV.RiscvPagingModes.supported_for_xlen(m, xlen)]
        if len(modes) and not supported:
            raise ValueError(f"None of the requested paging modes {[m.name for m in modes]} are supported on {arch.value}")
        return Candidate(*supported)

    def _merge_extension_controls(self) -> dict[str, dict[str, str]]:
        """Union ``get_extension_enablement()`` from every ``--conf`` file.

        Conflicting snippets for the same canonical extension name raise ``ValueError``.
        """
        controls: dict[str, dict[str, str]] = {}
        for conf in self.conf:
            additions = Conf.normalize_extension_enablement(conf.get_extension_enablement())
            for extension, snippets in additions.items():
                existing = controls.get(extension)
                if existing is not None and existing != snippets:
                    raise ValueError(f"conflicting extension enablement for {extension!r} across --conf files")
                controls[extension] = snippets
        return controls

    def duplicate(self) -> "FeatMgrBuilder":
        """
        Used to duplicate a FeatMgrBuilder for each test case.
        """
        new_builder = replace(self)
        new_builder.featmgr = self.featmgr.duplicate()
        return new_builder

    def with_priv_mode(self, priv_mode: RV.RiscvPrivileges) -> FeatMgrBuilder:
        """
        Shortcut for setting privilege mode candidate to a single item
        """
        self.priv_mode = Candidate(priv_mode)
        return self

    def with_paging_mode(self, paging_mode: RV.RiscvPagingModes) -> FeatMgrBuilder:
        """
        Shortcut for setting paging mode candidate to a single item
        """

        self.paging_mode = Candidate(paging_mode)
        return self
