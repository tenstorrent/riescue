# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import unittest
import argparse
import logging
import tempfile
import json
from unittest.mock import patch
from pathlib import Path

from riescue.lib.rand import RandNum
from riescue.lib.enums import RiscvPrivileges, RiscvPagingModes, RiscvTestEnv, RiscvBaseArch, RiscvSecureModes
from riescue.lib.feature_discovery import FeatureDiscovery
from riescue.dtest_framework.config import FeatMgrBuilder, FeatMgr
from riescue.dtest_framework.config.candidate import Candidate
from riescue.dtest_framework.parser import ParsedTestHeader
from riescue.dtest_framework.config.conf import Conf
from riescue.dtest_framework.lib.pma import tt_pmacfg
from riescue.dtest_framework.lib.pma.attrs import AmoClass, PmaKind, from_label
from riescue.dtest_framework.lib.pma.confs import tt_legacy, tt
from riescue.dtest_framework.lib.pma.entries import SlotState
import riescue.lib.enums as RV

from tests.dtest_framework.config.data.example_conf import CandidateConf, PrivConfig
from tests.dtest_framework.config.data.extension_enablement_conf import DISABLE_SNIPPET, ENABLE_SNIPPET, ZacasEnablementConf


# Privilege-mode features the cli_adapter consults when no --supported_priv_modes flag is supplied.
# Listed explicitly here (rather than loaded from a JSON cpu_config) so the test platform's
# advertised priv modes are visible in-source and decoupled from any external fixture.
_DEFAULT_SUPPORTED_PRIV_FEATURES = {
    "m": {"supported": True, "enabled": True},
    "s": {"supported": True, "enabled": True},
    "u": {"supported": True, "enabled": True},
}


class FeatMgrBuilderBase(unittest.TestCase):
    "Standalone class so tests aren't repeated"

    def setUp(self):
        self.rng = RandNum(seed=42)  # Fixed seed for reproducibility
        self.builder = FeatMgrBuilder()
        # No cpu_config.json is loaded in these tests, so seed FeatureDiscovery directly so that
        # CliAdapter's "no --supported_priv_modes" branch sees M/S/U as enabled. Without this,
        # featmgr.feature.is_enabled("m"/"s"/"u") all return False on the empty default, leaving
        # supported_priv_modes={} and causing build() to raise.
        self.builder.featmgr.feature = FeatureDiscovery(dict(_DEFAULT_SUPPORTED_PRIV_FEATURES))

    def parse_args(self, args: list[str]) -> argparse.Namespace:
        parser = argparse.ArgumentParser()
        self.builder.add_arguments(parser)
        return parser.parse_args(args)


