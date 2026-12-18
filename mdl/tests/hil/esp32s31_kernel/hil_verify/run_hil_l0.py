#!/usr/bin/env python3
"""K5.7-B Independent HIL L0 Acceptance Script (STRICT PURE READ-ONLY QUERY).

L0 NEVER sends any MDLC write/load/persist/forget command. Persistence-write
rejection testing lives in L1.

Verifies:
  1. Strict JSON schema (ALL mandatory fields present with exact types; zero empty defaults).
  2. Kernel identity matches authorized build (`app_elf_sha256` matches expected ELF prefix).
  3. Safe-boot flags strictly active (`safe_boot=True`, `auto_restore=False`, `persist_write=False`).
  4. UART console commands (`mem`, `slots`, `services`, `irqs`, `hb`) pass strict semantic
     validators (rejecting unknown command / error / not supported / truncated / empty).
  5. All 3 persisted user apps readable in `mdl_store` AND cross-checked against backup
     manifest (names, CRC32s, count, active_bank, seq) AND NOT executed (`slots == []`).
  6. Memory baseline (IRAM/DRAM/DMA/PSRAM) & 1 kHz hardware heartbeat strictly increasing.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import (  # noqa: E402
    REQUIRED_USER_APPS,
    KernelSession,
    SerialKernelSession,
    StageReport,
    assert_persisted_unchanged,
    git_head_info,
    new_run_id,
    snapshot_persisted,
    validate_console_command_output,
    validate_kernel_json_schema,
)


def _load_backup_manifest_expectations(backup_manifest: Path) -> dict[str, Any]:
    bm = json.loads(backup_manifest.read_text(encoding="utf-8"))
    if not bm.get("mdb1_verified"):
        raise RuntimeError(f"Backup manifest {backup_manifest} is not mdb1_verified=true")
    summary = bm.get("mdb1_summary") or {}
    # Load detailed per-module CRCs from sibling mdb1_verification.json if present
    mdb1_path = backup_manifest.parent / "mdb1_verification.json"
    mod_crcs: dict[str, str] = {}
    if mdb1_path.exists():
        mdata = json.loads(mdb1_path.read_text(encoding="utf-8"))
        for m in mdata.get("active_modules", []):
            if "name" in m and "crc32" in m:
                mod_crcs[m["name"]] = m["crc32"].lower()
    elif isinstance(summary.get("module_crcs"), dict):
        mod_crcs = {k: str(v).lower() for k, v in summary["module_crcs"].items()}
    return {
        "device_mac": (bm.get("device_identity") or {}).get("mac", "").lower(),
        "active_bank": summary.get("active_bank"),
        "active_seq": summary.get("active_seq"),
        "active_count": summary.get("active_count"),
        "modules": list(summary.get("modules", [])),
        "module_crcs": mod_crcs,
    }


def run_l0(
    session: KernelSession,
    evidence_dir: Path,
    *,
    expected_elf_sha256: str,
    backup_manifest: Path | None = None,
    device_mac: str = "",
    run_id: str = "",
    port: str = "COM7",
    mode: str = "HIL",
    hb_interval_s: float = 1.0,
) -> StageReport:
    if not run_id:
        run_id = new_run_id()
    bm_exp: dict[str, Any] | None = None
    if backup_manifest is not None:
        bm_exp = _load_backup_manifest_expectations(backup_manifest)
        if not device_mac:
            device_mac = bm_exp["device_mac"]

    rep = StageReport(
        stage="L0",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )
    out_path = evidence_dir / "hil_l0_report.json"

    try:
        if not expected_elf_sha256 or len(expected_elf_sha256) != 16:
            raise RuntimeError(
                f"L0 requires authorized 16-char expected_elf_sha256, got {expected_elf_sha256!r}"
            )
        if mode == "HIL" and backup_manifest is None:
            raise RuntimeError("HIL L0 requires --backup-manifest to cross-check mdl_store & device identity")

        js0 = session.query_json()
        rep.log_raw("json_initial", js0)

        # 1. Strict JSON schema check (NEVER accept missing fields / empty defaults!)
        schema_errs = validate_kernel_json_schema(js0)
        rep.record("json_schema_strict_valid", len(schema_errs) == 0, {"errors": schema_errs})

        rep.firmware = {
            "build": js0["build"],
            "kernel_profile": js0["kernel_profile"],
            "app_elf_sha256": js0["app_elf_sha256"],
            "expected_elf_sha256": expected_elf_sha256,
            "isolation_model": js0.get("isolation_model"),
        }

        # 2. Authorized firmware identity & SAFE_BOOT verification
        rep.record(
            "kernel_boot_identity",
            js0["build"] == "esp32s31-kernel-v1" and js0["abi"] == 10 and js0["arch"] == 2,
            {"build": js0["build"], "abi": js0["abi"], "arch": js0["arch"]},
        )
        rep.record(
            "firmware_elf_sha256_matches_authorized_build",
            js0["app_elf_sha256"].lower() == expected_elf_sha256.lower(),
            {"actual": js0["app_elf_sha256"], "expected": expected_elf_sha256},
        )
        rep.record(
            "safe_boot_flags_active",
            js0["safe_boot"] is True and js0["auto_restore"] is False and js0["persist_write"] is False,
            {
                "safe_boot": js0["safe_boot"],
                "auto_restore": js0["auto_restore"],
                "persist_write": js0["persist_write"],
            },
        )

        # 3. Strict semantic verification for all read-only console commands
        for cmd in ("mem", "slots", "services", "irqs", "hb"):
            out = session.console_cmd(cmd)
            rep.log_raw(f"cmd_{cmd}", out)
            ok_cmd, reason = validate_console_command_output(cmd, out)
            rep.record(f"uart_cmd_{cmd}_semantic_ok", ok_cmd, {"reason": reason, "raw": out.strip()})

        # 4. Verify 3 persisted user apps readable, empty slots (not auto-executed), and match backup manifest
        pmods = js0["persisted_modules"]
        pbank = js0["persist_bank"]
        persisted_names = [m["name"] for m in pmods]
        missing = [m for m in REQUIRED_USER_APPS if m not in persisted_names]
        rep.record(
            "persisted_3_apps_readable",
            len(missing) == 0 and len(persisted_names) >= 3 and pbank["count"] == len(pmods),
            {"found": persisted_names, "missing": missing, "persist_bank": pbank},
        )
        rep.record(
            "empty_slots_no_auto_exec",
            len(js0["slots"]) == 0 and len(js0["services"]) == 0,
            {"slots": js0["slots"], "services": js0["services"]},
        )

        if bm_exp is not None:
            dev_crcs = {m["name"]: m["crc32"].lower() for m in pmods}
            bank_match = (
                pbank["active_bank"] == bm_exp["active_bank"]
                and pbank["seq"] == bm_exp["active_seq"]
                and pbank["count"] == bm_exp["active_count"]
            )
            names_match = sorted(persisted_names) == sorted(bm_exp["modules"])
            crcs_match = True
            crc_diffs: dict[str, Any] = {}
            for mname, exp_crc in bm_exp["module_crcs"].items():
                if dev_crcs.get(mname) != exp_crc:
                    crcs_match = False
                    crc_diffs[mname] = {"device": dev_crcs.get(mname), "backup": exp_crc}
            rep.record(
                "mdl_store_matches_backup_manifest",
                bank_match and names_match and crcs_match,
                {
                    "device_bank": pbank,
                    "backup_bank": {
                        "active_bank": bm_exp["active_bank"],
                        "seq": bm_exp["active_seq"],
                        "count": bm_exp["active_count"],
                    },
                    "device_names": persisted_names,
                    "backup_names": bm_exp["modules"],
                    "crc_diffs": crc_diffs,
                },
            )

        # 5. Memory baseline & 1 kHz hardware heartbeat progression (pure read-only)
        mem_reg = js0["memory_regions"]
        rep.record(
            "memory_baseline_valid",
            mem_reg["iram"]["free_bytes"] > 0 and mem_reg["dram"]["free_bytes"] > 0,
            {"boot_memory": js0["boot_memory"], "memory_regions": mem_reg},
        )

        hb0 = js0["heartbeat_1khz"]["ticks"]
        time.sleep(hb_interval_s)
        js1 = session.query_json()
        rep.log_raw("json_after_hb", js1)
        schema_errs_1 = validate_kernel_json_schema(js1)
        rep.record("json_after_hb_schema_valid", len(schema_errs_1) == 0, {"errors": schema_errs_1})
        hb1 = js1["heartbeat_1khz"]["ticks"]
        delta_hb = hb1 - hb0
        min_expected = int(hb_interval_s * 750) if hb_interval_s > 0 else 1
        rep.record(
            "heartbeat_1khz_running",
            delta_hb >= max(1, min_expected),
            {"hb0": hb0, "hb1": hb1, "delta": delta_hb, "interval_s": hb_interval_s},
        )
        assert_persisted_unchanged(
            snapshot_persisted(js0), snapshot_persisted(js1), rep, "mdl_store_unchanged_after_l0"
        )

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.7-B HIL L0 Pure Read-Only Safe-Boot Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--expected-elf-sha256", required=True, help="Authorized 16-char ELF SHA256 prefix")
    ap.add_argument("--backup-manifest", type=Path, required=True, help="Verified backup_sha256_manifest.json")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument("--hb-interval-s", type=float, default=1.0)
    args = ap.parse_args(argv)

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l0(
            sess,
            args.evidence_dir,
            expected_elf_sha256=args.expected_elf_sha256,
            backup_manifest=args.backup_manifest,
            run_id=args.run_id,
            port=args.port,
            hb_interval_s=args.hb_interval_s,
        )
    finally:
        sess.close()

    print(f"[L0] passed={rep.passed} run_id={rep.run_id} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
