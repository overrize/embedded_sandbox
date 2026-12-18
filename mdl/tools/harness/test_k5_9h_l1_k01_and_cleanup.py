"""K5.9-H Offline Regression Tests for Strict L1 K01 / touch_led Criteria, Named Failure Cleanup & RV32 Build Spec.

Strictly offline (zero COM7 / serial access; never modifies firmware or .agents):
  1. Validates exact K5.9-G real ESP32-S31 live-board `k01` outputs from
     `docs/evidence/k59g_s31_hil_summary.json` PASS strict K01 validation.
  2. Rejects every K01 false-pass / spoof / duplicate / truncation / negative /
     mismatch pattern (including fake `cmd_ret=0`, `fail=1`, `cmd_ret != p50`,
     wrong `trials`, non-monotonic or zero cycles, duplicate lines, reversed order,
     truncated lines, `K01_DYN_ERR`).
  3. Validates strict `touch_led` output checking (accepts authentic
     `[app_touch_led] synced touch -> led.rgb ok` + `cmd_ret=0`; rejects
     `led.rgb call failed`, missing marker, duplicate `cmd_ret`, non-zero/negative).
  4. Verifies `run_l1()` performs strictly NAMED RAM-only cleanup on mid-run failure
     (never empty-name unload-all, never `--forget`), leaving `slots == []`,
     `services == []`, and `mdl_store` 100% unchanged, and surfaces cleanup errors
     without masking the primary failure.
  5. Verifies `build_l1_rv32_modules.py` specs match real `module.c` `MDL_MODULE_NAME`
     / `MDL_MODULE_COMMAND` declarations and rejects corrupted/wrong-arch/wrong-name `.mdl`.
"""

from __future__ import annotations

import json
import re
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
for p in (HARNESS_DIR, HIL_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import build_l1_rv32_modules as l1_builder  # noqa: E402
from hil_common import (  # noqa: E402
    validate_console_command_output,
    validate_k01_command_output,
    validate_touch_led_command_output,
)
from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    MockKernelSession,
    populate_stub_modules,
    write_mock_backup_manifest,
)


