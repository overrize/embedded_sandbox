#!/usr/bin/env python3
"""K5.6-E Staged HIL Suite Orchestrator (Fail-Fast Gate: L0 -> L1 -> L2 -> L3).

Defaults to `--max-stage L0` (safest read-only probe).
Stops IMMEDIATELY on any stage failure and NEVER auto-advances.
Running L3 requires BOTH `--max-stage L3` AND `--authorize-l3-fault-injection`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import KernelSession, SerialKernelSession  # noqa: E402
from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from run_hil_l2 import run_l2  # noqa: E402
from run_hil_l3 import run_l3  # noqa: E402

STAGE_ORDER = ["L0", "L1", "L2", "L3"]


def run_staged_suite(
    session: KernelSession,
    evidence_dir: Path,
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
    target_idx = STAGE_ORDER.index(max_stage)
    results: dict[str, bool] = {}

    for idx in range(target_idx + 1):
        st = STAGE_ORDER[idx]
        if st == "L0":
            rep = run_l0(session, evidence_dir, port=port, mode=mode, hb_interval_s=hb_interval_s)
        elif st == "L1":
            rep = run_l1(session, evidence_dir, modules_dir=modules_dir, port=port, mode=mode)
        elif st == "L2":
            rep = run_l2(
                session,
                evidence_dir,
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
                modules_dir=modules_dir,
                port=port,
                mode=mode,
            )

        results[st] = rep.passed
        print(f"[SUITE:{st}] passed={rep.passed} checks={len(rep.checks)} error={rep.error!r}")
        if not rep.passed:
            print(f"[SUITE] Stage {st} FAILED. Stopping immediately without advancing.")
            break

    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.6-E Staged ESP32-S31 Kernel HIL Suite")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--max-stage", choices=STAGE_ORDER, default="L0")
    ap.add_argument("--authorize-l3-fault-injection", action="store_true")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--rpc-rounds", type=int, default=30)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        res = run_staged_suite(
            sess,
            args.evidence_dir,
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
