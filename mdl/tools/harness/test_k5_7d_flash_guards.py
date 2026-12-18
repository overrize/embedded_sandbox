"""K5.7-D Negative Security & Cross-Environment Tests for Flash Guards and Serial DTR/RTS.

Covers every K5.7-D requirement without touching COM7:
  1. Missing ExpectedSha256 + unreadable/missing audit report MUST reject BOTH
     safe-boot flashing (`flash_kernel_factory.ps1`) and traditional factory
     restore (`restore_reference_factory.ps1`) with `ERR_CODE=ERR_MISSING_EXPECTED_SHA256`.
  2. Missing trusted reference partition table MUST reject `backup_flash.ps1`
     with `ERR_CODE=ERR_MISSING_REF_PART_TABLE` (cannot emit flash-usable manifest).
  3. Backup region name, offset, size, end, and SHA256 MUST match fixed authorized
     partition layout; tampering offset/size/name or dropping partition_table_verified
     MUST abort with stable ERR_CODEs.
  4. Zero `Get-FileHash` module autoload dependency: scripts execute cleanly even
     under empty `PSModulePath=""` (pure .NET SHA256).
  5. All 3 scripts default to Dry-Run (zero device access/writes) with no flags.
  6. `SerialKernelSession` sets `dtr=False` and `rts=False` strictly BEFORE `open()`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SAFE_BOOT_DIR = REPO_ROOT / "docs" / "safe_boot"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
sys.path.insert(0, str(REPO_ROOT / "mdl" / "tools" / "harness"))
sys.path.insert(0, str(HIL_DIR))

from test_k5_6_safe_boot_tools import make_authorized_backup, run_ps1, sha256_bytes  # noqa: E402
import hil_common  # noqa: E402


class K57DFlashGuardsTests(unittest.TestCase):
    def _make_fw_and_sdkconfig(self, tdir: Path) -> tuple[Path, Path, str]:
        fw = tdir / "esp32s31_kernel.bin"
        data = b"\xE9\x04\x02\x30" + b"\x5A" * 4092
        fw.write_bytes(data)
        sc = tdir / "sdkconfig"
        sc.write_text(
            "CONFIG_MDL_SAFE_BOOT=y\n"
            "# CONFIG_MDL_AUTO_RESTORE is not set\n"
            "# CONFIG_MDL_PERSIST_WRITE is not set\n",
            encoding="utf-8",
        )
        return fw, sc, sha256_bytes(data)

    def test_01_missing_expected_sha256_rejects_safe_boot_flash(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            fw, sc, _ = self._make_fw_and_sdkconfig(tdir)
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                [
                    "-FirmwarePath", str(fw),
                    "-SdkconfigPath", str(sc),
                    "-AuditReportPath", str(tdir / "nonexistent_audit.json"),
                ],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_MISSING_EXPECTED_SHA256", cp.stderr)

    def test_02_missing_expected_sha256_rejects_traditional_restore(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_fw = tdir / "esp32s31_mdl.bin"
            ref_fw.write_bytes(b"\xE9\x04\x02\x30" + b"\x11" * 4092)
            cp = run_ps1(
                SAFE_BOOT_DIR / "restore_reference_factory.ps1",
                [
                    "-ReferenceFirmwarePath", str(ref_fw),
                    "-AuditReportPath", str(tdir / "nonexistent_audit.json"),
                ],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_MISSING_EXPECTED_SHA256", cp.stderr)

    def test_03_missing_reference_partition_table_rejects_backup(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                ["-RefPartitionTablePath", str(tdir / "missing_partition_table.bin")],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_MISSING_REF_PART_TABLE", cp.stderr)

    def test_04_backup_default_invocation_is_dry_run_without_flags(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ref_pt = tdir / "partition-table.bin"
            ref_pt.write_bytes(b"\xAA\x50" + b"\xFF" * 3070)
            # Invoke WITHOUT -DryRun and WITHOUT -ConfirmBackup: MUST stay Dry-Run!
            cp = run_ps1(
                SAFE_BOOT_DIR / "backup_flash.ps1",
                ["-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("[DRY-RUN PASS]", cp.stdout)
            self.assertIn("DRY-RUN (default; zero serial access)", cp.stdout)

    def test_05_backup_manifest_layout_mismatches_rejected(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            fw, sc, fw_sha = self._make_fw_and_sdkconfig(tdir)
            mpath, base = make_authorized_backup(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"

            # 5a. Wrong offset (e.g. factory offset shifted from 0x10000 to 0x20000)
            bad_off = json.loads(json.dumps(base))
            for r in bad_off["regions"]:
                if r["name"] == "factory":
                    r["offset"] = "0x20000"
            m_off = tdir / "m_bad_off.json"
            m_off.write_text(json.dumps(bad_off), encoding="utf-8")
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                ["-FirmwarePath", str(fw), "-SdkconfigPath", str(sc), "-ExpectedSha256", fw_sha, "-BackupManifestPath", str(m_off), "-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_BACKUP_LAYOUT_MISMATCH", cp.stderr)

            # 5b. Wrong size (mdl_store shrunk from 0x40000 to 0x20000)
            bad_sz = json.loads(json.dumps(base))
            for r in bad_sz["regions"]:
                if r["name"] == "mdl_store":
                    r["size"] = 0x20000
            m_sz = tdir / "m_bad_sz.json"
            m_sz.write_text(json.dumps(bad_sz), encoding="utf-8")
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                ["-FirmwarePath", str(fw), "-SdkconfigPath", str(sc), "-ExpectedSha256", fw_sha, "-BackupManifestPath", str(m_sz), "-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_BACKUP_LAYOUT_MISMATCH", cp.stderr)

            # 5c. Missing partition_table_verified=true
            bad_pt = json.loads(json.dumps(base))
            bad_pt["partition_table_verified"] = False
            m_pt = tdir / "m_bad_pt.json"
            m_pt.write_text(json.dumps(bad_pt), encoding="utf-8")
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                ["-FirmwarePath", str(fw), "-SdkconfigPath", str(sc), "-ExpectedSha256", fw_sha, "-BackupManifestPath", str(m_pt), "-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_PART_TABLE_NOT_VERIFIED", cp.stderr)

            # 5d. Unauthorized region name
            bad_nm = json.loads(json.dumps(base))
            bad_nm["regions"][0]["name"] = "rogue_region"
            m_nm = tdir / "m_bad_nm.json"
            m_nm.write_text(json.dumps(bad_nm), encoding="utf-8")
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                ["-FirmwarePath", str(fw), "-SdkconfigPath", str(sc), "-ExpectedSha256", fw_sha, "-BackupManifestPath", str(m_nm), "-RefPartitionTablePath", str(ref_pt)],
            )
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("ERR_CODE=ERR_BACKUP_LAYOUT_MISMATCH", cp.stderr)

    def test_06_no_get_filehash_and_works_with_empty_psmodulepath(self) -> None:
        # Static check: none of the 3 scripts may rely on Get-FileHash module autoload
        for ps_name in ("backup_flash.ps1", "flash_kernel_factory.ps1", "restore_reference_factory.ps1"):
            txt = (SAFE_BOOT_DIR / ps_name).read_text(encoding="utf-8")
            self.assertNotIn("Get-FileHash", txt, f"{ps_name} must use pure .NET SHA256 instead of Get-FileHash")

        if sys.platform != "win32":
            self.skipTest("Windows PowerShell test")

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            fw, sc, fw_sha = self._make_fw_and_sdkconfig(tdir)
            mpath, _ = make_authorized_backup(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            env = os.environ.copy()
            env["PSModulePath"] = ""
            cp = run_ps1(
                SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                [
                    "-FirmwarePath", str(fw),
                    "-SdkconfigPath", str(sc),
                    "-ExpectedSha256", fw_sha,
                    "-BackupManifestPath", str(mpath),
                    "-RefPartitionTablePath", str(ref_pt),
                ],
                env=env,
            )
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertIn("[BACKUP GATE OK]", cp.stdout)
            self.assertIn("[DRY-RUN PASS]", cp.stdout)

    def test_07_serial_kernel_session_sets_dtr_rts_false_before_open(self) -> None:
        events: list[tuple[str, object]] = []

        class FakeSerial:
            def __init__(self) -> None:
                self._dtr = None
                self._rts = None
                self.port = None
                self.baudrate = None
                self.timeout = None
                self.opened = False

            @property
            def dtr(self):
                return self._dtr

            @dtr.setter
            def dtr(self, val: bool) -> None:
                events.append(("set_dtr", val))
                self._dtr = val

            @property
            def rts(self):
                return self._rts

            @rts.setter
            def rts(self, val: bool) -> None:
                events.append(("set_rts", val))
                self._rts = val

            def open(self) -> None:
                events.append(("open", (self._dtr, self._rts)))
                self.opened = True

            def reset_input_buffer(self) -> None:
                events.append(("reset_input_buffer", None))

            def read(self, size: int = 4096) -> bytes:
                return b""

            def write(self, data: bytes) -> int:
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                events.append(("close", None))

        fake_mod = types.ModuleType("serial")
        fake_mod.Serial = FakeSerial  # type: ignore[attr-defined]
        orig = sys.modules.get("serial")
        sys.modules["serial"] = fake_mod
        try:
            sess = hil_common.SerialKernelSession(port="COM99", baud=921600)
            sess.close()
        finally:
            if orig is None:
                sys.modules.pop("serial", None)
            else:
                sys.modules["serial"] = orig

        self.assertIn(("set_dtr", False), events)
        self.assertIn(("set_rts", False), events)
        open_idx = next(i for i, e in enumerate(events) if e[0] == "open")
        dtr_idx = events.index(("set_dtr", False))
        rts_idx = events.index(("set_rts", False))
        self.assertLess(dtr_idx, open_idx, f"dtr=False must precede open(): {events}")
        self.assertLess(rts_idx, open_idx, f"rts=False must precede open(): {events}")
        self.assertEqual(events[open_idx][1], (False, False))


if __name__ == "__main__":
    unittest.main()
