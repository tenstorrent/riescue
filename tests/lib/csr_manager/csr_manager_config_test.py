# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import unittest

from riescue.lib.csr_manager.csr_manager_config import CsrConfig, csr_asm_name


class CsrAsmNameTest(unittest.TestCase):
    def test_standard_isa_csr_keeps_name(self):
        self.assertEqual(csr_asm_name("mstatus", CsrConfig({"type": "ISA", "address": "300"})), "mstatus")

    def test_csr_gated_on_march_extension_keeps_name(self):
        "sstc is in MARCH_EXTENSIONS, so stimecmp can be named"
        self.assertEqual(csr_asm_name("stimecmp", CsrConfig({"type": "ISA", "address": "14D", "required_feature": "sstc"})), "stimecmp")

    def test_csr_gated_on_single_letter_extension_keeps_name(self):
        self.assertEqual(csr_asm_name("hstatus", CsrConfig({"type": "ISA", "address": "600", "required_feature": "h"})), "hstatus")

    def test_csr_gated_on_non_march_extension_uses_address(self):
        "smrnmi can't go in -march, and the assembler rejects mnstatus by name without it"
        self.assertEqual(csr_asm_name("mnstatus", CsrConfig({"type": "ISA", "address": "744", "required_feature": "smrnmi"})), "0x744")

    def test_custom_csr_uses_address(self):
        self.assertEqual(csr_asm_name("pmacfg0", CsrConfig({"type": "CFG", "address": "7e5"})), "0x7E5")


if __name__ == "__main__":
    unittest.main()
