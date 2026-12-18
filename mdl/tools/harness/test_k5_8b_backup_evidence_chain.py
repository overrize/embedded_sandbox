"""K5.8-B Regression Tests: Windows PowerShell UTF-8 BOM Backup Manifest & Strict HIL L0 Evidence Chain.

Zero device / COM7 access: constructs production-format backup fixtures using the
REAL `docs/safe_boot/mdb1_verify.py` CLI and REAL Windows `powershell.exe`
`Set-Content -Encoding UTF8` (producing actual `EF BB BF` UTF-8 BOM) as well as
BOM-less UTF-8 files.

Covers:
  1. Positive: PowerShell 5.1 UTF-8 BOM manifest + real mdb1_verify.py output + 5 regions -> HIL L0 PASS.
  2. Positive: BOM-less UTF-8 manifest (and BOM-encoded mdb1_verification.json / prior report) -> PASS.
  3. Positive: Independent MOCK mode without backup_manifest still passes, while MOCK report is rejected in HIL mode.
  4. Negative: Missing mdb1_verification.json MUST FAIL (never skip CRC loop!).
  5. Negative: Device identity failures (wrong chip, bad MAC, missing port, mismatched expected MAC).
  6. Negative: Partition & region failures (partition_table_verified=false, missing/duplicate/unknown region,
               bad offset/size/end, missing region file, tampered region SHA256).
  7. Negative: MDB1 & module consistency failures (ok=false, wrong file basename, bank/seq/count mismatch,
               duplicate module names in manifest/mdb1/device, missing required app, extra module,
               per-module CRC mismatch, stored_bytes mismatch, banks[] mismatch, binary tamper).
  8. Negative: Pre-serial gate refuses to open COM7 (`SerialKernelSession` NEVER instantiated!) when
               evidence is missing/invalid across `run_hil_l0`, `run_hil_suite`, `run_hil_l1`, `run_hil_l2`, `run_hil_l3`.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
SAFE_BOOT_DIR = REPO_ROOT / "docs" / "safe_boot"
for p in (HARNESS_DIR, HIL_DIR, SAFE_BOOT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import hil_common  # noqa: E402
import mdb1_verify  # noqa: E402
import run_hil_l0  # noqa: E402
import run_hil_l1  # noqa: E402
import run_hil_l2  # noqa: E402
import run_hil_l3  # noqa: E402
import run_hil_suite  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    TEST_MAC,
    MockKernelSession,
    _build_mdb1_bank,
    _default_persisted_mdl_images,
    make_stub_mdl,
)


def _write_json_via_powershell_utf8_bom(path: Path, obj: dict) -> None:
    """Write JSON using the EXACT PowerShell 5.1 command used by backup_flash.ps1 (`Set-Content -Encoding UTF8`)."""
    raw = json.dumps(obj, indent=2, ensure_ascii=False)
    if sys.platform == "win32":
        tmp_nobom = path.with_suffix(".tmp_src.json")
        tmp_nobom.write_text(raw, encoding="utf-8")
        try:
            ps_cmd = (
                f"$txt = [System.IO.File]::ReadAllText('{tmp_nobom}', [System.Text.Encoding]::UTF8); "
                f"$txt | Set-Content -Path '{path}' -Encoding UTF8"
            )
            cp = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if cp.returncode != 0:
                raise RuntimeError(f"powershell Set-Content failed: {cp.stdout} {cp.stderr}")
        finally:
            tmp_nobom.unlink(missing_ok=True)
    else:
        path.write_text(raw + "\n", encoding="utf-8-sig")


def create_production_backup_fixture(
    bdir: Path,
    *,
    mac: str = TEST_MAC,
    seq: int = 3,
    use_powershell_bom: bool = True,
    images: list[tuple[str, bytes]] | None = None,
) -> Path:
    """Build a realistic backup folder matching exact `backup_flash.ps1` + `mdb1_verify.py` output."""
    bdir.mkdir(parents=True, exist_ok=True)
    imgs = images if images is not None else _default_persisted_mdl_images()
    b0 = _build_mdb1_bank(seq, [img for _, img in imgs])
    b1 = b"\xff" * mdb1_verify.BANK_SIZE
    store_bytes = b0 + b1

    region_payloads = {
        "bootloader": ("bootloader_0x2000.bin", b"\xAA" * hil_common.AUTHORIZED_BACKUP_REGIONS["bootloader"]["size"]),
        "partition_table": (
            "partition_table_0x8000.bin",
            b"\xAA\x50" + b"\xFF" * (hil_common.AUTHORIZED_BACKUP_REGIONS["partition_table"]["size"] - 2),
        ),
        "nvs": ("nvs_0x9000.bin", b"\xFF" * hil_common.AUTHORIZED_BACKUP_REGIONS["nvs"]["size"]),
        "factory": (
            "factory_0x10000.bin",
            b"\xE9\x04\x02\x30" + b"\x00" * (hil_common.AUTHORIZED_BACKUP_REGIONS["factory"]["size"] - 4),
        ),
        "mdl_store": ("mdl_store_0x190000.bin", store_bytes),
    }

    regions_json = []
    for rname, spec in hil_common.AUTHORIZED_BACKUP_REGIONS.items():
        fname, rdata = region_payloads[rname]
        fpath = bdir / fname
        fpath.write_bytes(rdata)
        regions_json.append(
            {
                "name": rname,
                "offset": f"0x{spec['offset']:X}",
                "end": f"0x{spec['offset'] + spec['size']:X}",
                "size": spec["size"],
                "file": fname,
                "sha256": hashlib.sha256(rdata).hexdigest(),
            }
        )

    store_path = bdir / "mdl_store_0x190000.bin"
    mdb1_out = bdir / "mdb1_verification.json"
    cp = subprocess.run(
        [
            sys.executable,
            str(SAFE_BOOT_DIR / "mdb1_verify.py"),
            str(store_path),
            "--expect-modules",
            "app_handwrite,app_rgb_lab,smart_pad",
            "--min-count",
            "3",
            "--out-json",
            str(mdb1_out),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if cp.returncode != 0:
        raise RuntimeError(f"mdb1_verify.py failed on fixture: {cp.stdout} {cp.stderr}")

    mdb1_data = json.loads(mdb1_out.read_text(encoding="utf-8"))
    ref_pt_sha = hashlib.sha256(region_payloads["partition_table"][1][:3072]).hexdigest()
    manifest = {
        "schema_version": "k5.7-d-v1",
        "timestamp_utc": "2026-12-18T07:30:00Z",
        "device_identity": {"chip": "ESP32-S31", "mac": mac, "port": "COM7"},
        "partition_table_verified": True,
        "ref_partition_table_sha256": ref_pt_sha,
        "mdb1_verified": bool(mdb1_data["ok"]),
        "mdb1_summary": {
            "active_bank": mdb1_data["active_bank"],
            "active_seq": mdb1_data["active_seq"],
            "active_count": mdb1_data["active_count"],
            "modules": mdb1_data["active_module_names"],
        },
        "regions": regions_json,
    }
    manifest_path = bdir / "backup_sha256_manifest.json"
    if use_powershell_bom:
        _write_json_via_powershell_utf8_bom(manifest_path, manifest)
    else:
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest_path


class K58BBackupEvidenceChainTests(unittest.TestCase):
    def test_01_powershell_utf8_bom_and_bomless_manifests_pass_hil_l0(self) -> None:
        for use_bom in (True, False):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                mpath = create_production_backup_fixture(tdir / "bak", use_powershell_bom=use_bom)
                raw_prefix = mpath.read_bytes()[:3]
                if use_bom:
                    self.assertEqual(raw_prefix, b"\xef\xbb\xbf", "PowerShell UTF8 manifest must start with EF BB BF BOM")
                else:
                    self.assertNotEqual(raw_prefix, b"\xef\xbb\xbf", "BOM-less manifest must NOT start with UTF-8 BOM")

                # Also verify BOM-encoded mdb1_verification.json is accepted
                if use_bom:
                    mdb1_p = tdir / "bak" / "mdb1_verification.json"
                    mdb1_p.write_bytes(b"\xef\xbb\xbf" + mdb1_p.read_bytes())

                sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
                rep = run_hil_l0.run_l0(
                    sess,
                    tdir / "ev",
                    expected_elf_sha256=AUTH_ELF_SHA,
                    backup_manifest=mpath,
                    mode="HIL",
                    hb_interval_s=0.0,
                )
                self.assertTrue(rep.passed, f"use_bom={use_bom} failed: {rep.error}")
                self.assertEqual(rep.device_mac, TEST_MAC)

                # Verify BOM-encoded prior stage report is also readable by require_prior_stage
                l0_rep_path = tdir / "ev" / "hil_l0_report.json"
                if use_bom:
                    l0_rep_path.write_bytes(b"\xef\xbb\xbf" + l0_rep_path.read_bytes())
                loaded = hil_common.require_prior_stage(
                    tdir / "ev",
                    "L0",
                    expected_mode="HIL",
                    expected_run_id=rep.run_id,
                    expected_device_mac=TEST_MAC,
                    expected_elf_sha256=AUTH_ELF_SHA,
                )
                self.assertEqual(loaded["stage"], "L0")

    def test_02_independent_mock_mode_preserved_without_backup_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            rep = run_hil_l0.run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=None,
                mode="MOCK",
                hb_interval_s=0.0,
            )
            self.assertTrue(rep.passed, rep.error)
            self.assertEqual(rep.precondition_checked, "MOCK_INDEPENDENT_NO_BACKUP_MANIFEST")

            # MOCK report still MUST be rejected by HIL evidence chain
            with self.assertRaisesRegex(RuntimeError, "evidence mode mismatch"):
                hil_common.require_prior_stage(tdir / "ev", "L0", expected_mode="HIL")

            # HIL mode WITHOUT backup_manifest MUST FAIL
            rep_hil = run_hil_l0.run_l0(
                sess,
                tdir / "ev_hil",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=None,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep_hil.passed)
            self.assertIn("backup-manifest", rep_hil.error)

    def test_03_missing_mdb1_verification_json_rejected_never_skips_crc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mpath = create_production_backup_fixture(tdir / "bak", use_powershell_bom=True)
            (tdir / "bak" / "mdb1_verification.json").unlink()

            sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            rep = run_hil_l0.run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(rep.passed)
            self.assertIn("mdb1_verification.json", rep.error)

    def test_04_device_identity_and_partition_and_region_negative_cases(self) -> None:
        cases: list[tuple[str, object, str]] = [
            ("wrong_chip", lambda bm, _d: bm["device_identity"].__setitem__("chip", "ESP32-S3"), "chip mismatch"),
            ("invalid_mac", lambda bm, _d: bm["device_identity"].__setitem__("mac", "not-a-mac"), "MAC"),
            ("empty_port", lambda bm, _d: bm["device_identity"].__setitem__("port", ""), "port"),
            ("pt_unverified", lambda bm, _d: bm.__setitem__("partition_table_verified", False), "partition_table_verified"),
            ("bad_ref_pt_sha", lambda bm, _d: bm.__setitem__("ref_partition_table_sha256", "1234"), "ref_partition_table_sha256"),
            ("missing_region", lambda bm, _d: bm["regions"].pop(), "missing required authorized regions"),
            ("duplicate_region", lambda bm, _d: bm["regions"].append(dict(bm["regions"][0])), "Duplicate backup region"),
            ("unknown_region", lambda bm, _d: bm["regions"][0].__setitem__("name", "rogue"), "Unauthorized or unknown"),
            ("bad_offset", lambda bm, _d: bm["regions"][0].__setitem__("offset", "0x0"), "offset mismatch"),
            ("bad_size", lambda bm, _d: bm["regions"][0].__setitem__("size", 4096), "size mismatch"),
            ("bad_end", lambda bm, _d: bm["regions"][0].__setitem__("end", "0x9999"), "end mismatch"),
            ("missing_disk_file", lambda _bm, d: (d / "nvs_0x9000.bin").unlink(), "file missing on disk"),
            ("tampered_sha", lambda _bm, d: (d / "nvs_0x9000.bin").write_bytes(b"\x55" * 0x6000), "SHA256 mismatch"),
            ("mdb1_unverified", lambda bm, _d: bm.__setitem__("mdb1_verified", False), "mdb1_verified=true"),
        ]
        for label, mutator, expected_err in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    bdir = Path(td) / "bak"
                    mpath = create_production_backup_fixture(bdir, use_powershell_bom=True)
                    bm = hil_common.load_json_file(mpath)
                    mutator(bm, bdir)
                    _write_json_via_powershell_utf8_bom(mpath, bm)
                    with self.assertRaisesRegex(RuntimeError, expected_err):
                        hil_common.validate_and_load_backup_evidence(mpath)

        # Explicit device_mac mismatch check
        with tempfile.TemporaryDirectory() as td:
            mpath = create_production_backup_fixture(Path(td) / "bak", use_powershell_bom=True)
            with self.assertRaisesRegex(RuntimeError, "device MAC mismatch"):
                hil_common.validate_and_load_backup_evidence(mpath, expected_device_mac="11:22:33:44:55:66")

    def test_05_mdb1_bank_seq_count_name_crc_duplicates_and_binary_mismatch_rejected(self) -> None:
        # 5a. Mutate mdb1_verification.json fields
        mdb1_cases: list[tuple[str, object, str]] = [
            ("mdb1_ok_false", lambda m: m.__setitem__("ok", False), "ok=true"),
            ("mdb1_nonempty_errors", lambda m: m.__setitem__("errors", ["corrupt"]), "non-empty errors"),
            ("mdb1_wrong_file", lambda m: m.__setitem__("file", "other_store.bin"), "does not match manifest mdl_store"),
            ("mdb1_bank_mismatch", lambda m: m.__setitem__("active_bank", 1), "active_bank mismatch"),
            ("mdb1_seq_mismatch", lambda m: m.__setitem__("active_seq", 99), "active_seq mismatch"),
            ("mdb1_count_mismatch", lambda m: m.__setitem__("active_count", 2), "active_count mismatch"),
            ("mdb1_names_mismatch", lambda m: m.__setitem__("active_module_names", ["a", "b", "c"]), "active_module_names mismatch"),
            ("mdb1_empty_active_modules", lambda m: m.__setitem__("active_modules", []), "active_modules missing or length mismatch"),
            (
                "mdb1_dup_module",
                lambda m: m["active_modules"][1].__setitem__("name", m["active_modules"][0]["name"]),
                "duplicate module name",
            ),
            (
                "mdb1_bad_crc_format",
                lambda m: m["active_modules"][0].__setitem__("crc32", "not_crc"),
                "crc32",
            ),
            (
                "mdb1_banks_crc_inconsistent",
                lambda m: m["banks"][0]["modules"][0].__setitem__("crc32", "0x00000000"),
                "inconsistent with active_modules",
            ),
            (
                "mdb1_binary_crc_tamper",
                lambda m: (
                    m["active_modules"][0].__setitem__("crc32", "0x00000001"),
                    m["banks"][0]["modules"][0].__setitem__("crc32", "0x00000001"),
                ),
                "do not match mdb1_verification.json",
            ),
        ]
        for label, mutator, expected_err in mdb1_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    bdir = Path(td) / "bak"
                    mpath = create_production_backup_fixture(bdir, use_powershell_bom=True)
                    mdb1_p = bdir / "mdb1_verification.json"
                    mdata = hil_common.load_json_file(mdb1_p)
                    mutator(mdata)
                    mdb1_p.write_text(json.dumps(mdata), encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, expected_err):
                        hil_common.validate_and_load_backup_evidence(mpath)

        # 5b. Duplicate module names in manifest summary rejected
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "bak"
            mpath = create_production_backup_fixture(bdir, use_powershell_bom=False)
            bm = hil_common.load_json_file(mpath)
            bm["mdb1_summary"]["modules"] = ["app_handwrite", "app_handwrite", "smart_pad"]
            mpath.write_text(json.dumps(bm), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "duplicate module name"):
                hil_common.validate_and_load_backup_evidence(mpath)

        # 5c. Device readback anomalies against valid backup evidence: duplicate, extra, wrong seq, wrong CRC, wrong stored_bytes
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mpath = create_production_backup_fixture(tdir / "bak", use_powershell_bom=True)

            # Duplicate module in device persisted_modules
            sess_dup = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_dup.persisted_modules.append(dict(sess_dup.persisted_modules[0]))
            r_dup = run_hil_l0.run_l0(
                sess_dup, tdir / "ev_dup", expected_elf_sha256=AUTH_ELF_SHA, backup_manifest=mpath, mode="HIL", hb_interval_s=0.0
            )
            self.assertFalse(r_dup.passed)
            self.assertIn("persisted_3_apps_readable", r_dup.error)

            # Extra unexpected module in device persisted_modules (count & set mismatch)
            sess_extra = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            extra_img = make_stub_mdl("rogue_app")
            sess_extra.persisted_modules.append({"name": "rogue_app", "stored_bytes": len(extra_img), "crc32": "0x12345678"})
            orig_qj = sess_extra.query_json

            def _qj_extra(timeout_s: float = 3.0):
                js = orig_qj(timeout_s)
                js["persist_bank"]["count"] = 4
                return js

            sess_extra.query_json = _qj_extra  # type: ignore[method-assign]
            r_extra = run_hil_l0.run_l0(
                sess_extra, tdir / "ev_extra", expected_elf_sha256=AUTH_ELF_SHA, backup_manifest=mpath, mode="HIL", hb_interval_s=0.0
            )
            self.assertFalse(r_extra.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_extra.error)

            # Single-module stored_bytes mismatch
            sess_sz = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_sz.persisted_modules[1]["stored_bytes"] += 4
            r_sz = run_hil_l0.run_l0(
                sess_sz, tdir / "ev_sz", expected_elf_sha256=AUTH_ELF_SHA, backup_manifest=mpath, mode="HIL", hb_interval_s=0.0
            )
            self.assertFalse(r_sz.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_sz.error)

            # Single-module CRC mismatch
            sess_crc = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_crc.persisted_modules[2]["crc32"] = "0xBAD0BEEF"
            r_crc = run_hil_l0.run_l0(
                sess_crc, tdir / "ev_crc", expected_elf_sha256=AUTH_ELF_SHA, backup_manifest=mpath, mode="HIL", hb_interval_s=0.0
            )
            self.assertFalse(r_crc.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_crc.error)

    def test_06_never_opens_serial_port_when_evidence_missing_or_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir = tdir / "ev"

            # Fixture with missing mdb1_verification.json
            mpath = create_production_backup_fixture(tdir / "bak_bad", use_powershell_bom=True)
            (tdir / "bak_bad" / "mdb1_verification.json").unlink()

            with mock.patch.object(run_hil_l0, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_l0:
                rc = run_hil_l0.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(mpath),
                        "--evidence-dir", str(ev_dir),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(m_l0.call_count, 0)
                rep_json = json.loads((ev_dir / "hil_l0_report.json").read_text(encoding="utf-8"))
                self.assertFalse(rep_json["passed"])
                self.assertIn("mdb1_verification.json", rep_json["error"])

            with mock.patch.object(run_hil_suite, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_suite:
                rc = run_hil_suite.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(tdir / "nonexistent_manifest.json"),
                        "--evidence-dir", str(tdir / "ev_suite"),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(m_suite.call_count, 0)

            with mock.patch.object(run_hil_l1, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_l1:
                rc = run_hil_l1.main(["--port", "COM7", "--evidence-dir", str(tdir / "ev_empty")])
                self.assertEqual(rc, 1)
                self.assertEqual(m_l1.call_count, 0)

            with mock.patch.object(run_hil_l2, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_l2:
                rc = run_hil_l2.main(["--port", "COM7", "--evidence-dir", str(tdir / "ev_empty")])
                self.assertEqual(rc, 1)
                self.assertEqual(m_l2.call_count, 0)

            with mock.patch.object(run_hil_l3, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_l3:
                rc = run_hil_l3.main(["--port", "COM7", "--evidence-dir", str(tdir / "ev_empty")])
                self.assertEqual(rc, 1)
                self.assertEqual(m_l3.call_count, 0)


if __name__ == "__main__":
    unittest.main()