class TestFeatMgrBuilder(FeatMgrBuilderBase):

    def test_default_construction(self):
        """
        Test builder creates FeatMgr with default values
        Don't use randomization here, since any changes to config will change the values

        Machine + paging selection should also pick DISABLED paging mode since --enable_machine_paging is not set
        """
        # making it so RNG only picks one choice for each field
        self.builder.priv_mode = Candidate(RiscvPrivileges.MACHINE)
        self.builder.paging_mode = Candidate(RiscvPagingModes.SV39)
        self.builder.env = Candidate(RiscvTestEnv.TEST_ENV_BARE_METAL)
        featmgr = self.builder.build(rng=self.rng)

        self.assertIsInstance(featmgr, FeatMgr)
        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.MACHINE)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.DISABLE)
        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_BARE_METAL)

    def test_with_args(self):
        """Test builder applies command line arguments correctly"""
        args = self.parse_args(
            [
                "--counter_event_path",
                "events.txt",
                "--test_priv_mode",
                "SUPER",
                "--test_paging_mode",
                "SV39",
                "--test_env",
                "virtualized",
            ]
        )
        featmgr = self.builder.with_args(args).build(rng=self.rng)

        self.assertEqual(featmgr.counter_event_path, Path("events.txt"))
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.SV39)
        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED)

    def test_with_test_header(self):
        """Test builder applies test header configuration correctly"""
        header = ParsedTestHeader(
            cpus="4",
            arch="rv64i",
            priv="user",
            secure_mode="on",
            env="bare_metal",
            features="wysiwyg.enable rv64.enable",
        )
        self.builder.with_test_header(header)
        self.assertEqual(self.builder.featmgr.num_cpus, 4)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(self.builder.featmgr.num_cpus, 4)
        self.assertEqual(featmgr.arch, RiscvBaseArch.ARCH_RV64I)
        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.USER)
        self.assertEqual(featmgr.secure_mode, RiscvSecureModes.SECURE)
        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_BARE_METAL)

    def test_priority_override(self):
        """Test that configuration sources override each other in correct priority"""
        header = ParsedTestHeader(priv="user", paging="sv39", env="bare_metal")
        args = self.parse_args(["--test_priv_mode", "SUPER", "--test_paging_mode", "sv48", "--test_env", "virtualized"])
        featmgr = self.builder.with_test_header(header).with_args(args).build(rng=self.rng)
        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.SUPER)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.SV48)
        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED)

    def test_machine_mode_paging_constraints(self):
        """Test that machine mode enforces correct paging constraints"""
        args = self.parse_args(["--test_priv_mode", "machine", "--test_paging_mode", "sv39", "--test_paging_g_mode", "sv48"])

        featmgr = self.builder.with_args(args).build(rng=self.rng)

        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.MACHINE)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.DISABLE, "machine mode should force paging to disable")
        self.assertEqual(featmgr.paging_g_mode, RiscvPagingModes.DISABLE, "machine mode can't be virtualized, so guest-stage paging should force to disable")

    def test_secure_mode_pmp_setup(self):
        """Test that secure mode properly configures PMP setup"""
        args = self.parse_args(["--test_secure_mode", "on"])

        featmgr = self.builder.with_args(args).build(rng=self.rng)

        self.assertEqual(featmgr.secure_mode, RiscvSecureModes.SECURE)
        self.assertTrue(featmgr.setup_pmp)

    def test_swid_init_defaults_to_random(self):
        seen = set()
        for seed in range(20):
            self.setUp()  # fresh builder: Candidate.choose() caches its pick and duplicate() shares it
            args = self.parse_args(["--test_secure_mode", "on"])
            seen.add(self.builder.with_args(args).build(rng=RandNum(seed=seed)).swid_init)
        self.assertEqual(seen, {RV.RiscvSwid.SWID0, RV.RiscvSwid.SWID1})

    def test_swid_init_forced(self):
        for value, expected in (("0", RV.RiscvSwid.SWID0), ("1", RV.RiscvSwid.SWID1)):
            with self.subTest(value=value):
                args = self.parse_args(["--test_secure_mode", "on", "--swid_init", value])
                featmgr = self.builder.duplicate().with_args(args).build(rng=RandNum(seed=0))
                self.assertEqual(featmgr.swid_init, expected)

    def test_swid_init_random_hits_both_values(self):
        seen = set()
        for seed in range(20):
            args = self.parse_args(["--test_secure_mode", "on", "--swid_init", "random"])
            seen.add(self.builder.duplicate().with_args(args).build(rng=RandNum(seed=seed)).swid_init)
        self.assertEqual(seen, {RV.RiscvSwid.SWID0, RV.RiscvSwid.SWID1})

    def test_swid_init_random_ignored_without_secure_mode(self):
        args = self.parse_args(["--test_secure_mode", "off", "--swid_init", "random"])
        featmgr = self.builder.with_args(args).build(rng=self.rng)
        self.assertEqual(featmgr.swid_init, RV.RiscvSwid.SWID0, "non-secure: loader never writes matp, so SWID stays at reset 0")
        self.assertEqual(featmgr.get_summary()["SWID_INIT"], 0)

    def test_swid_init_forced_and_non_secure_do_not_draw(self):
        "A forced --swid_init 0 or 1 draws no RNG bits for SWID"
        draws = []
        for argv in (["--test_secure_mode", "on", "--swid_init", "1"], ["--test_secure_mode", "on", "--swid_init", "0"]):
            self.setUp()  # fresh builder: a prior build() mutates shared builder state
            rng = RandNum(seed=7)
            self.builder.with_args(self.parse_args(argv)).build(rng=rng)
            draws.append(rng.random_nbit(64))
        self.assertEqual(draws[0], draws[1])

    def test_tohost_argument(self):
        """Test that secure mode properly configures PMP setup"""
        args = self.parse_args(["--tohost", "0xBEEF"])

        featmgr = self.builder.with_args(args).build(rng=self.rng)

        self.assertEqual(featmgr.io_htif_addr, 0xBEEF)

    def test_paging_mode_supervisor(self):
        """Test that paging mode gets set correctly with supervisor mode"""
        header = ParsedTestHeader(
            priv="super",
            paging="sv39",
        )

        featmgr = self.builder.with_test_header(header).build(rng=self.rng)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.SV39)

    def test_rv32_sv32_paging(self):
        header = ParsedTestHeader(priv="super", arch="rv32", paging="sv32")
        featmgr = self.builder.with_test_header(header).build(rng=self.rng)
        self.assertEqual(featmgr.xlen, RV.Xlen.XLEN32)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.SV32)

    def test_rv32_any_paging_excludes_rv64_modes(self):
        header = ParsedTestHeader(priv="super", arch="rv32", paging="any")
        for seed in range(10):
            featmgr = self.builder.duplicate().with_test_header(header).build(rng=RandNum(seed=seed))
            self.assertIn(featmgr.paging_mode, (RiscvPagingModes.DISABLE, RiscvPagingModes.SV32))

    def test_rv32_unsupported_paging_mode_fails(self):
        header = ParsedTestHeader(priv="super", arch="rv32", paging="sv39")
        with self.assertRaises(ValueError):
            self.builder.with_test_header(header).build(rng=self.rng)

    def test_rv32_rejects_64bit_only_features(self):
        header = ParsedTestHeader(priv="super", arch="rv32", paging="sv32")
        for flag in ("big_endian", "needs_pma"):
            builder = self.builder.duplicate().with_test_header(header)
            setattr(builder.featmgr, flag, True)
            with self.assertRaises(ValueError, msg=flag):
                builder.build(rng=self.rng)
        builder = self.builder.duplicate().with_test_header(header)
        builder.secure_mode = Candidate(RiscvSecureModes.SECURE)
        with self.assertRaises(ValueError):
            builder.build(rng=self.rng)

    def test_rv64_sv32_paging_mode_fails(self):
        header = ParsedTestHeader(priv="super", arch="rv64", paging="sv32")
        with self.assertRaises(ValueError):
            self.builder.with_test_header(header).build(rng=self.rng)

    def test_mp_mode_off(self):
        header = ParsedTestHeader(
            priv="machine super user any",
            cpus="1",
            env="virtualized bare_metal",
            paging="sv39 sv48 sv57 disable any",
            features="not_hooked_up_yet ext_v.enable ext_fp.disable",
        )

        args = self.parse_args([])
        self.builder = self.builder.with_test_header(header).with_args(args)

        self.assertEqual(self.builder.mp, [RV.RiscvMPEnablement.MP_OFF], "Tests should default to MP_OFF")

    def test_mp_mode_default(self):
        header = ParsedTestHeader(
            priv="machine super user any",
            cpus="1",
            env="virtualized bare_metal",
            paging="sv39 sv48 sv57 disable any",
            features="not_hooked_up_yet ext_v.enable ext_fp.disable",
        )

        args = self.parse_args([])
        feat_mgr = self.builder.with_test_header(header).with_args(args).build(rng=self.rng)
        self.assertEqual(feat_mgr.mp, RV.RiscvMPEnablement.MP_OFF, "Tests should default to MP_OFF")
        self.assertEqual(feat_mgr.mp_mode, RV.RiscvMPMode.MP_PARALLEL, "Tests should default to MP_PARALLEL")

    def test_mp_header_on(self):
        """
        Not sure what the expected behavior is here. ;#test.mp  doesn't seem useful if we are going to fall back to cpus > 2?

        Assuming that the intended behavior is that mp mode set to on in the test header means that test should ALWAYS run with MP_ON, regardless of num cpus or other non-mp fields
        """
        header = ParsedTestHeader(
            mp="on",
        )
        feat_mgr = self.builder.with_test_header(header).build(rng=self.rng)
        self.assertEqual(feat_mgr.mp, RV.RiscvMPEnablement.MP_ON, "Tests should default to MP_ON when mp is set to on ")

    def test_mp_header_on_conflicting_args(self):
        """
        Currently legal behavior
        -> Does it make sense to allow for MP_ON when num_cpus is 1 AND mp is set to MP_ON in the header?
        """
        header = ParsedTestHeader(
            mp="on",
            cpus="1",
        )
        args = self.parse_args(["--mp", "off"])
        feat_mgr = self.builder.with_test_header(header).with_args(args).build(rng=self.rng)
        self.assertEqual(feat_mgr.mp, RV.RiscvMPEnablement.MP_OFF, "Tests should default to MP_OFF when mp is set to off on the command line")

    def test_force_alignment_arg(self):
        """
        Test that force alignment is set correctly
        """
        header = ParsedTestHeader(
            priv="machine super user any",
            cpus="1",
            env="virtualized bare_metal",
            paging="sv39 sv48 sv57 disable any",
            features="not_hooked_up_yet ext_v.enable ext_fp.disable",
        )

        parser = argparse.ArgumentParser()
        self.builder.add_arguments(parser)
        args = parser.parse_args(["--force_alignment"])
        self.builder = self.builder.with_test_header(header).with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertTrue(featmgr.force_alignment)
        self.assertFalse(featmgr.mp_mode_on())

    def test_paging_mode_machine(self):
        """Test that paging mode gets set correctly with supervisor mode"""
        header = ParsedTestHeader(
            priv="machine",
            paging="sv39",
        )

        featmgr = self.builder.with_test_header(header).build(rng=self.rng)
        self.assertEqual(featmgr.paging_mode, RiscvPagingModes.DISABLE)

    def test_tohost_auto_arg(self):
        """the args "--tohost auto" should resut in a io_htif_addr of None"""
        logging.disable(logging.WARNING)
        args = self.parse_args(["--tohost", "auto"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)
        self.assertIsNone(featmgr.io_htif_addr)

    def test_supervisor_virtualized_trap_delegation(self):
        """
        Tests targeting supervisor mode when randomly environment selects virtualized should default to delegating traps to supervisor mode, not machine mode.

        Also checking that --test_env=virtualized overrides the test header's bare_metal
        """
        header = ParsedTestHeader(
            priv="supervisor",
            env="any",
        )

        self.builder = self.builder.with_test_header(header)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED)
        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.SUPER)

    def test_eot_args(self):
        "Test that --eot_fail_value and --eot_pass_value work"
        args = self.parse_args(["--eot_fail_value", "0x1000", "--eot_pass_value", "0x2000"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.eot_fail_value, 0x1000)
        self.assertEqual(featmgr.eot_pass_value, 0x2000)

    def test_envcfg_args(self):
        "Check that --menvcfg, --henvcfg, and --senvcfg work"
        args = self.parse_args(["--menvcfg", "0x70", "--henvcfg", "0x70", "--senvcfg", "0x70", "--test_paging_mode", "disable", "--test_priv_mode", "user"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.menvcfg, 0x70)
        self.assertEqual(featmgr.henvcfg, 0x70)
        self.assertEqual(featmgr.senvcfg, 0x70)

    def test_repeat_times_arg(self):
        "Check that --repeat_times=1 is respected"
        args = self.parse_args(["--repeat_times=1"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.repeat_times, 1)

    def test_linux_mode(self):
        "Check that --linux_mode is respected"
        args = self.parse_args(["--linux_mode"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertTrue(featmgr.linux_mode)

    def _enable_svpbmt(self):
        # CpuConfig is frozen, so swap the whole thing rather than its features field.
        features = FeatureDiscovery({"svpbmt": {"supported": True, "enabled": True, "randomize": 0}})
        self.builder.featmgr.cpu_config = dataclasses.replace(self.builder.featmgr.cpu_config, features=features)

    def test_pbmt_ncio_randomization_enables_pbmt_ncio_when_svpbmt_is_enabled(self):
        """--pbmt_ncio_randomization 100 turns pbmt_ncio on -- but only on an Svpbmt target."""
        self._enable_svpbmt()
        featmgr = self.builder.with_args(self.parse_args(["--pbmt_ncio_randomization", "100"])).build(rng=self.rng)
        self.assertTrue(featmgr.pbmt_ncio)

    def test_pbmt_ncio_randomization_is_gated_on_svpbmt(self):
        """PBMT is an Svpbmt field: without the feature the knob must stay off.

        The loader keys menvcfg/henvcfg.PBMTE off svpbmt, so an ungated knob used to authorize
        its own PBMTE and emit PBMT on a target that does not implement it."""
        featmgr = self.builder.with_args(self.parse_args(["--pbmt_ncio_randomization", "100"])).build(rng=self.rng)
        self.assertFalse(featmgr.pbmt_ncio)

    def test_pbmt_ncio_randomization_zero_leaves_it_off(self):
        featmgr = self.builder.with_args(self.parse_args(["--pbmt_ncio_randomization", "0"])).build(rng=self.rng)
        self.assertFalse(featmgr.pbmt_ncio)

    def test_pbmt_ncio_off_by_default(self):
        self.assertFalse(self.builder.build(rng=self.rng).pbmt_ncio)

    def test_paging_g_mode_sv39(self):
        "Check that --test_paging_g_mode=sv39 is respected under a virtualized env"
        args = self.parse_args(["--test_paging_g_mode", "sv39", "--test_env", "virtualized"])
        self.builder = self.builder.with_args(args)

        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.paging_g_mode, RiscvPagingModes.SV39)
        self.assertIn(featmgr.paging_mode, [RV.RiscvPagingModes.DISABLE, RV.RiscvPagingModes.SV39])

    def test_deleg_excp_to_super(self):
        """Test deleg_excp_to argument"""
        args = self.parse_args(["--deleg_excp_to", "super"])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.medeleg, 0xFFFFFFFFFFFFF0FF)
        self.assertEqual(featmgr.mideleg, (1 << 9) | (1 << 5) | (1 << 1) | (1 << 11) | (1 << 7) | (1 << 3))
        self.assertEqual(featmgr.hedeleg, 0)

    def test_deleg_excp_to_machine(self):
        "Check that --delege_excep_to machine works"
        args = self.parse_args(["--deleg_excp_to", "machine"])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(featmgr.medeleg, 0)
        self.assertEqual(featmgr.mideleg, 0)
        self.assertEqual(featmgr.hedeleg, 0)

    def test_supported_priv_modes(self):
        "Check that supported_priv_modes get set correctly from the command line"

        # check default
        args = self.parse_args([])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(featmgr.supported_priv_modes, {RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER, RV.RiscvPrivileges.USER})

        # check M
        args = self.parse_args(["--supported_priv_modes", "M"])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(featmgr.supported_priv_modes, {RV.RiscvPrivileges.MACHINE})
        self.assertEqual(featmgr.priv_mode, RV.RiscvPrivileges.MACHINE, "Only supporting machine mode should set priv_mode to machine")

        # check S
        args = self.parse_args(["--supported_priv_modes", "MS"])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(featmgr.supported_priv_modes, {RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER})
        self.assertIn(featmgr.priv_mode, [RV.RiscvPrivileges.MACHINE, RV.RiscvPrivileges.SUPER], "Only supporting supervisor mode should set priv_mode to machine or supervisor")

    def test_supported_priv_modes_invalid_combo(self):
        """
        Picking conflicting priv modes and supported priv modes should raise an informative error
        """
        args = self.parse_args(["--supported_priv_modes", "MS", "--test_priv_mode", "user"])
        self.builder = self.builder.with_args(args)
        with self.assertRaises(ValueError):
            self.builder.build(rng=self.rng)


class TestFeatMgrBuilderVirtualization(FeatMgrBuilderBase):
    """
    Tests for FeatMgrBuilder that target virtualization.

    """

    def test_virtualized_header_any(self):
        """
        Tests targeting supervisor mode when randomly environment selects virtualized should default to delegating traps to supervisor mode, not machine mode.

        Also checking that --test_env=virtualized overrides the test header's bare_metal
        """
        header = ParsedTestHeader(
            priv="supervisor",
        )

        args = self.parse_args([])
        self.builder = self.builder.with_test_header(header).with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertNotEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED, "virtualized should only be picked when --test_env=virtualized is specified or --test_env_any is set")

    def test_virtualized_header_any_with_args(self):
        """
        Tests targeting supervisor mode when randomly environment selects virtualized should default to delegating traps to supervisor mode, not machine mode.

        Also checking that --test_env=virtualized overrides the test header's bare_metal
        """
        header = ParsedTestHeader(
            priv="supervisor",
            env="any",
        )

        args = self.parse_args(["--test_env", "virtualized"])
        self.builder = self.builder.with_test_header(header).with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED, "virtualized should be picked when --test_env=virtualized is specified")

    def test_virtualized_header_virtualized(self):
        """
        Tests targeting supervisor mode when randomly environment selects virtualized should default to delegating traps to supervisor mode, not machine mode.

        Also checking that --test_env=virtualized overrides the test header's bare_metal
        """
        header = ParsedTestHeader(
            priv="supervisor",
            env="virtualized",
        )

        args = self.parse_args([])
        self.builder = self.builder.with_test_header(header).with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED, "virtualized should only be picked when --test_env=virtualized is specified or --test_env_any is set")

    def test_virtualized_header_virtualized_with_args(self):
        """
        Tests targeting supervisor mode when randomly environment selects virtualized should default to delegating traps to supervisor mode, not machine mode.

        Also checking that --test_env=virtualized overrides the test header's bare_metal
        """
        header = ParsedTestHeader(
            priv="supervisor",
            env="virtualized",
            opts="nop?",  # not sure if this is used or not at this point
        )

        args = self.parse_args(["--test_env", "virtualized"])
        self.builder = self.builder.with_test_header(header).with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED, "virtualized should be picked when --test_env=virtualized is specified")

    def test_csr_init_args(self):
        """
        Test that --csr_init works
        """
        header = ParsedTestHeader(
            priv="super",
            env="virtualized",
            paging="sv39 sv48 sv57",
            paging_g="any",
        )

        args = self.parse_args(["--csr_init", "mstatus=0x8000000A00046800", "--test_priv", "super", "--test_env", "virtualized", "--deleg_excp_to", "machine"])
        self.builder = self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(featmgr.csr_init, ["mstatus=0x8000000A00046800"])
        self.assertEqual(featmgr.priv_mode, RiscvPrivileges.SUPER)
        self.assertEqual(featmgr.env, RiscvTestEnv.TEST_ENV_VIRTUALIZED)


