"""K5.6-D Offline Unit Tests for MDB1 Verifier and Hardened Safe-Boot Scripts.

Zero serial/COM7 access: constructs synthetic 256 KiB dual-bank MDB1 binaries
and mock backup manifests in a temp directory to prove every pre-flash safety
gate fails closed with non-zero exit codes.
"""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SAFE_BOOT_DIR = REPO_ROOT / "docs" / "safe_boot"
sys.path.insert(0, str(SAFE_BOOT_DIR))
import mdb1_verify  # noqa: E402


def make_fake_mdl(name: str, payload: bytes = b"\x13\x00\x00\x00" * 8) -> bytes:
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, mdb1_verify.MDL_MAGIC, 10, 2, crc)
    name_b = name.encode("ascii")[:15]
    hdr[72 : 72 + len(name_b)] = name_b
    return bytes(hdr) + payload


def build_bank(seq: int, modules: list[bytes]) -> bytes:
    body = bytearray()
    for img in modules:
        body += struct.pack("<I", len(img))
        body += img
        pad = ((len(img) + 3) & ~3) - len(img)
        body += b"\x00" * pad
    crc = zlib.crc32(body) & 0xFFFFFFFF
    hdr = struct.pack("<5I", mdb1_verify.BANK_MAGIC, seq, len(modules), len(body), crc)
    bank = bytearray(b"\xff" * mdb1_verify.BANK_SIZE)
    bank[: len(hdr)] = hdr
    bank[len(hdr) : len(hdr) + len(body)] = body
    return bytes(bank)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class K56SafeBootToolsTests(unittest.TestCase):
    def test_01_mdb1_valid_dual_bank_selects_higher_seq(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mdl_store.bin"
            b0 = build_bank(4, [make_fake_mdl("old_only")])
            b1 = build_bank(
                5,
                [
                    make_fake_mdl("app_handwrite"),
                    make_fake_mdl("app_rgb_lab"),
                    make_fake_mdl("smart_pad"),
                ],
            )
            p.write_bytes(b0 + b1)
            res = mdb1_verify.verify_mdl_store(
                p, expect_modules=["app_handwrite", "app_rgb_lab", "smart_pad"], min_count=3
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["active_bank"], 1)
            self.assertEqual(res["active_seq"], 5)
            self.assertEqual(res["active_count"], 3)
            self.assertEqual(
                res["active_module_names"], ["app_handwrite", "app_rgb_lab", "smart_pad"]
            )

    def test_02_mdb1_corrupt_bank1_falls_back_to_bank0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mdl_store.bin"
            b0 = build_bank(
                7,
                [
                    make_fake_mdl("app_handwrite"),
                    make_fake_mdl("app_rgb_lab"),
                    make_fake_mdl("smart_pad"),
                ],
            )
            b1 = bytearray(build_bank(8, [make_fake_mdl("app_handwrite")]))
            b1[25] ^= 0xFF  # Corrupt bank1 payload -> CRC mismatch
            p.write_bytes(b0 + bytes(b1))
            res = mdb1_verify.verify_mdl_store(
                p, expect_modules=["app_handwrite", "app_rgb_lab", "smart_pad"], min_count=3
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["active_bank"], 0)
            self.assertFalse(res["banks"][1]["valid"])

    def test_03_mdb1_rejects_missing_app_and_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mdl_store.bin"
            b0 = build_bank(1, [make_fake_mdl("app_handwrite"), make_fake_mdl("app_rgb_lab")])
            b1 = b"\xff" * mdb1_verify.BANK_SIZE
            p.write_bytes(b0 + b1)
            cp = subprocess.run(
                [sys.executable, str(SAFE_BOOT_DIR / "mdb1_verify.py"), str(p)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(cp.returncode, 0)
            data = json.loads(cp.stdout)
            self.assertFalse(data["ok"])
            self.assertTrue(any("smart_pad" in e for e in data["errors"]))

    def test_04_mdb1_rejects_corrupt_inner_mdl_crc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mdl_store.bin"
            bad_img = bytearray(make_fake_mdl("app_handwrite"))
            bad_img[-1] ^= 0x55  # Corrupt inner MDL payload while outer bank CRC is recomputed
            b0 = build_bank(
                2,
                [bytes(bad_img), make_fake_mdl("app_rgb_lab"), make_fake_mdl("smart_pad")],
            )
            p.write_bytes(b0 + b"\xff" * mdb1_verify.BANK_SIZE)
            res = mdb1_verify.verify_mdl_store(p)
            self.assertFalse(res["ok"])
            self.assertIn("inner MDL payload CRC mismatch", res["banks"][0]["error"])

    def test_05_powershell_gates_fail_closed_without_touching_com7(self) -> None:
        if sys.platform != "win32":
            self.skipTest("PowerShell gate tests run on Windows")

        # 5a. backup_flash.ps1 -DryRun succeeds cleanly
        cp = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(SAFE_BOOT_DIR / "backup_flash.ps1"),
                "-DryRun",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertIn("[DRY-RUN PASS]", cp.stdout)

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # Prepare synthetic 5-region backup + manifest
            region_specs = [
                ("bootloader", "bootloader_0x2000.bin", 0x6000),
                ("partition_table", "partition_table_0x8000.bin", 0x1000),
                ("nvs", "nvs_0x9000.bin", 0x6000),
                ("factory", "factory_0x10000.bin", 0x180000),
                ("mdl_store", "mdl_store_0x190000.bin", 0x40000),
            ]
            regs = []
            for name, fname, sz in region_specs:
                data = bytes([0xAA]) * sz
                (tdir / fname).write_bytes(data)
                regs.append(
                    {
                        "name": name,
                        "offset": "0x0",
                        "end": "0x0",
                        "size": sz,
                        "file": fname,
                        "sha256": sha256_bytes(data),
                    }
                )
            manifest = {
                "schema_version": "k5.6-d-v1",
                "device_identity": {"chip": "ESP32-S31", "mac": "aa:bb:cc:dd:ee:ff", "port": "COM7"},
                "mdb1_verified": True,
                "mdb1_summary": {
                    "active_bank": 0,
                    "active_seq": 3,
                    "active_count": 3,
                    "modules": ["app_handwrite", "app_rgb_lab", "smart_pad"],
                },
                "regions": regs,
            }
            mpath = tdir / "backup_sha256_manifest.json"
            mpath.write_text(json.dumps(manifest), encoding="utf-8")

            # 5b. flash_kernel_factory.ps1 -ConfirmFlash WITHOUT -BackupManifestPath MUST abort!
            cp_no_bm = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(SAFE_BOOT_DIR / "flash_kernel_factory.ps1"),
                    "-ConfirmFlash",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(cp_no_bm.returncode, 0)
            self.assertIn("REQUIRES -BackupManifestPath", cp_no_bm.stdout + cp_no_bm.stderr)

            # 5c. Dry-Run with valid backup manifest PASSES
            cp_ok = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(SAFE_BOOT_DIR / "flash_kernel_factory.ps1"),
                    "-BackupManifestPath",
                    str(mpath),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stdout + cp_ok.stderr)
            self.assertIn("[BACKUP GATE OK]", cp_ok.stdout)
            self.assertIn("[DRY-RUN PASS]", cp_ok.stdout)

            # 5d. Non-SAFE_BOOT sdkconfig MUST abort!
            bad_sc = tdir / "bad_sdkconfig"
            bad_sc.write_text("CONFIG_MDL_AUTO_RESTORE=y\nCONFIG_MDL_PERSIST_WRITE=y\n", encoding="utf-8")
            cp_bad_sc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(SAFE_BOOT_DIR / "flash_kernel_factory.ps1"),
                    "-SdkconfigPath",
                    str(bad_sc),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(cp_bad_sc.returncode, 0)
            self.assertIn("NOT a verified SAFE_BOOT build", cp_bad_sc.stdout + cp_bad_sc.stderr)

            # 5e. Restore script with -BackupManifestPath (Dry-Run) validates backup factory image
            cp_rest = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(SAFE_BOOT_DIR / "restore_reference_factory.ps1"),
                    "-BackupManifestPath",
                    str(mpath),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(cp_rest.returncode, 0, cp_rest.stdout + cp_rest.stderr)
            self.assertIn("verified_live_backup", cp_rest.stdout)

            # 5f. Tampered backup SHA256 MUST abort flash_kernel_factory.ps1!
            (tdir / "mdl_store_0x190000.bin").write_bytes(bytes([0xBB]) * 0x40000)
            cp_tamper = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(SAFE_BOOT_DIR / "flash_kernel_factory.ps1"),
                    "-BackupManifestPath",
                    str(mpath),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(cp_tamper.returncode, 0)
            self.assertIn("SHA256 mismatch", cp_tamper.stdout + cp_tamper.stderr)


if __name__ == "__main__":
    unittest.main()
