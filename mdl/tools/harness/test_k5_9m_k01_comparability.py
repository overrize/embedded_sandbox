#!/usr/bin/env python3
"""K5.9-M Offline Positive & Negative Tests for K01 Comparability Audit & Evidence Aggregator.

Strictly offline (zero serial/COM7 access, zero `.agents/` reads, zero firmware edits):
  T01: Live source comparability audit across all 4 K01 implementations
       (Static C, LuatOS, MicroPython, Dynamic MDL).
  T02: MDL-only valid HIL A/B ingestion -> missing LuatOS/MPY marked NOT_MEASURED,
       5 latency scopes strictly separated, ratios/verdicts withheld.
  T03: Desktop interpreters NEVER impersonate MCU (`DESKTOP_NON_MCU_NOT_COMPARABLE`
       with `ratio=None`); forged `is_board_mcu=True` on desktop platform REJECTED.
  T04: Same-SoC & same-clock MCU evidence (including JSON inside raw serial logs)
       produces strictly scope-separated execution & on-device load/import ratios.
  T05: Different SoC, different CPU MHz, or missing version/clock/platform metadata
       withholds speedup ratios and PASS verdicts (`NOT_EVALUATED_NOT_COMPARABLE`).
  T06: Tamper & integrity negatives fail closed (MOCK MDL report, JSONL SHA256
       mismatch, missing/failed/non-contiguous rows, summary p50 tamper, bad digest,
       incomplete timed_batches < 100, non-monotonic timings).
  T07: CLI end-to-end exit codes and static offline safety (zero `.agents/` / `serial`).
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
P4_DIR = REPO_ROOT / "mdl" / "tests" / "bench" / "k01_cross_runtime"
if str(P4_DIR) not in sys.path:
    sys.path.insert(0, str(P4_DIR))

import summarize_k01_evidence as k01_sum  # noqa: E402


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_mdl_ab_bundle(
    base_dir: Path,
    *,
    mode: str = "HIL",
    rounds: int = 20,
    k01_trials: int = 100,
    adaptive_host_ms: float = 30.017,
    legacy_host_ms: float = 233.885,
    board_load_us: int = 1260,
    k01_p50_cyc: int = 185565,
    tamper_jsonl_sha: bool = False,
    tamper_report_p50: bool = False,
    drop_last_row: bool = False,
    fail_row_index: int = 0,
) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    arms_meta: dict[str, Any] = {}
    for arm, hms in (("legacy", legacy_host_ms), ("adaptive", adaptive_host_ms)):
        arm_dir = base_dir / arm
        arm_dir.mkdir(parents=True, exist_ok=True)
        jp = arm_dir / "rounds.jsonl"
        lines: list[str] = []
        n_rows = rounds - 1 if (drop_last_row and arm == "adaptive") else rounds
        for r in range(1, n_rows + 1):
            row = {
                "arm": arm,
                "round": r,
                "timestamp_utc": "2026-12-19T03:37:11Z",
                "module_name": "k01_bench",
                "module_crc32": "0xD2B1EAB8",
                "persist": False,
                "frame_bytes": 2347,
                "theoretical_min_wire_ms": 25.466,
                "host_load_ms": hms,
                "host_tx_write_flush_ms": 25.5,
                "host_rx_wait_ms": round(hms - 25.5, 3),
                "host_load_read_calls": 2,
                "board_load_us": board_load_us,
                "board_load_ms": round(board_load_us / 1000.0, 3),
                "cmd_ms": 12.0,
                "unload_ms": 4.0,
                "round_core_ms": round(hms + 16.0, 3),
                "k01_p50_cyc": k01_p50_cyc,
                "ok": not (fail_row_index == r and arm == "adaptive"),
                "error": "",
            }
            lines.append(json.dumps(row))
        jp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sha = _sha256_file(jp)
        if tamper_jsonl_sha and arm == "adaptive":
            sha = "0" * 64
        rep_p50 = (hms + 5.0) if (tamper_report_p50 and arm == "adaptive") else hms
        arms_meta[arm] = {
            "read_mode": arm,
            "rounds_completed": rounds,
            "host_load_ms": {"count": rounds, "min": hms, "p50": rep_p50, "p95": hms, "max": hms},
            "board_load_ms": {"count": rounds, "min": 1.26, "p50": 1.26, "p95": 1.26, "max": 1.26},
            "rounds_jsonl": str(jp),
            "rounds_jsonl_sha256": sha,
        }

    report = {
        "schema_version": "k5.9-l-k01-load-ab-v1",
        "stage": "K01_LOAD_AB",
        "mode": mode,
        "run_id": "hil-20261219T031213Z-ae4fa6d0",
        "device_mac": "aa:bb:cc:dd:ee:01",
        "firmware": {"app_elf_sha256": "de28a8063aaf766a"},
        "passed": True,
        "hil_verified": (mode == "HIL"),
        "hil_k01_load_ab_accepted": (mode == "HIL"),
        "rounds_per_arm": rounds,
        "k01_trials": k01_trials,
        "baud": 921600,
        "arms": arms_meta,
    }
    rp = base_dir / "k01_load_ab_report.json"
    rp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return rp


def make_interpreter_json(
    *,
    kind: str,
    is_board_mcu: bool = True,
    execution_env: str | None = None,
    platform: str = "esp32",
    exec_p50_us: float = 28994.55,
    cold_import_us: float = 2520.0,
    warm_reload_us: float = 1900.0,
    timed_batches: int = 100,
    warmup_batches: int = 10,
    observed_digests: list[int] | None = None,
    fail_count: int = 0,
    logging_excluded: bool = True,
    non_monotonic: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    obs = observed_digests if observed_digests is not None else [59650, 18762, 47994, 21952]
    if kind == "luatos":
        env = execution_env or ("BOARD_LUATOS_MCU" if is_board_mcu else "DESKTOP_LUA_INTERPRETER")
        obj: dict[str, Any] = {
            "runtime": "luatos_lua",
            "lua_version": "Lua 5.3",
            "execution_env": env,
            "is_board_mcu": is_board_mcu,
            "batch_n": 4096,
            "warmup_batches": warmup_batches,
            "timed_batches": timed_batches,
            "logging_excluded_from_timing": logging_excluded,
            "import_timing_us": {
                "cold_import_us": cold_import_us,
                "warm_reload_us": warm_reload_us,
                "heap_delta_bytes": 4096,
            },
            "seeds": [0, 1, 17, 8191],
            "expected_digests": [59650, 18762, 47994, 21952],
            "observed_digests": obs,
            "digest_ok": (fail_count == 0 and obs == [59650, 18762, 47994, 21952]),
            "fail_count": fail_count,
            "steady_state_batch_us": {
                "min": exec_p50_us + 500.0 if non_monotonic else exec_p50_us * 0.98,
                "avg": exec_p50_us,
                "p50": exec_p50_us,
                "p95": exec_p50_us * 1.02,
                "max": exec_p50_us * 1.05,
            },
        }
    else:
        env = execution_env or ("BOARD_MICROPYTHON_MCU" if is_board_mcu else "DESKTOP_CPYTHON_INTERPRETER")
        obj = {
            "runtime": "micropython" if (is_board_mcu or "MICROPYTHON" in env) else "cpython_running_mpy_sample",
            "implementation": "micropython" if (is_board_mcu or "MICROPYTHON" in env) else "cpython",
            "platform": platform,
            "execution_env": env,
            "is_board_mcu": is_board_mcu,
            "batch_n": 4096,
            "warmup_batches": warmup_batches,
            "timed_batches": timed_batches,
            "logging_excluded_from_timing": logging_excluded,
            "import_timing_us": {
                "cold_import_us": cold_import_us,
                "warm_reload_us": warm_reload_us,
                "heap_delta_bytes": 2048,
            },
            "seeds": [0, 1, 17, 8191],
            "expected_digests": [59650, 18762, 47994, 21952],
            "observed_digests": obs,
            "digest_ok": (fail_count == 0 and obs == [59650, 18762, 47994, 21952]),
            "fail_count": fail_count,
            "steady_state_batch_us": {
                "min": exec_p50_us + 500.0 if non_monotonic else exec_p50_us * 0.98,
                "avg": exec_p50_us,
                "p50": exec_p50_us,
                "p95": exec_p50_us * 1.02,
                "max": exec_p50_us * 1.05,
            },
        }
    if extra:
        obj.update(extra)
    return obj


class TestK59MK01Comparability(unittest.TestCase):
    def test_01_live_source_comparability_audit(self) -> None:
        audit = k01_sum.audit_k01_comparability()
        self.assertTrue(audit["workload_algorithm_identical"])
        self.assertTrue(audit["seeds_and_expected_aligned"])
        self.assertTrue(audit["logging_excluded_from_timed_brackets_all_4"])
        diffs = {d["id"]: d for d in audit["verified_differences"]}
        for req_id in (
            "DIFF_CLIP_INLINING",
            "DIFF_MDL_INDIRECT_CALL",
            "DIFF_TIMING_CLOCK_UNITS",
            "DIFF_MODULE_INIT_SELF_TEST",
            "DIFF_PRETIMED_WARMUP_AND_FAIL_COUNT",
            "DIFF_PERCENTILE_METHOD",
            "DIFF_IMPORT_CACHE_AND_LOAD_SCOPES",
        ):
            self.assertIn(req_id, diffs)
            self.assertTrue(diffs[req_id]["detected"], f"{req_id} must be detected in repo sources")

    def test_02_mdl_only_with_missing_interpreters_marks_not_measured_and_withholds_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = make_mdl_ab_bundle(Path(td) / "ab")
            res = k01_sum.summarize_k01_evidence(
                mdl_ab_report=rp,
                mdl_soc="ESP32-S31",
                mdl_cpu_mhz=320.0,
            )
            self.assertTrue(res["inputs_integrity_ok"])
            mdl = res["baselines"]["mdl_dynamic_rv32"]
            self.assertEqual(mdl["status"], "VERIFIED_BOARD_MCU")
            self.assertEqual(mdl["separated_scopes"]["board_load_us"]["p50"], 1260.0)
            self.assertEqual(mdl["separated_scopes"]["serial_host_load_ms_adaptive"]["p50"], 30.017)
            self.assertEqual(mdl["separated_scopes"]["serial_host_load_ms_legacy"]["p50"], 233.885)
            self.assertEqual(mdl["separated_scopes"]["save_to_effective_ms"], "NOT_MEASURED_IN_K01_AB")
            self.assertAlmostEqual(mdl["separated_scopes"]["steady_state_exec_us"]["p50_us"], 579.891, places=3)

            self.assertEqual(res["baselines"]["luatos_lua"]["status"], "NOT_MEASURED")
            self.assertEqual(res["baselines"]["micropython"]["status"], "NOT_MEASURED")
            for pair in ("mdl_vs_luatos", "mdl_vs_micropython"):
                cmp_p = res["comparisons"][pair]
                self.assertFalse(cmp_p["comparable"])
                self.assertEqual(cmp_p["target_verdict"], "NOT_EVALUATED_MISSING_BASELINE")
                self.assertIsNone(cmp_p["execution_comparison"]["speedup_ratio_other_over_mdl"])
                self.assertIsNone(cmp_p["on_device_load_vs_import_comparison"]["speedup_ratio_other_over_mdl"])

    def test_03_desktop_interpreters_never_impersonate_mcu_and_never_emit_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rp = make_mdl_ab_bundle(d / "ab")
            mpy_desk = d / "mpy_desktop.json"
            mpy_desk.write_text(
                json.dumps(make_interpreter_json(kind="micropython", is_board_mcu=False, platform="win32")),
                encoding="utf-8",
            )
            lua_desk = d / "lua_desktop.json"
            lua_desk.write_text(
                json.dumps(make_interpreter_json(kind="luatos", is_board_mcu=False)),
                encoding="utf-8",
            )

            res = k01_sum.summarize_k01_evidence(
                mdl_ab_report=rp,
                mdl_soc="ESP32-S31",
                mdl_cpu_mhz=320.0,
                luatos_json=lua_desk,
                luatos_soc="ESP32-S31",
                luatos_cpu_mhz=320.0,
                mpy_json=mpy_desk,
                mpy_soc="ESP32-S31",
                mpy_cpu_mhz=320.0,
                mpy_version="3.12",
            )
            self.assertTrue(res["inputs_integrity_ok"])
            self.assertEqual(res["baselines"]["luatos_lua"]["status"], "DESKTOP_NON_MCU_NOT_COMPARABLE")
            self.assertEqual(res["baselines"]["micropython"]["status"], "DESKTOP_NON_MCU_NOT_COMPARABLE")
            for pair in ("mdl_vs_luatos", "mdl_vs_micropython"):
                self.assertFalse(res["comparisons"][pair]["comparable"])
                self.assertEqual(res["comparisons"][pair]["target_verdict"], "NOT_EVALUATED_NOT_COMPARABLE")
                self.assertIsNone(res["comparisons"][pair]["execution_comparison"]["speedup_ratio_other_over_mdl"])

            # Forged is_board_mcu=True on win32 desktop -> MUST fail integrity!
            forged = d / "forged_mpy.json"
            forged.write_text(
                json.dumps(
                    make_interpreter_json(
                        kind="micropython",
                        is_board_mcu=True,
                        execution_env="BOARD_MICROPYTHON_MCU",
                        platform="win32",
                    )
                ),
                encoding="utf-8",
            )
            res_bad = k01_sum.summarize_k01_evidence(
                mdl_ab_report=rp,
                mdl_soc="ESP32-S31",
                mdl_cpu_mhz=320.0,
                mpy_json=forged,
                mpy_soc="ESP32-S31",
                mpy_cpu_mhz=320.0,
                mpy_version="1.24",
            )
            self.assertFalse(res_bad["inputs_integrity_ok"])
            self.assertEqual(res_bad["baselines"]["micropython"]["status"], "INVALID_EVIDENCE")
            self.assertFalse(res_bad["comparisons"]["mdl_vs_micropython"]["comparable"])

    def test_04_same_soc_and_clock_mcu_comparison_emits_scope_separated_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rp = make_mdl_ab_bundle(d / "ab", board_load_us=1260, k01_p50_cyc=185565)
            # Wrap interpreter JSON inside realistic UART boot logs to test log extraction!
            lua_p = d / "luatos_uart.log"
            lua_p.write_text(
                "[I/main] LuatOS boot ok\n"
                + json.dumps(make_interpreter_json(kind="luatos", is_board_mcu=True, exec_p50_us=57989.1, cold_import_us=3780.0))
                + "\n[I/main] done\n",
                encoding="utf-8",
            )
            mpy_p = d / "mpy_uart.log"
            mpy_p.write_text(
                "MicroPython v1.24.0 on esp32\n"
                + json.dumps(make_interpreter_json(kind="micropython", is_board_mcu=True, exec_p50_us=28994.55, cold_import_us=2520.0))
                + "\n>>> \n",
                encoding="utf-8",
            )

            res = k01_sum.summarize_k01_evidence(
                mdl_ab_report=rp,
                mdl_soc="ESP32-S31",
                mdl_cpu_mhz=320.0,
                luatos_json=lua_p,
                luatos_soc="esp32s31",  # normalized matching
                luatos_cpu_mhz=320.0,
                luatos_script_format="lua",
                mpy_json=mpy_p,
                mpy_soc="ESP32-S31",
                mpy_cpu_mhz=320.0,
                mpy_version="1.24.0",
                mpy_script_format="mpy",
            )
            self.assertTrue(res["inputs_integrity_ok"])
            c_lua = res["comparisons"]["mdl_vs_luatos"]
            c_mpy = res["comparisons"]["mdl_vs_micropython"]
            self.assertTrue(c_lua["comparable"])
            self.assertTrue(c_mpy["comparable"])
            self.assertEqual(c_lua["target_verdict"], "COMPARABLE_SAME_SOC_AND_CLOCK_MEASURED")
            self.assertAlmostEqual(c_lua["execution_comparison"]["speedup_ratio_other_over_mdl"], 100.0, places=1)
            self.assertAlmostEqual(c_lua["on_device_load_vs_import_comparison"]["speedup_ratio_other_over_mdl"], 3.0, places=2)
            self.assertAlmostEqual(c_mpy["execution_comparison"]["speedup_ratio_other_over_mdl"], 50.0, places=1)
            self.assertAlmostEqual(c_mpy["on_device_load_vs_import_comparison"]["speedup_ratio_other_over_mdl"], 2.0, places=2)
            self.assertEqual(
                c_mpy["non_comparable_scopes_excluded_from_ratios"]["mdl_save_to_effective_ms"],
                "NOT_MEASURED_IN_K01_AB",
            )

    def test_05_different_soc_or_clock_or_missing_metadata_refuses_ratios(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rp = make_mdl_ab_bundle(d / "ab")
            mpy_p = d / "mpy_mcu.json"
            mpy_p.write_text(json.dumps(make_interpreter_json(kind="micropython", is_board_mcu=True)), encoding="utf-8")

            cases = [
                ("diff_soc", {"mpy_soc": "ESP32-S3", "mpy_cpu_mhz": 320.0, "mpy_version": "1.24"}),
                ("diff_mhz", {"mpy_soc": "ESP32-S31", "mpy_cpu_mhz": 240.0, "mpy_version": "1.24"}),
                ("missing_version", {"mpy_soc": "ESP32-S31", "mpy_cpu_mhz": 320.0, "mpy_version": None}),
                ("missing_mhz", {"mpy_soc": "ESP32-S31", "mpy_cpu_mhz": None, "mpy_version": "1.24"}),
            ]
            for label, kw in cases:
                with self.subTest(case=label):
                    res = k01_sum.summarize_k01_evidence(
                        mdl_ab_report=rp,
                        mdl_soc="ESP32-S31",
                        mdl_cpu_mhz=320.0,
                        mpy_json=mpy_p,
                        **kw,
                    )
                    cmp_m = res["comparisons"]["mdl_vs_micropython"]
                    self.assertFalse(cmp_m["comparable"], label)
                    self.assertEqual(cmp_m["target_verdict"], "NOT_EVALUATED_NOT_COMPARABLE", label)
                    self.assertIsNone(cmp_m["execution_comparison"]["speedup_ratio_other_over_mdl"], label)
                    self.assertIsNone(cmp_m["on_device_load_vs_import_comparison"]["speedup_ratio_other_over_mdl"], label)

    def test_06_integrity_and_tamper_negatives_fail_closed(self) -> None:
        # MDL A/B tamper cases
        mdl_bad_cases = [
            ("mock_mode", {"mode": "MOCK"}),
            ("tamper_jsonl_sha", {"tamper_jsonl_sha": True}),
            ("tamper_report_p50", {"tamper_report_p50": True}),
            ("drop_last_row", {"drop_last_row": True}),
            ("failed_row", {"fail_row_index": 3}),
        ]
        for label, kw in mdl_bad_cases:
            with self.subTest(mdl_case=label), tempfile.TemporaryDirectory() as td:
                rp = make_mdl_ab_bundle(Path(td) / "ab", **kw)
                res = k01_sum.summarize_k01_evidence(mdl_ab_report=rp, mdl_soc="ESP32-S31", mdl_cpu_mhz=320.0)
                self.assertFalse(res["inputs_integrity_ok"], label)
                self.assertEqual(res["baselines"]["mdl_dynamic_rv32"]["status"], "INVALID_OR_NON_MCU", label)

        # Interpreter tamper / incomplete cases
        interp_bad_cases = [
            ("wrong_digest", {"observed_digests": [1, 2, 3, 4]}),
            ("nonzero_fail", {"fail_count": 1}),
            ("too_few_trials", {"timed_batches": 10}),
            ("logging_included", {"logging_excluded": False}),
            ("non_monotonic", {"non_monotonic": True}),
        ]
        for label, kw in interp_bad_cases:
            with self.subTest(interp_case=label), tempfile.TemporaryDirectory() as td:
                d = Path(td)
                p = d / "bad.json"
                p.write_text(json.dumps(make_interpreter_json(kind="luatos", is_board_mcu=True, **kw)), encoding="utf-8")
                res = k01_sum.summarize_k01_evidence(
                    luatos_json=p, luatos_soc="ESP32-S31", luatos_cpu_mhz=320.0
                )
                self.assertFalse(res["inputs_integrity_ok"], label)
                self.assertEqual(res["baselines"]["luatos_lua"]["status"], "INVALID_EVIDENCE", label)

    def test_07_cli_end_to_end_and_static_offline_safety(self) -> None:
        src = (P4_DIR / "summarize_k01_evidence.py").read_text(encoding="utf-8")
        self.assertNotIn("import serial", src)
        self.assertNotIn("SerialKernelSession", src)
        # Never automatically accesses .agents/
        code_body = src.split("from __future__", 1)[1]
        self.assertNotIn(".agents", code_body)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rp = make_mdl_ab_bundle(d / "ab")
            out_json = d / "summary.json"
            rc = k01_sum.main(
                [
                    "--mdl-ab-report", str(rp),
                    "--mdl-soc", "ESP32-S31",
                    "--mdl-cpu-mhz", "320",
                    "--out", str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            loaded = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(loaded["inputs_integrity_ok"])
            self.assertFalse(loaded["serial_port_opened"])
            self.assertEqual(loaded["baselines"]["luatos_lua"]["status"], "NOT_MEASURED")

            # Tampered input -> non-zero exit code 1
            rp_bad = make_mdl_ab_bundle(d / "ab_bad", tamper_jsonl_sha=True)
            rc_bad = k01_sum.main(["--mdl-ab-report", str(rp_bad), "--mdl-soc", "ESP32-S31", "--mdl-cpu-mhz", "320"])
            self.assertEqual(rc_bad, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
