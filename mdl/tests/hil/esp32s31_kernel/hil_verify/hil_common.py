#!/usr/bin/env python3
"""K5.7-A/B Shared HIL Verification Infrastructure.

- Unified MDLC wire protocol via `mdl/tools/mdl_proto.py` (no duplicate constants).
- Strict JSON schema validation (missing keys / wrong types FAIL immediately;
  never substitute empty defaults for device readback).
- Semantic console command validators (reject unknown command / error / truncation).
- Strict evidence-chain validation (mode, stage, passed, device_mac, firmware_id,
  run_id). MOCK reports are strictly rejected by HIL runs.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol

REPO_ROOT_DEFAULT = Path(__file__).resolve().parents[5]
MDL_TOOLS_DIR = REPO_ROOT_DEFAULT / "mdl" / "tools"
SAFE_BOOT_DIR_DEFAULT = REPO_ROOT_DEFAULT / "docs" / "safe_boot"
if str(MDL_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(MDL_TOOLS_DIR))
if str(SAFE_BOOT_DIR_DEFAULT) not in sys.path:
    sys.path.insert(0, str(SAFE_BOOT_DIR_DEFAULT))

import mdb1_verify  # noqa: E402
import mdl_proto  # noqa: E402

REQUIRED_USER_APPS = ["app_handwrite", "app_rgb_lab", "smart_pad"]
HEX16_RE = re.compile(r"^[0-9a-fA-F]{16}$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CRC32_HEX_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")

AUTHORIZED_BACKUP_REGIONS: dict[str, dict[str, int]] = {
    "bootloader": {"offset": 0x00002000, "size": 0x00006000},
    "partition_table": {"offset": 0x00008000, "size": 0x00001000},
    "nvs": {"offset": 0x00009000, "size": 0x00006000},
    "factory": {"offset": 0x00010000, "size": 0x00180000},
    "mdl_store": {"offset": 0x00190000, "size": 0x00040000},
}

REF_PART_TABLE_SIZE = 3072
DEFAULT_REF_PART_TABLE = (
    REPO_ROOT_DEFAULT
    / "mdl"
    / "tests"
    / "hil"
    / "esp32s31_mdl"
    / "build"
    / "partition_table"
    / "partition-table.bin"
)


def load_json_file(path: Path) -> Any:
    """Read and parse JSON accepting both UTF-8 with BOM (PowerShell 5.1) and UTF-8 without BOM."""
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_hex_or_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if re.match(r"^0[xX][0-9a-fA-F]+$", s):
            return int(s, 16)
        if re.match(r"^[0-9]+$", s):
            return int(s, 10)
    return None


def _basename_cross_platform(raw_path: str) -> str:
    if "\\" in raw_path or (len(raw_path) >= 2 and raw_path[1] == ":"):
        return PureWindowsPath(raw_path).name
    return PurePosixPath(raw_path).name


def validate_and_load_backup_evidence(
    backup_manifest: Path,
    *,
    expected_device_mac: str = "",
    ref_partition_table: Path | None = None,
    verify_region_files: bool = True,
) -> dict[str, Any]:
    """Strictly validate production backup_sha256_manifest.json + mdb1_verification.json + region files.

    Compatible with both UTF-8 with BOM (Windows powershell.exe Set-Content -Encoding UTF8)
    and UTF-8 without BOM. Fails closed on ANY missing field, missing sibling evidence,
    duplicate module/region, layout/hash mismatch, missing/mismatched trusted reference
    partition table (3-way binding: trusted ref 3072B <-> manifest ref_partition_table_sha256
    <-> backed-up 4096B partition_table[:3072], while retaining full 4096B region SHA256),
    or inconsistency between manifest, mdb1_verification.json, and mdl_store binary.
    """
    if not backup_manifest.exists() or not backup_manifest.is_file():
        raise RuntimeError(f"Backup manifest not found: {backup_manifest}")

    # Independent trusted reference partition table (NEVER chosen by the manifest under test!)
    ref_pt_path = ref_partition_table if ref_partition_table is not None else DEFAULT_REF_PART_TABLE
    if not ref_pt_path.exists() or not ref_pt_path.is_file():
        raise RuntimeError(
            f"Trusted reference partition table not found: {ref_pt_path} "
            "(refusing unanchored partition table verification)"
        )
    ref_pt_bytes = ref_pt_path.read_bytes()
    if len(ref_pt_bytes) != REF_PART_TABLE_SIZE:
        raise RuntimeError(
            f"Trusted reference partition table size invalid: expected {REF_PART_TABLE_SIZE}B, "
            f"got {len(ref_pt_bytes)}B ({ref_pt_path})"
        )
    trusted_ref_pt_sha = hashlib.sha256(ref_pt_bytes).hexdigest()

    try:
        bm = load_json_file(backup_manifest)
    except Exception as exc:
        raise RuntimeError(f"Failed to parse backup manifest {backup_manifest}: {exc}") from exc
    if not isinstance(bm, dict):
        raise RuntimeError(f"Malformed backup manifest {backup_manifest}: root must be JSON object")

    # 1. Device identity
    dev_id = bm.get("device_identity")
    if not isinstance(dev_id, dict):
        raise RuntimeError("Backup manifest missing valid 'device_identity' object")
    if dev_id.get("chip") != "ESP32-S31":
        raise RuntimeError(f"Backup manifest chip mismatch: expected 'ESP32-S31', got {dev_id.get('chip')!r}")
    raw_mac = dev_id.get("mac")
    if not isinstance(raw_mac, str) or not MAC_RE.match(raw_mac.strip()):
        raise RuntimeError(f"Backup manifest missing valid ESP32-S31 MAC address: {raw_mac!r}")
    device_mac = raw_mac.strip().lower()
    if expected_device_mac and expected_device_mac.strip().lower() != device_mac:
        raise RuntimeError(
            f"Backup manifest device MAC mismatch: expected {expected_device_mac!r}, got {device_mac!r}"
        )
    raw_port = dev_id.get("port")
    if not isinstance(raw_port, str) or not raw_port.strip():
        raise RuntimeError(f"Backup manifest missing valid device_identity.port: {raw_port!r}")

    # 2. Partition table verification & 5 authorized regions
    if bm.get("partition_table_verified") is not True:
        raise RuntimeError("Backup manifest does not have partition_table_verified=true")
    ref_pt_sha = bm.get("ref_partition_table_sha256")
    if not isinstance(ref_pt_sha, str) or not HEX64_RE.match(ref_pt_sha.strip()):
        raise RuntimeError(
            f"Backup manifest missing valid 64-hex ref_partition_table_sha256: {ref_pt_sha!r}"
        )
    manifest_ref_pt_sha = ref_pt_sha.strip().lower()
    if manifest_ref_pt_sha != trusted_ref_pt_sha:
        raise RuntimeError(
            f"Backup manifest ref_partition_table_sha256 mismatch vs trusted reference: "
            f"manifest={manifest_ref_pt_sha} trusted_ref={trusted_ref_pt_sha}"
        )

    regions = bm.get("regions")
    if not isinstance(regions, list) or len(regions) == 0:
        raise RuntimeError("Backup manifest missing 'regions' array")

    backup_dir = backup_manifest.resolve().parent
    seen_regions: dict[str, dict[str, Any]] = {}
    for idx, reg in enumerate(regions):
        if not isinstance(reg, dict):
            raise RuntimeError(f"Backup manifest regions[{idx}] must be object")
        rname = reg.get("name")
        if not isinstance(rname, str) or rname not in AUTHORIZED_BACKUP_REGIONS:
            raise RuntimeError(f"Unauthorized or unknown backup region {rname!r} at regions[{idx}]")
        if rname in seen_regions:
            raise RuntimeError(f"Duplicate backup region {rname!r} in manifest")

        exp_spec = AUTHORIZED_BACKUP_REGIONS[rname]
        off_v = _parse_hex_or_int(reg.get("offset"))
        sz_v = _parse_hex_or_int(reg.get("size"))
        end_v = _parse_hex_or_int(reg.get("end"))
        if off_v != exp_spec["offset"]:
            raise RuntimeError(
                f"Backup region '{rname}' offset mismatch: expected 0x{exp_spec['offset']:X}, got {reg.get('offset')!r}"
            )
        if sz_v != exp_spec["size"]:
            raise RuntimeError(
                f"Backup region '{rname}' size mismatch: expected 0x{exp_spec['size']:X}, got {reg.get('size')!r}"
            )
        if end_v != (exp_spec["offset"] + exp_spec["size"]):
            raise RuntimeError(
                f"Backup region '{rname}' end mismatch: expected 0x{exp_spec['offset'] + exp_spec['size']:X}, got {reg.get('end')!r}"
            )

        rsha = reg.get("sha256")
        if not isinstance(rsha, str) or not HEX64_RE.match(rsha.strip()):
            raise RuntimeError(f"Backup region '{rname}' missing valid 64-hex sha256: {rsha!r}")
        rsha_norm = rsha.strip().lower()

        rfile = reg.get("file")
        if not isinstance(rfile, str) or not rfile.strip():
            raise RuntimeError(f"Backup region '{rname}' missing valid file name")
        rpath = (backup_dir / rfile).resolve()
        try:
            rpath.relative_to(backup_dir)
        except ValueError as exc:
            raise RuntimeError(f"Backup region '{rname}' file path escapes backup directory: {rfile!r}") from exc

        if verify_region_files:
            if not rpath.exists() or not rpath.is_file():
                raise RuntimeError(f"Backup region '{rname}' file missing on disk: {rpath}")
            actual_sz = rpath.stat().st_size
            if actual_sz != exp_spec["size"]:
                raise RuntimeError(
                    f"Backup region '{rname}' on-disk size mismatch: expected {exp_spec['size']}B, got {actual_sz}B"
                )
            actual_sha = _sha256_file(rpath)
            if actual_sha != rsha_norm:
                raise RuntimeError(
                    f"Backup region '{rname}' SHA256 mismatch: manifest={rsha_norm} actual={actual_sha}"
                )

        seen_regions[rname] = {
            "name": rname,
            "offset": off_v,
            "size": sz_v,
            "end": end_v,
            "file": rfile,
            "path": rpath,
            "sha256": rsha_norm,
        }

    missing_regions = [k for k in AUTHORIZED_BACKUP_REGIONS if k not in seen_regions]
    if missing_regions:
        raise RuntimeError(f"Backup manifest missing required authorized regions: {missing_regions}")

    # 3-way partition table binding: trusted ref (3072B) <-> manifest ref_sha <-> backed-up 4096B[:3072]
    # (Full 4096B region SHA256 was already verified above.)
    if verify_region_files:
        bak_pt_bytes = seen_regions["partition_table"]["path"].read_bytes()
        bak_pt_prefix = bak_pt_bytes[:REF_PART_TABLE_SIZE]
        bak_pt_prefix_sha = hashlib.sha256(bak_pt_prefix).hexdigest()
        if bak_pt_prefix != ref_pt_bytes or bak_pt_prefix_sha != trusted_ref_pt_sha:
            raise RuntimeError(
                f"Backed-up partition_table[:{REF_PART_TABLE_SIZE}] mismatch vs trusted reference: "
                f"backup_prefix_sha={bak_pt_prefix_sha} trusted_ref={trusted_ref_pt_sha}"
            )

    # 3. MDB1 summary in backup manifest
    if bm.get("mdb1_verified") is not True:
        raise RuntimeError(f"Backup manifest {backup_manifest} does not have mdb1_verified=true")
    summary = bm.get("mdb1_summary")
    if not isinstance(summary, dict):
        raise RuntimeError("Backup manifest missing valid 'mdb1_summary' object")

    sum_bank = summary.get("active_bank")
    sum_seq = summary.get("active_seq")
    sum_count = summary.get("active_count")
    sum_mods = summary.get("modules")
    if not _is_int(sum_bank) or sum_bank not in (0, 1):
        raise RuntimeError(f"Backup manifest mdb1_summary.active_bank must be 0 or 1, got {sum_bank!r}")
    if not _is_int(sum_seq) or sum_seq < 0:
        raise RuntimeError(f"Backup manifest mdb1_summary.active_seq must be int >= 0, got {sum_seq!r}")
    if not _is_int(sum_count) or sum_count < len(REQUIRED_USER_APPS):
        raise RuntimeError(
            f"Backup manifest mdb1_summary.active_count must be >= {len(REQUIRED_USER_APPS)}, got {sum_count!r}"
        )
    if not isinstance(sum_mods, list) or len(sum_mods) != sum_count:
        raise RuntimeError(
            f"Backup manifest mdb1_summary.modules count mismatch: active_count={sum_count}, modules={sum_mods!r}"
        )
    seen_sum_names: set[str] = set()
    for mn in sum_mods:
        if not isinstance(mn, str) or not mn.strip():
            raise RuntimeError(f"Backup manifest mdb1_summary.modules contains invalid name: {mn!r}")
        if mn in seen_sum_names:
            raise RuntimeError(f"Backup manifest mdb1_summary.modules contains duplicate module name: {mn!r}")
        seen_sum_names.add(mn)
    missing_req_sum = [req for req in REQUIRED_USER_APPS if req not in seen_sum_names]
    if missing_req_sum:
        raise RuntimeError(f"Backup manifest mdb1_summary.modules missing required apps: {missing_req_sum}")

    # 4. Mandatory sibling mdb1_verification.json (NEVER silently skip per-module CRC verification!)
    mdb1_path = backup_dir / "mdb1_verification.json"
    if not mdb1_path.exists() or not mdb1_path.is_file():
        raise RuntimeError(
            f"Missing required MDB1 verification detail file: {mdb1_path} "
            "(refusing to skip per-module CRC verification)"
        )
    try:
        mdata = load_json_file(mdb1_path)
    except Exception as exc:
        raise RuntimeError(f"Failed to parse {mdb1_path}: {exc}") from exc
    if not isinstance(mdata, dict):
        raise RuntimeError(f"Malformed {mdb1_path}: root must be JSON object")
    if mdata.get("ok") is not True:
        raise RuntimeError(f"MDB1 verification report is not ok=true: errors={mdata.get('errors')!r}")
    if not isinstance(mdata.get("errors"), list) or len(mdata["errors"]) != 0:
        raise RuntimeError(f"MDB1 verification report has non-empty errors: {mdata.get('errors')!r}")
    if mdata.get("size_bytes") != AUTHORIZED_BACKUP_REGIONS["mdl_store"]["size"]:
        raise RuntimeError(
            f"MDB1 verification size_bytes mismatch: expected {AUTHORIZED_BACKUP_REGIONS['mdl_store']['size']}, "
            f"got {mdata.get('size_bytes')!r}"
        )
    mfile = mdata.get("file")
    if not isinstance(mfile, str) or not mfile.strip():
        raise RuntimeError(f"MDB1 verification report missing 'file' field: {mfile!r}")
    if _basename_cross_platform(mfile) != _basename_cross_platform(seen_regions["mdl_store"]["file"]):
        raise RuntimeError(
            f"MDB1 verification 'file' ({mfile!r}) does not match manifest mdl_store region "
            f"({seen_regions['mdl_store']['file']!r})"
        )

    if mdata.get("active_bank") != sum_bank:
        raise RuntimeError(
            f"MDB1 active_bank mismatch between manifest ({sum_bank}) and mdb1_verification.json ({mdata.get('active_bank')!r})"
        )
    if mdata.get("active_seq") != sum_seq:
        raise RuntimeError(
            f"MDB1 active_seq mismatch between manifest ({sum_seq}) and mdb1_verification.json ({mdata.get('active_seq')!r})"
        )
    if mdata.get("active_count") != sum_count:
        raise RuntimeError(
            f"MDB1 active_count mismatch between manifest ({sum_count}) and mdb1_verification.json ({mdata.get('active_count')!r})"
        )

    m_names = mdata.get("active_module_names")
    if not isinstance(m_names, list) or m_names != sum_mods:
        raise RuntimeError(
            f"MDB1 active_module_names mismatch between manifest ({sum_mods!r}) and mdb1_verification.json ({m_names!r})"
        )

    active_mods = mdata.get("active_modules")
    if not isinstance(active_mods, list) or len(active_mods) != sum_count:
        raise RuntimeError(
            f"MDB1 active_modules missing or length mismatch: expected {sum_count}, got {active_mods!r}"
        )
    mod_crcs: dict[str, str] = {}
    mod_sizes: dict[str, int] = {}
    active_mod_order: list[str] = []
    for idx, entry in enumerate(active_mods):
        if not isinstance(entry, dict):
            raise RuntimeError(f"MDB1 active_modules[{idx}] must be object")
        nm = entry.get("name")
        crc = entry.get("crc32")
        sbytes = entry.get("stored_bytes")
        if not isinstance(nm, str) or not nm.strip():
            raise RuntimeError(f"MDB1 active_modules[{idx}] missing valid 'name': {nm!r}")
        if nm in mod_crcs:
            raise RuntimeError(f"MDB1 active_modules contains duplicate module name: {nm!r}")
        if not isinstance(crc, str) or not CRC32_HEX_RE.match(crc.strip()):
            raise RuntimeError(f"MDB1 active_modules[{idx}] ('{nm}') missing valid 0xXXXXXXXX crc32: {crc!r}")
        if not _is_int(sbytes) or sbytes <= 0:
            raise RuntimeError(f"MDB1 active_modules[{idx}] ('{nm}') missing valid stored_bytes: {sbytes!r}")
        mod_crcs[nm] = crc.strip().lower()
        mod_sizes[nm] = sbytes
        active_mod_order.append(nm)

    if active_mod_order != sum_mods:
        raise RuntimeError(
            f"MDB1 active_modules names ({active_mod_order!r}) do not match manifest summary ({sum_mods!r})"
        )

    # Cross-check banks[] entry inside mdb1_verification.json
    banks = mdata.get("banks")
    if not isinstance(banks, list) or len(banks) != 2:
        raise RuntimeError(f"MDB1 verification report missing valid 2-bank 'banks' list: {banks!r}")
    active_bank_entry = next((b for b in banks if isinstance(b, dict) and b.get("bank") == sum_bank), None)
    if active_bank_entry is None or active_bank_entry.get("valid") is not True:
        raise RuntimeError(f"MDB1 verification banks[{sum_bank}] is missing or not valid=true")
    if active_bank_entry.get("seq") != sum_seq or active_bank_entry.get("count") != sum_count:
        raise RuntimeError(
            f"MDB1 banks[{sum_bank}] seq/count inconsistent with active summary: "
            f"bank=({active_bank_entry.get('seq')},{active_bank_entry.get('count')}) summary=({sum_seq},{sum_count})"
        )
    bank_mods = active_bank_entry.get("modules")
    if not isinstance(bank_mods, list) or len(bank_mods) != sum_count:
        raise RuntimeError(f"MDB1 banks[{sum_bank}].modules length mismatch")
    bank_pairs = [
        (m.get("name"), str(m.get("crc32", "")).strip().lower())
        for m in bank_mods
        if isinstance(m, dict)
    ]
    active_pairs = [(nm, mod_crcs[nm]) for nm in active_mod_order]
    if bank_pairs != active_pairs:
        raise RuntimeError(
            f"MDB1 banks[{sum_bank}].modules {bank_pairs!r} inconsistent with active_modules {active_pairs!r}"
        )

    # 5. Cross-verify directly against the backed-up 256 KiB mdl_store binary on disk
    if verify_region_files:
        bin_check = mdb1_verify.verify_mdl_store(
            seen_regions["mdl_store"]["path"],
            expect_modules=list(REQUIRED_USER_APPS),
            min_count=len(REQUIRED_USER_APPS),
        )
        if not bin_check.get("ok"):
            raise RuntimeError(
                f"Backed-up mdl_store binary failed independent MDB1 parse: {bin_check.get('errors')!r}"
            )
        if (
            bin_check.get("active_bank") != sum_bank
            or bin_check.get("active_seq") != sum_seq
            or bin_check.get("active_count") != sum_count
        ):
            raise RuntimeError(
                f"Backed-up mdl_store binary bank/seq/count "
                f"({bin_check.get('active_bank')},{bin_check.get('active_seq')},{bin_check.get('active_count')}) "
                f"does not match manifest/mdb1_verification ({sum_bank},{sum_seq},{sum_count})"
            )
        bin_pairs = [
            (m["name"], m["crc32"].lower())
            for m in bin_check.get("active_modules", [])
        ]
        if bin_pairs != active_pairs:
            raise RuntimeError(
                f"Backed-up mdl_store binary modules/CRCs {bin_pairs!r} "
                f"do not match mdb1_verification.json {active_pairs!r}"
            )

    return {
        "device_mac": device_mac,
        "device_chip": "ESP32-S31",
        "device_port": raw_port.strip(),
        "partition_table_verified": True,
        "ref_partition_table_sha256": trusted_ref_pt_sha,
        "partition_table_full_sha256": seen_regions["partition_table"]["sha256"],
        "ref_partition_table_path": str(ref_pt_path),
        "regions": seen_regions,
        "active_bank": sum_bank,
        "active_seq": sum_seq,
        "active_count": sum_count,
        "modules": list(sum_mods),
        "module_crcs": mod_crcs,
        "module_sizes": mod_sizes,
    }

# Negative patterns that MUST fail any console command response immediately
FORBIDDEN_CONSOLE_PATTERNS = [
    re.compile(r"unknown\s+command", re.IGNORECASE),
    re.compile(r"not\s+supported", re.IGNORECASE),
    re.compile(r"^\s*error\s*:", re.IGNORECASE | re.MULTILINE),
    re.compile(r"K01_DYN_ERR\s*:", re.IGNORECASE),
]

K01_DYN_LINE_RE = re.compile(
    r"^K01_DYN:\s+trials=(?P<trials>\d+)\s+fail=(?P<fail>\d+)\s+"
    r"cyc\(min=(?P<min>\d+)\s+p50=(?P<p50>\d+)\s+p95=(?P<p95>\d+)\s+max=(?P<max>\d+)\)\s+"
    r"runs=(?P<runs>\d+)$"
)
CMD_RET_LINE_RE = re.compile(r"^cmd_ret=(?P<ret>-?\d+)$")
TOUCH_LED_OK_MARKER = "[app_touch_led] synced touch -> led.rgb ok"
TOUCH_LED_FAIL_MARKER = "[app_touch_led] led.rgb call failed"


class ProtocolError(RuntimeError):
    """Raised on malformed or unexpected MDLC wire responses."""


def new_run_id() -> str:
    return f"hil-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"


def git_head_info(repo_root: Path) -> dict[str, Any]:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=repo_root, text=True, stderr=subprocess.DEVNULL
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=repo_root, text=True, stderr=subprocess.DEVNULL
            ).strip()
        )
        return {"commit": sha, "dirty": dirty}
    except Exception:
        return {"commit": "unknown", "dirty": None}


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate_kernel_json_schema(js: Any) -> list[str]:
    """Strictly validate every mandatory key and type in `json` output.

    Returns a list of violation descriptions (empty list == valid).
    NEVER supplies default values for missing fields!
    """
    errs: list[str] = []
    if not isinstance(js, dict):
        return [f"json root must be dict, got {type(js).__name__}"]

    def req_key(d: dict[str, Any], key: str, predicate, desc: str, prefix: str = "") -> Any:
        full = f"{prefix}{key}"
        if key not in d:
            errs.append(f"missing required field '{full}'")
            return None
        val = d[key]
        if not predicate(val):
            errs.append(f"field '{full}' failed type/constraint ({desc}), got {val!r}")
            return None
        return val

    req_key(js, "abi", lambda v: _is_int(v) and v == 10, "int == 10")
    req_key(js, "arch", lambda v: _is_int(v) and v == 2, "int == 2 (RV32)")
    req_key(js, "build", lambda v: isinstance(v, str) and len(v) > 0, "non-empty str")
    req_key(js, "kernel_profile", lambda v: isinstance(v, str) and len(v) > 0, "non-empty str")
    req_key(js, "safe_boot", lambda v: isinstance(v, bool), "bool")
    req_key(js, "auto_restore", lambda v: isinstance(v, bool), "bool")
    req_key(js, "persist_write", lambda v: isinstance(v, bool), "bool")
    req_key(
        js,
        "app_elf_sha256",
        lambda v: isinstance(v, str) and bool(HEX16_RE.match(v)),
        "16-char hex str",
    )
    req_key(js, "uptime_ms", lambda v: _is_int(v) and v >= 0, "int >= 0")

    hb = req_key(js, "heartbeat_1khz", lambda v: isinstance(v, dict), "dict")
    if isinstance(hb, dict):
        for k in ("ticks", "min_us", "max_us", "over_1100us"):
            req_key(hb, k, lambda v: _is_int(v) and v >= 0, "int >= 0", "heartbeat_1khz.")

    bm = req_key(js, "boot_memory", lambda v: isinstance(v, dict), "dict")
    if isinstance(bm, dict):
        for k in ("iram_exec_free", "iram_exec_largest", "dram_free", "psram_free"):
            req_key(bm, k, lambda v: _is_int(v) and v >= 0, "int >= 0", "boot_memory.")

    mr = req_key(js, "memory_regions", lambda v: isinstance(v, dict), "dict")
    if isinstance(mr, dict):
        for reg in ("iram", "dram", "dma", "psram", "flash_persist"):
            sub = req_key(mr, reg, lambda v: isinstance(v, dict), "dict", "memory_regions.")
            if isinstance(sub, dict):
                for k in ("total_bytes", "free_bytes", "largest_block_bytes"):
                    req_key(sub, k, lambda v: _is_int(v) and v >= 0, "int >= 0", f"memory_regions.{reg}.")

    slots = req_key(js, "slots", lambda v: isinstance(v, list), "list")
    if isinstance(slots, list):
        for idx, s in enumerate(slots):
            if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not isinstance(s.get("state"), str):
                errs.append(f"slots[{idx}] must be dict with str name & state, got {s!r}")

    svcs = req_key(js, "services", lambda v: isinstance(v, list), "list")
    if isinstance(svcs, list):
        for idx, s in enumerate(svcs):
            if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not isinstance(s.get("ver"), str):
                errs.append(f"services[{idx}] must be dict with str name & ver, got {s!r}")

    pmods = req_key(js, "persisted_modules", lambda v: isinstance(v, list), "list")
    if isinstance(pmods, list):
        for idx, pm in enumerate(pmods):
            if not isinstance(pm, dict):
                errs.append(f"persisted_modules[{idx}] must be dict")
                continue
            req_key(pm, "name", lambda v: isinstance(v, str) and len(v) > 0, "non-empty str", f"persisted_modules[{idx}].")
            req_key(pm, "stored_bytes", lambda v: _is_int(v) and v > 0, "int > 0", f"persisted_modules[{idx}].")
            req_key(
                pm,
                "crc32",
                lambda v: isinstance(v, str) and bool(re.match(r"^0x[0-9a-fA-F]{8}$", v)),
                "0xXXXXXXXX str",
                f"persisted_modules[{idx}].",
            )

    pbank = req_key(js, "persist_bank", lambda v: isinstance(v, dict), "dict")
    if isinstance(pbank, dict):
        req_key(pbank, "active_bank", lambda v: _is_int(v) and v in (-1, 0, 1), "int in {-1,0,1}", "persist_bank.")
        req_key(pbank, "seq", lambda v: _is_int(v) and v >= 0, "int >= 0", "persist_bank.")
        req_key(pbank, "count", lambda v: _is_int(v) and v >= 0, "int >= 0", "persist_bank.")

    rpc = req_key(js, "rpc_pool", lambda v: isinstance(v, dict), "dict")
    if isinstance(rpc, dict):
        for k in ("cap", "in_use", "hwm", "total", "late", "exhausted"):
            req_key(rpc, k, lambda v: _is_int(v) and v >= 0, "int >= 0", "rpc_pool.")

    dr = req_key(js, "deferred_reclaim", lambda v: isinstance(v, dict), "dict")
    if isinstance(dr, dict):
        cap = req_key(dr, "cap", lambda v: _is_int(v) and v > 0, "int > 0", "deferred_reclaim.")
        pend = req_key(dr, "pending", lambda v: _is_int(v) and v >= 0, "int >= 0", "deferred_reclaim.")
        resv = req_key(dr, "reserved", lambda v: _is_int(v) and v >= 0, "int >= 0", "deferred_reclaim.")
        for k in ("in_slot_retiring", "total", "recovered", "overflows"):
            req_key(dr, k, lambda v: _is_int(v) and v >= 0, "int >= 0", "deferred_reclaim.")
        req_key(dr, "items", lambda v: isinstance(v, list), "list", "deferred_reclaim.")
        if _is_int(cap) and _is_int(pend) and pend > cap:
            errs.append(f"field 'deferred_reclaim.pending' ({pend}) exceeds cap ({cap})")
        if _is_int(cap) and _is_int(pend) and _is_int(resv) and (pend + resv) > cap:
            errs.append(f"field 'deferred_reclaim.pending+reserved' ({pend + resv}) exceeds cap ({cap})")

    if "fault" not in js:
        errs.append("missing required field 'fault'")
    elif js["fault"] is not None and not isinstance(js["fault"], dict):
        errs.append(f"field 'fault' must be null or dict, got {js['fault']!r}")

    return errs


SLOTS_SUMMARY_RE = re.compile(
    r"^(?P<active>\d+)\s+active\s+modules\s*\|\s*"
    r"deferred_reclaim=(?P<pending>\d+)/(?P<cap>\d+)\s+"
    r"\(in_slot_retiring=(?P<retiring>\d+)\)\s*\|\s*"
    r"Flash:\s*(?P<flash_used>\d+)/(?P<flash_total>\d+)B\s+"
    r"\((?P<persisted>\d+)\s+persisted\)$"
)
SLOTS_ENTRY_RE = re.compile(
    r"^slot\[\d+\]\s+\S+\s+state=(?:EMPTY|LOADED|RUNNING|FAULTED)\s+task=[01]\s+cmd=\S+\s+text=0x[0-9a-fA-F]+\s+alloc=\d+B$"
)


def parse_slots_summary(raw: str) -> dict[str, int] | None:
    """Parse real firmware `mdl_kernel_print_slots()` output summary and validate counts."""
    if not isinstance(raw, str):
        return None
    matches: list[re.Match[str]] = []
    entry_count = 0
    for line in raw.splitlines():
        s = line.strip()
        if not s or s == ">":
            continue
        if SLOTS_ENTRY_RE.match(s):
            entry_count += 1
            continue
        m = SLOTS_SUMMARY_RE.match(s)
        if m:
            matches.append(m)
    if len(matches) != 1:
        return None
    m = matches[0]
    return {
        "active": int(m.group("active")),
        "entry_lines": entry_count,
        "deferred_pending": int(m.group("pending")),
        "deferred_cap": int(m.group("cap")),
        "in_slot_retiring": int(m.group("retiring")),
        "flash_used": int(m.group("flash_used")),
        "flash_total": int(m.group("flash_total")),
        "persisted": int(m.group("persisted")),
    }


def _check_base_console_output(cmd: str, raw: str) -> tuple[bool, str]:
    if not isinstance(raw, str) or not raw.strip():
        return False, f"empty response for '{cmd}'"
    if not raw.rstrip().endswith(">"):
        return False, f"truncated response for '{cmd}' (missing '>' prompt terminator)"
    for pat in FORBIDDEN_CONSOLE_PATTERNS:
        m = pat.search(raw)
        if m:
            return False, f"forbidden error text in '{cmd}' response: {m.group(0)!r}"
    return True, "ok"


def validate_k01_command_output(
    raw: str,
    *,
    expected_trials: int = 100,
) -> tuple[bool, str, dict[str, int] | None]:
    """Strictly validate real `k01_bench` console output against hardware semantics.

    Real `k01_bench/module.c` logs:
      K01_DYN: trials=<T> fail=0 cyc(min=<MIN> p50=<P50> p95=<P95> max=<MAX>) runs=<R>
    and returns `(fail == 0) ? (int)c_p50 : -1`, printed by kernel as:
      cmd_ret=<P50>
      >

    Rejects fake `cmd_ret=0`, negative return codes, `fail != 0`, wrong `trials`,
    non-monotonic or zero cycles, `cmd_ret != p50`, duplicate/truncated lines,
    or out-of-order output.
    """
    ok_base, reason_base = _check_base_console_output("k01", raw)
    if not ok_base:
        return False, reason_base, None

    k01_matches: list[tuple[int, re.Match[str]]] = []
    ret_matches: list[tuple[int, re.Match[str]]] = []
    lines = [ln.strip() for ln in raw.splitlines()]

    for idx, s in enumerate(lines):
        if not s or s == ">":
            continue
        if s.startswith("K01_DYN"):
            m = K01_DYN_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated K01_DYN line: {s!r}", None
            k01_matches.append((idx, m))
            continue
        if s.startswith("cmd_ret"):
            m = CMD_RET_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated cmd_ret line: {s!r}", None
            ret_matches.append((idx, m))
            continue

    if len(k01_matches) == 0:
        return False, "'k01' output missing strict 'K01_DYN: trials=... fail=... cyc(...) runs=...' line", None
    if len(k01_matches) > 1:
        return False, f"'k01' output contains duplicate K01_DYN lines ({len(k01_matches)})", None
    if len(ret_matches) == 0:
        return False, "'k01' output missing 'cmd_ret=<int>' line", None
    if len(ret_matches) > 1:
        return False, f"'k01' output contains duplicate cmd_ret lines ({len(ret_matches)})", None

    k01_idx, km = k01_matches[0]
    ret_idx, rm = ret_matches[0]
    if k01_idx >= ret_idx:
        return False, "'k01' output out of order: K01_DYN line must precede cmd_ret line", None

    parsed = {
        "trials": int(km.group("trials")),
        "fail": int(km.group("fail")),
        "min": int(km.group("min")),
        "p50": int(km.group("p50")),
        "p95": int(km.group("p95")),
        "max": int(km.group("max")),
        "runs": int(km.group("runs")),
        "cmd_ret": int(rm.group("ret")),
    }

    if parsed["trials"] != expected_trials:
        return (
            False,
            f"'k01' trials mismatch: expected {expected_trials}, got {parsed['trials']}",
            parsed,
        )
    if parsed["fail"] != 0:
        return False, f"'k01' reported non-zero fail={parsed['fail']}", parsed
    if parsed["runs"] < 1:
        return False, f"'k01' reported illegal runs={parsed['runs']} (must be >= 1)", parsed
    if parsed["min"] <= 0 or parsed["p50"] <= 0:
        return (
            False,
            f"'k01' cycles must be strictly positive (min={parsed['min']}, p50={parsed['p50']})",
            parsed,
        )
    if not (parsed["min"] <= parsed["p50"] <= parsed["p95"] <= parsed["max"]):
        return (
            False,
            f"'k01' cycles non-monotonic: min={parsed['min']} p50={parsed['p50']} "
            f"p95={parsed['p95']} max={parsed['max']}",
            parsed,
        )
    if parsed["cmd_ret"] <= 0:
        return (
            False,
            f"'k01' cmd_ret must be positive p50 cycle count, got cmd_ret={parsed['cmd_ret']}",
            parsed,
        )
    if parsed["cmd_ret"] > 0x7FFFFFFF:
        return False, f"'k01' cmd_ret exceeds signed 32-bit int: {parsed['cmd_ret']}", parsed
    if parsed["cmd_ret"] != parsed["p50"]:
        return (
            False,
            f"'k01' cmd_ret ({parsed['cmd_ret']}) != K01_DYN p50 ({parsed['p50']})",
            parsed,
        )
    return True, "ok", parsed


def validate_touch_led_command_output(raw: str) -> tuple[bool, str, dict[str, int] | None]:
    """Strictly validate real `app_touch_led_demo` (`touch_led`) console output."""
    ok_base, reason_base = _check_base_console_output("touch_led", raw)
    if not ok_base:
        return False, reason_base, None

    ok_indices: list[int] = []
    ret_matches: list[tuple[int, re.Match[str]]] = []
    lines = [ln.strip() for ln in raw.splitlines()]

    for idx, s in enumerate(lines):
        if not s or s == ">":
            continue
        if TOUCH_LED_FAIL_MARKER in s or "call failed" in s.lower():
            return False, f"'touch_led' reported failure marker: {s!r}", None
        if s == TOUCH_LED_OK_MARKER:
            ok_indices.append(idx)
            continue
        if s.startswith("cmd_ret"):
            m = CMD_RET_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated cmd_ret line: {s!r}", None
            ret_matches.append((idx, m))
            continue

    if len(ok_indices) == 0:
        return False, f"'touch_led' output missing expected log line {TOUCH_LED_OK_MARKER!r}", None
    if len(ok_indices) > 1:
        return False, f"'touch_led' output contains duplicate success markers ({len(ok_indices)})", None
    if len(ret_matches) == 0:
        return False, "'touch_led' output missing 'cmd_ret=0' line", None
    if len(ret_matches) > 1:
        return False, f"'touch_led' output contains duplicate cmd_ret lines ({len(ret_matches)})", None

    ret_idx, rm = ret_matches[0]
    if ok_indices[0] >= ret_idx:
        return False, "'touch_led' success marker must precede cmd_ret line", None

    cmd_ret = int(rm.group("ret"))
    parsed = {"cmd_ret": cmd_ret}
    if cmd_ret != 0:
        return False, f"'touch_led' returned non-zero cmd_ret={cmd_ret}", parsed
    return True, "ok", parsed


def validate_console_command_output(cmd: str, raw: str) -> tuple[bool, str]:
    """Validate console command output for completeness, absence of errors, and exact semantics."""
    ok_base, reason_base = _check_base_console_output(cmd, raw)
    if not ok_base:
        return False, reason_base

    parts = cmd.strip().split()
    c = parts[0]
    if c == "mem":
        patterns = [
            r"iram_exec:\s+free=\d+B\s+largest=\d+B\s+total=\d+B",
            r"dram:\s+free=\d+B\s+largest=\d+B\s+total=\d+B",
            r"psram:\s+free=\d+B\s+largest=\d+B\s+total=\d+B",
            r"flash_persist:\s+free=\d+B\s+used=\d+B\s+total=\d+B",
        ]
        for p in patterns:
            if not re.search(p, raw):
                return False, f"'mem' output missing expected pattern {p!r}"
    elif c == "slots":
        parsed = parse_slots_summary(raw)
        if parsed is None:
            return (
                False,
                "'slots' output missing valid firmware summary line "
                "'<N> active modules | deferred_reclaim=<P>/<C> (in_slot_retiring=<R>) | Flash: <U>/<T>B (<M> persisted)'",
            )
        if parsed["deferred_cap"] <= 0:
            return False, f"'slots' output has illegal deferred_reclaim cap={parsed['deferred_cap']} (must be > 0)"
        if parsed["deferred_pending"] > parsed["deferred_cap"]:
            return (
                False,
                f"'slots' output has illegal deferred_reclaim pending={parsed['deferred_pending']} > cap={parsed['deferred_cap']}",
            )
        if parsed["flash_total"] <= 0 or parsed["flash_used"] > parsed["flash_total"]:
            return (
                False,
                f"'slots' output has illegal Flash usage {parsed['flash_used']}/{parsed['flash_total']}B",
            )
        if parsed["entry_lines"] != parsed["active"]:
            return (
                False,
                f"'slots' output entry lines ({parsed['entry_lines']}) != active modules ({parsed['active']})",
            )
    elif c == "services":
        if not re.search(r"\d+\s+active\s+services", raw):
            return False, "'services' output missing '<N> active services' summary line"
    elif c == "irqs":
        if not re.search(r"\d+\s+active\s+IRQ\s+routes", raw):
            return False, "'irqs' output missing '<N> active IRQ routes' summary line"
    elif c == "hb":
        if not re.search(r"hb_1khz:\s+ticks=\d+\s+min=\d+us\s+max=\d+us\s+over_1100us=\d+", raw):
            return False, "'hb' output missing 'hb_1khz: ticks=... min=... max=... over_1100us=...'"
    elif c == "k01":
        expected_trials = 100
        if len(parts) >= 2:
            try:
                req = int(parts[1], 10)
                if 4 <= req <= 200:
                    expected_trials = req
            except ValueError:
                pass
        ok_k01, reason_k01, _ = validate_k01_command_output(raw, expected_trials=expected_trials)
        if not ok_k01:
            return False, reason_k01
    elif c == "touch_led":
        ok_tl, reason_tl, _ = validate_touch_led_command_output(raw)
        if not ok_tl:
            return False, reason_tl

    return True, "ok"


class ByteStream(Protocol):
    def read(self, size: int = 4096) -> bytes: ...
    def write(self, data: bytes) -> int: ...
    def flush(self) -> None: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


class KernelSession(Protocol):
    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str: ...
    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]: ...
    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]: ...
    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]: ...
    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]: ...
    def close(self) -> None: ...


VALID_READ_MODES: tuple[str, ...] = ("adaptive", "legacy")
ADAPTIVE_READ_SLICE_S = 0.01
ADAPTIVE_PROMPT_QUIET_S = 0.02
LEGACY_READ_TIMEOUT_S = 0.2


def _ends_with_console_prompt(buf: bytes | bytearray) -> bool:
    """Strictly match ESP32-S31 console prompt `> ` at start of the final line.

    Rejects mid-line `->`, `-> `, `a > `, split `\\r\\n>` (before trailing space),
    and `\\n> text\\r\\n` false prompt matches during incremental byte reads.
    """
    if buf == b"> ":
        return True
    if len(buf) >= 3 and buf.endswith(b"\n> "):
        return True
    return False


def _console_reply_semantically_complete(cmd: str, raw_buf: bytes | bytearray) -> bool:
    """Tier-1 command completion disambiguation before accepting a trailing `> `.

    Returns True ONLY when `raw_buf` ends with the line-anchored `> ` prompt AND
    the preceding body satisfies the known firmware completion semantics for
    `cmd` (matching `esp32s31_kernel/main/app_main.c`). When False (e.g. a fake
    `\\r\\n> ` inside log text, a bare prompt `""`, or a non-standard error
    reply), `console_cmd()` falls back to Tier-2 bounded short quiet confirmation
    (`prompt_quiet_s`) and consumes any trailing bytes instead of truncating.

    Protocol Limit (unframed text UART console):
      Because the text console shares one unframed byte stream with module logs,
      if a module prints a literal line starting with `> ` and then stalls
      silently for longer than `prompt_quiet_s` (default 20 ms) before emitting
      the rest of the line, or deliberately spoofs both a command's terminal
      signature and `\\r\\n> ` followed by silence, an unframed text reader cannot
      distinguish it from genuine command completion without stalling all replies.
      Binary framing isolation belongs strictly to MDLC (`MDLC` + length + CRC32).
    """
    if not _ends_with_console_prompt(raw_buf):
        return False
    if raw_buf == b"> ":
        return False

    parts = cmd.strip().split()
    if not parts:
        return False

    body = raw_buf[:-2].decode("utf-8", errors="replace")
    non_empty = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not non_empty:
        return False
    last_line = non_empty[-1]
    verb = parts[0]

    if last_line == f"unknown command: {verb}":
        return True

    if verb == "json":
        if last_line.startswith("{") and last_line.endswith("}"):
            try:
                return isinstance(json.loads(last_line), dict)
            except Exception:
                return False
        return False

    if verb in ("slots", "status"):
        return bool(SLOTS_SUMMARY_RE.match(last_line))

    if verb == "mem":
        return (
            "iram_exec:" in body
            and "dram:" in body
            and "psram:" in body
            and "flash_persist:" in last_line
        )

    if verb == "services":
        return bool(re.match(r"^\d+\s+active\s+services$", last_line))

    if verb == "irqs":
        return bool(re.match(r"^\d+\s+active\s+IRQ\s+routes$", last_line))

    if verb == "hb":
        return bool(re.match(r"^hb_1khz:\s+ticks=\d+\s+min=\d+us\s+max=\d+us\s+over_1100us=\d+$", last_line))

    if verb == "hb_reset":
        return last_line == "hb reset ok"

    if verb == "fault":
        return last_line == "fault cleared" or last_line.startswith("fault:")

    if verb == "unload":
        return last_line in ("unload ok", "unload+forget ok") or last_line.startswith("error:")

    if verb == "forget":
        return last_line in ("persist erased", "persist erase failed")

    if verb == "param":
        return last_line.startswith("param ") or last_line.startswith("error:")

    if verb == "help":
        return last_line.startswith("commands:")

    if verb == "k01":
        if not CMD_RET_LINE_RE.match(last_line):
            return False
        return any(ln.startswith("K01_DYN:") or ln.startswith("K01_DYN_ERR:") for ln in non_empty[:-1])

    if verb == "touch_led":
        if not CMD_RET_LINE_RE.match(last_line):
            return False
        return any("[app_touch_led]" in ln for ln in non_empty[:-1])

    if verb == "rmt_probe":
        if not CMD_RET_LINE_RE.match(last_line):
            return False
        return any(
            ln.startswith("RMT_PROBE_TX:")
            or ln.startswith("RMT_PROBE_STAT:")
            or ln.startswith("RMT_PROBE_ERR:")
            for ln in non_empty[:-1]
        )

    if verb == "exec_probe":
        if not CMD_RET_LINE_RE.match(last_line):
            return False
        return any(
            ln.startswith("LIVE_EXEC_OK:") or ln.startswith("LIVE_EXEC_ERR:")
            for ln in non_empty[:-1]
        )

    if verb in ("conc_p", "conc_a", "conc_b"):
        if not CMD_RET_LINE_RE.match(last_line):
            return False
        return any(
            ln.startswith("CONC_PROV:")
            or ln.startswith("CONC_ARM:")
            or ln.startswith("CONC_STAT:")
            or ln.startswith("CONC_STOP:")
            or ln.startswith("CONC_ERR:")
            for ln in non_empty[:-1]
        )

    return bool(CMD_RET_LINE_RE.match(last_line))


class ByteStreamKernelSession:
    """Real byte-stream session speaking both text console and mdl_proto MDLC frames.

    Supports two selectable read paths for same-board A/B latency comparison:
      - `read_mode="adaptive"` (default): drains `in_waiting` immediately when
        bytes are queued and uses bounded blocking `read(1)` (10 ms slice,
        clamped to remaining absolute deadline) when idle — eliminating the
        200 ms fixed stall on short replies with ZERO CPU busy-wait. Console
        termination disambiguates fake mid-log `> ` prompts via:
          1. Immediate drain whenever `in_waiting > 0`
          2. Tier-1 command completion semantics (`_console_reply_semantically_complete`)
          3. Tier-2 bounded short quiet confirmation (`prompt_quiet_s`, default 20 ms)
             for un-disambiguated or bare prompts, consuming any trailing bytes.
      - `read_mode="legacy"`: preserves the original fixed `read(4096)` path
        (with `ser.timeout=0.2` in `SerialKernelSession`) for apples-to-apples A/B.
    """

    def __init__(
        self,
        stream: ByteStream,
        *,
        read_mode: str = "adaptive",
        adaptive_slice_s: float = ADAPTIVE_READ_SLICE_S,
        prompt_quiet_s: float = ADAPTIVE_PROMPT_QUIET_S,
    ) -> None:
        if read_mode not in VALID_READ_MODES:
            raise ValueError(f"Unsupported read_mode={read_mode!r}; expected one of {VALID_READ_MODES}")
        if adaptive_slice_s <= 0.0 or adaptive_slice_s > 0.2:
            raise ValueError(f"adaptive_slice_s must be in (0.0, 0.2], got {adaptive_slice_s}")
        if prompt_quiet_s <= 0.0 or prompt_quiet_s > 0.1:
            raise ValueError(f"prompt_quiet_s must be in (0.0, 0.1], got {prompt_quiet_s}")
        self._stream = stream
        self._read_mode = read_mode
        self._adaptive_slice_s = float(adaptive_slice_s)
        self._prompt_quiet_s = float(prompt_quiet_s)
        self._rx_buf = bytearray()
        self.last_leading_text: bytes = b""
        self.last_mdlc_timing: dict[str, Any] = {}
        self.last_console_timing: dict[str, Any] = {}

    @property
    def read_mode(self) -> str:
        return self._read_mode

    def close(self) -> None:
        self._stream.close()

    def clear_rx(self) -> None:
        self._rx_buf.clear()
        self._stream.reset_input_buffer()

    def _clamp_stream_timeout(self, remaining: float) -> None:
        if not hasattr(self._stream, "timeout"):
            return
        target = (
            self._adaptive_slice_s
            if remaining >= self._adaptive_slice_s
            else max(0.001, round(remaining, 4))
        )
        cur = getattr(self._stream, "timeout", None)
        if cur != target:
            try:
                setattr(self._stream, "timeout", target)
            except Exception:
                pass

    def _read_chunk(self, deadline: float) -> bytes:
        if self._read_mode == "legacy":
            return self._stream.read(4096)

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return b""

        in_w = getattr(self._stream, "in_waiting", None)
        if isinstance(in_w, int) and not isinstance(in_w, bool):
            if in_w > 0:
                return self._stream.read(min(in_w, 4096))
            self._clamp_stream_timeout(remaining)
            first = self._stream.read(1)
            if not first:
                return b""
            extra_w = getattr(self._stream, "in_waiting", 0)
            if isinstance(extra_w, int) and not isinstance(extra_w, bool) and extra_w > 0:
                more = self._stream.read(min(extra_w, 4096))
                if more:
                    return first + more
            return first

        return self._stream.read(4096)

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        self.clear_rx()
        t_start = time.perf_counter()
        self._stream.write((cmd.strip() + "\r\n").encode("utf-8"))
        self._stream.flush()
        t_after_tx = time.perf_counter()

        raw_buf = bytearray()
        read_calls = 0
        deadline = time.monotonic() + timeout_s

        if self._read_mode == "legacy":
            chunks: list[str] = []
            while time.monotonic() < deadline:
                read_calls += 1
                data = self._stream.read(4096)
                if data:
                    txt = data.decode("utf-8", errors="replace")
                    chunks.append(txt)
                    joined = "".join(chunks)
                    if "\n> " in joined or joined.rstrip().endswith(">"):
                        break
                else:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    time.sleep(min(0.002, rem))
            out = "".join(chunks)
        else:
            quiet_deadline: float | None = None
            while True:
                now = time.monotonic()
                if now >= deadline:
                    break

                if _ends_with_console_prompt(raw_buf):
                    in_w = getattr(self._stream, "in_waiting", None)
                    has_queued = isinstance(in_w, int) and not isinstance(in_w, bool) and in_w > 0
                    if not has_queued:
                        if _console_reply_semantically_complete(cmd, raw_buf):
                            break
                        if quiet_deadline is None:
                            quiet_deadline = min(deadline, now + self._prompt_quiet_s)
                        elif now >= quiet_deadline:
                            break
                    else:
                        quiet_deadline = None

                read_deadline = quiet_deadline if quiet_deadline is not None else deadline
                if time.monotonic() >= read_deadline:
                    break

                t_r0 = time.monotonic()
                read_calls += 1
                data = self._read_chunk(read_deadline)
                if data:
                    raw_buf.extend(data)
                    quiet_deadline = None
                else:
                    now_after = time.monotonic()
                    if quiet_deadline is not None and now_after >= quiet_deadline and _ends_with_console_prompt(raw_buf):
                        break
                    rem = read_deadline - now_after
                    if rem <= 0.0:
                        break
                    # Anti-busy-wait guard for non-blocking streams returning b"" immediately
                    if (now_after - t_r0) < 0.001:
                        time.sleep(min(0.002, rem))
            out = raw_buf.decode("utf-8", errors="replace")

        t_end = time.perf_counter()
        self.last_console_timing = {
            "cmd": cmd.strip(),
            "tx_write_flush_ms": round((t_after_tx - t_start) * 1000.0, 3),
            "rx_wait_ms": round((t_end - t_after_tx) * 1000.0, 3),
            "total_ms": round((t_end - t_start) * 1000.0, 3),
            "rx_bytes": len(out.encode("utf-8", errors="replace")),
            "read_calls": read_calls,
            "read_mode": self._read_mode,
        }
        return out

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        raw = self.console_cmd("json", timeout_s=timeout_s)
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        raise RuntimeError(f"No valid JSON object returned from 'json' command. Raw={raw!r}")

    def _read_next_mdlc_frame(self, timeout_s: float) -> tuple[int, bytes, bytes, int]:
        deadline = time.monotonic() + timeout_s
        read_calls = 0
        while True:
            parsed = mdl_proto.parse_frame(bytes(self._rx_buf))
            if parsed is not None:
                resp_code, payload, consumed, leading_text = parsed
                del self._rx_buf[:consumed]
                self.last_leading_text = leading_text
                return resp_code, payload, leading_text, read_calls

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for MDLC response frame after {timeout_s}s "
                    f"(buffered={len(self._rx_buf)}B)"
                )

            t_r0 = time.monotonic()
            read_calls += 1
            chunk = self._read_chunk(deadline)
            if chunk:
                self._rx_buf.extend(chunk)
            else:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    continue
                if self._read_mode == "legacy" or (time.monotonic() - t_r0) < 0.001:
                    time.sleep(min(0.002, rem))

    def mdlc_exchange(self, cmd: int, payload: bytes, timeout_s: float = 10.0) -> tuple[int, bytes]:
        frame = mdl_proto.build_frame(cmd, payload)
        t_start = time.perf_counter()
        self._stream.write(frame)
        self._stream.flush()
        t_after_tx = time.perf_counter()
        resp_code, resp_payload, _, read_calls = self._read_next_mdlc_frame(timeout_s=timeout_s)
        t_end = time.perf_counter()
        self.last_mdlc_timing = {
            "cmd": cmd,
            "frame_bytes": len(frame),
            "resp_payload_bytes": len(resp_payload),
            "tx_write_flush_ms": round((t_after_tx - t_start) * 1000.0, 3),
            "rx_wait_ms": round((t_end - t_after_tx) * 1000.0, 3),
            "total_ms": round((t_end - t_start) * 1000.0, 3),
            "read_calls": read_calls,
            "read_mode": self._read_mode,
        }
        if resp_code not in (mdl_proto.RESP_OK, mdl_proto.RESP_ERROR, mdl_proto.RESP_STATUS):
            raise ProtocolError(
                f"Unknown MDLC response code 0x{resp_code:02X} for cmd 0x{cmd:02X} "
                f"(expected 0x81/0x82/0x83)"
            )
        return resp_code, resp_payload

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        cmd = mdl_proto.CMD_LOAD_PERSIST if persist else mdl_proto.CMD_LOAD
        code, pay = self.mdlc_exchange(cmd, image, timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace").rstrip("\x00")
        if code == mdl_proto.RESP_OK:
            return True, msg
        if code == mdl_proto.RESP_ERROR:
            return False, msg
        raise ProtocolError(f"Unexpected MDLC response {mdl_proto.resp_name(code)} (0x{code:02X}) to LOAD")

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        code, pay = self.mdlc_exchange(mdl_proto.CMD_UNLOAD, name.encode("ascii"), timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace").rstrip("\x00")
        if code == mdl_proto.RESP_OK:
            return True, msg
        if code == mdl_proto.RESP_ERROR:
            return False, msg
        raise ProtocolError(f"Unexpected MDLC response {mdl_proto.resp_name(code)} (0x{code:02X}) to UNLOAD")

    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]:
        code, pay = self.mdlc_exchange(mdl_proto.CMD_STATUS, b"", timeout_s=timeout_s)
        if code != mdl_proto.RESP_STATUS:
            raise ProtocolError(
                f"Expected RESP_STATUS (0x{mdl_proto.RESP_STATUS:02X}), got 0x{code:02X}"
            )
        decoded = mdl_proto.decode_status(pay)
        if not decoded:
            raise ProtocolError(f"Truncated RESP_STATUS payload ({len(pay)}B, expected >=12B)")
        return decoded


class SerialKernelSession(ByteStreamKernelSession):
    """Real UART0 session; sets DTR=False & RTS=False BEFORE opening port to prevent board reset."""

    def __init__(
        self,
        port: str = "COM7",
        baud: int = 921600,
        *,
        read_mode: str = "adaptive",
        adaptive_slice_s: float = ADAPTIVE_READ_SLICE_S,
    ) -> None:
        if read_mode not in VALID_READ_MODES:
            raise ValueError(f"Unsupported read_mode={read_mode!r}; expected one of {VALID_READ_MODES}")
        import serial  # type: ignore

        self.port = port
        self.baud = baud
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.timeout = LEGACY_READ_TIMEOUT_S if read_mode == "legacy" else float(adaptive_slice_s)
        ser.dtr = False
        ser.rts = False
        ser.open()
        time.sleep(0.1)
        ser.reset_input_buffer()
        super().__init__(ser, read_mode=read_mode, adaptive_slice_s=adaptive_slice_s)


@dataclass
class StageReport:
    stage: str
    port: str
    mode: str
    run_id: str = ""
    device_mac: str = ""
    started_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_utc: str = ""
    git: dict[str, Any] = field(default_factory=dict)
    firmware: dict[str, Any] = field(default_factory=dict)
    precondition_checked: str = ""
    passed: bool = False
    checks: list[dict[str, Any]] = field(default_factory=list)
    raw_logs: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def record(self, name: str, ok: bool, detail: Any = None) -> None:
        self.checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"[{self.stage}] Check failed: {name} -> {detail}")

    def log_raw(self, label: str, content: Any) -> None:
        self.raw_logs.append({"label": label, "content": content})

    def finalize(self, out_path: Path, passed: bool, error: str = "") -> Path:
        self.passed = bool(passed) and len(self.checks) > 0 and all(c["passed"] for c in self.checks)
        self.error = error
        self.finished_utc = datetime.now(timezone.utc).isoformat()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(self.__dict__, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return out_path


def require_prior_stage(
    evidence_dir: Path,
    prior_stage: str,
    *,
    expected_mode: str = "HIL",
    expected_run_id: str = "",
    expected_device_mac: str = "",
    expected_elf_sha256: str = "",
) -> dict[str, Any]:
    """Fail-closed evidence-chain validator.

    Verifies:
      - Prior stage JSON exists and parses cleanly
      - stage == prior_stage
      - mode == expected_mode (MOCK evidence is STRICTLY REJECTED for HIL runs!)
      - passed == True and all recorded checks passed
      - run_id matches (when non-empty)
      - device_mac matches (when non-empty)
      - firmware.app_elf_sha256 matches (when non-empty)
    """
    p = evidence_dir / f"hil_{prior_stage.lower()}_report.json"
    if not p.exists():
        raise RuntimeError(
            f"PRECONDITION FAILED: required prior stage report not found: {p}. "
            f"Run {prior_stage} first; auto-advancing is forbidden."
        )
    data = load_json_file(p)
    if not isinstance(data, dict):
        raise RuntimeError(f"PRECONDITION FAILED: malformed prior stage report {p}")
    if data.get("stage") != prior_stage:
        raise RuntimeError(
            f"PRECONDITION FAILED: stage mismatch in {p}: expected {prior_stage}, got {data.get('stage')!r}"
        )
    if data.get("mode") != expected_mode:
        raise RuntimeError(
            f"PRECONDITION FAILED: evidence mode mismatch in {p}: expected mode={expected_mode!r}, "
            f"got {data.get('mode')!r} (MOCK evidence cannot satisfy HIL runs!)"
        )
    checks = data.get("checks")
    if data.get("passed") is not True or not isinstance(checks, list) or len(checks) == 0 or not all(
        isinstance(c, dict) and c.get("passed") is True for c in checks
    ):
        raise RuntimeError(
            f"PRECONDITION FAILED: prior stage {prior_stage} did NOT pass cleanly ({p}). Stopping immediately."
        )
    if expected_run_id:
        if data.get("run_id") != expected_run_id:
            raise RuntimeError(
                f"PRECONDITION FAILED: run_id mismatch: expected {expected_run_id!r}, got {data.get('run_id')!r}"
            )
    if expected_device_mac:
        if (data.get("device_mac") or "").lower() != expected_device_mac.lower():
            raise RuntimeError(
                f"PRECONDITION FAILED: device_mac mismatch: expected {expected_device_mac!r}, "
                f"got {data.get('device_mac')!r}"
            )
    if expected_elf_sha256:
        prior_sha = ((data.get("firmware") or {}).get("app_elf_sha256") or "").lower()
        if prior_sha != expected_elf_sha256.lower():
            raise RuntimeError(
                f"PRECONDITION FAILED: firmware app_elf_sha256 mismatch: expected {expected_elf_sha256!r}, "
                f"got {prior_sha!r}"
            )
    return data


def snapshot_persisted(js: dict[str, Any]) -> dict[str, Any]:
    if "persist_bank" not in js or "persisted_modules" not in js:
        raise RuntimeError("Cannot snapshot persisted state: missing persist_bank or persisted_modules")
    return {
        "persist_bank": js["persist_bank"],
        "persisted_modules": js["persisted_modules"],
    }


def assert_persisted_unchanged(before: dict[str, Any], after: dict[str, Any], report: StageReport, label: str) -> None:
    same = (before == after)
    report.record(
        label,
        same,
        {"before": before, "after": after},
    )


def find_built_mdl(repo_root: Path, mod_name: str, extra_dir: Path | None = None) -> Path:
    candidates: list[Path] = []
    if extra_dir is not None:
        candidates.append(extra_dir / f"{mod_name}.mdl")
    candidates.extend(
        [
            repo_root / "mdl" / "tests" / "modules" / mod_name / "build" / f"{mod_name}.mdl",
            repo_root / "mdl" / "tests" / "modules" / mod_name / f"{mod_name}.mdl",
            repo_root / "mdl" / "build_rv32" / f"{mod_name}.mdl",
        ]
    )
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(
        f"Prebuilt RV32 module '{mod_name}.mdl' not found in {[str(c) for c in candidates]}. "
        "Build RV32 modules first or pass --modules-dir."
    )