class TestConfWithBuilder(FeatMgrBuilderBase):
    """
    Tests for Conf that target FeatMgrBuilder.
    """

    def test_conf_prebuild_library(self):
        """
        Test that Conf class passed as an instantiated class works correctly and that the pre_build method is called.
        This should take priority over the test header, and arguments
        """
        self.builder.conf = [CandidateConf()]
        self.builder.with_test_header(ParsedTestHeader(priv="super"))
        args = self.parse_args(["--test_priv_mode", "user"])
        self.builder.with_args(args)
        for _ in range(10):
            featmgr = self.builder.build(rng=self.rng)
            self.assertEqual(featmgr.priv_mode, RiscvPrivileges.MACHINE)

    def test_conf_postbuild_library(self):
        """
        Test that Conf class passed as an instantiated class works correctly and that the post_build method is called.
        This should take priority over the test header, and arguments
        """
        self.builder.conf = [PrivConfig()]
        self.builder.with_test_header(ParsedTestHeader(priv="machine"))
        args = self.parse_args(["--test_priv_mode", "user"])
        self.builder.with_args(args)
        for _ in range(10):
            featmgr = self.builder.build(rng=self.rng)
            self.assertEqual(featmgr.priv_mode, RiscvPrivileges.SUPER)

    def test_conf_init_stores_rng(self):
        """``Conf(rng)`` keeps the ``RandNum`` as ``self.rng``; the default is ``None``."""
        self.assertIs(Conf(self.rng).rng, self.rng)
        self.assertIsNone(Conf().rng)

    def test_conf_rng_set_before_pre_build(self):
        """A conf built with ``rng`` sees it as ``self.rng`` in ``pre_build``."""
        seen = []

        class RngConf(Conf):
            def pre_build(self, featmgr_builder: FeatMgrBuilder) -> None:
                seen.append(self.rng)

        self.builder.conf = [RngConf(self.rng)]
        self.builder.build(rng=self.rng)
        self.assertEqual(seen, [self.rng])

    def test_conf_comma_separated_paths(self):
        """
        --conf accepts a comma-separated list; the conf files are loaded in the order listed
        and their hooks are injected in that same order.
        """
        data = Path(__file__).parent / "data"
        arg = ",".join([str(data / "hook_conf_a.py"), str(data / "hook_conf_b.py")])
        args = self.parse_args(["--conf", arg])
        self.builder.with_args(args)
        featmgr = self.builder.build(rng=self.rng)

        self.assertEqual(len(self.builder.conf), 2)
        self.assertIsInstance(self.builder.conf[0], Conf)
        self.assertIsInstance(self.builder.conf[1], Conf)

        # First-listed conf registers its hook first -> emitted first.
        self.assertEqual(featmgr.call_hook(RV.HookPoint.PRE_LOADER), "HOOK_A\nHOOK_B")

    def test_conf_setup_receives_rng(self):
        """--conf files are loaded in build() and ``setup(rng)`` gets the build rng for ``__init__``."""
        path = Path(__file__).parent / "data" / "rng_conf.py"
        self.builder.with_args(self.parse_args(["--conf", str(path)]))
        self.assertEqual(self.builder.conf, [])  # deferred until build()
        self.builder.build(rng=self.rng)

        conf = self.builder.conf[0]
        self.assertIs(conf.init_rng, self.rng)  # type: ignore[attr-defined]
        self.assertIs(conf.rng, self.rng)

    def test_conf_setup_rng_reproducible_per_seed(self):
        """Same seed gives the same ``__init__`` draw; a different seed gives a different one."""
        path = Path(__file__).parent / "data" / "rng_conf.py"

        def draw(seed: int) -> int:
            self.setUp()
            self.builder.with_args(self.parse_args(["--conf", str(path)]))
            self.builder.build(rng=RandNum(seed=seed))
            return self.builder.conf[0].draw  # type: ignore[attr-defined]

        self.assertEqual(draw(7), draw(7))
        self.assertNotEqual(draw(7), draw(8))