class RecordingFaultSession(MockKernelSession):
    """MockKernelSession that records every unload call and can inject targeted command/unload failures."""

    def __init__(
        self,
        *,
        k01_override: str | None = None,
        touch_led_fail_on_call: int | None = None,
        touch_led_override: str | None = None,
        fail_unload_for: set[str] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.k01_override = k01_override
        self.touch_led_fail_on_call = touch_led_fail_on_call
        self.touch_led_override = touch_led_override
        self.fail_unload_for = fail_unload_for or set()
        self.touch_led_calls = 0
        self.unload_calls: list[str] = []

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        if c == "k01" and self.k01_override is not None:
            return self.k01_override
        if c == "touch_led":
            self.touch_led_calls += 1
            if self.touch_led_fail_on_call is not None and self.touch_led_calls == self.touch_led_fail_on_call:
                return self.touch_led_override or "[app_touch_led] led.rgb call failed\r\ncmd_ret=-5\r\n> "
        return super().console_cmd(cmd, timeout_s=timeout_s)

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        self.unload_calls.append(name)
        if name in self.fail_unload_for:
            return False, f"unload deferred (DEFERRED_RECLAIM): `{name}` worker still active"
        return super().mdlc_unload(name, timeout_s=timeout_s)


class K59HL1K01AndCleanupTests(unittest.TestCase):
    def test_01_live_k59g_evidence_k01_outputs_pass_strict_validator(self) -> None:
        summary_path = REPO_ROOT / "docs" / "evidence" / "k59g_s31_hil_summary.json"
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        for key in ("before", "after"):
            raw = data[key]
            ok, reason, parsed = validate_k01_command_output(raw, expected_trials=100)
            self.assertTrue(ok, f"K5.9-G live output '{key}' rejected: {reason} ({raw!r})")
            assert parsed is not None
            self.assertEqual(parsed["trials"], 100)
            self.assertEqual(parsed["fail"], 0)
            self.assertGreater(parsed["p50"], 0)
            self.assertEqual(parsed["cmd_ret"], parsed["p50"])
            self.assertLessEqual(parsed["min"], parsed["p50"])
            self.assertLessEqual(parsed["p50"], parsed["p95"])
            self.assertLessEqual(parsed["p95"], parsed["max"])

            ok_generic, reason_generic = validate_console_command_output("k01 100", raw)
            self.assertTrue(ok_generic, reason_generic)

    def test_02_k01_strict_validator_rejects_false_pass_duplicate_truncated_negative(self) -> None:
        bad_cases = [
            ("legacy_fake_cmd_ret_0", "k01_bench sum=499500\r\ncmd_ret=0\r\n> "),
            (
                "real_header_but_cmd_ret_0",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=0\r\n> ",
            ),
            (
                "negative_cmd_ret",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=-1\r\n> ",
            ),
            (
                "fault_cmd_ret_minus_128",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=-128\r\n> ",
            ),
            (
                "cmd_ret_mismatch_p50",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185566\r\n> ",
            ),
            (
                "nonzero_fail_count",
                "K01_DYN: trials=100 fail=1 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "wrong_trials_count",
                "K01_DYN: trials=10 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "zero_cycles",
                "K01_DYN: trials=100 fail=0 cyc(min=0 p50=0 p95=0 max=0) runs=1\r\ncmd_ret=0\r\n> ",
            ),
            (
                "zero_min_cycle",
                "K01_DYN: trials=100 fail=0 cyc(min=0 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "non_monotonic_min_gt_p50",
                "K01_DYN: trials=100 fail=0 cyc(min=190000 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "non_monotonic_p50_gt_p95",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185620 p95=185612 max=185630) runs=1\r\ncmd_ret=185620\r\n> ",
            ),
            (
                "non_monotonic_p95_gt_max",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185700 max=185616) runs=1\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "zero_runs",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=0\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "duplicate_k01_lines",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\n"
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=2\r\n"
                "cmd_ret=185565\r\n> ",
            ),
            (
                "duplicate_cmd_ret_lines",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\n"
                "cmd_ret=185565\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "truncated_k01_line",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565\r\ncmd_ret=185565\r\n> ",
            ),
            (
                "truncated_missing_prompt",
                "K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=185565\r\n",
            ),
            (
                "reversed_order",
                "cmd_ret=185565\r\nK01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\n> ",
            ),
            (
                "alloc_error_banner",
                "K01_DYN_ERR: host->alloc failed\r\ncmd_ret=-1\r\n> ",
            ),
        ]
        for label, raw in bad_cases:
            ok, _reason, _parsed = validate_k01_command_output(raw, expected_trials=100)
            self.assertFalse(ok, f"K01 validator falsely accepted '{label}': {raw!r}")
            ok_g, _ = validate_console_command_output("k01", raw)
            self.assertFalse(ok_g, f"validate_console_command_output('k01') falsely accepted '{label}'")

    def test_03_touch_led_strict_validator(self) -> None:
        ok, reason, parsed = validate_touch_led_command_output("[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\n> ")
        self.assertTrue(ok, reason)
        self.assertEqual(parsed, {"cmd_ret": 0})

        bad_touch_led = [
            "[app_touch_led] led.rgb call failed\r\ncmd_ret=-5\r\n> ",
            "[app_touch_led] led.rgb call failed\r\ncmd_ret=0\r\n> ",
            "cmd_ret=0\r\n> ",  # missing positive module log marker
            "[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=-1\r\n> ",
            "[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\ncmd_ret=0\r\n> ",
            "cmd_ret=0\r\n[app_touch_led] synced touch -> led.rgb ok\r\n> ",
            "[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\n",
        ]
        for raw in bad_touch_led:
            ok_tl, _, _ = validate_touch_led_command_output(raw)
            self.assertFalse(ok_tl, f"touch_led validator falsely accepted: {raw!r}")

    def _prepare_l0_passed(self, tdir: Path, sess: MockKernelSession) -> tuple[Path, Path]:
        ev_dir = tdir / "ev"
        mod_dir = tdir / "mods"
        mod_dir.mkdir(parents=True)
        populate_stub_modules(mod_dir)
        bm = write_mock_backup_manifest(tdir)
        ref_pt = tdir / "trusted_ref_partition_table.bin"
        r0 = run_l0(
            sess,
            ev_dir,
            expected_elf_sha256=AUTH_ELF_SHA,
            backup_manifest=bm,
            ref_partition_table=ref_pt,
            mode="MOCK",
            hb_interval_s=0.0,
        )
        self.assertTrue(r0.passed, r0.error)
        return ev_dir, mod_dir

    def test_04_l1_named_cleanup_after_k01_compute_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            sess = RecordingFaultSession(
                k01_override="K01_DYN: trials=100 fail=1 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=-1\r\n> "
            )
            ev_dir, mod_dir = self._prepare_l0_passed(tdir, sess)
            r1 = run_l1(sess, ev_dir, expected_elf_sha256=AUTH_ELF_SHA, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r1.passed)
            self.assertIn("k01_bench_compute", r1.error)
            # Strictly NAMED unload of k01_bench only (never empty-name unload-all!)
            self.assertEqual(sess.unload_calls, ["k01_bench"])
            self.assertEqual(sess.slots, {})
            self.assertEqual(sess.services, {})
            cleanup_logs = [entry["content"] for entry in r1.raw_logs if entry["label"] == "cleanup_on_failure"]
            self.assertEqual(len(cleanup_logs), 1)
            self.assertTrue(cleanup_logs[0]["persisted_unchanged"])

    def test_05_l1_named_cleanup_after_mid_driver_chain_failure_and_cleanup_error_surfacing(self) -> None:
        # 5a. Failure on V2 touch_led -> reverse-order named cleanup of all 3 loaded modules
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            sess = RecordingFaultSession(touch_led_fail_on_call=2)
            ev_dir, mod_dir = self._prepare_l0_passed(tdir, sess)
            r1 = run_l1(sess, ev_dir, expected_elf_sha256=AUTH_ELF_SHA, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r1.passed)
            self.assertIn("app_reacquires_and_calls_v2_ok", r1.error)
            # First unload was normal k01_bench; failure cleanup must unload in reverse dependency order
            self.assertEqual(sess.unload_calls, ["k01_bench", "app_touch_led", "gt1151_touch", "ws2812_drv"])
            self.assertTrue(all(bool(nm.strip()) for nm in sess.unload_calls))
            self.assertEqual(sess.slots, {})
            self.assertEqual(sess.services, {})

        # 5b. If cleanup itself encounters a deferred unload error, primary error AND cleanup error are surfaced
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            sess = RecordingFaultSession(touch_led_fail_on_call=1, fail_unload_for={"ws2812_drv"})
            ev_dir, mod_dir = self._prepare_l0_passed(tdir, sess)
            r1 = run_l1(sess, ev_dir, expected_elf_sha256=AUTH_ELF_SHA, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r1.passed)
            self.assertIn("app_calls_v1_service_ok", r1.error)
            self.assertIn("cleanup_errors=", r1.error)
            self.assertIn("ws2812_drv", r1.error)

    def test_06_l1_rv32_module_specs_match_real_sources_and_reject_corrupt_header(self) -> None:
        self.assertEqual(len(l1_builder.L1_MODULE_SPECS), 6)
        name_re = re.compile(r'MDL_MODULE_NAME\("([^"]+)"\)')
        cmd_re = re.compile(r'MDL_MODULE_COMMAND\("([^"]+)"\)')

        for spec in l1_builder.L1_MODULE_SPECS:
            src = (REPO_ROOT / spec.source_rel).read_text(encoding="utf-8")
            nm = name_re.search(src)
            cm = cmd_re.search(src)
            self.assertIsNotNone(nm, f"Missing MDL_MODULE_NAME in {spec.source_rel}")
            self.assertIsNotNone(cm, f"Missing MDL_MODULE_COMMAND in {spec.source_rel}")
            self.assertEqual(nm.group(1), spec.expected_module_name)
            self.assertEqual(cm.group(1), spec.expected_cmd_name)

        # Verify binary validator accepts valid RV32 header and rejects wrong arch / bad CRC / wrong name
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            spec = l1_builder.L1_MODULE_SPECS[0]
            payload = b"\x13\x00\x00\x00" * 4
            crc = zlib.crc32(payload) & 0xFFFFFFFF

            def write_img(fname: str, *, abi: int = 10, arch: int = 2, crc_v: int = crc, name: str = "k01_bench", cmd: str = "k01") -> Path:
                hdr = bytearray(96)
                struct.pack_into("<IHHI", hdr, 0, l1_builder.MDL_MAGIC, abi, arch, crc_v)
                hdr[56 : 56 + len(cmd)] = cmd.encode("ascii")
                hdr[72 : 72 + len(name)] = name.encode("ascii")
                p = tdir / fname
                p.write_bytes(bytes(hdr) + payload)
                return p

            good = write_img("good.mdl")
            info = l1_builder.verify_mdl_against_spec(good, spec)
            self.assertEqual(info["module_name"], "k01_bench")
            self.assertEqual(info["cmd_name"], "k01")

            with self.assertRaises(ValueError):
                l1_builder.verify_mdl_against_spec(write_img("bad_arch.mdl", arch=1), spec)
            with self.assertRaises(ValueError):
                l1_builder.verify_mdl_against_spec(write_img("bad_crc.mdl", crc_v=crc ^ 1), spec)
            with self.assertRaises(ValueError):
                l1_builder.verify_mdl_against_spec(write_img("bad_name.mdl", name="wrong"), spec)


if __name__ == "__main__":
    unittest.main()
