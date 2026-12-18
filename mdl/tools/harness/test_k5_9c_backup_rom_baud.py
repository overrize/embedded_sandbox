"""K5.9-C Offline Tests for ESP32-S31 backup_flash.ps1 ROM Baudrate Reliability.

Strictly offline (zero COM7 / serial port access; never reads live backups):
  1. Default invocation uses ROM initial baud 115200 across Step 1 (read-mac)
     and Step 2 (5x cross-process --before no-reset --no-stub read-flash).
  2. Non-initial baud (e.g. 460800 / 921600 / 230400) and invalid baud/port/min-count
     fail closed BEFORE creating OutDir or launching Python/esptool, emitting
     stable ERR_CODEs and actionable diagnostics.
  3. Cross-process offline ROM state-machine simulation (via PYTHONPATH fake esptool)
     verifies:
     - Field failure model: switching ROM away from 115200 in Step 1 (`--after no-reset`)
       causes Step 2 (`--before no-reset`) to fail with `No serial data received`.
     - Fixed `backup_flash.ps1 -ConfirmBackup` keeps ROM strictly at 115200 across all
       6 cross-process `esptool --no-stub` invocations, reads all 5 regions, verifies
       partition table byte-for-byte + real `mdb1_verify.py`, and emits a valid manifest.
  4. Existing safety gates (partition table mismatch, MDB1 failure, empty PSModulePath)
     remain strictly enforced.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SAFE_BOOT_DIR = REPO_ROOT / "docs" / "safe_boot"
sys.path.insert(0, str(REPO_ROOT / "mdl" / "tools" / "harness"))

from test_k5_6_safe_boot_tools import (  # noqa: E402
    AUTHORIZED_REGIONS,
    build_bank,
    make_fake_mdl,
    run_ps1,
    sha256_bytes,
)

FAKE_ESPTOOL_CODE = r'''
import json
import os
import sys
from pathlib import Path

ROM_INITIAL_BAUD = 115200

def main() -> int:
    argv = sys.argv[1:]
    state_path = Path(os.environ["K59C_SIM_STATE"])
    log_path = Path(os.environ["K59C_SIM_LOG"])
    data_dir = Path(os.environ["K59C_SIM_FLASH_DIR"])

    def get_opt(flag: str, default: str = "") -> str:
        if flag in argv:
            idx = argv.index(flag)
            if idx + 1 < len(argv):
                return argv[idx + 1]
        return default

    port = get_opt("-p")
    baud = int(get_opt("-b", "115200"))
    before = get_opt("--before", "default-reset")
    after = get_opt("--after", "hard-reset")
    no_stub = "--no-stub" in argv

    # Safety guard: this offline test MUST NEVER receive COM7
    if port.upper() == "COM7":
        print("FATAL: offline fake esptool received COM7!", file=sys.stderr)
        return 99

    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {"rom_baud": ROM_INITIAL_BAUD}

    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    log.append({
        "argv": argv,
        "port": port,
        "baud": baud,
        "before": before,
        "after": after,
        "no_stub": no_stub,
        "rom_baud_before_connect": state["rom_baud"],
    })
    log_path.write_text(json.dumps(log), encoding="utf-8")

    # Model real ESP32-S31 --no-stub ROM bootloader sync behavior:
    # esptool ALWAYS probes ROM sync at 115200 before optional CHANGE_BAUDRATE.
    if before == "default-reset":
        state["rom_baud"] = ROM_INITIAL_BAUD
    elif before == "no-reset":
        if state["rom_baud"] != ROM_INITIAL_BAUD:
            print("A fatal error occurred: Failed to connect to ESP32-S31: No serial data received.", file=sys.stderr)
            return 2

    # Switch ROM baud if non-initial baud requested
    if baud != ROM_INITIAL_BAUD:
        state["rom_baud"] = baud

    if "read-mac" in argv:
        print("Detecting chip type... ESP32-S31")
        print("Chip is ESP32-S31 (revision v0.0)")
        print("MAC: 11:22:33:44:55:66")
    elif "read-flash" in argv:
        rf_idx = argv.index("read-flash")
        off = int(argv[rf_idx + 1], 0)
        size = int(argv[rf_idx + 2], 0)
        dst = Path(argv[rf_idx + 3])
        src_map = {
            0x00002000: data_dir / "bootloader_0x2000.bin",
            0x00008000: data_dir / "partition_table_0x8000.bin",
            0x00009000: data_dir / "nvs_0x9000.bin",
            0x00010000: data_dir / "factory_0x10000.bin",
            0x00190000: data_dir / "mdl_store_0x190000.bin",
        }
        src = src_map[off]
        raw = src.read_bytes()
        assert len(raw) == size, f"sim flash size mismatch for 0x{off:x}: {len(raw)} != {size}"
        dst.write_bytes(raw)
    else:
        print(f"Unsupported fake command: {argv}", file=sys.stderr)
        return 3

    if after == "hard-reset":
        state["rom_baud"] = ROM_INITIAL_BAUD
    state_path.write_text(json.dumps(state), encoding="utf-8")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def _setup_sim_env(tdir: Path, corrupt_pt: bool = False, drop_app: bool = False) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    shim_dir = tdir / "shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "esptool.py").write_text(FAKE_ESPTOOL_CODE, encoding="utf-8")

    flash_dir = tdir / "sim_flash"
    flash_dir.mkdir(parents=True, exist_ok=True)

    ref_pt_bytes = b"\xAA\x50" + bytes((i * 19 + 5) & 0xFF for i in range(3070))
    ref_pt_path = tdir / "trusted_ref_pt.bin"
    ref_pt_path.write_bytes(ref_pt_bytes)

    mods = [make_fake_mdl("app_handwrite"), make_fake_mdl("app_rgb_lab")]
    if not drop_app:
        mods.append(make_fake_mdl("smart_pad"))
    bank0 = build_bank(1, [make_fake_mdl("old_only")])
    bank1 = build_bank(2, mods)
    mdl_store_bytes = bank0 + bank1

    for name, _off, sz, fname in AUTHORIZED_REGIONS:
        if name == "partition_table":
            pt_data = bytearray(ref_pt_bytes + b"\xFF" * (sz - len(ref_pt_bytes)))
            if corrupt_pt:
                pt_data[42] ^= 0xFF
            (flash_dir / fname).write_bytes(bytes(pt_data))
        elif name == "mdl_store":
            assert len(mdl_store_bytes) == sz
            (flash_dir / fname).write_bytes(mdl_store_bytes)
        else:
            (flash_dir / fname).write_bytes(bytes([0x5A]) * sz)

    state_path = tdir / "rom_state.json"
    log_path = tdir / "esptool_calls.json"

    env = os.environ.copy()
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(shim_dir) + (os.pathsep + prev_pp if prev_pp else "")
    env["K59C_SIM_STATE"] = str(state_path)
    env["K59C_SIM_LOG"] = str(log_path)
    env["K59C_SIM_FLASH_DIR"] = str(flash_dir)
    return ref_pt_path, flash_dir, state_path, log_path, env


class K59CBackupRomBaudTests(unittest.TestCase):
    def test_01_default_dry_run_uses_115200_and_never_switches_baud(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt = tdir / "partition-table.bin"
            ref_pt.write_bytes(b"\xAA\x50" + b"\xFF" * 3070)

            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                ["-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertEqual(cp.stderr.strip(), "")
            self.assertIn("[DRY-RUN PASS]", cp.stdout)
            self.assertIn("DRY-RUN (default; zero serial access)", cp.stdout)
            self.assertIn("115200 bps", cp.stdout)
            self.assertIn("-b 115200 --before default-reset --after no-reset --no-stub read-mac", cp.stdout)
            self.assertIn("before=no-reset after=no-reset baud=115200 --no-stub", cp.stdout)
            self.assertIn("before=no-reset after=hard-reset baud=115200 --no-stub", cp.stdout)
            self.assertNotIn("460800", cp.stdout)

    def test_02_non_initial_and_invalid_configs_rejected_before_serial(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt, _flash_dir, _state, log_path, env = _setup_sim_env(tdir)

            # 2a. Non-initial baud rates rejected in Dry-Run with clear diagnostic
            for bad_baud in ("460800", "921600", "230400", "57600"):
                cp = run_ps1(
                    SAFE_BOOT_DIR / "backup_flash.ps1",
                    ["-RefPartitionTablePath", str(ref_pt), "-Baud", bad_baud],
                    env=env,
                )
                self.assertNotEqual(cp.returncode, 0, f"expected failure for -Baud {bad_baud}")
                self.assertIn("ERR_CODE=ERR_UNSAFE_NO_RESET_BAUD", cp.stderr)
                self.assertIn("115200", cp.stderr)
                self.assertIn("no-reset", cp.stderr)

            # 2b. Live -ConfirmBackup with -Baud 460800 MUST abort BEFORE OutDir creation & BEFORE Python/serial
            out_dir = tdir / "must_not_be_created"
            cp_live = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                [
                    "-Port", "COM_OFFLINE_SIM",
                    "-Baud", "460800",
                    "-OutDir", str(out_dir),
                    "-RefPartitionTablePath", str(ref_pt),
                    "-PythonExe", sys.executable,
                    "-ConfirmBackup",
                ],
                env=env,
            )
            self.assertNotEqual(cp_live.returncode, 0)
            self.assertIn("ERR_CODE=ERR_UNSAFE_NO_RESET_BAUD", cp_live.stderr)
            self.assertFalse(out_dir.exists(), "OutDir must not be created when pre-serial gate fails")
            self.assertFalse(log_path.exists(), "esptool/Python must NOT be invoked when baud gate fails")

            # 2c. Non-positive baud rejected with ERR_INVALID_BAUD
            for zero_neg in ("0", "-115200"):
                cp_z = run_ps1(
                    SAFE_BOOT_DIR / "backup_flash.ps1",
                    ["-RefPartitionTablePath", str(ref_pt), "-Baud", zero_neg],
                    env=env,
                )
                self.assertNotEqual(cp_z.returncode, 0)
                self.assertIn("ERR_CODE=ERR_INVALID_BAUD", cp_z.stderr)

            # 2d. Empty port & invalid MinModuleCount rejected before serial
            cp_port = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                ["-Port", " ", "-RefPartitionTablePath", str(ref_pt)],
                env=env,
            )
            self.assertNotEqual(cp_port.returncode, 0)
            self.assertIn("ERR_CODE=ERR_INVALID_PORT", cp_port.stderr)

            cp_min = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                ["-MinModuleCount", "0", "-RefPartitionTablePath", str(ref_pt)],
                env=env,
            )
            self.assertNotEqual(cp_min.returncode, 0)
            self.assertIn("ERR_CODE=ERR_INVALID_MIN_MODULES", cp_min.stderr)

    def test_03_cross_process_no_reset_rom_state_machine_e2e_offline(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt, flash_dir, state_path, log_path, env = _setup_sim_env(tdir)

            # 3a. Prove fake ROM state machine faithfully reproduces the field 460800 failure:
            # Step 1 read-mac at 460800 succeeds, then Step 2 no-reset read-flash fails!
            r1 = subprocess.run(
                [sys.executable, "-m", "esptool", "--chip", "esp32s31", "-p", "COM_OFFLINE_SIM",
                 "-b", "460800", "--before", "default-reset", "--after", "no-reset", "--no-stub", "read-mac"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = subprocess.run(
                [sys.executable, "-m", "esptool", "--chip", "esp32s31", "-p", "COM_OFFLINE_SIM",
                 "-b", "460800", "--before", "no-reset", "--after", "no-reset", "--no-stub",
                 "read-flash", "0x2000", "0x6000", str(tdir / "fail_boot.bin")],
                capture_output=True, text=True, env=env,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("No serial data received", r2.stderr)

            # Reset sim logs/state and run real backup_flash.ps1 -ConfirmBackup with default baud (115200)
            state_path.unlink()
            log_path.unlink()
            out_dir = tdir / "backup_out"
            env_no_psmod = dict(env)
            env_no_psmod["PSModulePath"] = ""

            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                [
                    "-Port", "COM_OFFLINE_SIM",
                    "-OutDir", str(out_dir),
                    "-RefPartitionTablePath", str(ref_pt),
                    "-PythonExe", sys.executable,
                    "-ConfirmBackup",
                ],
                env=env_no_psmod,
            )
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("[STEP 1 OK] Verified chip=ESP32-S31 MAC=11:22:33:44:55:66", cp.stdout)
            self.assertIn("[STEP 3 OK] Backed-up partition table matches reference byte-for-byte.", cp.stdout)
            self.assertIn("[BACKUP VERIFIED]", cp.stdout)

            # Verify all 6 cross-process esptool calls stayed strictly at 115200 with --no-stub
            calls = json.loads(log_path.read_text(encoding="utf-8"))
            self.assertEqual(len(calls), 6, f"expected 1 read-mac + 5 read-flash calls, got {len(calls)}")
            for idx, c in enumerate(calls):
                self.assertEqual(c["baud"], 115200, f"call #{idx} switched baud: {c}")
                self.assertTrue(c["no_stub"], f"call #{idx} missing --no-stub: {c}")
                self.assertEqual(c["rom_baud_before_connect"], 115200, f"call #{idx} saw drifted ROM baud: {c}")
            self.assertEqual(calls[0]["before"], "default-reset")
            self.assertEqual(calls[0]["after"], "no-reset")
            for idx in range(1, 5):
                self.assertEqual(calls[idx]["before"], "no-reset")
                self.assertEqual(calls[idx]["after"], "no-reset")
            self.assertEqual(calls[5]["before"], "no-reset")
            self.assertEqual(calls[5]["after"], "hard-reset")

            # Verify emitted manifest integrity
            mpath = out_dir / "backup_sha256_manifest.json"
            self.assertTrue(mpath.exists())
            manifest = json.loads(mpath.read_text(encoding="utf-8-sig"))
            self.assertEqual(manifest["schema_version"], "k5.7-d-v1")
            self.assertEqual(manifest["device_identity"]["chip"], "ESP32-S31")
            self.assertEqual(manifest["device_identity"]["mac"], "11:22:33:44:55:66")
            self.assertTrue(manifest["partition_table_verified"])
            self.assertTrue(manifest["mdb1_verified"])
            self.assertEqual(manifest["mdb1_summary"]["active_count"], 3)
            self.assertEqual(len(manifest["regions"]), 5)
            for reg, (name, _off, sz, fname) in zip(manifest["regions"], AUTHORIZED_REGIONS):
                self.assertEqual(reg["name"], name)
                self.assertEqual(reg["size"], sz)
                self.assertEqual(reg["sha256"], sha256_bytes((flash_dir / fname).read_bytes()))

    def test_04_preserved_gates_partition_mismatch_and_mdb1_failure(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")

        # 4a. Corrupted partition table readback -> ERR_PART_TABLE_MISMATCH, no manifest
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt, _fd, _st, _lg, env = _setup_sim_env(tdir, corrupt_pt=True)
            out_dir = tdir / "out_bad_pt"
            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                [
                    "-Port", "COM_OFFLINE_SIM",
                    "-OutDir", str(out_dir),
                    "-RefPartitionTablePath", str(ref_pt),
                    "-PythonExe", sys.executable,
                    "-ConfirmBackup",
                ],
                env=env,
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_PART_TABLE_MISMATCH", cp.stderr)
            self.assertFalse((out_dir / "backup_sha256_manifest.json").exists())

        # 4b. Missing required user app in MDB1 -> ERR_MDB1_VERIFY_FAILED, no manifest
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt, _fd, _st, _lg, env = _setup_sim_env(tdir, drop_app=True)
            out_dir = tdir / "out_bad_mdb1"
            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                [
                    "-Port", "COM_OFFLINE_SIM",
                    "-OutDir", str(out_dir),
                    "-RefPartitionTablePath", str(ref_pt),
                    "-PythonExe", sys.executable,
                    "-ConfirmBackup",
                ],
                env=env,
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_MDB1_VERIFY_FAILED", cp.stderr)
            self.assertFalse((out_dir / "backup_sha256_manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
