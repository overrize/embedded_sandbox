#!/usr/bin/env python3
"""K5.6-E Independent HIL L3 Acceptance Script (Synchronous CPU Fault Recovery).

STRICT DUAL PRECONDITION:
  1. Requires `hil_l2_report.json` with `passed == true`.
  2. Requires EXPLICIT `--authorize-l3-fault-injection` flag (refuses to run otherwise!).

Executes `k1_fault_null` and `k1_fault_illegal` (RAM-only), recording for each fault:
  - board_reset_detected (via uptime_ms monotonicity check)
  - mcause, mepc, mtval, text_offset, module identity, fault reason
  - host UART recovery & zero-impact on `mdl_store`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import (  # noqa: E402
    KernelSession,
    SerialKernelSession,
    StageReport,
    assert_persisted_unchanged,
    find_built_mdl,
    git_head_info,
    require_prior_stage,
    snapshot_persisted,
)


def run_l3(
    session: KernelSession,
    evidence_dir: Path,
    authorized: bool,
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
) -> StageReport:
    rep = StageReport(stage="L3", port=port, mode=mode, git=git_head_info(REPO_ROOT))
    out_path = evidence_dir / "hil_l3_report.json"

    try:
        if not authorized:
            raise RuntimeError(
                "L3 AUTHORIZATION REQUIRED: synchronous CPU fault injection requires explicit "
                "--authorize-l3-fault-injection flag."
            )
        l2 = require_prior_stage(evidence_dir, "L2")
        rep.precondition_checked = f"L2 PASSED ({l2.get('finished_utc')}) + EXPLICIT L3 AUTH"

        js0 = session.query_json()
        before_store = snapshot_persisted(js0)
        rep.firmware = {
            "build": js0.get("build"),
            "app_elf_sha256": js0.get("app_elf_sha256"),
        }

        fault_cases = [
            ("k1_fault_null", "k1_fault_null", "k1_null", "null_deref_sync_fault"),
            ("k1_fault_illegal", "k1_fault_ill", "k1_ill", "illegal_inst_sync_fault"),
        ]
        for file_stem, mod_name, trigger_cmd, label in fault_cases:
            session.console_cmd("fault clear")
            js_pre = session.query_json()
            up_before = int(js_pre.get("uptime_ms", 0))

            img = find_built_mdl(REPO_ROOT, file_stem, modules_dir).read_bytes()
            ok_load, msg_load = session.mdlc_load(img, persist=False, timeout_s=8.0)
            rep.record(f"{label}_armed_load", ok_load, msg_load)

            cmd_out = session.console_cmd(trigger_cmd, timeout_s=8.0)

            js_post = session.query_json()
            up_after = int(js_post.get("uptime_ms", 0))
            board_reset = up_after < up_before
            fault = js_post.get("fault") or {}

            detail = {
                "file": file_stem,
                "module": mod_name,
                "trigger_cmd": trigger_cmd,
                "cmd_out": cmd_out.strip(),
                "uptime_before_ms": up_before,
                "uptime_after_ms": up_after,
                "board_reset_detected": board_reset,
                "fault_record": fault,
            }
            rep.log_raw(label, detail)
            rep.record(
                f"{label}_recovered_without_reset",
                ("cmd_ret=-128" in cmd_out)
                and (not board_reset)
                and bool(fault)
                and fault.get("module") == mod_name,
                detail,
            )
            ok_u, msg_u = session.mdlc_unload(mod_name)
            rep.record(f"{label}_unload_faulted_slot", ok_u, msg_u)

        js_end = session.query_json()
        rep.record(
            "baseline_clean_after_l3",
            len(js_end.get("slots", [])) == 0 and js_end.get("rpc_pool", {}).get("in_use", 0) == 0,
            {"slots": js_end.get("slots", []), "rpc_pool": js_end.get("rpc_pool")},
        )
        assert_persisted_unchanged(before_store, snapshot_persisted(js_end), rep, "mdl_store_unchanged_after_l3")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.6-E HIL L3 Synchronous Fault Recovery Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument(
        "--authorize-l3-fault-injection",
        action="store_true",
        help="Explicit authorization required before executing CPU fault injection.",
    )
    args = ap.parse_args(argv)

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l3(
            sess,
            args.evidence_dir,
            authorized=args.authorize_l3_fault_injection,
            modules_dir=args.modules_dir,
            port=args.port,
        )
    finally:
        sess.close()

    print(f"[L3] passed={rep.passed} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
