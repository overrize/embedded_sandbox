"""K5.9-I Offline Positive & Negative Tests for Independent Non-Destructive RAM 1000-Round Entrypoint.

Strictly offline (zero COM7 / serial access; never modifies firmware, L2, or .agents):
  1. Pre-serial fail-closed gates:
     - Missing L1 report -> refused (0 serial open)
     - MOCK L1 report rejected in HIL mode -> refused (0 serial open)
     - Mismatched run_id / device_mac / app_elf_sha256 -> refused (0 serial open)
     - Short `--rounds 10` without `--allow-short-run` -> CLI exit 2 (0 serial open)
  2. Pre-round device gates (0 loads attempted on failure):
     - SAFE_BOOT disabled (`safe_boot=False` / `persist_write=True`) -> refused
     - Non-empty initial `slots` or non-zero `deferred_reclaim.pending` -> refused
     - `mdl_store` CRC mismatch vs L1 -> refused
  3. Full 1000-round offline MOCK simulation:
     - All 1000 rounds RAM-only (`persist=False`), strict K01 check, named unload
       `k01_bench` (never unload-all / `--forget`), streaming 1000 rows to
       `ram1000_rounds.jsonl`, atomic checkpoint `ram1000_checkpoint.json`
     - Independent percentile recomputation from `ram1000_rounds.jsonl` matches report
     - `full_1000_rounds_completed == True`, `hil_1000_accepted == False`,
       `hil_verified == False`, `acceptance_verdict == "MOCK_1000_NOT_HIL"` (MOCK never poses as HIL!)
  4. Short-run classification:
     - `rounds=5` even in `mode="HIL"` -> `full_1000_rounds_completed == False`,
       `hil_1000_accepted == False`, `acceptance_verdict == "HIL_SHORT_RUN_NOT_1000"`
       (short run NEVER counts as 1000 rounds!)
  5. Fail-first & single-round named cleanup:
     - K01 error (`fail=1` / `cmd_ret=0`) on round 3 stops immediately (never executes round 4),
       unloads ONLY `"k01_bench"` (never empty name / `--forget`), leaves `slots == []`
       & `mdl_store` unchanged, writes fail-first checkpoint & `cleanup_on_failure`
     - Load error on round 2 stops at round 2 without unloading an unloaded module
  6. Runtime anomaly & missing-metric detection:
     - Board reset (`uptime_ms` drops) -> fails immediately with `board_reset_detected=True`
     - Heap leak (`iram.free_bytes` drops > tolerance) -> fails `ram1000_heap_watermarks_verified`
     - Missing heap metric (`dram.free_bytes` deleted) -> explicitly marked `"UNVERIFIED"` and fails
     - Mid-run `mdl_store` CRC tamper -> stops immediately and fails
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
for p in (HARNESS_DIR, HIL_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import build_l1_rv32_modules as l1_builder  # noqa: E402
import run_hil_ram1000 as ram1000  # noqa: E402
from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    TEST_MAC,
    MockKernelSession,
    populate_stub_modules,
    write_mock_backup_manifest,
)


def _write_valid_k01_rv32_mdl(mod_dir: Path) -> Path:
    payload = b"\x13\x00\x00\x00" * 8
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, l1_builder.MDL_MAGIC, 10, 2, crc)
    hdr[56:59] = b"k01"
    hdr[72:81] = b"k01_bench"
    p = mod_dir / "k01_bench.mdl"
    p.write_bytes(bytes(hdr) + payload)
    return p


class InstrumentedRam1000Session(MockKernelSession):
    def __init__(
        self,
        *,
        fail_load_on_round: int | None = None,
        fail_k01_on_round: int | None = None,
        bad_k01_text: str = "K01_DYN: trials=100 fail=1 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\ncmd_ret=-1\r\n> ",
        reset_on_json_call: int | None = None,
        leak_iram_per_load: int = 0,
        drop_dram_free_on_json_call: int | None = None,
        tamper_store_on_json_call: int | None = None,
        initial_pending_deferred: int = 0,
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.fail_load_on_round = fail_load_on_round
        self.fail_k01_on_round = fail_k01_on_round
        self.bad_k01_text = bad_k01_text
        self.reset_on_json_call = reset_on_json_call
        self.leak_iram_per_load = leak_iram_per_load
        self.drop_dram_free_on_json_call = drop_dram_free_on_json_call
        self.tamper_store_on_json_call = tamper_store_on_json_call
        self.initial_pending_deferred = initial_pending_deferred
        self.iram_free = 180000
        self.load_round_counter = 0
        self.k01_round_counter = 0
        self.json_call_counter = 0
        self.persist_load_flags: list[bool] = []
        self.unload_names: list[str] = []

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        self.json_call_counter += 1
        js = super().query_json(timeout_s=timeout_s)
        js["memory_regions"]["iram"]["free_bytes"] = self.iram_free
        js["deferred_reclaim"]["pending"] = self.initial_pending_deferred
        if self.reset_on_json_call is not None and self.json_call_counter == self.reset_on_json_call:
            self.uptime_ms = 120
            js["uptime_ms"] = 120
        if self.drop_dram_free_on_json_call is not None and self.json_call_counter == self.drop_dram_free_on_json_call:
            del js["memory_regions"]["dram"]["free_bytes"]
        if self.tamper_store_on_json_call is not None and self.json_call_counter == self.tamper_store_on_json_call:
            js["persisted_modules"][0]["crc32"] = "0xDEADBEEF"
        return js

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        self.persist_load_flags.append(persist)
        self.load_round_counter += 1
        if self.fail_load_on_round is not None and self.load_round_counter == self.fail_load_on_round:
            return False, "OOM: simulated load failure"
        self.iram_free = max(0, self.iram_free - self.leak_iram_per_load)
        return super().mdlc_load(image, persist=persist, timeout_s=timeout_s)

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        if c == "k01" or c.startswith("k01 "):
            self.k01_round_counter += 1
            if self.fail_k01_on_round is not None and self.k01_round_counter == self.fail_k01_on_round:
                return self.bad_k01_text
        return super().console_cmd(cmd, timeout_s=timeout_s)

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        self.unload_names.append(name)
        return super().mdlc_unload(name, timeout_s=timeout_s)


def _setup_l0_l1_chain(tdir: Path, *, mode: str = "MOCK") -> tuple[Path, Path, str]:
    ev_dir = tdir / "ev"
    mod_dir = tdir / "mods"
    mod_dir.mkdir(parents=True, exist_ok=True)
    populate_stub_modules(mod_dir)
    _write_valid_k01_rv32_mdl(mod_dir)
    bm = write_mock_backup_manifest(tdir)
    ref_pt = tdir / "trusted_ref_partition_table.bin"

    setup_sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
    r0 = run_l0(
        setup_sess,
        ev_dir,
        expected_elf_sha256=AUTH_ELF_SHA,
        backup_manifest=bm,
        ref_partition_table=ref_pt,
        mode=mode,
        hb_interval_s=0.0,
    )
    assert r0.passed, r0.error
    r1 = run_l1(
        setup_sess,
        ev_dir,
        run_id=r0.run_id,
        device_mac=TEST_MAC,
        expected_elf_sha256=AUTH_ELF_SHA,
        modules_dir=mod_dir,
        mode=mode,
    )
    assert r1.passed, r1.error
    return ev_dir, mod_dir, r0.run_id


class K59IRam1000Tests(unittest.TestCase):
    def test_01_cli_pre_serial_gates_never_open_serial(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_mock, mod_dir, run_id = _setup_l0_l1_chain(tdir, mode="MOCK")

            with mock.patch.object(ram1000, "SerialKernelSession") as mock_ser:
                # 1a. Short run without --allow-short-run -> refused exit 2
                rc = ram1000.main(["--rounds", "10", "--evidence-dir", str(ev_mock), "--modules-dir", str(mod_dir)])
                self.assertEqual(rc, 2)
                mock_ser.assert_not_called()

                # 1b. Missing L1 report -> refused exit 1
                rc = ram1000.main(["--evidence-dir", str(tdir / "empty_ev"), "--modules-dir", str(mod_dir)])
                self.assertEqual(rc, 1)
                mock_ser.assert_not_called()

                # 1c. MOCK L1 report MUST be rejected in HIL CLI mode
                rc = ram1000.main([
                    "--evidence-dir", str(ev_mock),
                    "--modules-dir", str(mod_dir),
                    "--run-id", run_id,
                    "--device-mac", TEST_MAC,
                    "--expected-elf-sha256", AUTH_ELF_SHA,
                ])
                self.assertEqual(rc, 1)
                mock_ser.assert_not_called()
                rep = json.loads((ev_mock / "hil_ram1000_report.json").read_text(encoding="utf-8"))
                self.assertFalse(rep["hil_1000_accepted"])
                self.assertIn("MOCK evidence", rep["error"])

                # 1d. Mismatched run_id / device_mac / elf_sha with HIL L1 -> refused before serial
                ev_hil, mod_hil, hil_run_id = _setup_l0_l1_chain(tdir / "hil_case", mode="HIL")
                for bad_flag in (
                    ["--run-id", "hil-wrong-run"],
                    ["--device-mac", "00:11:22:33:44:55"],
                    ["--expected-elf-sha256", "ffffffffffffffff"],
                ):
                    rc = ram1000.main([
                        "--evidence-dir", str(ev_hil),
                        "--modules-dir", str(mod_hil),
                        *bad_flag,
                    ])
                    self.assertEqual(rc, 1)
                    mock_ser.assert_not_called()

    def test_02_pre_round_device_state_gates_block_unsafe_start(self) -> None:
        # 2a. SAFE_BOOT off -> refused, 0 loads
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=False, elf_sha=AUTH_ELF_SHA)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("ram1000_safe_boot_readonly_active", rep["error"])
            self.assertEqual(sess.load_round_counter, 0)

        # 2b. Non-empty initial slot -> refused, 0 loads
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess.slots["stray_mod"] = {"name": "stray_mod", "state": "RUNNING"}
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("ram1000_start_slots_and_resources_clean", rep["error"])
            self.assertEqual(sess.load_round_counter, 0)

        # 2c. Store CRC mismatch vs L1 -> refused, 0 loads
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, tamper_store_on_json_call=1)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("ram1000_start_store_matches_l1", rep["error"])
            self.assertEqual(sess.load_round_counter, 0)

        # 2d. Non-zero deferred_reclaim.pending -> refused, 0 loads
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, initial_pending_deferred=1)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("ram1000_start_slots_and_resources_clean", rep["error"])
            self.assertEqual(sess.load_round_counter, 0)

    def test_03_full_1000_rounds_mock_never_poses_as_hil_and_jsonl_recomputable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(tdir, mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA)

            rep = ram1000.run_ram1000(
                sess,
                ev_dir,
                rounds=1000,
                checkpoint_every=200,
                run_id=run_id,
                device_mac=TEST_MAC,
                expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir,
                mode="MOCK",
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertEqual(rep["completed_rounds"], 1000)
            self.assertEqual(rep["failed_rounds"], 0)
            self.assertTrue(rep["full_1000_rounds_completed"])
            # MOCK MUST NEVER claim HIL acceptance!
            self.assertFalse(rep["hil_verified"])
            self.assertFalse(rep["hil_1000_accepted"])
            self.assertEqual(rep["acceptance_verdict"], "MOCK_1000_NOT_HIL")

            # Every single load was RAM-only (persist=False), every unload was named "k01_bench"
            self.assertEqual(len(sess.persist_load_flags), 1000)
            self.assertTrue(all(p is False for p in sess.persist_load_flags))
            self.assertEqual(len(sess.unload_names), 1000)
            self.assertTrue(all(nm == "k01_bench" for nm in sess.unload_names))

            # Independent recomputation from ram1000_rounds.jsonl
            jsonl_path = Path(rep["artifacts"]["rounds_jsonl"])
            lines = [json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1000)
            self.assertTrue(all(row["ok"] and row["k01_fail"] == 0 and row["k01_cmd_ret"] == 185565 for row in lines))
            recomp_p50 = ram1000.percentile_linear([float(row["round_total_ms"]) for row in lines], 50.0)
            self.assertEqual(rep["timing_ms"]["round_total_ms"]["p50"], recomp_p50)

            ckpt = json.loads(Path(rep["artifacts"]["checkpoint_json"]).read_text(encoding="utf-8"))
            self.assertEqual(ckpt["completed_rounds"], 1000)

    def test_04_short_run_never_counts_as_1000_rounds_even_in_hil_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(tdir, mode="HIL")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA)

            rep = ram1000.run_ram1000(
                sess,
                ev_dir,
                rounds=5,
                checkpoint_every=2,
                run_id=run_id,
                device_mac=TEST_MAC,
                expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir,
                mode="HIL",
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertEqual(rep["completed_rounds"], 5)
            self.assertFalse(rep["full_1000_rounds_completed"])
            self.assertFalse(rep["hil_1000_accepted"])
            self.assertEqual(rep["acceptance_verdict"], "HIL_SHORT_RUN_NOT_1000")

    def test_05_fail_first_stops_immediately_and_cleans_only_current_round_module(self) -> None:
        # 5a. K01 failure on round 3 -> stops at round 3, cleans ONLY k01_bench, never runs round 4
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(tdir, mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, fail_k01_on_round=3)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=10, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["acceptance_verdict"], "FAILED")
            self.assertEqual(rep["completed_rounds"], 2)
            self.assertEqual(rep["failed_rounds"], 1)
            self.assertEqual(rep["first_failure_round"], 3)
            self.assertEqual(sess.load_round_counter, 3)  # Never attempted round 4!
            self.assertEqual(sess.unload_names, ["k01_bench", "k01_bench", "k01_bench"])
            self.assertEqual(sess.slots, {})
            self.assertIsNotNone(rep["cleanup_on_failure"])
            self.assertTrue(rep["cleanup_on_failure"]["unload_ok"])
            self.assertTrue(rep["cleanup_on_failure"]["persisted_unchanged"])

        # 5b. Load failure on round 2 -> stops at round 2, does NOT invoke extra unload for unloaded round 2
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(tdir, mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, fail_load_on_round=2)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=10, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["completed_rounds"], 1)
            self.assertEqual(rep["first_failure_round"], 2)
            self.assertEqual(sess.unload_names, ["k01_bench"])  # Only round 1 unloaded!
            self.assertFalse(rep["cleanup_on_failure"]["unload_attempted"])

    def test_06_detects_reset_heap_leak_missing_metric_and_store_drift(self) -> None:
        # 6a. Unexpected board reset mid-run -> fail-first board_reset_detected
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            # json_call 1 = start, 2 = round 1 checkpoint, 3 = round 2 checkpoint -> reset!
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, reset_on_json_call=3)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=1, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertTrue(rep["metrics_summary"]["board_reset_detected"])
            self.assertIn("board reset detected", rep["error"])

        # 6b. Heap leak beyond tolerance -> fails ram1000_heap_watermarks_verified
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, leak_iram_per_load=2048)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, max_heap_drift_bytes=4096,
                run_id=run_id, device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("ram1000_heap_watermarks_verified", rep["error"])

        # 6c. Missing heap metric -> explicitly marked 'UNVERIFIED' and fails
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, drop_dram_free_on_json_call=1)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=5, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["metrics_summary"]["start_heap"]["dram_free_bytes"], "UNVERIFIED")
            self.assertIn("memory_regions.dram.free_bytes", rep["metrics_summary"]["missing_metrics"])

        # 6d. Mid-run store CRC tamper -> fail-first
        with tempfile.TemporaryDirectory() as td:
            ev_dir, mod_dir, run_id = _setup_l0_l1_chain(Path(td), mode="MOCK")
            sess = InstrumentedRam1000Session(safe_boot=True, elf_sha=AUTH_ELF_SHA, tamper_store_on_json_call=3)
            rep = ram1000.run_ram1000(
                sess, ev_dir, rounds=5, checkpoint_every=1, run_id=run_id,
                device_mac=TEST_MAC, expected_elf_sha256=AUTH_ELF_SHA,
                modules_dir=mod_dir, mode="MOCK",
            )
            self.assertFalse(rep["passed"])
            self.assertIn("mdl_store persisted snapshot drifted", rep["error"])


if __name__ == "__main__":
    unittest.main()
