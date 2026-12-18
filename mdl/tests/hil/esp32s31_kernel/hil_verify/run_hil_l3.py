#!/usr/bin/env python3
"""K5.7-B Independent HIL L3 Acceptance Script (Synchronous CPU Fault Recovery).

STRICT DUAL PRECONDITION:
  1. Requires `hil_l2_report.json` with matching mode, run_id, device_mac, firmware
     app_elf_sha256, and passed == True. MOCK evidence strictly rejected in HIL mode.
  2. Requires EXPLICIT `--authorize-l3-fault-injection` flag.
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
    validate_kernel_json_schema,
)


def run_l3(
    session: KernelSession,
    evidence_dir: Path,
    authorized: bool,
    *,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
) -> StageReport:
    rep = StageReport(
        stage="L3",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )
    out_path = evidence_dir / "hil_l3_report.json"

    try:
        if not authorized:
            raise RuntimeError(
                "L3 AUTHORIZATION REQUIRED: synchronous CPU fault injection requires explicit "
                "--authorize-l3-fault-injection flag."
            )
        l2 = require_prior_stage(
            evidence_dir,
            "L2",
            expected_mode=mode,
            expected_run_id=run_id,
            expected_device_mac=device_mac,
            expected_elf_sha256=expected_elf_sha256,
        )
        rep.run_id = l2["run_id"]
        rep.device_mac = l2["device_mac"]
        expected_sha = expected_elf_sha256 or l2["firmware"]["app_elf_sha256"]
        rep.precondition_checked = f"L2 PASSED (mode={mode} run_id={rep.run_id}) + EXPLICIT L3 AUTH"

        js0 = session.query_json()
        rep.record("l3_initial_json_schema_valid", len(validate_kernel_json_schema(js0)) == 0, None)
        rep.firmware = {
            "build": js0["build"],
            "app_elf_sha256": js0["app_elf_sha256"],
        }
        rep.record(
            "l3_firmware_matches_l2",
            js0["app_elf_sha256"].lower() == expected_sha.lower(),
            {"actual": js0["app_elf_sha256"], "expected": expected_sha},
        )
        before_store = snapshot_persisted(js0)

        fault_cases = [
            ("k1_fault_null", "k1_fault_null", "k1_null", "null_deref_sync_fault"),
            ("k1_fault_illegal", "k1_fault_ill", "k1_ill", "illegal_inst_sync_fault"),
        ]
        for file_stem, mod_name, trigger_cmd, label in fault_cases:
            session.console_cmd("fault clear")
            js_pre = session.query_json()
            up_before = int(js_pre["uptime_ms"])

            img = find_built_mdl(REPO_ROOT, file_stem, modules_dir).read_bytes()
            ok_load, msg_load = session.mdlc_load(img, persist=False, timeout_s=8.0)
            rep.record(f"{label}_armed_load", ok_load, msg_load)

            cmd_out = session.console_cmd(trigger_cmd, timeout_s=8.0)

            js_post = session.query_json()
            up_after = int(js_post["uptime_ms"])
            board_reset = up_after < up_before
            fault = js_post["fault"]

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
                and isinstance(fault, dict)
                and fault.get("module") == mod_name,
                detail,
            )
            ok_u, msg_u = session.mdlc_unload(mod_name)
            rep.record(f"{label}_unload_faulted_slot", ok_u, msg_u)

        js_end = session.query_json()
        rep.record("l3_end_json_schema_valid", len(validate_kernel_json_schema(js_end)) == 0, None)
        rep.record(
            "baseline_clean_after_l3",
            len(js_end["slots"]) == 0 and js_end["rpc_pool"]["in_use"] == 0,
            {"slots": js_end["slots"], "rpc_pool": js_end["rpc_pool"]},
        )
        assert_persisted_unchanged(before_store, snapshot_persisted(js_end), rep, "mdl_store_unchanged_after_l3")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.7-B HIL L3 Synchronous Fault Recovery Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument(
        "--authorize-l3-fault-injection",
        action="store_true",
        help="Explicit authorization required before executing CPU fault injection.",
    )
    args = ap.parse_args(argv)

    # Pre-serial fail-closed gate: NEVER open COM7 without L3 auth AND valid L2 HIL evidence!
    try:
        if not args.authorize_l3_fault_injection:
            raise RuntimeError(
                "L3 AUTHORIZATION REQUIRED: synchronous CPU fault injection requires explicit "
                "--authorize-l3-fault-injection flag."
            )
        require_prior_stage(
            args.evidence_dir,
            "L2",
            expected_mode="HIL",
            expected_run_id=args.run_id,
            expected_device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
        )
    except Exception as exc:
        rep = StageReport(
            stage="L3",
            port=args.port,
            mode="HIL",
            run_id=args.run_id,
            device_mac=args.device_mac,
            git=git_head_info(REPO_ROOT),
        )
        rep.finalize(args.evidence_dir / "hil_l3_report.json", passed=False, error=str(exc))
        print(f"[L3] passed=False run_id={args.run_id} checks=0 error={str(exc)!r}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l3(
            sess,
            args.evidence_dir,
            authorized=args.authorize_l3_fault_injection,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            modules_dir=args.modules_dir,
            port=args.port,
        )
    finally:
        sess.close()

    print(f"[L3] passed={rep.passed} run_id={rep.run_id} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
