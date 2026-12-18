"""K5.9-F Offline Regression Tests for Strict 16-Hex ELF SHA-256 Identity.

Verifies:
  1. Production firmware source `mdl_kernel_rt.c` no longer relies on the
     CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9 truncated `esp_app_get_elf_sha256()`,
     and instead reads `esp_app_get_description()->app_elf_sha256` via
     `mdl_format_elf_sha256_prefix16()` (with volatile reads in `mdl_app_id.c`).
  2. HIL L0 strict validation STILL rejects the exact K5.9-E live-board 9-char
     truncation (`d02c6890f`), zero-padded fake (`d02c6890f0000000`), empty `""`,
     and non-hex strings (strict 16-char gate preserved, never weakened).
  3. HIL L0 PASSES on exact 16-char lowercase hex including leading zeros
     (`00050a00010f0009` and `d02c6890f2e2857b`).
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
KERNEL_MAIN = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "main"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
sys.path.insert(0, str(HARNESS_DIR))
sys.path.insert(0, str(HIL_DIR))

from run_hil_l0 import run_l0  # noqa: E402
from test_k5_6e_hil_scripts import MockKernelSession, write_mock_backup_manifest  # noqa: E402


class K59FL0ElfSha256Tests(unittest.TestCase):
    def test_01_production_kernel_uses_app_desc_prefix16_not_truncated_api(self) -> None:
        rt_src = (KERNEL_MAIN / "mdl_kernel_rt.c").read_text(encoding="utf-8")
        app_id_src = (KERNEL_MAIN / "mdl_app_id.c").read_text(encoding="utf-8")
        cmake_src = (KERNEL_MAIN / "CMakeLists.txt").read_text(encoding="utf-8")

        self.assertNotIn(
            "esp_app_get_elf_sha256(",
            rt_src,
            "mdl_kernel_rt.c must not call esp_app_get_elf_sha256() which truncates to CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9",
        )
        self.assertIn("esp_app_get_description()", rt_src)
        self.assertIn("mdl_format_elf_sha256_prefix16(", rt_src)
        self.assertIn("volatile uint8_t", app_id_src)
        self.assertIn('"mdl_app_id.c"', cmake_src)

    def test_02_l0_strictly_rejects_9char_truncation_padding_and_empty(self) -> None:
        expected = "d02c6890f2e2857b"
        bad_identities = [
            "d02c6890f",          # exact K5.9-E live-board 9-char truncation
            "d02c6890f0000000",   # zero-padded forgery (must never match expected)
            "0000000000000000",   # zeroed forgery
            "",                   # empty fail-closed output
            "d02c6890f2e2857g",   # non-hex char
            "d02c6890f2e2857",    # 15 chars
            "d02c6890f2e2857ba",  # 17 chars
        ]
        for actual in bad_identities:
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                bm = write_mock_backup_manifest(tdir)
                ref_pt = tdir / "trusted_ref_partition_table.bin"
                sess = MockKernelSession(elf_sha=actual)
                rep = run_l0(
                    sess,
                    tdir / "ev",
                    expected_elf_sha256=expected,
                    backup_manifest=bm,
                    ref_partition_table=ref_pt,
                    mode="MOCK",
                    hb_interval_s=0.0,
                )
                self.assertFalse(rep.passed, f"L0 must reject bad app_elf_sha256={actual!r}")

    def test_03_l0_passes_exact_16_hex_including_leading_zeros(self) -> None:
        for sha16 in ("d02c6890f2e2857b", "00050a00010f0009"):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                bm = write_mock_backup_manifest(tdir)
                ref_pt = tdir / "trusted_ref_partition_table.bin"
                sess = MockKernelSession(elf_sha=sha16)
                rep = run_l0(
                    sess,
                    tdir / "ev",
                    expected_elf_sha256=sha16,
                    backup_manifest=bm,
                    ref_partition_table=ref_pt,
                    mode="MOCK",
                    hb_interval_s=0.0,
                )
                self.assertTrue(rep.passed, f"L0 failed on valid 16-hex {sha16!r}: {rep.error}")


if __name__ == "__main__":
    unittest.main()
