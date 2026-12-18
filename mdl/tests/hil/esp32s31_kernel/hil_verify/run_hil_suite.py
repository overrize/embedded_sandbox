#!/usr/bin/env python3
"""K5.7-B Staged HIL Suite Orchestrator (Fail-Fast Gate + Single run_id Chain).

Defaults to `--max-stage L0` (pure read-only probe).
Stops IMMEDIATELY on any stage failure and NEVER auto-advances.
Threads a single `run_id`, `device_mac`, and authorized `expected_elf_sha256`
across L0 -> L1 -> L2 -> L3 so evidence chains are cryptographically tied.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import KernelSession, SerialKernelSession, StageReport, git_head_info, new_run_id  # noqa: E402
from run_hil_l0 import run_l0, validate_l0_preconditions  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from run_hil_l2 import run_l2  # noqa: E402
from run_hil_l3 import run_l3  # noqa: E402

STAGE_ORDER = ["L0", "L1", "L2", "L3"]


def run_staged_suite(
    session: KernelSession,
    evidence_dir: Path,
    *,
    expected_elf_sha256: str,
    backup_manifest: Path | None = None,
    device_mac: str = "",
    ref_partition_table: Path | None = None,
    run_id: str = "",
    max_stage: str = "L0",
    authorize_l3: bool = False,
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
    hb_interval_s: float = 1.0,
    irq_wait_s: float = 0.25,
    rpc_rounds: int = 30,
) -> dict[str, bool]:
    if max_stage not in STAGE_ORDER:
        raise ValueError(f"Unknown max_stage: {max_stage}")
    if not run_id:
        run_id = new_run_id()
    target_idx = STAGE_ORDER.index(max_stage)
    results: dict[str, bool] = {}

    for idx in range(target_idx + 1):
        st = STAGE_ORDER[idx]
        if st == "L0":
            rep = run_l0(
                session,
                evidence_dir,
                expected_elf_sha256=expected_elf_sha256,
                backup_manifest=backup_manifest,
                device_mac=device_mac,
                ref_partition_table=ref_partition_table,
                run_id=run_id,
                port=port,
                mode=mode,
                hb_interval_s=hb_interval_s,
            )
            if not device_mac and rep.device_mac:
                device_mac = rep.device_mac
        elif st == "L1":
            rep = run_l1(
                session,
                evidence_dir,
                run_id=run_id,
                device_mac=device_mac,
                expected_elf_sha256=expected_elf_sha256,
                modules_dir=modules_dir,
                port=port,
                mode=mode,
            )
        elif st == "L2":
            rep = run_l2(
                session,
                evidence_dir,
                run_id=run_id,
                device_mac=device_mac,
                expected_elf_sha256=expected_elf_sha256,
                modules_dir=modules_dir,
                rpc_rounds=rpc_rounds,
                port=port,
                mode=mode,
                irq_wait_s=irq_wait_s,
            )
        else:
            rep = run_l3(
                session,
                evidence_dir,
                authorized=authorize_l3,
                run_id=run_id,
                device_mac=device_mac,
                expected_elf_sha256=expected_elf_sha256,
                modules_dir=modules_dir,
                port=port,
                mode=mode,
            )

        results[st] = rep.passed
        print(f"[SUITE:{st}] passed={rep.passed} run_id={run_id} checks={len(rep.checks)} error={rep.error!r}")
        if not rep.passed:
            print(f"[SUITE] Stage {st} FAILED. Stopping immediately without advancing.")
            break

    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.7-B Staged ESP32-S31 Kernel HIL Suite")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--expected-elf-sha256", required=True)
    ap.add_argument("--backup-manifest", type=Path, required=True)
    ap.add_argument("--ref-partition-table", type=Path, default=None)
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--max-stage", choices=STAGE_ORDER, default="L0")
    ap.add_argument("--authorize-l3-fault-injection", action="store_true")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--rpc-rounds", type=int, default=30)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    run_id = args.run_id or new_run_id()
    # Pre-serial fail-closed gate: NEVER open COM7 when backup/L0 evidence is missing or invalid!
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
        print(f"[SUITE:L0] passed=False run_id={run_id} checks=0 error={str(exc)!r}")
        print("[SUITE] Pre-serial evidence gate FAILED. Serial port was NOT opened.")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        res = run_staged_suite(
            sess,
            args.evidence_dir,
            expected_elf_sha256=args.expected_elf_sha256,
            backup_manifest=args.backup_manifest,
            device_mac=(bm_exp["device_mac"] if bm_exp else args.device_mac),
            ref_partition_table=args.ref_partition_table,
            run_id=run_id,
            max_stage=args.max_stage,
            authorize_l3=args.authorize_l3_fault_injection,
            modules_dir=args.modules_dir,
            port=args.port,
            rpc_rounds=args.rpc_rounds,
        )
    finally:
        sess.close()

    return 0 if (res and all(res.values()) and args.max_stage in res) else 1


if __name__ == "__main__":
    sys.exit(main())
