# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

"""E2E test: link prebuilt ``.o`` and ``.a`` files directly into RiescueD tests via ``--link_obj``."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from elftools.elf.constants import P_FLAGS
from elftools.elf.elffile import ELFFile

from riescue.lib.toolchain.exceptions import ToolFailureType
from tests.cli_tests.riescued.base_riescued import BaseRiescuedTest


_TEST_ASM = """\
;#test.name       link_obj_smoke
;#test.author     riescue
;#test.arch       rv64
;#test.priv       machine super user
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable sv39
;#test.category   arch

;#random_addr(name=c_stack, type=linear, size=0x2000, and_mask=0xfffffffffffff000)
;#random_addr(name=c_stack_phys, type=physical, size=0x2000, and_mask=0xfffffffffffff000)
;#page_mapping(lin_name=c_stack, phys_name=c_stack_phys, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])
;#page_mapping(lin_name=c_stack+0x1000, phys_name=c_stack_phys+0x1000, v=1, r=1, w=1, x=0, a=1, d=1, pagesize=['4kb'])

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    mv s0, sp
    li sp, c_stack + 0x2000
    li a0, 19
    li a1, 23
    la t0, helper_ptr
    ld t0, 0(t0)
    jalr t0
    mv sp, s0
    li t1, 50
    bne a0, t1, 1f
    ;#test_passed()
1:
    ;#test_failed()

    .balign 8
helper_ptr:
    .dword compute_with_state

test_cleanup:
    ;#test_passed()
"""

_MINIMAL_ASM = """\
;#test.name       link_obj_minimal
;#test.author     riescue
;#test.arch       rv64
;#test.priv       machine
;#test.env        bare_metal
;#test.cpus       1
;#test.paging     disable
;#test.category   arch

.section .code, "ax"

test_setup:
    ;#test_passed()

;#discrete_test(test=test01)
test01:
    ;#test_passed()

test_cleanup:
    ;#test_passed()