class TestPmaEntries(FeatMgrBuilderBase):
    """The core's PMA entries: a ``--conf`` file's, else the built-in pmacfg ones."""

    CONFS = Path(tt_pmacfg.__file__).parent / "confs"

    def build(self, *args: str, conf: str = "") -> FeatMgr:
        argv = list(args) + (["--conf", str(self.CONFS / conf)] if conf else [])
        return self.builder.with_args(self.parse_args(argv)).build(rng=self.rng)

    def ncio_atomics(self, featmgr: FeatMgr) -> bool:
        entries = featmgr.pma_entries
        assert entries is not None
        legal = [from_label(label, entries.space) for label in entries.legal_labels()]
        return any(a.amo is not AmoClass.NONE for a in legal if not (a.kind is PmaKind.MAIN and a.cacheable))

    def custom_attrs(self, featmgr: FeatMgr) -> list[str]:
        assert featmgr.pma_entries is not None
        return [f.name for f in featmgr.pma_entries.attr_fields]

    def test_default_is_the_current_pmacfg_core(self):
        featmgr = self.build()
        self.assertEqual(self.custom_attrs(featmgr), ["combining"])
        self.assertFalse(self.ncio_atomics(featmgr))

    def test_current_conf_matches_the_default(self):
        featmgr = self.build(conf="tt.py")
        self.assertEqual(self.custom_attrs(featmgr), ["combining"])
        self.assertFalse(self.ncio_atomics(featmgr))

    def test_legacy_conf_has_routing(self):
        featmgr = self.build(conf="tt_legacy.py")
        self.assertEqual(self.custom_attrs(featmgr), ["combining", "routing"])
        self.assertFalse(self.ncio_atomics(featmgr))

    def test_ncio_atomics_conf(self):
        featmgr = self.build(conf="tt_ncio_atomics.py")
        self.assertEqual(self.custom_attrs(featmgr), ["combining"])
        self.assertTrue(self.ncio_atomics(featmgr))

    def test_entries_are_sized_from_the_pma_settings(self):
        featmgr = self.build("--num_pmas", "16", "--shift_pma_on_load", "2")
        entries = featmgr.pma_entries
        assert entries is not None
        self.assertEqual(entries.count, 16)
        self.assertEqual(entries.indices(SlotState.RW), list(range(12)))
        self.assertEqual(entries.indices(SlotState.OPAQUE), [12, 13])

    def test_two_confs_supplying_entries_is_an_error(self):
        self.builder.conf = [tt.setup(self.rng), tt_legacy.setup(self.rng)]
        with self.assertRaisesRegex(ValueError, "get_pma_entries"):
            self.builder.build(rng=self.rng)


