"""K5.8-B / K5.8-B1 Regression Tests: Windows PowerShell UTF-8 BOM Backup Manifest,
Strict HIL L0 Evidence Chain, and 3-Way Trusted Reference Partition Table Binding.

Zero device / COM7 access: constructs completely isolated temporary fixtures using
the REAL `docs/safe_boot/mdb1_verify.py` CLI and REAL Windows `powershell.exe`
`Set-Content -Encoding UTF8` (producing actual `EF BB BF` UTF-8 BOM) as well as
BOM-less UTF-8 files, with an independent trusted 3072B reference partition table
stored OUTSIDE the backup directory under test.

Covers:
  1. Positive: PowerShell 5.1 UTF-8 BOM & BOM-less manifests + 3-way ref PT binding -> HIL L0 PASS.
  2. Positive: Independent MOCK mode without backup_manifest still passes, while MOCK report rejected in HIL.
  3. Negative: Missing mdb1_verification.json MUST FAIL (never skips CRC loop).
  4. Negative: Device identity, partition, and region integrity failures.
  5. Negative: MDB1 bank/seq/count/name/CRC/duplicate/binary-tamper failures.
  6. Negative: Pre-serial gate refuses to open COM7 (`SerialKernelSession` NEVER instantiated!) when
               evidence or trusted reference partition table is missing/invalid.
  7. K5.8-B1 3-way partition table reference binding (HIL + flash_kernel_factory.ps1 + restore_reference_factory.ps1):
     - Prior review counterexample: manifest.ref_partition_table_sha256 set to 64 zeros -> REJECTED everywhere;
     - Tampered backed-up partition_table[:3072] WITH recomputed self-reported full-region & ref SHA256
       (and even injected manifest trust-source path field) -> REJECTED everywhere;
     - Full 4096B region SHA256 retained: tampering only padding bytes [3072:4096] -> REJECTED everywhere;
     - Missing / truncated / oversized trusted reference partition table -> REJECTED everywhere (zero serial open);
     - Valid BOM & BOM-less fixtures pass HIL L0, flash_kernel_factory.ps1 Dry-Run, and restore_reference_factory.ps1 Dry-Run.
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
from test_k5_6_safe_boot_tools import run_ps1, sha256_bytes  # noqa: E402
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
    ref_pt_path: Path | None = None,
    mac: str = TEST_MAC,
    seq: int = 3,
    use_powershell_bom: bool = True,
    images: list[tuple[str, bytes]] | None = None,
) -> tuple[Path, Path]:
    """Build an isolated backup folder matching exact `backup_flash.ps1` + `mdb1_verify.py` output.

    Returns `(manifest_path, trusted_ref_pt_path)` where `trusted_ref_pt_path` lives outside `bdir`
    so the trust anchor is strictly independent of the backup directory under test.
    """
    bdir.mkdir(parents=True, exist_ok=True)
    imgs = images if images is not None else _default_persisted_mdl_images()
    b0 = _build_mdb1_bank(seq, [img for _, img in imgs])
    b1 = b"\xff" * mdb1_verify.BANK_SIZE
    store_bytes = b0 + b1

    ref_pt_bytes = b"\xAA\x50" + bytes((i * 29 + 11) & 0xFF for i in range(hil_common.REF_PART_TABLE_SIZE - 2))
    trusted_ref = ref_pt_path if ref_pt_path is not None else (bdir.parent / "trusted_ref" / "partition-table.bin")
    trusted_ref.parent.mkdir(parents=True, exist_ok=True)
    trusted_ref.write_bytes(ref_pt_bytes)

    # 4096B flash readback = 3072B partition table + 1024B trailing sector padding
    bak_pt_4096 = ref_pt_bytes + (b"\xFF" * (hil_common.AUTHORIZED_BACKUP_REGIONS["partition_table"]["size"] - len(ref_pt_bytes)))

    region_payloads = {
        "bootloader": ("bootloader_0x2000.bin", b"\xAA" * hil_common.AUTHORIZED_BACKUP_REGIONS["bootloader"]["size"]),
        "partition_table": ("partition_table_0x8000.bin", bak_pt_4096),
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
    ref_pt_sha = hashlib.sha256(ref_pt_bytes).hexdigest()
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
    return manifest_path, trusted_ref


class K58BBackupEvidenceChainTests(unittest.TestCase):
    def test_01_powershell_utf8_bom_and_bomless_manifests_pass_hil_l0(self) -> None:
        for use_bom in (True, False):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                mpath, ref_pt = create_production_backup_fixture(tdir / "bak", use_powershell_bom=use_bom)
                raw_prefix = mpath.read_bytes()[:3]
                if use_bom:
                    self.assertEqual(raw_prefix, b"\xef\xbb\xbf", "PowerShell UTF8 manifest must start with EF BB BF BOM")
                else:
                    self.assertNotEqual(raw_prefix, b"\xef\xbb\xbf", "BOM-less manifest must NOT start with UTF-8 BOM")

                if use_bom:
                    mdb1_p = tdir / "bak" / "mdb1_verification.json"
                    mdb1_p.write_bytes(b"\xef\xbb\xbf" + mdb1_p.read_bytes())

                sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
                rep = run_hil_l0.run_l0(
                    sess,
                    tdir / "ev",
                    expected_elf_sha256=AUTH_ELF_SHA,
                    backup_manifest=mpath,
                    ref_partition_table=ref_pt,
                    mode="HIL",
                    hb_interval_s=0.0,
                )
                self.assertTrue(rep.passed, f"use_bom={use_bom} failed: {rep.error}")
                self.assertEqual(rep.device_mac, TEST_MAC)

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

            with self.assertRaisesRegex(RuntimeError, "evidence mode mismatch"):
                hil_common.require_prior_stage(tdir / "ev", "L0", expected_mode="HIL")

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
            mpath, ref_pt = create_production_backup_fixture(tdir / "bak", use_powershell_bom=True)
            (tdir / "bak" / "mdb1_verification.json").unlink()

            sess = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            rep = run_hil_l0.run_l0(
                sess,
                tdir / "ev",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                ref_partition_table=ref_pt,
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
                    mpath, ref_pt = create_production_backup_fixture(bdir, use_powershell_bom=True)
                    bm = hil_common.load_json_file(mpath)
                    mutator(bm, bdir)
                    _write_json_via_powershell_utf8_bom(mpath, bm)
                    with self.assertRaisesRegex(RuntimeError, expected_err):
                        hil_common.validate_and_load_backup_evidence(mpath, ref_partition_table=ref_pt)

        with tempfile.TemporaryDirectory() as td:
            mpath, ref_pt = create_production_backup_fixture(Path(td) / "bak", use_powershell_bom=True)
            with self.assertRaisesRegex(RuntimeError, "device MAC mismatch"):
                hil_common.validate_and_load_backup_evidence(
                    mpath, expected_device_mac="11:22:33:44:55:66", ref_partition_table=ref_pt
                )

    def test_05_mdb1_bank_seq_count_name_crc_duplicates_and_binary_mismatch_rejected(self) -> None:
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
                    mpath, ref_pt = create_production_backup_fixture(bdir, use_powershell_bom=True)
                    mdb1_p = bdir / "mdb1_verification.json"
                    mdata = hil_common.load_json_file(mdb1_p)
                    mutator(mdata)
                    mdb1_p.write_text(json.dumps(mdata), encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, expected_err):
                        hil_common.validate_and_load_backup_evidence(mpath, ref_partition_table=ref_pt)

        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "bak"
            mpath, ref_pt = create_production_backup_fixture(bdir, use_powershell_bom=False)
            bm = hil_common.load_json_file(mpath)
            bm["mdb1_summary"]["modules"] = ["app_handwrite", "app_handwrite", "smart_pad"]
            mpath.write_text(json.dumps(bm), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "duplicate module name"):
                hil_common.validate_and_load_backup_evidence(mpath, ref_partition_table=ref_pt)

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            mpath, ref_pt = create_production_backup_fixture(tdir / "bak", use_powershell_bom=True)

            sess_dup = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_dup.persisted_modules.append(dict(sess_dup.persisted_modules[0]))
            r_dup = run_hil_l0.run_l0(
                sess_dup,
                tdir / "ev_dup",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                ref_partition_table=ref_pt,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(r_dup.passed)
            self.assertIn("persisted_3_apps_readable", r_dup.error)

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
                sess_extra,
                tdir / "ev_extra",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                ref_partition_table=ref_pt,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(r_extra.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_extra.error)

            sess_sz = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_sz.persisted_modules[1]["stored_bytes"] += 4
            r_sz = run_hil_l0.run_l0(
                sess_sz,
                tdir / "ev_sz",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                ref_partition_table=ref_pt,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(r_sz.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_sz.error)

            sess_crc = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
            sess_crc.persisted_modules[2]["crc32"] = "0xBAD0BEEF"
            r_crc = run_hil_l0.run_l0(
                sess_crc,
                tdir / "ev_crc",
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=mpath,
                ref_partition_table=ref_pt,
                mode="HIL",
                hb_interval_s=0.0,
            )
            self.assertFalse(r_crc.passed)
            self.assertIn("mdl_store_matches_backup_manifest", r_crc.error)

    def test_06_never_opens_serial_port_when_evidence_missing_or_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir = tdir / "ev"

            mpath, ref_pt = create_production_backup_fixture(tdir / "bak_bad", use_powershell_bom=True)
            (tdir / "bak_bad" / "mdb1_verification.json").unlink()

            with mock.patch.object(run_hil_l0, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_l0:
                rc = run_hil_l0.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(mpath),
                        "--ref-partition-table", str(ref_pt),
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
                        "--ref-partition-table", str(ref_pt),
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

    def test_07_k58b1_three_way_partition_table_binding_hil_and_ps1_gates(self) -> None:
        """K5.8-B1: 3-way binding (trusted ref 3072B <-> manifest ref_sha <-> backup 4096B[:3072])
        while retaining full 4096B region SHA256, verified across HIL + flash + restore offline gates.
        """
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            fw = tdir / "esp32s31_kernel_safe.bin"
            fw_bytes = b"\xE9\x04\x02\x30" + b"\x42" * 4092
            fw.write_bytes(fw_bytes)
            fw_sha = sha256_bytes(fw_bytes)
            sc = tdir / "sdkconfig"
            sc.write_text(
                "CONFIG_MDL_SAFE_BOOT=y\n"
                "# CONFIG_MDL_AUTO_RESTORE is not set\n"
                "# CONFIG_MDL_PERSIST_WRITE is not set\n",
                encoding="utf-8",
            )

            # 7a. Positive: both UTF-8 BOM and BOM-less pass HIL + flash + restore Dry-Run
            for use_bom in (True, False):
                bdir = tdir / f"ok_bom_{use_bom}"
                mpath, ref_pt = create_production_backup_fixture(bdir, use_powershell_bom=use_bom)
                ev = hil_common.validate_and_load_backup_evidence(mpath, ref_partition_table=ref_pt)
                self.assertEqual(ev["ref_partition_table_sha256"], sha256_bytes(ref_pt.read_bytes()))
                self.assertEqual(
                    ev["partition_table_full_sha256"],
                    sha256_bytes((bdir / "partition_table_0x8000.bin").read_bytes()),
                )
                if sys.platform == "win32":
                    cp_fl = run_ps1(
                        SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                        [
                            "-FirmwarePath", str(fw),
                            "-SdkconfigPath", str(sc),
                            "-ExpectedSha256", fw_sha,
                            "-BackupManifestPath", str(mpath),
                            "-RefPartitionTablePath", str(ref_pt),
                        ],
                    )
                    self.assertEqual(cp_fl.returncode, 0, cp_fl.stdout + cp_fl.stderr)
                    self.assertIn("[DRY-RUN PASS]", cp_fl.stdout)

                    cp_rs = run_ps1(
                        SAFE_BOOT_DIR / "restore_reference_factory.ps1",
                        [
                            "-BackupManifestPath", str(mpath),
                            "-RefPartitionTablePath", str(ref_pt),
                        ],
                    )
                    self.assertEqual(cp_rs.returncode, 0, cp_rs.stdout + cp_rs.stderr)
                    self.assertIn("[DRY-RUN PASS]", cp_rs.stdout)

            # 7b. Prior REVIEW counterexample: manifest.ref_partition_table_sha256 replaced with 64 zeros!
            bdir_zero = tdir / "bak_zero"
            m_zero, ref_zero = create_production_backup_fixture(bdir_zero, use_powershell_bom=True)
            bm_zero = hil_common.load_json_file(m_zero)
            bm_zero["ref_partition_table_sha256"] = "0" * 64
            _write_json_via_powershell_utf8_bom(m_zero, bm_zero)

            with self.assertRaisesRegex(RuntimeError, "ref_partition_table_sha256 mismatch"):
                hil_common.validate_and_load_backup_evidence(m_zero, ref_partition_table=ref_zero)

            with mock.patch.object(run_hil_l0, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_ser:
                rc = run_hil_l0.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(m_zero),
                        "--ref-partition-table", str(ref_zero),
                        "--evidence-dir", str(tdir / "ev_zero"),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(m_ser.call_count, 0)

            if sys.platform == "win32":
                cp_fl_z = run_ps1(
                    SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                    [
                        "-FirmwarePath", str(fw),
                        "-SdkconfigPath", str(sc),
                        "-ExpectedSha256", fw_sha,
                        "-BackupManifestPath", str(m_zero),
                        "-RefPartitionTablePath", str(ref_zero),
                    ],
                )
                self.assertNotEqual(cp_fl_z.returncode, 0)
                self.assertIn("ERR_CODE=ERR_PART_TABLE_REF_MISMATCH", cp_fl_z.stderr)

                cp_rs_z = run_ps1(
                    SAFE_BOOT_DIR / "restore_reference_factory.ps1",
                    [
                        "-BackupManifestPath", str(m_zero),
                        "-RefPartitionTablePath", str(ref_zero),
                    ],
                )
                self.assertNotEqual(cp_rs_z.returncode, 0)
                self.assertIn("ERR_CODE=ERR_PART_TABLE_REF_MISMATCH", cp_rs_z.stderr)

            # 7c. Tamper backed-up partition_table[:3072] AND recompute ALL self-reported hashes
            #     (AND try injecting a rogue trust-source path into manifest -> MUST STILL FAIL!)
            bdir_forg = tdir / "bak_forged"
            m_forg, ref_forg = create_production_backup_fixture(bdir_forg, use_powershell_bom=True)
            pt_file = bdir_forg / "partition_table_0x8000.bin"
            forged_pt = bytearray(pt_file.read_bytes())
            forged_pt[42] ^= 0xFF
            pt_file.write_bytes(bytes(forged_pt))

            rogue_ref = bdir_forg / "rogue_ref.bin"
            rogue_ref.write_bytes(bytes(forged_pt[:3072]))

            bm_forg = hil_common.load_json_file(m_forg)
            bm_forg["ref_partition_table_sha256"] = sha256_bytes(bytes(forged_pt[:3072]))
            bm_forg["ref_partition_table_path"] = str(rogue_ref)  # Manifest MUST NOT pick its own trust source!
            for r in bm_forg["regions"]:
                if r["name"] == "partition_table":
                    r["sha256"] = sha256_bytes(bytes(forged_pt))
            _write_json_via_powershell_utf8_bom(m_forg, bm_forg)

            with self.assertRaisesRegex(RuntimeError, "ref_partition_table_sha256 mismatch"):
                hil_common.validate_and_load_backup_evidence(m_forg, ref_partition_table=ref_forg)

            # Even if manifest keeps original ref_sha, tampered prefix [:3072] with recomputed 4096B sha MUST fail!
            bm_forg2 = hil_common.load_json_file(m_forg)
            bm_forg2["ref_partition_table_sha256"] = sha256_bytes(ref_forg.read_bytes())
            _write_json_via_powershell_utf8_bom(m_forg, bm_forg2)
            with self.assertRaisesRegex(RuntimeError, "Backed-up partition_table\\[:3072\\] mismatch"):
                hil_common.validate_and_load_backup_evidence(m_forg, ref_partition_table=ref_forg)

            with mock.patch.object(run_hil_l0, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_ser2:
                rc = run_hil_l0.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(m_forg),
                        "--ref-partition-table", str(ref_forg),
                        "--evidence-dir", str(tdir / "ev_forg"),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(m_ser2.call_count, 0)

            if sys.platform == "win32":
                cp_fl_f = run_ps1(
                    SAFE_BOOT_DIR / "flash_kernel_factory.ps1",
                    [
                        "-FirmwarePath", str(fw),
                        "-SdkconfigPath", str(sc),
                        "-ExpectedSha256", fw_sha,
                        "-BackupManifestPath", str(m_forg),
                        "-RefPartitionTablePath", str(ref_forg),
                    ],
                )
                self.assertNotEqual(cp_fl_f.returncode, 0)
                self.assertIn("ERR_CODE=ERR_PART_TABLE_REF_MISMATCH", cp_fl_f.stderr)

                cp_rs_f = run_ps1(
                    SAFE_BOOT_DIR / "restore_reference_factory.ps1",
                    [
                        "-BackupManifestPath", str(m_forg),
                        "-RefPartitionTablePath", str(ref_forg),
                    ],
                )
                self.assertNotEqual(cp_rs_f.returncode, 0)
                self.assertIn("ERR_CODE=ERR_PART_TABLE_REF_MISMATCH", cp_rs_f.stderr)

            # 7d. Full 4096B region SHA256 retained: tampering only padding bytes [3072:4096] MUST still fail!
            bdir_pad = tdir / "bak_pad"
            m_pad, ref_pad = create_production_backup_fixture(bdir_pad, use_powershell_bom=False)
            pad_pt = bytearray((bdir_pad / "partition_table_0x8000.bin").read_bytes())
            pad_pt[4095] ^= 0xAA  # Prefix [:3072] untouched; full 4096B hash broken
            (bdir_pad / "partition_table_0x8000.bin").write_bytes(bytes(pad_pt))
            with self.assertRaisesRegex(RuntimeError, "Backup region 'partition_table' SHA256 mismatch"):
                hil_common.validate_and_load_backup_evidence(m_pad, ref_partition_table=ref_pad)
            if sys.platform == "win32":
                cp_rs_pad = run_ps1(
                    SAFE_BOOT_DIR / "restore_reference_factory.ps1",
                    [
                        "-BackupManifestPath", str(m_pad),
                        "-RefPartitionTablePath", str(ref_pad),
                    ],
                )
                self.assertNotEqual(cp_rs_pad.returncode, 0)
                self.assertIn("ERR_CODE=ERR_BACKUP_SHA256_MISMATCH", cp_rs_pad.stderr)

            # 7e. Missing or invalid-size trusted reference partition table MUST fail everywhere (zero serial open!)
            bdir_ref = tdir / "bak_missing_ref"
            m_ref, _ = create_production_backup_fixture(bdir_ref, use_powershell_bom=True)
            missing_ref = tdir / "no_such_ref_pt.bin"
            bad_size_ref = tdir / "short_ref_pt.bin"
            bad_size_ref.write_bytes(b"\xAA\x50" * 512)  # 1024B != 3072B

            with self.assertRaisesRegex(RuntimeError, "Trusted reference partition table not found"):
                hil_common.validate_and_load_backup_evidence(m_ref, ref_partition_table=missing_ref)
            with self.assertRaisesRegex(RuntimeError, "size invalid"):
                hil_common.validate_and_load_backup_evidence(m_ref, ref_partition_table=bad_size_ref)

            # Default reference path missing when ref_partition_table=None -> MUST fail!
            with mock.patch.object(hil_common, "DEFAULT_REF_PART_TABLE", missing_ref):
                with self.assertRaisesRegex(RuntimeError, "Trusted reference partition table not found"):
                    hil_common.validate_and_load_backup_evidence(m_ref)

            with mock.patch.object(run_hil_suite, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL!")) as m_ser3:
                rc = run_hil_suite.main(
                    [
                        "--port", "COM7",
                        "--expected-elf-sha256", AUTH_ELF_SHA,
                        "--backup-manifest", str(m_ref),
                        "--ref-partition-table", str(missing_ref),
                        "--evidence-dir", str(tdir / "ev_missing_ref"),
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(m_ser3.call_count, 0)

            if sys.platform == "win32":
                for script_name, extra in (
                    (
                        "flash_kernel_factory.ps1",
                        ["-FirmwarePath", str(fw), "-SdkconfigPath", str(sc), "-ExpectedSha256", fw_sha],
                    ),
                    ("restore_reference_factory.ps1", []),
                ):
                    cp_miss = run_ps1(
                        SAFE_BOOT_DIR / script_name,
                        [*extra, "-BackupManifestPath", str(m_ref), "-RefPartitionTablePath", str(missing_ref)],
                    )
                    self.assertNotEqual(cp_miss.returncode, 0)
                    self.assertIn("ERR_CODE=ERR_MISSING_REF_PART_TABLE", cp_miss.stderr)

                    cp_sz = run_ps1(
                        SAFE_BOOT_DIR / script_name,
                        [*extra, "-BackupManifestPath", str(m_ref), "-RefPartitionTablePath", str(bad_size_ref)],
                    )
                    self.assertNotEqual(cp_sz.returncode, 0)
                    self.assertIn("ERR_CODE=ERR_INVALID_REF_PART_TABLE", cp_sz.stderr)


if __name__ == "__main__":
    unittest.main()
