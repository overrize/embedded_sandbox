"""K5.8-D Regression Tests: Real Firmware `slots` Output Validation & L0 Clean-Reclaim Guards.

Closes BLOCKER_L0_SLOTS_REGEX_DRIFT by verifying `hil_common.validate_console_command_output('slots', ...)`,
`validate_kernel_json_schema()`, and `run_hil_l0.run_l0()` against exact `mdl_kernel_rt.c:2358-2382` output:
  - Authentic empty & populated `slots` lines PASS;
  - Legacy format (without deferred_reclaim), truncated lines, forbidden error texts FAIL;
  - Illegal counts (cap=0, pending>cap, flash_used>flash_total, flash_total=0, negative,
    entry_lines!=active, duplicate summary) FAIL;
  - L0 non-empty slots or unclean reclaim state (console OR JSON) FAIL.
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
for p in (HARNESS_DIR, HIL_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import hil_common  # noqa: E402
import run_hil_l0  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    MockKernelSession,
    write_mock_backup_manifest,
)


class MutatedL0Session(MockKernelSession):
    def __init__(self, *, slots_raw: str | None = None, dr_override: dict[str, Any] | None = None) -> None:
        super().__init__(safe_boot=True, elf_sha=AUTH_ELF_SHA)
        self._slots_raw = slots_raw
        self._dr_override = dr_override

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        if cmd.strip() == "slots" and self._slots_raw is not None:
            return self._slots_raw
        return super().console_cmd(cmd, timeout_s=timeout_s)

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        js = super().query_json(timeout_s=timeout_s)
        if self._dr_override is not None:
            js["deferred_reclaim"].update(self._dr_override)
        return js


class K58DSlotsValidationTests(unittest.TestCase):
    def test_01_authentic_firmware_slots_lines_pass(self) -> None:
        empty_real = (
            "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) "
            "| Flash: 34700/131072B (3 persisted)\r\n> "
        )
        ok, reason = hil_common.validate_console_command_output("slots", empty_real)
        self.assertTrue(ok, reason)
        parsed = hil_common.parse_slots_summary(empty_real)
        self.assertEqual(
            parsed,
            {
                "active": 0,
                "entry_lines": 0,
                "deferred_pending": 0,
                "deferred_cap": 32,
                "in_slot_retiring": 0,
                "flash_used": 34700,
                "flash_total": 131072,
                "persisted": 3,
            },
        )

        populated_real = (
            "slot[0] ws2812_drv       state=RUNNING task=1 cmd=-            text=0x40810000 alloc=1024B\r\n"
            "slot[1] gt1151_touch     state=RUNNING task=1 cmd=touch        text=0x40810400 alloc=2048B\r\n"
            "2 active modules | deferred_reclaim=1/32 (in_slot_retiring=1) "
            "| Flash: 34700/131072B (3 persisted)\r\n> "
        )
        ok2, reason2 = hil_common.validate_console_command_output("slots", populated_real)
        self.assertTrue(ok2, reason2)

    def test_02_legacy_truncated_and_error_slots_responses_rejected(self) -> None:
        bad_cases = [
            ("legacy_format_missing_deferred", "0 active modules | Flash: 34700/131072B (3 persisted)\r\n> "),
            ("truncated_no_prompt", "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n"),
            ("truncated_mid_line", "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash:\r\n> "),
            ("empty_response", ""),
            ("unknown_command", "unknown command: slots\r\n> "),
            ("not_supported", "not supported\r\n> "),
            ("error_prefix", "error: rt lock busy\r\n0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> "),
        ]
        for label, raw in bad_cases:
            with self.subTest(case=label):
                ok, _ = hil_common.validate_console_command_output("slots", raw)
                self.assertFalse(ok, f"Expected FAIL for {label}: {raw!r}")

    def test_03_illegal_counts_in_slots_and_json_rejected(self) -> None:
        illegal_slots = [
            ("cap_zero", "0 active modules | deferred_reclaim=0/0 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> "),
            ("pending_gt_cap", "0 active modules | deferred_reclaim=33/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> "),
            ("flash_used_gt_total", "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 200000/131072B (3 persisted)\r\n> "),
            ("flash_total_zero", "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 0/0B (3 persisted)\r\n> "),
            ("negative_active", "-1 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> "),
            ("entry_lines_mismatch_active", "1 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> "),
            (
                "extra_entry_line",
                "slot[0] ws2812_drv       state=RUNNING task=1 cmd=-            text=0x40810000 alloc=1024B\r\n"
                "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> ",
            ),
            (
                "duplicate_summary_lines",
                "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n"
                "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: 34700/131072B (3 persisted)\r\n> ",
            ),
        ]
        for label, raw in illegal_slots:
            with self.subTest(case=label):
                ok, _ = hil_common.validate_console_command_output("slots", raw)
                self.assertFalse(ok, f"Expected FAIL for illegal slots {label}")

        # JSON schema illegal deferred_reclaim counts
        base_js = MockKernelSession().query_json()
        self.assertEqual(hil_common.validate_kernel_json_schema(base_js), [])
        for label, patch in (
            ("json_cap_zero", {"cap": 0}),
            ("json_pending_gt_cap", {"pending": 33}),
            ("json_pending_plus_reserved_gt_cap", {"pending": 20, "reserved": 13}),
            ("json_negative_overflows", {"overflows": -1}),
        ):
            with self.subTest(case=label):
                js = MockKernelSession().query_json()
                js["deferred_reclaim"].update(patch)
                errs = hil_common.validate_kernel_json_schema(js)
                self.assertTrue(len(errs) > 0, f"Expected schema error for {label}")

    def test_04_l0_rejects_non_empty_slots_or_unclean_reclaim(self) -> None:
        l0_dirty_cases: list[tuple[str, dict[str, Any]]] = [
            (
                "console_active_nonzero",
                {
                    "slots_raw": (
                        "slot[0] rogue            state=RUNNING task=1 cmd=-            text=0x40810000 alloc=512B\r\n"
                        "1 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) "
                        "| Flash: 34700/131072B (3 persisted)\r\n> "
                    )
                },
            ),
            (
                "console_deferred_pending_nonzero",
                {
                    "slots_raw": (
                        "0 active modules | deferred_reclaim=1/32 (in_slot_retiring=0) "
                        "| Flash: 34700/131072B (3 persisted)\r\n> "
                    )
                },
            ),
            (
                "console_in_slot_retiring_nonzero",
                {
                    "slots_raw": (
                        "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=1) "
                        "| Flash: 34700/131072B (3 persisted)\r\n> "
                    )
                },
            ),
            (
                "console_persisted_count_mismatch",
                {
                    "slots_raw": (
                        "0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) "
                        "| Flash: 34700/131072B (2 persisted)\r\n> "
                    )
                },
            ),
            ("json_deferred_pending_nonzero", {"dr_override": {"pending": 1}}),
            ("json_deferred_reserved_nonzero", {"dr_override": {"reserved": 1}}),
            ("json_in_slot_retiring_nonzero", {"dr_override": {"in_slot_retiring": 1}}),
            ("json_deferred_overflows_nonzero", {"dr_override": {"overflows": 1}}),
            ("json_deferred_items_nonempty", {"dr_override": {"items": [{"name": "stuck", "slot": 0, "gen": 1, "retries": 2}]}}),
        ]
        for label, kwargs in l0_dirty_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    tdir = Path(td)
                    bm = write_mock_backup_manifest(tdir)
                    ref_pt = tdir / "trusted_ref_partition_table.bin"
                    sess = MutatedL0Session(**kwargs)
                    rep = run_hil_l0.run_l0(
                        sess,
                        tdir / "ev",
                        expected_elf_sha256=AUTH_ELF_SHA,
                        backup_manifest=bm,
                        ref_partition_table=ref_pt,
                        mode="HIL",
                        hb_interval_s=0.0,
                    )
                    self.assertFalse(rep.passed, f"L0 falsely passed on {label}")
                    self.assertIn("empty_slots_no_auto_exec", rep.error)


if __name__ == "__main__":
    unittest.main()