class TestFeatMgrBuilderFeatureDiscovery(FeatMgrBuilderBase):
    """
    Tests for FeatMgrBuilder that target feature and feature discovery.

    Note feature discovery only works when cpuconfig gets parsed first
    """

    def test_feature_discovery_wysiwyg_header(self):
        """
        Test that feature discovery works with wysiwyg in header
        """
        header = ParsedTestHeader(
            priv="machine",
            paging="sv39",
            features="ext_i.enable wysiwyg",
        )
        config = {
            "mmap": {"dram": {"dram0": {"address": "0x8000_0000", "size": "0x1000_0000"}}},
            "features": {"zba": {"enabled": True}},
            "isa": ["c"],
            "mp": "on",
            "mp_mode": "simultaneous",
            "reset_pc": "0x1000",
        }
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(config, f)
            f.flush()
            featmgr = self.builder.with_test_header(header).with_cpu_json(Path(f.name)).build(rng=self.rng)

        self.assertTrue(featmgr.wysiwyg)


class TestFeatMgrExceptionHandlerOverrides(unittest.TestCase):
    """
    Tests for FeatMgr.register_default_exception_handler().
    """

    def setUp(self):
        # An unrelated test above calls logging.disable(logging.WARNING), which
        # is a process-global setting that persists across tests and would
        # silence the warning we rely on in test_double_register_overwrites_with_warning.
        # Reset it here so log capture is deterministic regardless of test order.
        logging.disable(logging.NOTSET)

    def _make_handler(self):
        def handler(ctx):
            return f"{ctx.xret}"

        return handler

    def test_register_stores_label_and_callable(self):
        fm = FeatMgr()
        h = self._make_handler()
        fm.register_default_exception_handler(2, "my_illegal", h)
        self.assertIn(2, fm.exception_handler_overrides)
        self.assertEqual(fm.exception_handler_overrides[2], ("my_illegal", h))

    def test_reserved_ecall_causes_rejected(self):
        fm = FeatMgr()
        h = self._make_handler()
        for reserved in (8, 9, 10, 11):
            with self.assertRaises(ValueError):
                fm.register_default_exception_handler(reserved, "bad", h)
            self.assertNotIn(reserved, fm.exception_handler_overrides)

    def test_double_register_overwrites_with_warning(self):
        fm = FeatMgr()
        h1 = self._make_handler()
        h2 = self._make_handler()
        fm.register_default_exception_handler(2, "first", h1)
        # Attach to the root logger so capture is independent of how featmanager was
        # imported (Bazel runfiles can expose it under a different fully-qualified
        # name than the normal riescue.dtest_framework.config.featmanager path).
        with self.assertLogs(level="WARNING") as cm:
            fm.register_default_exception_handler(2, "second", h2)
        self.assertTrue(any("already has handler 'first'" in msg for msg in cm.output))
        self.assertEqual(fm.exception_handler_overrides[2], ("second", h2))

    def test_non_reserved_causes_accepted(self):
        fm = FeatMgr()
        h = self._make_handler()
        # A selection of non-reserved, common synchronous causes.
        for cause in (0, 1, 2, 3, 4, 5, 6, 7, 12, 13, 15, 20, 21, 22, 23):
            fm.register_default_exception_handler(cause, f"h_{cause}", h)
            self.assertIn(cause, fm.exception_handler_overrides)


