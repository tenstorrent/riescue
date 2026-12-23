# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

import riescue.lib.enums as RV

M, P = RV.RiscvPagingModes, RV.RiscvPageSizes


class TestPickablePagesizes(unittest.TestCase):
    def test_matches_supported_pagesizes(self):
        for mode in (M.SV32, M.SV39, M.SV48, M.SV57):
            for napot in (False, True):
                self.assertEqual(M.pickable_pagesizes(mode, napot), tuple(M.supported_pagesizes(mode, napot_supported=napot)))

    def test_bare_mode_offers_4kb(self):
        self.assertEqual(M.pickable_pagesizes(M.DISABLE), (P.S4KB,))

    def test_named_pagesize_is_the_first_name_containing_it(self):
        self.assertIs(M.named_pagesize(M.SV39, "2mb"), P.S2MB)
        self.assertIs(M.named_pagesize(M.SV39, "64kb", True), P.S64KB)
        self.assertIsNone(M.named_pagesize(M.SV39, "64kb"))
        self.assertIsNone(M.named_pagesize(M.SV39, "512gb"))
        self.assertIs(M.named_pagesize(M.SV48, "gb"), P.S1GB)
        self.assertIs(M.named_pagesize(M.DISABLE, "4kb"), P.S4KB)


if __name__ == "__main__":
    unittest.main()
