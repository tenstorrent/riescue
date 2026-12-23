# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

import pathlib
import tempfile
import unittest

from riescue.dtest_framework.parser import ParsedExtIntr, ParsedVectorDelegation, Parser
from riescue.dtest_framework.pool import Pool


class ExtIntrDirectiveTest(unittest.TestCase):
    def _pool(self, text: str) -> Pool:
        with tempfile.NamedTemporaryFile("w", suffix=".s", delete=False) as handle:
            handle.write(text)
            path = handle.name
        self.addCleanup(pathlib.Path(path).unlink)
        parser = Parser(filename=pathlib.Path(path), pool=Pool())
        parser.parse()
        return parser.pool

    def test_fields(self):
        pool = self._pool(";#set_aplic_attr(max_aplic_irq=127)\n;#enable_ext_intr_id(intr=2, isr=my_isr, eiid=40, source_mode=level0, hart=1, state=disabled)\n")
        self.assertTrue(pool.aia.enabled)
        self.assertEqual(pool.aia.max_irq, 127)
        self.assertEqual(pool.aia.ext_interrupts, {2: ParsedExtIntr(isr="my_isr", eiid=40, hart=1, source_mode=7, state=0)})

    def test_duplicate_field_keeps_first(self):
        pool = self._pool(";#enable_ext_intr_id(intr=2, eiid=40, eiid=41)\n")
        self.assertEqual(pool.aia.ext_interrupts[2].eiid, 40)

    def test_bare_directive_keeps_existing_declaration(self):
        full = ParsedExtIntr(isr="my_isr", eiid=40, mode="v")
        for text in (
            ";#enable_ext_intr_id(intr=1, isr=my_isr, eiid=40, mode=v)\n;#enable_ext_intr_id(intr=1)\n",
            ";#enable_ext_intr_id(intr=1)\n;#enable_ext_intr_id(intr=1, isr=my_isr, eiid=40, mode=v)\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(self._pool(text).aia.ext_interrupts, {1: full})
        self.assertEqual(self._pool(";#enable_ext_intr_id(intr=1)\n").aia.ext_interrupts, {1: ParsedExtIntr()})

    def test_mode_v_enables_guest_files(self):
        self.assertTrue(self._pool(";#enable_ext_intr_id(intr=2, mode=v)\n").aia.guest_imsic)
        self.assertFalse(self._pool(";#enable_ext_intr_id(intr=2, mode=s)\n").aia.guest_imsic)

    def test_mode_s_isr_delegates_sei(self):
        sei = ParsedVectorDelegation(vector_num=9, delegate_to_supervisor=True)
        self.assertEqual(self._pool(";#enable_ext_intr_id(intr=2, isr=my_isr, mode=s)\n").parsed_vector_delegations, [sei])
        self.assertEqual(self._pool(";#enable_ext_intr_id(intr=2, mode=s)\n").parsed_vector_delegations, [])
        self.assertEqual(self._pool(";#enable_ext_intr_id(intr=2, isr=my_isr)\n").parsed_vector_delegations, [])


if __name__ == "__main__":
    unittest.main()