class ExtensionControlsMergeTest(FeatMgrBuilderBase):
    """Conf extension enablement is merged onto FeatMgr during build()."""

    def test_default_extension_controls_empty(self):
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(featmgr.extension_controls, {})

    def test_merges_normalized_conf_mapping(self):
        self.builder.conf = [ZacasEnablementConf()]
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(set(featmgr.extension_controls), {"zacas"})
        self.assertEqual(featmgr.extension_controls["zacas"]["enable"], ENABLE_SNIPPET)
        self.assertEqual(featmgr.extension_controls["zacas"]["disable"], DISABLE_SNIPPET)
        self.assertEqual(featmgr.extension_control_action_id("zacas", True), 0)
        self.assertEqual(featmgr.extension_control_action_id("zacas", False), 1)
        self.assertIsNone(featmgr.extension_control_action_id("zvbb", True))

    def test_identical_snippets_from_two_confs_ok(self):
        self.builder.conf = [ZacasEnablementConf(), ZacasEnablementConf()]
        featmgr = self.builder.build(rng=self.rng)
        self.assertEqual(set(featmgr.extension_controls), {"zacas"})

    def test_conflicting_snippets_raise(self):
        class OtherZacas(Conf):
            def get_extension_enablement(self) -> dict[str, dict[str, str]]:
                return {"zacas": {"enable": "OTHER_EN", "disable": "OTHER_DIS"}}

        self.builder.conf = [ZacasEnablementConf(), OtherZacas()]
        with self.assertRaises(ValueError):
            self.builder.build(rng=self.rng)
