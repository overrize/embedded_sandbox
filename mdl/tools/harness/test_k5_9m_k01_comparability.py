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
import math
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
P4_DIR = REPO_ROOT / "mdl" / "tests" / "bench" / "k01_cross_runtime"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
for _p in (str(P4_DIR), str(HIL_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hil_common  # noqa: E402
import run_hil_k01_load_ab as k01_ab  # noqa: E402
import summarize_k01_evidence as k01_sum  # noqa: E402


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_mdl_ab_bundle(
    base_dir: Path,
    *,
    mode: str = "HIL",
    rounds: int = 20,
    k01_trials: int = 100,
    module_crc32: str = "0xA1B2C3D4",  # Deliberately non-hardcoded arbitrary valid CRC32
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
    b_ms = round(board_load_us / 1000.0, 3)
    for arm, hms in (("legacy", legacy_host_ms), ("adaptive", adaptive_host_ms)):
        arm_dir = base_dir / arm
        arm_dir.mkdir(parents=True, exist_ok=True)
        jp = arm_dir / "rounds.jsonl"
        lines: list[str] = []
        n_rows = rounds - 1 if (drop_last_row and arm == "adaptive") else rounds
        tx_ms = 25.5
        rx_ms = round(hms - tx_ms, 3)
        cmd_ms = 12.0
        unload_ms = 4.0
        core_ms = round(hms + cmd_ms + unload_ms, 3)
        for r in range(1, n_rows + 1):
            row = {
                "arm": arm,
                "round": r,
                "timestamp_utc": "2026-12-19T03:37:11Z",
                "module_name": "k01_bench",
                "module_crc32": module_crc32,
                "persist": False,
                "frame_bytes": 2347,
                "theoretical_min_wire_ms": 25.466,
                "host_load_ms": hms,
                "host_tx_write_flush_ms": tx_ms,
                "host_rx_wait_ms": rx_ms,
                "host_load_read_calls": 2,
                "board_load_us": board_load_us,
                "board_load_ms": b_ms,
                "cmd_ms": cmd_ms,
                "unload_ms": unload_ms,
                "round_core_ms": core_ms,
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

        def _dist(val: float, p50_override: float | None = None) -> dict[str, Any]:
            p50v = val if p50_override is None else p50_override
            return {"count": rounds, "min": val, "p50": p50v, "p95": val, "p99": val, "max": val}

        arms_meta[arm] = {
            "read_mode": arm,
            "rounds_completed": rounds,
            "frame_bytes": 2347,
            "theoretical_min_wire_ms": 25.466,
            "host_load_ms": _dist(hms, rep_p50),
            "host_tx_write_flush_ms": _dist(tx_ms),
            "host_rx_wait_ms": _dist(rx_ms),
            "host_load_read_calls": _dist(2.0),
            "board_load_ms": _dist(b_ms),
            "cmd_ms": _dist(cmd_ms),
            "unload_ms": _dist(unload_ms),
            "round_core_ms": _dist(core_ms),
            "rounds_jsonl": str(jp),
            "rounds_jsonl_sha256": sha,
        }

    leg_core = round(legacy_host_ms + 16.0, 3)
    adp_core = round(adaptive_host_ms + 16.0, 3)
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
        "checks": [
            {"name": "ab_k01_mdl_verified", "passed": True, "detail": {"header_crc32": module_crc32}},
        ],
        "rounds_per_arm": rounds,
        "k01_trials": k01_trials,
        "baud": 921600,
        "arms": arms_meta,
        "comparison": {
            "host_load_p50_legacy_ms": legacy_host_ms,
            "host_load_p50_adaptive_ms": adaptive_host_ms,
            "host_load_p50_delta_ms": round(adaptive_host_ms - legacy_host_ms, 3),
            "round_core_p50_legacy_ms": leg_core,
            "round_core_p50_adaptive_ms": adp_core,
            "round_core_p50_delta_ms": round(adp_core - leg_core, 3),
        },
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

    def test_08_k59m1_real_producer_compat_and_codex_four_negatives(self) -> None:
        """Generate a real bundle via run_hil_k01_load_ab.run_k01_load_ab() and test all 4 Codex negatives."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev_dir = root / "l1_ev"
            mods_dir = root / "mods"
            out_dir = root / "ab_out"
            ev_dir.mkdir()
            mods_dir.mkdir()

            # Build synthetic k01_bench.mdl with arbitrary valid CRC (never hardcoded!)
            payload = b"\x13\x00\x00\x00" * 64 + b"K59M1"
            crc_val = zlib.crc32(payload) & 0xFFFFFFFF
            hdr = bytearray(96)
            struct.pack_into("<IHHI", hdr, 0, 0x304C444D, 10, 2, crc_val)
            hdr[56:59] = b"k01"
            hdr[72:81] = b"k01_bench"
            (mods_dir / "k01_bench.mdl").write_bytes(bytes(hdr) + payload)

            snap = {
                "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
                "persisted_modules": [
                    {"name": "app_handwrite", "stored_bytes": 4096, "crc32": "0x11111111"},
                    {"name": "app_rgb_lab", "stored_bytes": 4096, "crc32": "0x22222222"},
                    {"name": "smart_pad", "stored_bytes": 4096, "crc32": "0x33333333"},
                ],
            }
            (ev_dir / "hil_l1_report.json").write_text(
                json.dumps(
                    {
                        "stage": "L1",
                        "port": "COM7",
                        "mode": "MOCK",
                        "run_id": "hil-20261219T031213Z-ae4fa6d0",
                        "device_mac": "aa:bb:cc:dd:ee:01",
                        "firmware": {"app_elf_sha256": "de28a8063aaf766a"},
                        "passed": True,
                        "checks": [
                            {"name": "mdl_store_unchanged_after_l1", "passed": True, "detail": {"before": snap, "after": snap}}
                        ],
                        "raw_logs": [{"label": "json_end", "content": snap}],
                    }
                ),
                encoding="utf-8",
            )

            class MiniProducerSession:
                def __init__(self, arm_mode: str) -> None:
                    self.read_mode = arm_mode
                    self.loaded = False
                    self.up = 10000
                    self.last_mdlc_timing: dict[str, Any] = {}

                def close(self) -> None:
                    pass

                def mdlc_load(self, img: bytes, persist: bool = False, timeout_s: float = 10.0):
                    import time as _t
                    _t.sleep(0.002)
                    self.loaded = True
                    self.up += 10
                    self.last_mdlc_timing = {"tx_write_flush_ms": 1.0, "rx_wait_ms": 1.0, "read_calls": 2}
                    return True, "ok"

                def mdlc_unload(self, name: str, timeout_s: float = 5.0):
                    import time as _t
                    _t.sleep(0.001)
                    self.loaded = False
                    self.up += 5
                    return True, "ok"

                def mdlc_status(self, timeout_s: float = 5.0):
                    return {}

                def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
                    self.up += 5
                    if cmd.strip() == "irqs":
                        return "0 active IRQ routes\r\n> "
                    return (
                        "K01_DYN: trials=100 fail=0 cyc(min=185000 p50=185597 p95=185620 max=185640) runs=1\r\n"
                        "cmd_ret=185597\r\n> "
                    )

                def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
                    self.up += 5
                    slots = (
                        [
                            {
                                "i": 0,
                                "state": "RUNNING",
                                "name": "k01_bench",
                                "cmd": "k01",
                                "text": 0x40800000,
                                "alloc_bytes": 4096,
                                "crc32": f"0x{crc_val:08X}",
                                "persisted": False,
                                "load_us": 1260,
                                "claims": 0,
                                "task_active": True,
                                "retire_pending": False,
                                "events": {"delivered": 0, "lost": 0},
                            }
                        ]
                        if self.loaded
                        else []
                    )
                    return {
                        "abi": 10,
                        "arch": 2,
                        "build": "esp32s31_kernel-safe-boot",
                        "kernel_profile": "minimal-safe-boot",
                        "safe_boot": True,
                        "auto_restore": False,
                        "persist_write": False,
                        "app_elf_sha256": "de28a8063aaf766a",
                        "uptime_ms": self.up,
                        "heartbeat_1khz": {"ticks": self.up, "min_us": 995, "max_us": 1005, "over_1100us": 0},
                        "boot_memory": {"iram_exec_free": 180000, "iram_exec_largest": 160000, "dram_free": 200000, "psram_free": 8000000},
                        "memory_regions": {
                            "iram": {"total_bytes": 262144, "free_bytes": 180000, "largest_block_bytes": 160000},
                            "dram": {"total_bytes": 262144, "free_bytes": 200000, "largest_block_bytes": 180000},
                            "dma": {"total_bytes": 131072, "free_bytes": 120000, "largest_block_bytes": 100000},
                            "psram": {"total_bytes": 8388608, "free_bytes": 8000000, "largest_block_bytes": 7900000},
                            "flash_persist": {"total_bytes": 262144, "free_bytes": 249856, "largest_block_bytes": 249856},
                        },
                        "slots": slots,
                        "services": [],
                        "persisted_modules": list(snap["persisted_modules"]),
                        "persist_bank": dict(snap["persist_bank"]),
                        "rpc_pool": {"cap": 16, "in_use": 0, "hwm": 0, "total": 0, "late": 0, "exhausted": 0},
                        "deferred_reclaim": {"cap": 8, "pending": 0, "reserved": 0, "in_slot_retiring": 0, "total": 0, "recovered": 0, "overflows": 0, "items": []},
                        "fault": None,
                    }

            ab_rep = k01_ab.run_k01_load_ab(
                lambda m: MiniProducerSession(m),
                ev_dir,
                out_dir,
                rounds=3,
                run_id="hil-20261219T031213Z-ae4fa6d0",
                device_mac="aa:bb:cc:dd:ee:01",
                expected_elf_sha256="de28a8063aaf766a",
                modules_dir=mods_dir,
                mode="MOCK",
            )
            self.assertTrue(ab_rep["passed"], ab_rep["error"])
            iso_dir = Path(ab_rep["isolated_output_dir"])
            rp = iso_dir / "k01_load_ab_report.json"

            # Promote test copy to HIL so ingest_mdl_ab_evidence exercises the real producer format!
            raw_rep = json.loads(rp.read_text(encoding="utf-8"))
            raw_rep["mode"] = "HIL"
            raw_rep["hil_verified"] = True
            raw_rep["hil_k01_load_ab_accepted"] = True
            rp.write_text(json.dumps(raw_rep, indent=2), encoding="utf-8")

            leg_j = iso_dir / "legacy" / "rounds.jsonl"
            adp_j = iso_dir / "adaptive" / "rounds.jsonl"
            ok_ev = k01_sum.ingest_mdl_ab_evidence(
                rp, adaptive_jsonl=adp_j, legacy_jsonl=leg_j, soc="ESP32-S31", cpu_mhz=320.0
            )
            self.assertEqual(ok_ev["status"], "VERIFIED_BOARD_MCU", ok_ev["errors"])
            self.assertTrue(ok_ev["valid"])
            self.assertEqual(ok_ev["errors"], [])

            # Valid LuatOS MCU file to verify bad MDL inputs NEVER produce speedup ratios!
            lua_mcu = root / "lua_mcu.json"
            lua_mcu.write_text(json.dumps(make_interpreter_json(kind="luatos", is_board_mcu=True)), encoding="utf-8")

            # Codex 4 exact rejection cases on fresh copies of the real producer bundle!
            def _run_mutated(case_name: str, mutator) -> None:
                cdir = root / f"case_{case_name}"
                (cdir / "legacy").mkdir(parents=True)
                (cdir / "adaptive").mkdir(parents=True)
                c_rp = cdir / "k01_load_ab_report.json"
                c_leg = cdir / "legacy" / "rounds.jsonl"
                c_adp = cdir / "adaptive" / "rounds.jsonl"
                c_leg.write_bytes(leg_j.read_bytes())
                c_adp.write_bytes(adp_j.read_bytes())
                c_rep = json.loads(rp.read_text(encoding="utf-8"))
                mutator(c_rep, c_adp, c_leg)
                c_rp.write_text(json.dumps(c_rep, indent=2), encoding="utf-8")

                ev = k01_sum.ingest_mdl_ab_evidence(
                    c_rp, adaptive_jsonl=c_adp, legacy_jsonl=c_leg, soc="ESP32-S31", cpu_mhz=320.0
                )
                self.assertFalse(ev["valid"], f"case '{case_name}' MUST be rejected")
                self.assertNotEqual(ev["status"], "VERIFIED_BOARD_MCU", case_name)
                self.assertTrue(len(ev["errors"]) >= 1, case_name)

                summary = k01_sum.summarize_k01_evidence(
                    mdl_ab_report=c_rp,
                    mdl_adaptive_jsonl=c_adp,
                    mdl_legacy_jsonl=c_leg,
                    mdl_soc="ESP32-S31",
                    mdl_cpu_mhz=320.0,
                    luatos_json=lua_mcu,
                    luatos_soc="ESP32-S31",
                    luatos_cpu_mhz=320.0,
                )
                self.assertFalse(summary["inputs_integrity_ok"], case_name)
                self.assertFalse(summary["comparisons"]["mdl_vs_luatos"]["comparable"], case_name)
                self.assertIsNone(
                    summary["comparisons"]["mdl_vs_luatos"]["execution_comparison"]["speedup_ratio_other_over_mdl"],
                    case_name,
                )

            # Case ①: delete arms.adaptive.rounds_jsonl_sha256
            def mut_del_sha(rep, adp, leg):
                del rep["arms"]["adaptive"]["rounds_jsonl_sha256"]

            # Case ②: adaptive module_crc32 changed to 0x12345678 (differs from legacy) + recomputed SHA
            def mut_diff_crc(rep, adp, leg):
                rows = [json.loads(ln) for ln in adp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for r in rows:
                    r["module_crc32"] = "0x12345678"
                adp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                rep["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp)

            # Case ③: every adaptive row arm changed to "legacy" + recomputed SHA
            def mut_wrong_arm(rep, adp, leg):
                rows = [json.loads(ln) for ln in adp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for r in rows:
                    r["arm"] = "legacy"
                adp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                rep["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp)

            # Case ④: every adaptive row module_name changed to "not_k01" + recomputed SHA
            def mut_wrong_mod(rep, adp, leg):
                rows = [json.loads(ln) for ln in adp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for r in rows:
                    r["module_name"] = "not_k01"
                adp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                rep["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp)

            for nm, fn in (
                ("1_deleted_sha256", mut_del_sha),
                ("2_cross_arm_crc_mismatch", mut_diff_crc),
                ("3_row_arm_mismatch", mut_wrong_arm),
                ("4_row_module_name_mismatch", mut_wrong_mod),
            ):
                with self.subTest(codex_case=nm):
                    _run_mutated(nm, fn)

    def test_09_k59m1_missing_fields_stat_mismatches_and_non_finite_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # A. Missing arm, missing summary stats, wrong rounds_completed, stat mismatch, bad CRC format
            def _check_bad_bundle(label: str, mutator) -> None:
                bdir = root / label
                rp = make_mdl_ab_bundle(bdir, rounds=5)
                adp = bdir / "adaptive" / "rounds.jsonl"
                rep = json.loads(rp.read_text(encoding="utf-8"))
                mutator(rep, adp)
                rp.write_text(json.dumps(rep, indent=2), encoding="utf-8")
                res = k01_sum.summarize_k01_evidence(mdl_ab_report=rp, mdl_soc="ESP32-S31", mdl_cpu_mhz=320.0)
                self.assertFalse(res["inputs_integrity_ok"], label)
                self.assertFalse(res["baselines"]["mdl_dynamic_rv32"]["valid"], label)

            _check_bad_bundle("missing_legacy_arm", lambda rep, adp: rep["arms"].pop("legacy"))
            _check_bad_bundle("missing_cmd_ms_summary", lambda rep, adp: rep["arms"]["adaptive"].pop("cmd_ms"))
            _check_bad_bundle("wrong_rounds_completed", lambda rep, adp: rep["arms"]["adaptive"].__setitem__("rounds_completed", 4))
            _check_bad_bundle("mismatch_board_load_p50", lambda rep, adp: rep["arms"]["adaptive"]["board_load_ms"].__setitem__("p50", 9.999))
            _check_bad_bundle("mismatch_comparison_delta", lambda rep, adp: rep["comparison"].__setitem__("host_load_p50_delta_ms", -1.0))

            def _mut_bad_crc_fmt(rep, adp):
                rows = [json.loads(ln) for ln in adp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for r in rows:
                    r["module_crc32"] = "NOT_HEX"
                adp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                rep["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp)

            _check_bad_bundle("invalid_crc_format", _mut_bad_crc_fmt)

            def _mut_missing_row_field(rep, adp):
                rows = [json.loads(ln) for ln in adp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                del rows[0]["cmd_ms"]
                adp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                rep["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp)

            _check_bad_bundle("missing_row_cmd_ms", _mut_missing_row_field)

            # B. Non-finite JSON constants (NaN / Infinity) in JSONL, report JSON, interpreter JSON, and CLI args
            b_nan = root / "nan_jsonl"
            rp_nan = make_mdl_ab_bundle(b_nan, rounds=3)
            adp_nan = b_nan / "adaptive" / "rounds.jsonl"
            adp_nan.write_text(adp_nan.read_text(encoding="utf-8").replace("30.017", "NaN", 1), encoding="utf-8")
            rep_nan = json.loads(rp_nan.read_text(encoding="utf-8"))
            rep_nan["arms"]["adaptive"]["rounds_jsonl_sha256"] = _sha256_file(adp_nan)
            rp_nan.write_text(json.dumps(rep_nan, indent=2), encoding="utf-8")
            res_nan = k01_sum.summarize_k01_evidence(mdl_ab_report=rp_nan, mdl_soc="ESP32-S31", mdl_cpu_mhz=320.0)
            self.assertFalse(res_nan["inputs_integrity_ok"])

            b_inf = root / "inf_report"
            rp_inf = make_mdl_ab_bundle(b_inf, rounds=3)
            rp_inf.write_text(rp_inf.read_text(encoding="utf-8").replace("30.017", "Infinity", 1), encoding="utf-8")
            res_inf = k01_sum.summarize_k01_evidence(mdl_ab_report=rp_inf, mdl_soc="ESP32-S31", mdl_cpu_mhz=320.0)
            self.assertFalse(res_inf["inputs_integrity_ok"])

            interp_nan = root / "interp_nan.json"
            interp_nan.write_text(
                json.dumps(make_interpreter_json(kind="luatos", is_board_mcu=True)).replace("28994.55", "NaN"),
                encoding="utf-8",
            )
            res_in = k01_sum.summarize_k01_evidence(luatos_json=interp_nan, luatos_soc="ESP32-S31", luatos_cpu_mhz=320.0)
            self.assertFalse(res_in["inputs_integrity_ok"])

            # Non-finite Python API cpu_mhz=NaN / Inf
            rp_good = make_mdl_ab_bundle(root / "good_for_nan_arg", rounds=3)
            for bad_mhz in (float("nan"), float("inf"), -10.0):
                res_bm = k01_sum.summarize_k01_evidence(mdl_ab_report=rp_good, mdl_soc="ESP32-S31", mdl_cpu_mhz=bad_mhz)
                self.assertFalse(res_bm["inputs_integrity_ok"])
                self.assertFalse(res_bm["baselines"]["mdl_dynamic_rv32"]["valid"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
