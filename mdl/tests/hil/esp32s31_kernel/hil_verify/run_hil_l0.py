#!/usr/bin/env python3
"""K5.8-B Independent HIL L0 Acceptance Script (STRICT PURE READ-ONLY QUERY).

L0 NEVER sends any MDLC write/load/persist/forget command. Persistence-write
rejection testing lives in L1.

Pre-serial fail-closed gate (enforced BEFORE opening UART/COM7 in CLI main()):
  - Authorized 16-hex `expected_elf_sha256` required.
  - In HIL mode, requires complete, verified production backup evidence
    (`backup_sha256_manifest.json` + sibling `mdb1_verification.json` + all 5
    authorized region files & SHA256 + `mdl_store` binary cross-check).
    Compatible with both UTF-8 with BOM (Windows PowerShell 5.1) and UTF-8 without BOM.
  - Refuses missing, duplicate, inconsistent, or skipped verification and NEVER
    opens the serial port when evidence is missing or invalid.
  - Retains independent MOCK mode (backup_manifest optional when mode == "MOCK").
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import (  # noqa: E402
    HEX16_RE,
    REQUIRED_USER_APPS,
    KernelSession,
    SerialKernelSession,
    StageReport,
    assert_persisted_unchanged,
    git_head_info,
    new_run_id,
    parse_slots_summary,
    snapshot_persisted,
    validate_and_load_backup_evidence,
    validate_console_command_output,
    validate_kernel_json_schema,
)


def _load_backup_manifest_expectations(
    backup_manifest: Path,
    *,
    expected_device_mac: str = "",
    ref_partition_table: Path | None = None,
) -> dict[str, Any]:
    return validate_and_load_backup_evidence(
        backup_manifest,
        expected_device_mac=expected_device_mac,
        ref_partition_table=ref_partition_table,
        verify_region_files=True,
    )


def validate_l0_preconditions(
    *,
    expected_elf_sha256: str,
    backup_manifest: Path | None,
    device_mac: str = "",
    ref_partition_table: Path | None = None,
    mode: str = "HIL",
) -> dict[str, Any] | None:
    """Offline pre-serial gate for L0. Must pass BEFORE opening COM7 in HIL mode."""
    if mode not in ("HIL", "MOCK"):
        raise RuntimeError(f"Unsupported L0 mode {mode!r}; expected 'HIL' or 'MOCK'")
    if not isinstance(expected_elf_sha256, str) or not HEX16_RE.match(expected_elf_sha256):
        raise RuntimeError(
            f"L0 requires authorized 16-char hex expected_elf_sha256, got {expected_elf_sha256!r}"
        )
    if mode == "HIL" and backup_manifest is None:
        raise RuntimeError(
            "HIL L0 requires verified --backup-manifest (and sibling mdb1_verification.json + region backups)"
        )
    if backup_manifest is not None:
        return _load_backup_manifest_expectations(
            backup_manifest,
            expected_device_mac=device_mac,
            ref_partition_table=ref_partition_table,
        )
    return None


def run_l0(
    session: KernelSession,
    evidence_dir: Path,
    *,
    expected_elf_sha256: str,
    backup_manifest: Path | None = None,
    device_mac: str = "",
    ref_partition_table: Path | None = None,
    run_id: str = "",
    port: str = "COM7",
    mode: str = "HIL",
    hb_interval_s: float = 1.0,
) -> StageReport:
    if not run_id:
        run_id = new_run_id()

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
        bm_exp = validate_l0_preconditions(
            expected_elf_sha256=expected_elf_sha256,
            backup_manifest=backup_manifest,
            device_mac=device_mac,
            ref_partition_table=ref_partition_table,
            mode=mode,
        )
        if bm_exp is not None:
            rep.device_mac = bm_exp["device_mac"]
            rep.precondition_checked = (
                f"BACKUP_VERIFIED(mac={bm_exp['device_mac']}, bank={bm_exp['active_bank']}, "
                f"seq={bm_exp['active_seq']}, count={bm_exp['active_count']})"
            )
            rep.record(
                "backup_evidence_complete_and_verified",
                True,
                {
                    "device_mac": bm_exp["device_mac"],
                    "partition_table_verified": bm_exp["partition_table_verified"],
                    "ref_partition_table_sha256": bm_exp["ref_partition_table_sha256"],
                    "regions": sorted(bm_exp["regions"].keys()),
                    "active_bank": bm_exp["active_bank"],
                    "active_seq": bm_exp["active_seq"],
                    "active_count": bm_exp["active_count"],
                    "modules": bm_exp["modules"],
                    "module_crcs": bm_exp["module_crcs"],
                },
            )
        else:
            rep.precondition_checked = "MOCK_INDEPENDENT_NO_BACKUP_MANIFEST"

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
        cmd_outputs: dict[str, str] = {}
        for cmd in ("mem", "slots", "services", "irqs", "hb"):
            out = session.console_cmd(cmd)
            cmd_outputs[cmd] = out
            rep.log_raw(f"cmd_{cmd}", out)
            ok_cmd, reason = validate_console_command_output(cmd, out)
            rep.record(f"uart_cmd_{cmd}_semantic_ok", ok_cmd, {"reason": reason, "raw": out.strip()})

        # 4. Verify 3 persisted user apps readable, unique, not auto-executed, reclaim clean, and match backup evidence
        pmods = js0["persisted_modules"]
        pbank = js0["persist_bank"]
        persisted_names = [m["name"] for m in pmods]
        dup_dev_names = sorted({nm for nm in persisted_names if persisted_names.count(nm) > 1})
        missing = [m for m in REQUIRED_USER_APPS if m not in persisted_names]
        rep.record(
            "persisted_3_apps_readable",
            len(missing) == 0
            and len(dup_dev_names) == 0
            and len(persisted_names) >= len(REQUIRED_USER_APPS)
            and pbank["count"] == len(pmods),
            {
                "found": persisted_names,
                "duplicates": dup_dev_names,
                "missing": missing,
                "persist_bank": pbank,
            },
        )
        slots_summary = parse_slots_summary(cmd_outputs["slots"])
        dr0 = js0["deferred_reclaim"]
        reclaim_clean_json = (
            dr0["pending"] == 0
            and dr0["reserved"] == 0
            and dr0["in_slot_retiring"] == 0
            and dr0["overflows"] == 0
            and len(dr0["items"]) == 0
        )
        reclaim_clean_slots_cmd = (
            slots_summary is not None
            and slots_summary["active"] == 0
            and slots_summary["entry_lines"] == 0
            and slots_summary["deferred_pending"] == 0
            and slots_summary["in_slot_retiring"] == 0
            and slots_summary["persisted"] == len(pmods)
        )
        rep.record(
            "empty_slots_no_auto_exec",
            len(js0["slots"]) == 0
            and len(js0["services"]) == 0
            and reclaim_clean_json
            and reclaim_clean_slots_cmd,
            {
                "slots": js0["slots"],
                "services": js0["services"],
                "deferred_reclaim": dr0,
                "slots_cmd_summary": slots_summary,
                "persisted_count": len(pmods),
            },
        )

        if bm_exp is not None:
            dev_crcs = {m["name"]: m["crc32"].lower() for m in pmods}
            dev_sizes = {m["name"]: m["stored_bytes"] for m in pmods}
            exp_crcs: dict[str, str] = bm_exp["module_crcs"]
            exp_sizes: dict[str, int] = bm_exp["module_sizes"]

            bank_match = (
                pbank["active_bank"] == bm_exp["active_bank"]
                and pbank["seq"] == bm_exp["active_seq"]
                and pbank["count"] == bm_exp["active_count"]
            )
            no_dups = len(dup_dev_names) == 0 and len(bm_exp["modules"]) == len(set(bm_exp["modules"]))
            names_match = (
                no_dups
                and len(persisted_names) == len(bm_exp["modules"])
                and set(persisted_names) == set(bm_exp["modules"])
                and set(exp_crcs.keys()) == set(bm_exp["modules"])
            )
            all_names = sorted(set(dev_crcs.keys()) | set(exp_crcs.keys()))
            crc_diffs: dict[str, Any] = {}
            size_diffs: dict[str, Any] = {}
            checked_modules = 0
            for mname in all_names:
                checked_modules += 1
                if dev_crcs.get(mname) != exp_crcs.get(mname):
                    crc_diffs[mname] = {"device": dev_crcs.get(mname), "backup": exp_crcs.get(mname)}
                if dev_sizes.get(mname) != exp_sizes.get(mname):
                    size_diffs[mname] = {"device": dev_sizes.get(mname), "backup": exp_sizes.get(mname)}

            crcs_match = (
                checked_modules == bm_exp["active_count"]
                and checked_modules >= len(REQUIRED_USER_APPS)
                and len(crc_diffs) == 0
                and len(size_diffs) == 0
            )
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
                    "checked_modules": checked_modules,
                    "crc_diffs": crc_diffs,
                    "size_diffs": size_diffs,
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
    ap = argparse.ArgumentParser(description="K5.8-B HIL L0 Pure Read-Only Safe-Boot Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--expected-elf-sha256", required=True, help="Authorized 16-char hex ELF SHA256 prefix")
    ap.add_argument("--backup-manifest", type=Path, required=True, help="Verified backup_sha256_manifest.json")
    ap.add_argument("--ref-partition-table", type=Path, default=None, help="Trusted 3072B reference partition-table.bin (defaults to repo reference)")
    ap.add_argument("--device-mac", default="", help="Optional expected ESP32-S31 MAC address")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument("--hb-interval-s", type=float, default=1.0)
    args = ap.parse_args(argv)

    run_id = args.run_id or new_run_id()
    # Pre-serial fail-closed gate: NEVER open COM7 when evidence is missing or invalid!
    try:
        bm_exp = validate_l0_preconditions(
            expected_elf_sha256=args.expected_elf_sha256,
            backup_manifest=args.backup_manifest,
            device_mac=args.device_mac,
            ref_partition_table=args.ref_partition_table,
            mode="HIL",
        )
    except Exception as exc:
        rep = StageReport(
            stage="L0",
            port=args.port,
            mode="HIL",
            run_id=run_id,
            device_mac=args.device_mac,
            git=git_head_info(REPO_ROOT),
        )
        rep.finalize(args.evidence_dir / "hil_l0_report.json", passed=False, error=str(exc))
        print(f"[L0] passed=False run_id={run_id} checks=0 error={str(exc)!r}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l0(
            sess,
            args.evidence_dir,
            expected_elf_sha256=args.expected_elf_sha256,
            backup_manifest=args.backup_manifest,
            device_mac=(bm_exp["device_mac"] if bm_exp else args.device_mac),
            ref_partition_table=args.ref_partition_table,
            run_id=run_id,
            port=args.port,
            mode="HIL",
            hb_interval_s=args.hb_interval_s,
        )
    finally:
        sess.close()

    print(f"[L0] passed={rep.passed} run_id={rep.run_id} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
