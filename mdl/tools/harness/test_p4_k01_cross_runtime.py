"""
Unit & offline correctness tests for P4 K01 Cross-Runtime Comparison Samples.

Covers:
  - Exact K01 arithmetic bit-width, overflow, and non-negative div/mod bounds proof.
  - Static C driver reusing existing `mdl/tests/hil/esp32s31_probe/main/workload.c`
    (pass path + digest-mismatch fail-closed path + non-board labeling).
  - MicroPython sample on desktop CPython (exact digests, separate import vs steady-state,
    DESKTOP_CPYTHON_INTERPRETER labeling, digest-mismatch fail-closed path).
  - MDL mock_host execution of `mdl/tests/modules/k01_bench/module.c`.
  - LuatOS Lua static contract (exact constants, integer `//`, zero logging in timed loop,
    separate import vs steady-state, BOARD_LUATOS_MCU vs DESKTOP_LUA_INTERPRETER).
  - Honest missing-runtime reporting (`MISSING_LOCAL_RUNTIME`, zero fabricated board numbers).
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
P4_DIR = REPO_ROOT / "mdl" / "tests" / "bench" / "k01_cross_runtime"
VERIFY_PY = P4_DIR / "verify_k01_cross_runtime.py"

_spec = importlib.util.spec_from_file_location("test_p4_verify_mod", VERIFY_PY)
assert _spec is not None and _spec.loader is not None
p4 = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = p4
_spec.loader.exec_module(p4)


class TestP4K01CrossRuntime(unittest.TestCase):
    def test_01_arithmetic_bounds_and_canonical_digests_exact(self) -> None:
        b = p4.verify_k01_arithmetic_bounds()
        self.assertTrue(b["ok"])
        self.assertEqual(b["observed_digests"], [59650, 18762, 47994, 21952])
        self.assertTrue(b["fits_signed_int32_no_overflow"])
        self.assertTrue(b["fits_micropython_30bit_small_int"])
        self.assertTrue(b["fits_lua32_float_exact_int"])
        self.assertTrue(b["all_div_mod_dividends_non_negative"])

    def test_02_static_c_reuses_workload_c_passes_and_fails_closed_on_mismatch(self) -> None:
        if not (shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")):
            self.skipTest("No native C compiler on PATH")

        res = p4.run_host_static_c(trials=20, warmup=4)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "EXECUTED_HOST_NATIVE_OK")
        self.assertFalse(res["is_board_mcu"])
        r = res["result"]
        self.assertEqual(r["execution_env"], "HOST_NATIVE_STATIC_C")
        self.assertFalse(r["is_board_mcu"])
        self.assertTrue(r["logging_excluded_from_timing"])
        self.assertEqual(r["observed_digests"], [59650, 18762, 47994, 21952])
        self.assertEqual(r["fail_count"], 0)
        self.assertGreaterEqual(r["steady_state_batch_us"]["p95"], r["steady_state_batch_us"]["p50"])

        # Negative test: injected wrong expected digest MUST exit non-zero and set digest_ok=False
        cc = res["compiler"]
        with tempfile.TemporaryDirectory(prefix="p4_c_neg_") as td:
            exe = Path(td) / ("k01_neg.exe" if sys.platform == "win32" else "k01_neg")
            subprocess.run(
                [cc, "-std=c11", "-O2", str(p4.STATIC_C_DRIVER), str(p4.CANONICAL_WORKLOAD_C), "-o", str(exe)],
                check=True,
                capture_output=True,
            )
            neg = subprocess.run(
                [str(exe), "--warmup", "2", "--trials", "4", "--inject-bad-expected"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        self.assertNotEqual(neg.returncode, 0)
        neg_doc = json.loads(neg.stdout.strip())
        self.assertFalse(neg_doc["digest_ok"])
        self.assertGreater(neg_doc["fail_count"], 0)

    def test_03_micropython_sample_on_cpython_separates_import_and_fails_closed(self) -> None:
        res = p4.run_desktop_cpython_mpy_sample(trials=20, warmup=4)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "EXECUTED_DESKTOP_CPYTHON_OK")
        self.assertEqual(res["execution_env"], "DESKTOP_CPYTHON_INTERPRETER")
        self.assertFalse(res["is_board_mcu"])
        r = res["result"]
        self.assertEqual(r["observed_digests"], [59650, 18762, 47994, 21952])
        self.assertTrue(r["logging_excluded_from_timing"])
        self.assertIsNotNone(r["import_timing_us"]["cold_import_us"])
        self.assertIsNotNone(r["import_timing_us"]["warm_reload_us"])
        self.assertGreaterEqual(r["steady_state_batch_us"]["p95"], r["steady_state_batch_us"]["p50"])

        # Negative test: injected wrong expected digest MUST fail closed
        neg = subprocess.run(
            [sys.executable, str(p4.MPY_DRIVER_PY), "--warmup", "2", "--trials", "4", "--inject-bad-expected"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(neg.returncode, 0)
        neg_doc = json.loads(neg.stdout.strip())
        self.assertFalse(neg_doc["digest_ok"])
        self.assertGreater(neg_doc["fail_count"], 0)

    def test_04_mdl_mock_host_verifies_k01_bench(self) -> None:
        if not (shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")):
            self.skipTest("No native C compiler on PATH")
        res = p4.run_host_mdl_mock()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["execution_env"], "HOST_NATIVE_MDL_MOCK")
        self.assertFalse(res["is_board_mcu"])
        self.assertTrue(res["init_seed0_digest_verified"])

    def test_05_missing_local_runtimes_reported_honestly_and_lua_contract_valid(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            mpy = p4.probe_and_run_micropython(trials=4, warmup=1)
            lua = p4.probe_and_run_lua()
        self.assertEqual(mpy["status"], "MISSING_LOCAL_RUNTIME")
        self.assertFalse(mpy["executed"])
        self.assertFalse(mpy["is_board_mcu"])

        self.assertEqual(lua["status"], "MISSING_LOCAL_RUNTIME")
        self.assertFalse(lua["executed"])
        self.assertFalse(lua["is_board_mcu"])
        self.assertTrue(lua["static_contract"]["static_contract_ok"])
        self.assertTrue(lua["static_contract"]["no_logging_in_timed_window"])
        self.assertTrue(lua["static_contract"]["has_separate_import_and_reload"])
        self.assertFalse(lua["static_contract"]["executed_in_lua_vm"])

    def test_06_full_verifier_never_claims_board_measurement(self) -> None:
        rep = p4.run_all_checks(trials=10, warmup=2)
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep["offline_only"])
        self.assertFalse(rep["serial_port_opened"])
        self.assertFalse(rep["board_mcu_measured"])
        self.assertFalse(rep["pc_speed_substituted_for_board"])
        self.assertFalse(rep["board_hil_steps"]["board_measured_in_p4"])


if __name__ == "__main__":
    unittest.main()
