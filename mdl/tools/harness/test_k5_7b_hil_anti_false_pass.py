"""K5.7-B Anti-False-Pass & Strict Evidence-Chain Negative Tests.

Explicitly reproduces and proves closed EVERY false-pass scenario identified in audit:
  1. Console commands returning `unknown command`, `not supported`, `error:`, empty,
     or truncated (missing '>') MUST fail L0.
  2. Missing `slots` key in `json` MUST fail L0 (never defaulted to []).
  3. Missing or mismatched `app_elf_sha256` MUST fail L0.
  4. MOCK-mode L0 report MUST be rejected when `require_prior_stage` / `run_l1` runs in HIL mode.
  5. Mismatched `run_id`, `device_mac`, or `firmware.app_elf_sha256` across stages MUST fail.
  6. Backup manifest CRC/seq mismatch vs device `mdl_store` readback MUST fail L0.
  7. L0 MUST remain strictly pure read-only (ZERO `mdlc_load` calls during L0).
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
sys.path.insert(0, str(HARNESS_DIR))
sys.path.insert(0, str(HIL_DIR))

from hil_common import require_prior_stage  # noqa: E402
from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    TEST_MAC,
    MockKernelSession,
    populate_stub_modules,
    write_mock_backup_manifest,
)


class MutatedSession(MockKernelSession):
    def __init__(self, *, drop_keys: list[str] | None = None, cmd_override: dict[str, str] | None = None, **kw) -> None:
        super().__init__(**kw)
        self._drop_keys = drop_keys or []
        self._cmd_override = cmd_override or {}

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        js = super().query_json(timeout_s=timeout_s)
        for k in self._drop_keys:
            js.pop(k, None)
        return js

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        if c in self._cmd_override:
            return self._cmd_override[c]
        return super().console_cmd(cmd, timeout_s=timeout_s)


class K57BAntiFalsePassTests(unittest.TestCase):
    def test_01_unknown_command_or_error_or_truncated_console_fails_l0(self) -> None:
        bad_outputs = [
            "unknown command: mem\r\n> ",
            "not supported\r\n> ",
            "error: bus busy\r\n> ",
            "",
            "iram_exec: free=180000B largest=140000B total=300000B\r\n",  # Truncated (no '>')
        ]
        for bad in bad_outputs:
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                bm = write_mock_backup_manifest(tdir)
                ref_pt = tdir / "trusted_ref_partition_table.bin"
                sess = MutatedSession(cmd_override={"mem": bad})
                rep = run_l0(
                    sess,
                    tdir / "ev",
                    expected_elf_sha256=AUTH_ELF_SHA,
                    backup_manifest=bm,
                    ref_partition_table=ref_pt,
                    mode="MOCK",
                    hb_interval_s=0.0,
                )
                self.assertFalse(rep.passed, f"L0 falsely passed on bad 'mem' output: {bad!r}")

    def test_02_missing_slots_key_fails_l0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MutatedSession(drop_keys=["slots"])
            rep = run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep.passed)
            self.assertIn("slots", rep.error)

    def test_03_missing_or_mismatched_app_elf_sha256_fails_l0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            # Missing key
            sess_missing = MutatedSession(drop_keys=["app_elf_sha256"])
            rep1 = run_l0(
                sess_missing,
                tdir / "ev1",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep1.passed)
            self.assertIn("app_elf_sha256", rep1.error)

            # Wrong firmware identity
            sess_wrong = MutatedSession(elf_sha="1111222233334444")
            rep2 = run_l0(
                sess_wrong,
                tdir / "ev2",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep2.passed)
            self.assertIn("firmware_elf_sha256_matches_authorized_build", rep2.error)

    def test_04_mock_report_rejected_by_hil_evidence_chain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir = tdir / "ev"
            mod_dir = tdir / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession()

            # Generate a PASSING L0 report in MOCK mode
            r0 = run_l0(
                sess,
                ev_dir,
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                run_id="run-001",
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertTrue(r0.passed)

            # Attempting to run L1 in HIL mode against MOCK L0 MUST FAIL!
            r1_hil = run_l1(
                sess,
                ev_dir,
                run_id="run-001",
                device_mac=TEST_MAC,
                expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir,
                mode="HIL",
            )
            self.assertFalse(r1_hil.passed)
            self.assertIn("evidence mode mismatch", r1_hil.error)

            # Direct require_prior_stage checks for run_id / device_mac / firmware_id mismatches
            with self.assertRaisesRegex(RuntimeError, "run_id mismatch"):
                require_prior_stage(ev_dir, "L0", expected_mode="MOCK", expected_run_id="run-OTHER")
            with self.assertRaisesRegex(RuntimeError, "device_mac mismatch"):
                require_prior_stage(ev_dir, "L0", expected_mode="MOCK", expected_device_mac="00:11:22:33:44:55")
            with self.assertRaisesRegex(RuntimeError, "app_elf_sha256 mismatch"):
                require_prior_stage(ev_dir, "L0", expected_mode="MOCK", expected_elf_sha256="aaaa1111bbbb2222")

    def test_05_backup_manifest_crc_or_seq_mismatch_fails_l0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            bm_bad_crc = write_mock_backup_manifest(tdir, crc_handwrite="0x99999999")
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession()
            rep = run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm_bad_crc,
                ref_partition_table=ref_pt,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep.passed)
            self.assertIn("mdl_store_matches_backup_manifest", rep.error)

    def test_06_l0_is_strictly_pure_read_only_zero_mdlc_load_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession()
            rep = run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertTrue(rep.passed, rep.error)
            self.assertEqual(sess.mdlc_load_calls, 0, "L0 MUST remain strictly pure read-only!")


if __name__ == "__main__":
    unittest.main()