"""

_HELPER_C = """\
int link_bias = 7;
const int link_const = 11;
int extra_add(int x, int y);
int third_one(void);
int compute_with_state(int a, int b) {
    return extra_add(a, b) + link_bias + third_one() + link_const - 11;
}
"""

_EXTRA_C = """\
int extra_add(int x, int y) {
    return x + y;
}
"""


_THIRD_C = """\
int third_one(void) {
    return 1;
}
"""


_BLOB_C = """\
__attribute__((section(".text.blob"), used)) const char blob[0x2000] = {1};
"""


class LinkObjectsE2ETest(BaseRiescuedTest):
    def _find_toolchain(self) -> tuple[str, str]:
        rv_gcc = os.environ.get("RV_GCC") or shutil.which("riscv64-unknown-elf-gcc")
        if not rv_gcc:
            msg = "RV_GCC is not set and riscv64-unknown-elf-gcc is not on PATH"
            if os.environ.get("TEST_SRCDIR"):
                self.fail(msg)
            self.skipTest(msg)
        rv_ar = rv_gcc[: -len("gcc")] + "ar" if rv_gcc.endswith("gcc") else str(Path(rv_gcc).parent / "riscv64-unknown-elf-ar")
        return rv_gcc, rv_ar

    def _compile_fixtures(self) -> tuple[Path, Path, Path]:
        rv_gcc, rv_ar = self._find_toolchain()

        build_dir = self.test_dir / "fixtures"
        build_dir.mkdir(parents=True, exist_ok=True)
        helper_c = build_dir / "helper.c"
        extra_c = build_dir / "extra.c"
        helper_o = build_dir / "helper.o"
        extra_o = build_dir / "extra.o"
        third_c = build_dir / "third.c"
        third_o = build_dir / "third.o"
        extra_a = build_dir / "libextra.a"

        helper_c.write_text(_HELPER_C)
        extra_c.write_text(_EXTRA_C)
        third_c.write_text(_THIRD_C)

        cflags = ["-O2", "-march=rv64ima_zicsr_zifencei", "-mabi=lp64", "-mcmodel=medany", "-fno-pic", "-c"]
        subprocess.run([rv_gcc, *cflags, str(helper_c), "-o", str(helper_o)], check=True)
        subprocess.run([rv_gcc, *cflags, str(extra_c), "-o", str(extra_o)], check=True)
        subprocess.run([rv_gcc, *cflags, str(third_c), "-o", str(third_o)], check=True)
        subprocess.run([rv_ar, "rcs", str(extra_a), str(extra_o)], check=True)
        return helper_o, third_o, extra_a

    def _assert_wx_segments(self, elf_path: Path) -> None:
        with elf_path.open("rb") as f:
            elf = ELFFile(f)
            text_sec = elf.get_section_by_name(".link_text")
            rodata_sec = elf.get_section_by_name(".link_rodata")
            data_sec = elf.get_section_by_name(".link_data")
            self.assertIsNotNone(text_sec)
            self.assertIsNotNone(rodata_sec)
            self.assertIsNotNone(data_sec)
            for seg in elf.iter_segments():
                if seg["p_type"] != "PT_LOAD":
                    continue
                if seg.section_in_segment(text_sec):
                    self.assertFalse(seg["p_flags"] & P_FLAGS.PF_W, ".link_text segment must not be writable")
                    self.assertTrue(seg["p_flags"] & P_FLAGS.PF_X, ".link_text segment must be executable")
                if seg.section_in_segment(rodata_sec):
                    self.assertFalse(seg["p_flags"] & P_FLAGS.PF_W, ".link_rodata segment must not be writable")
                    self.assertFalse(seg["p_flags"] & P_FLAGS.PF_X, ".link_rodata segment must not be executable")
                if seg.section_in_segment(data_sec):
                    self.assertTrue(seg["p_flags"] & P_FLAGS.PF_W, ".link_data segment must be writable")
                    self.assertFalse(seg["p_flags"] & P_FLAGS.PF_X, ".link_data segment must not be executable")

    def _assert_symbol_in_section(self, elf_path: Path, symbol: str, section: str) -> None:
        with elf_path.open("rb") as f:
            elf = ELFFile(f)
            sec = elf.get_section_by_name(section)
            self.assertIsNotNone(sec, f"{section} missing from {elf_path}")
            symtab = elf.get_section_by_name(".symtab")
            matches = symtab.get_symbol_by_name(symbol)
            self.assertTrue(matches, f"symbol {symbol} not found in {elf_path}")
            addr = matches[0]["st_value"]
            self.assertTrue(
                sec["sh_addr"] <= addr < sec["sh_addr"] + sec["sh_size"],
                f"{symbol} at {addr:#x} is outside {section} [{sec['sh_addr']:#x}, {sec['sh_addr'] + sec['sh_size']:#x})",
            )

    def _run_case(self, mode_args: list[str]) -> None:
        helper_o, third_o, extra_a = self._compile_fixtures()
        asm_path = self.test_dir / "link_obj_smoke.s"
        asm_path.write_text(_TEST_ASM)
        args = [
            "--run_iss",
            "--compiler_mabi",
            "lp64",
            "--link_obj",
            str(helper_o),
            "--link_obj",
            str(third_o),
            "--link_obj",
            str(extra_a),
            *mode_args,
        ]
        results = self.run_riescued(testname=str(asm_path), cli_args=args, iterations=1)
        self._assert_wx_segments(results[0].generated_files.elf)

    def test_link_obj_and_archive_machine_bare(self):
        self._run_case(["--test_priv_mode", "machine", "--test_paging_mode", "disable"])

    def test_link_obj_and_archive_super_sv39(self):
        self._run_case(["--test_env", "bare_metal", "--test_priv_mode", "super", "--test_paging_mode", "sv39"])

    def test_suffix_matching_object_name_does_not_collide(self):
        """A linked object whose basename ends with ``<test>.o`` must still land in ``.link_text``/``.link_data``."""
        helper_o, third_o, extra_a = self._compile_fixtures()
        suffix_o = self.test_dir / "fixtures" / "my_smoke.o"
        shutil.copy2(helper_o, suffix_o)
        asm_path = self.test_dir / "smoke.s"
        asm_path.write_text(_TEST_ASM + '\n.section .data, "aw"\ntest_own_word:\n    .dword 0xdeadbeef\n')
        args = [
            "--run_iss",
            "--compiler_mabi",
            "lp64",
            "--link_obj",
            str(suffix_o),
            "--link_obj",
            str(third_o),
            "--link_obj",
            str(extra_a),
            "--test_priv_mode",
            "machine",
            "--test_paging_mode",
            "disable",
        ]
        results = self.run_riescued(testname=str(asm_path), cli_args=args, iterations=1)
        elf = results[0].generated_files.elf
        self._assert_wx_segments(elf)
        self._assert_symbol_in_section(elf, "test_own_word", ".data")
        self._assert_symbol_in_section(elf, "link_bias", ".link_data")
        self._assert_symbol_in_section(elf, "link_const", ".link_rodata")

    def test_link_libs_with_objects(self):
        """Several ``--link_lib`` libraries can be passed alongside several ``--link_obj`` files."""
        helper_o, third_o, extra_a = self._compile_fixtures()
        asm_path = self.test_dir / "link_lib_smoke.s"
        asm_path.write_text(_TEST_ASM)
        args = [
            "--run_iss",
            "--compiler_mabi",
            "lp64",
            "--link_obj",
            str(helper_o),
            "--link_obj",
            str(third_o),
            "--link_obj",
            str(extra_a),
            "--link_lib",
            "gcc",
            "--link_lib",
            "m",
            "--test_priv_mode",
            "machine",
            "--test_paging_mode",
            "disable",
        ]
        results = self.run_riescued(testname=str(asm_path), cli_args=args, iterations=1)
        self._assert_wx_segments(results[0].generated_files.elf)

    def test_link_text_overflow_fails_link(self):
        """Linked code larger than ``allocated_code_pages.link_text`` fails at link time."""
        rv_gcc, _ = self._find_toolchain()
        build_dir = self.test_dir / "fixtures"
        build_dir.mkdir(parents=True, exist_ok=True)
        blob_c = build_dir / "blob.c"
        blob_o = build_dir / "blob.o"
        blob_c.write_text(_BLOB_C)
        subprocess.run([rv_gcc, "-O2", "-march=rv64ima_zicsr_zifencei", "-mabi=lp64", "-mcmodel=medany", "-fno-pic", "-c", str(blob_c), "-o", str(blob_o)], check=True)

        default_config = Path(__file__).resolve().parents[3] / "riescue" / "dtest_framework" / "lib" / "config.json"
        config = json.loads(default_config.read_text())
        config["test_generation"]["allocated_code_pages"]["link_text"] = 1
        config_path = self.test_dir / "small_link_text.json"
        config_path.write_text(json.dumps(config))

        asm_path = self.test_dir / "link_overflow.s"
        asm_path.write_text(_MINIMAL_ASM)
        args = [
            "--compiler_mabi",
            "lp64",
            "--cpuconfig",
            str(config_path),
            "--link_obj",
            str(blob_o),
            "--test_priv_mode",
            "machine",
            "--test_paging_mode",
            "disable",
        ]
        failures = self.expect_toolchain_failure(testname=str(asm_path), cli_args=args, failure_kind=ToolFailureType.COMPILE_FAILURE, iterations=1)
        self.assertIn(".link_text exceeded allocated pages", failures[0].error_text)

    def test_link_obj_and_archive_user_sv39(self):
        self._run_case(["--test_env", "bare_metal", "--test_priv_mode", "user", "--test_paging_mode", "sv39"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
