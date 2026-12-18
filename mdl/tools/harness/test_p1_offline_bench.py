"""
Unit tests for P1 ESP32-S31 Offline PC Performance Benchmark Tool.

Covers:
  - Percentile & series summary calculations (empty, single, unsorted, exact p50/p95, bounds).
  - Cold vs warm separation and per-iteration fresh isolated directories.
  - Artifact size, SHA256, and determinism checks.
  - All failure paths (missing source, compile error, link error, toolchain unavailable,
    mock_host failure, partial failure, invalid arguments, --port rejection).
  - Honesty guarantees (offline-only, no serial opened, explicit <2s gap, no fabricated
    LuatOS / MicroPython / static C numbers).
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from mdl.tools.harness import cli as harness_cli
from mdl.tools.harness import offline_bench as ob
from mdl.tools.harness.transport import EXIT_ARG_ERROR, EXIT_BUILD_ERROR, EXIT_OK


def _make_fake_check(
    outcomes: list[dict],
    *,
    seen_dirs: list[Path] | None = None,
    mdl_payloads: list[bytes] | None = None,
):
    """Build a deterministic stub check_fn that writes realistic artifacts into keep_dir."""
    call_idx = {"n": 0}

    def _fake(
        source_or_dir: str,
        *,
        target: str = "esp32s31",
        run_mock: bool = True,
        synthetic: bool = False,
        against_device: bool = False,
        keep_dir: Path | None = None,
    ) -> dict:
        assert synthetic is False
        assert against_device is False
        assert keep_dir is not None
        if seen_dirs is not None:
            seen_dirs.append(Path(keep_dir))
        i = call_idx["n"]
        call_idx["n"] += 1
        entry = outcomes[i] if i < len(outcomes) else outcomes[-1]
        if not entry.get("ok", True):
            return entry

        payload = (
            mdl_payloads[i]
            if (mdl_payloads is not None and i < len(mdl_payloads))
            else b"MDL0" + b"\x11" * 124
        )
        obj_bytes = b"\x7fELFobj" + b"\x22" * 40
        so_bytes = b"\x7fELFso" + b"\x33" * 80
        mdl_path = Path(keep_dir) / "module.mdl"
        (Path(keep_dir) / "module.o").write_bytes(obj_bytes)
        (Path(keep_dir) / "module.so").write_bytes(so_bytes)
        mdl_path.write_bytes(payload)

        timing = dict(entry.get("timing_ms") or {})
        if not run_mock:
            timing.pop("mock_host", None)

        return {
            "ok": True,
            "action": "check",
            "timing_ms": timing,
            "data": {
                "name": Path(source_or_dir).parent.name,
                "target": target,
                "arch_id": 2,
                "arch_name": "rv32",
                "build_mode": "real_toolchain",
                "mdl_path": str(mdl_path),
                "manifest": {
                    "image_size": len(payload),
                    "abi_ver": 10,
                    "arch": 2,
                    "crc32": "0x12345678",
                    "text_size": 96,
                    "data_size": 8,
                    "bss_size": 4,
                    "got_count": 0,
                    "reloc_count": 1,
                },
                "dict_meta_size_bytes": 20,
                "_image_bytes_len": len(payload),
            },
        }

    return _fake


FAKE_ENV = {
    "timestamp_utc": "2026-01-01T00:00:00Z",
    "git_commit": "test000",
    "git_dirty": False,
    "os_system": "Windows",
    "os_release": "11",
    "os_platform": "Windows-11-test",
    "machine": "AMD64",
    "processor": "test-cpu",
    "cpu_count_logical": 8,
    "python_version": "3.12.0",
    "target": "esp32s31",
    "target_chip": "ESP32-S31",
    "target_arch": "rv32",
    "target_arch_id": 2,
    "cross_gcc_found": True,
    "cross_gcc_runnable": True,
    "cross_gcc_path": "riscv32-esp-elf-gcc",
    "cross_gcc_version": "riscv32-esp-elf-gcc (test) 15.2.0",
    "cross_gcc_probe_error": None,
    "host_cc_name": "gcc",
    "host_cc_path": "gcc",
    "host_cc_version": "gcc (test) 16.1.0",
    "offline_only": True,
    "serial_port_opened": False,
}


class TestP1Percentiles(unittest.TestCase):
    def test_empty_returns_none(self) -> None:
        self.assertIsNone(ob.compute_percentile([], 50))
        self.assertIsNone(ob.compute_percentile([], 95))
        s = ob.summarize_series([])
        self.assertEqual(s["count"], 0)
        for k in ("min_ms", "avg_ms", "p50_ms", "p95_ms", "max_ms"):
            self.assertIsNone(s[k])

    def test_single_value(self) -> None:
        self.assertEqual(ob.compute_percentile([42.125], 50), 42.125)
        self.assertEqual(ob.compute_percentile([42.125], 95), 42.125)
        s = ob.summarize_series([42.125])
        self.assertEqual(s["count"], 1)
        self.assertEqual(s["min_ms"], 42.125)
        self.assertEqual(s["p50_ms"], 42.125)
        self.assertEqual(s["p95_ms"], 42.125)
        self.assertEqual(s["max_ms"], 42.125)

    def test_unsorted_linear_interpolation_exact(self) -> None:
        # Sorted: [10, 20, 30, 40, 50, 60, 70, 80, 90, 100] (n=10)
        # p50 idx = 0.50 * 9 = 4.5 -> 55.0
        # p95 idx = 0.95 * 9 = 8.55 -> 90 + 0.55 * 10 = 95.5
        vals = [100.0, 10.0, 70.0, 30.0, 90.0, 20.0, 80.0, 40.0, 60.0, 50.0]
        self.assertEqual(ob.compute_percentile(vals, 0), 10.0)
        self.assertEqual(ob.compute_percentile(vals, 50), 55.0)
        self.assertEqual(ob.compute_percentile(vals, 95), 95.5)
        self.assertEqual(ob.compute_percentile(vals, 100), 100.0)

        s = ob.summarize_series(vals)
        self.assertEqual(s["count"], 10)
        self.assertEqual(s["min_ms"], 10.0)
        self.assertEqual(s["avg_ms"], 55.0)
        self.assertEqual(s["p50_ms"], 55.0)
        self.assertEqual(s["p95_ms"], 95.5)
        self.assertEqual(s["max_ms"], 100.0)
        self.assertLessEqual(s["min_ms"], s["p50_ms"])
        self.assertLessEqual(s["p50_ms"], s["p95_ms"])
        self.assertLessEqual(s["p95_ms"], s["max_ms"])

    def test_out_of_range_percentile_raises(self) -> None:
        with self.assertRaises(ValueError):
            ob.compute_percentile([1.0, 2.0], -0.1)
        with self.assertRaises(ValueError):
            ob.compute_percentile([1.0, 2.0], 100.1)


class TestP1ColdWarmAndArtifacts(unittest.TestCase):
    def test_cold_vs_warm_separation_and_determinism(self) -> None:
        seen_dirs: list[Path] = []
        outcomes = [
            # Cold run: intentionally slow
            {
                "ok": True,
                "timing_ms": {
                    "prepare": 2.0,
                    "dict_encode": 0.5,
                    "toolchain_probe": 50.0,
                    "mock_host": 900.0,
                    "compile": 400.0,
                    "link": 120.0,
                    "pack": 10.0,
                    "total": 1482.5,
                },
            },
            # Warm runs 1..4
            {
                "ok": True,
                "timing_ms": {
                    "prepare": 0.5,
                    "dict_encode": 0.1,
                    "toolchain_probe": 20.0,
                    "mock_host": 700.0,
                    "compile": 150.0,
                    "link": 60.0,
                    "pack": 4.0,
                    "total": 934.6,
                },
            },
            {
                "ok": True,
                "timing_ms": {
                    "prepare": 0.5,
                    "dict_encode": 0.1,
                    "toolchain_probe": 22.0,
                    "mock_host": 720.0,
                    "compile": 160.0,
                    "link": 62.0,
                    "pack": 4.5,
                    "total": 969.1,
                },
            },
            {
                "ok": True,
                "timing_ms": {
                    "prepare": 0.5,
                    "dict_encode": 0.1,
                    "toolchain_probe": 21.0,
                    "mock_host": 740.0,
                    "compile": 170.0,
                    "link": 64.0,
                    "pack": 5.0,
                    "total": 1000.6,
                },
            },
            {
                "ok": True,
                "timing_ms": {
                    "prepare": 0.5,
                    "dict_encode": 0.1,
                    "toolchain_probe": 23.0,
                    "mock_host": 760.0,
                    "compile": 180.0,
                    "link": 66.0,
                    "pack": 5.5,
                    "total": 1035.1,
                },
            },
        ]
        payload = b"MDL0_DETERMINISTIC_PAYLOAD"
        fake_check = _make_fake_check(outcomes, seen_dirs=seen_dirs, mdl_payloads=[payload] * 5)

        report = ob.run_offline_benchmark(
            modules=["mdl/tests/modules/k01_bench/module.c"],
            target="esp32s31",
            warm_runs=4,
            run_mock=True,
            check_fn=fake_check,
            env_info=FAKE_ENV,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["exit_code"], EXIT_OK)
        self.assertEqual(len(seen_dirs), 5)
        self.assertEqual(len({str(d) for d in seen_dirs}), 5, "Each run must use a fresh temp dir")

        mod = report["modules"][0]
        self.assertEqual(mod["module"], "k01_bench")
        self.assertEqual(mod["cold_sample"]["timing_ms"]["compile_ms"], 400.0)
        self.assertEqual(mod["cold_sample"]["timing_ms"]["total_ms"], 1482.5)
        # Warm compile_ms = [150, 160, 170, 180] -> p50=165.0, p95=178.5 (cold 400ms excluded!)
        self.assertEqual(mod["warm_stats"]["compile_ms"]["count"], 4)
        self.assertEqual(mod["warm_stats"]["compile_ms"]["p50_ms"], 165.0)
        self.assertEqual(mod["warm_stats"]["compile_ms"]["p95_ms"], 178.5)
        self.assertEqual(mod["warm_stats"]["mock_ms"]["p50_ms"], 730.0)
        self.assertEqual(mod["warm_stats"]["pack_ms"]["p50_ms"], 4.75)
        self.assertEqual(mod["warm_stats"]["build_pack_ms"]["count"], 4)

        # Artifact size + SHA256 + determinism
        art = mod["artifact"]
        self.assertEqual(art["mdl_size_bytes"], len(payload))
        self.assertEqual(art["mdl_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertTrue(art["mdl_sha256_deterministic"])
        self.assertEqual(art["unique_mdl_sha256_count"], 1)

        # Honesty & methodology invariants
        gap = report["save_to_effective_gap"]
        self.assertEqual(gap["status"], "UNVERIFIED_OFFLINE_ONLY")
        self.assertFalse(gap["simulated_device_latency_used"])
        self.assertGreaterEqual(len(gap["missing_for_end_to_end_2s"]), 3)

        meth = report["future_comparison_methodology"]
        self.assertFalse(meth["fabricated_numbers_present"])
        for key in ("luatos_same_workload_throughput", "micropython_import_latency", "static_c_baseline"):
            self.assertEqual(meth[key]["status"], "NOT_MEASURED_YET")
            self.assertIsNone(meth[key]["measured_value"])

    def test_nondeterministic_artifact_flagged(self) -> None:
        outcomes = [
            {"ok": True, "timing_ms": {"compile": 100.0, "link": 50.0, "pack": 3.0, "total": 160.0}},
            {"ok": True, "timing_ms": {"compile": 100.0, "link": 50.0, "pack": 3.0, "total": 160.0}},
        ]
        fake_check = _make_fake_check(outcomes, mdl_payloads=[b"MDL_A", b"MDL_B"])
        report = ob.run_offline_benchmark(
            modules=["mdl/tests/modules/hello/module.c"],
            warm_runs=1,
            run_mock=False,
            check_fn=fake_check,
            env_info=FAKE_ENV,
        )
        art = report["modules"][0]["artifact"]
        self.assertFalse(art["mdl_sha256_deterministic"])
        self.assertEqual(art["unique_mdl_sha256_count"], 2)
        self.assertIsNone(report["modules"][0]["cold_sample"]["timing_ms"]["mock_ms"])


class TestP1FailurePaths(unittest.TestCase):
    def _run_error_case(self, code: str, expected_stage: str) -> None:
        err_resp = {
            "ok": False,
            "action": "check",
            "timing_ms": {"prepare": 0.4, "total": 12.3},
            "error": {
                "code": code,
                "exit_code": EXIT_BUILD_ERROR,
                "message": f"simulated {code}",
            },
        }
        fake_check = _make_fake_check([err_resp])
        report = ob.run_offline_benchmark(
            modules=["mdl/tests/modules/hello/module.c"],
            warm_runs=2,
            run_mock=True,
            check_fn=fake_check,
            env_info=FAKE_ENV,
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], EXIT_BUILD_ERROR)
        self.assertEqual(report["summary"]["samples_succeeded"], 0)
        self.assertEqual(report["summary"]["samples_failed"], 3)
        self.assertEqual(len(report["failures"]), 3)
        self.assertEqual(report["failures"][0]["error_code"], code)
        self.assertEqual(report["failures"][0]["failed_stage"], expected_stage)
        self.assertEqual(report["modules"][0]["warm_stats"]["compile_ms"]["count"], 0)
        self.assertIsNone(report["modules"][0]["warm_stats"]["compile_ms"]["p50_ms"])

    def test_compile_error_fails_loudly(self) -> None:
        self._run_error_case("compile_error", "compile")

    def test_link_error_fails_loudly(self) -> None:
        self._run_error_case("link_error", "link")

    def test_toolchain_unavailable_fails_loudly(self) -> None:
        self._run_error_case("toolchain_unavailable", "toolchain_probe")

    def test_mock_host_failure_fails_loudly(self) -> None:
        self._run_error_case("mock_host_failed", "mock_host")

    def test_missing_file_real_harness_fails_loudly(self) -> None:
        report = ob.run_offline_benchmark(
            modules=["mdl/tests/modules/__does_not_exist__/module.c"],
            target="esp32s31",
            warm_runs=1,
            run_mock=False,
            env_info=FAKE_ENV,
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], EXIT_BUILD_ERROR)
        self.assertEqual(report["summary"]["samples_failed"], 2)
        self.assertEqual(report["failures"][0]["error_code"], "invalid_input")
        self.assertEqual(report["failures"][0]["failed_stage"], "prepare")
        self.assertIsNone(report["modules"][0]["source_sha256"])

    def test_partial_failure_excluded_from_stats_and_fails_overall(self) -> None:
        outcomes = [
            {"ok": True, "timing_ms": {"compile": 200.0, "link": 80.0, "pack": 5.0, "total": 290.0}},
            {"ok": True, "timing_ms": {"compile": 150.0, "link": 60.0, "pack": 4.0, "total": 220.0}},
            {
                "ok": False,
                "action": "check",
                "timing_ms": {"compile": 9999.0, "total": 9999.0},
                "error": {"code": "compile_error", "exit_code": EXIT_BUILD_ERROR, "message": "transient err"},
            },
            {"ok": True, "timing_ms": {"compile": 170.0, "link": 70.0, "pack": 6.0, "total": 250.0}},
        ]
        fake_check = _make_fake_check(outcomes)
        report = ob.run_offline_benchmark(
            modules=["mdl/tests/modules/hello/module.c"],
            warm_runs=3,
            run_mock=False,
            check_fn=fake_check,
            env_info=FAKE_ENV,
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], EXIT_BUILD_ERROR)
        mod = report["modules"][0]
        self.assertFalse(mod["ok"])
        self.assertEqual(mod["succeeded"], 3)
        self.assertEqual(mod["failed"], 1)
        # Only the 2 succeeded warm runs (150, 170) should be in warm_stats, NOT the failed 9999ms!
        self.assertEqual(mod["warm_stats"]["compile_ms"]["count"], 2)
        self.assertEqual(mod["warm_stats"]["compile_ms"]["p50_ms"], 160.0)
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(report["failures"][0]["iteration"], 2)
        self.assertEqual(report["failures"][0]["run_kind"], "warm")

    def test_invalid_arguments_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ob.run_offline_benchmark(modules=["mdl/tests/modules/hello/module.c"], warm_runs=-1, env_info=FAKE_ENV)
        with self.assertRaises(ValueError):
            ob.run_offline_benchmark(modules=[], warm_runs=1, env_info=FAKE_ENV)
        with self.assertRaises(KeyError):
            ob.run_offline_benchmark(modules=["mdl/tests/modules/hello/module.c"], target="no_such_arch", env_info=FAKE_ENV)

    def test_cli_rejects_port_and_never_opens_serial(self) -> None:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("mdl.tools.harness.cli.SerialDeviceTransport") as mock_serial:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = harness_cli.main(["bench-offline", "--port", "COM7", "--json"])
        self.assertEqual(rc, EXIT_ARG_ERROR)
        mock_serial.assert_not_called()
        parsed = json.loads(out_buf.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["error"]["code"], "offline_only")

    def test_cli_out_file_and_nonzero_exit_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "bench_out.json"
            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = ob.main(
                    [
                        "--target",
                        "esp32s31",
                        "--modules",
                        "mdl/tests/modules/__missing__/module.c",
                        "--warm-runs",
                        "0",
                        "--no-mock",
                        "--out",
                        str(out_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc, EXIT_BUILD_ERROR)
            self.assertTrue(out_file.is_file())
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertFalse(data["ok"])
            self.assertEqual(data["summary"]["samples_failed"], 1)


if __name__ == "__main__":
    unittest.main()
