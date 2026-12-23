# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import re
import unittest
from typing import Optional

import riescue.lib.enums as RV
from riescue.dtest_framework.config import FeatMgr
from riescue.dtest_framework.parser import ParsedExtIntr
from riescue.dtest_framework.pool import Pool
from riescue.dtest_framework.runtime import Runtime
from riescue.dtest_framework.runtime.aia import Aia
from riescue.lib.rand import RandNum


class AiaTest(unittest.TestCase):
    def _runtime(self, pool: Optional[Pool] = None, **featmgr_kwargs) -> Runtime:
        pool = Pool() if pool is None else pool
        pool.aia.enabled = True
        featmgr_kwargs.setdefault("io_maplic_addr", 0x1080_0000)
        featmgr_kwargs.setdefault("io_saplic_addr", 0x2080_0000)
        featmgr_kwargs.setdefault("io_imsic_mfile_addr", 0x4000_0000)
        featmgr_kwargs.setdefault("io_imsic_mfile_stride", 0x4_0000)
        featmgr_kwargs.setdefault("io_imsic_sfile_addr", 0x4400_0000)
        featmgr_kwargs.setdefault("io_imsic_sfile_stride", 0x4_0000)
        return Runtime(rng=RandNum(seed=1), pool=pool, featmgr=FeatMgr(**featmgr_kwargs))

    def _aia(self, **kwargs) -> Aia:
        aia = self._runtime(**kwargs).modules["aia"]
        assert isinstance(aia, Aia)
        return aia

    def test_not_registered_without_directive(self):
        runtime = Runtime(rng=RandNum(seed=1), pool=Pool(), featmgr=FeatMgr())
        self.assertNotIn("aia", runtime.modules)
        self.assertNotIn("jal aia__init", runtime.modules["loader"].generate())

    def test_follows_loader_and_loader_calls_init(self):
        runtime = self._runtime()
        names = list(runtime.modules)
        self.assertEqual(names.index("aia"), names.index("loader") + 1)
        self.assertIn("jal aia__init", runtime.modules["loader"].generate())

    def test_mmio_bases_are_top_of_file_equates(self):
        equates = self._runtime().generate_equates()
        self.assertIn(".equ MAPLIC_MMR_BASE_ADDR, 0x10800000", equates)
        self.assertIn(".equ SAPLIC_MMR_BASE_ADDR, 0x20800000", equates)
        self.assertIn(".equ IMSIC_MFILE_BASE_ADDR, 0x40000000", equates)

    def test_mmio_bases_never_pc_relative(self):
        code = self._aia().generate()
        self.assertNotRegex(code, r"la\s+\w+,\s*[MS]APLIC_MMR_BASE_ADDR")

    def test_every_globl_matches_a_label(self):
        code = self._aia().generate()
        globls = re.findall(r"^\.globl (\S+)$", code, re.M)
        labels = set(re.findall(r"^(\w+):", code, re.M)) | set(re.findall(r"^\.set (\w+),", code, re.M))
        self.assertGreater(len(globls), 20)
        self.assertEqual([g for g in globls if g not in labels], [])

    def test_msiaddrcfg_from_config(self):
        aia = self._aia(
            pool=Pool(),
            num_cpus=4,
            io_imsic_mfile_addr=0x4000_0000,
            io_imsic_mfile_stride=0x4_0000,
            io_imsic_sfile_addr=0x44_0000_0000,
            io_imsic_sfile_stride=0x1000,
        )
        # hart IDs 0..3 -> LHXW 2; M stride 2^18 -> LHXS 6; S stride 2^12 -> LHXS 0
        self.assertEqual(aia.msiaddrcfg(), (0x40000, (6 << 20) | (2 << 12), 0x440_0000, 0x0))

    def test_msiaddrcfg_high_ppn(self):
        aia = self._aia(io_imsic_sfile_addr=0x1234_4400_0000, io_imsic_sfile_stride=0x1000)
        _, _, scfg, scfgh = aia.msiaddrcfg()
        self.assertEqual(scfg, 0x2344_4000)
        self.assertEqual(scfgh, 0x1)

    def test_bad_stride_raises(self):
        with self.assertRaises(ValueError):
            self._aia(io_imsic_mfile_addr=0x4000_0000, io_imsic_mfile_stride=0x3000).msiaddrcfg()

    def test_missing_aplic_raises(self):
        with self.assertRaises(ValueError):
            self._runtime(io_maplic_addr=None)

    def test_missing_imsic_raises(self):
        for field in ("io_imsic_mfile_addr", "io_imsic_mfile_stride", "io_imsic_sfile_addr", "io_imsic_sfile_stride"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "imsic_mfile and mmap.io.imsic_sfile"):
                self._runtime(**{field: None})

    def test_single_hart_has_no_gate(self):
        code = self._aia(num_cpus=1).generate()
        self.assertNotIn("aia__global_done", code)
        self.assertIn("aia__route_sources:", code)

    def test_mp_gates_aplic_on_hart_index_zero(self):
        code = self._aia(num_cpus=2).generate()
        # hart-local IMSIC setup runs on every hart, then non-zero indices skip the shared APLIC writes
        self.assertLess(code.index("aia__enable_all_ids:"), code.index("bnez t0, aia__global_done"))
        self.assertLess(code.index("bnez t0, aia__global_done"), code.index("aia__route_sources:"))
        self.assertLess(code.index("aia__route_sources:"), code.index("aia__global_done:"))

    def test_mp_loader_syncs_after_aia_init(self):
        loader = self._runtime(num_cpus=2, mp=RV.RiscvMPEnablement.MP_ON).modules["loader"].generate()
        self.assertLess(loader.index("jal aia__init"), loader.index("loader__sync"))
        self.assertLess(loader.index("loader__sync"), loader.index("j scheduler__init"))

    def test_ext_intr_eie_is_per_hart_and_aplic_calls_are_global(self):
        pool = Pool()
        pool.aia.ext_interrupts[1] = ParsedExtIntr(isr="my_isr", eiid=63, hart=0, source_mode=4, state=1)
        code = self._aia(pool=pool, num_cpus=2).generate()
        gate = code.index("bnez t0, aia__global_done")
        self.assertLess(code.index("li a0, 63\n    li a1, 1\n    jal __set_maplic_eie"), gate)
        self.assertGreater(code.index("ld a1, aia__isr_addr_1\n    jal __set_maplic_isr"), gate)
        self.assertGreater(code.index("li a1, 4\n    jal __set_maplic_sourcecfg_sm"), gate)
        self.assertGreater(code.index("li a1, 63\n    jal __set_maplic_target_eiid"), gate)
        self.assertGreater(code.index("li a0, 1\n    jal __set_maplic_setienum"), gate)

    @staticmethod
    def _ext_pool(mode: str) -> Pool:
        pool = Pool()
        pool.aia.ext_interrupts[5] = ParsedExtIntr(isr="my_isr", eiid=40, mode=mode)
        return pool

    def _registration(self, mode: str, **featmgr_kwargs) -> str:
        return self._aia(pool=self._ext_pool(mode), **featmgr_kwargs).generate()

    def test_isr_registered_in_receiving_handlers_table(self):
        virtualized = {"env": RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED, "priv_mode": RV.RiscvPrivileges.SUPER}
        for mode, featmgr_kwargs, helper, table in (
            ("m", {}, "__set_maplic_isr", "trap_handler_m__"),
            ("s", {}, "__set_saplic_isr", "trap_handler_s__"),
            ("s", virtualized, "__set_saplic_isr", "trap_handler_hs__"),
            ("v", virtualized, "__set_vaplic_isr", "trap_handler_s__"),
        ):
            with self.subTest(mode=mode, virtualized=bool(featmgr_kwargs)):
                code = self._registration(mode, **featmgr_kwargs)
                self.assertIn(f"li a0, 40\n    ld a1, aia__isr_addr_5\n    jal {helper}", code)
                self.assertIn("aia__isr_addr_5:\n    .dword my_isr", code)
                self.assertIn(f"{helper}:\n    li t0, {table}aplic_isr_table_ptr_pa", code)

    def test_undelegated_sei_goes_to_m_handlers_s_file_table(self):
        runtime = self._runtime(pool=self._ext_pool("s"), mideleg=0)
        self.assertIn("__set_saplic_isr:\n    li t0, trap_handler_m__aplic_s_isr_table_ptr_pa", runtime.modules["aia"].generate())
        m_handler = runtime.modules["trap_handler_m"].generate()
        self.assertIn(".dword __trap_handler_m__aplic_s_isr", m_handler)
        self.assertIn("__trap_handler_m__aplic_s_isr:", m_handler)
        self.assertIn("csrrw t0, stopei, zero", m_handler)
        self.assertNotIn("__trap_handler_s__aplic_isr:", runtime.modules["trap_handler_s"].generate())

    def test_s_and_v_sources_delegated_to_s_domain(self):
        virtualized = {"env": RV.RiscvTestEnv.TEST_ENV_VIRTUALIZED, "priv_mode": RV.RiscvPrivileges.SUPER}
        for mode, featmgr_kwargs in (("s", {}), ("v", virtualized)):
            with self.subTest(mode=mode):
                code = self._registration(mode, **featmgr_kwargs)
                delegate = code.index("li a0, 5\n    li a1, 0\n    jal __set_maplic_sourcecfg_childindex")
                self.assertLess(delegate, code.index("li a0, 5\n    li a1, 4\n    jal __set_saplic_sourcecfg_sm"))
                self.assertLess(delegate, code.index("li a0, 5\n    li a1, 40\n    jal __set_saplic_target_eiid"))
                self.assertLess(delegate, code.index("li a0, 5\n    jal __set_saplic_setienum"))
                self.assertEqual("li a1, 1\n    jal __set_saplic_target_guestindex" in code, mode == "v")

    def test_isr_without_receiving_handler_raises(self):
        with self.assertRaisesRegex(ValueError, "no trap handler"):
            self._registration("v")


if __name__ == "__main__":
    unittest.main()
