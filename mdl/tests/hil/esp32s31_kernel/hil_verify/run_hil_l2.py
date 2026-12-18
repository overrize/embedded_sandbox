#!/usr/bin/env python3
"""K5.7-B Independent HIL L2 Acceptance Script (Hardware IRQs, RPC Stress, Watchdog).

Strict Precondition:
  Requires `hil_l1_report.json` with matching mode, run_id, device_mac, firmware
  app_elf_sha256, and passed == True. MOCK evidence is strictly rejected in HIL mode.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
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
    validate_console_command_output,
    validate_kernel_json_schema,
)


def _parse_irq_hw_isr(irqs_text: str, source_tag: str) -> int:
    total = 0
    for line in irqs_text.splitlines():
        if re.search(rf"\b{re.escape(source_tag)}\b", line):
            m = re.search(r"hw_isr=(\d+)", line)
            if m:
                total += int(m.group(1))
    return total


def run_l2(
    session: KernelSession,
    evidence_dir: Path,
    *,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    rpc_rounds: int = 30,
    port: str = "COM7",
    mode: str = "HIL",
    irq_wait_s: float = 0.25,
) -> StageReport:
    rep = StageReport(
        stage="L2",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )
    out_path = evidence_dir / "hil_l2_report.json"

    try:
        l1 = require_prior_stage(
            evidence_dir,
            "L1",
            expected_mode=mode,
            expected_run_id=run_id,
            expected_device_mac=device_mac,
            expected_elf_sha256=expected_elf_sha256,
        )
        rep.run_id = l1["run_id"]
        rep.device_mac = l1["device_mac"]
        expected_sha = expected_elf_sha256 or l1["firmware"]["app_elf_sha256"]
        rep.precondition_checked = f"L1 PASSED (mode={mode} run_id={rep.run_id} mac={rep.device_mac})"

        js0 = session.query_json()
        rep.record("l2_initial_json_schema_valid", len(validate_kernel_json_schema(js0)) == 0, None)
        rep.firmware = {
            "build": js0["build"],
            "app_elf_sha256": js0["app_elf_sha256"],
        }
        rep.record(
            "l2_firmware_matches_l1",
            js0["app_elf_sha256"].lower() == expected_sha.lower(),
            {"actual": js0["app_elf_sha256"], "expected": expected_sha},
        )
        before_store = snapshot_persisted(js0)

        # 1. Hardware GPTimer + RMT TX-Done IRQ + RPC stress
        for mod in ("ws2812_drv", "gt1151_touch", "app_touch_led_demo"):
            ok, msg = session.mdlc_load(find_built_mdl(REPO_ROOT, mod, modules_dir).read_bytes(), persist=False)
            rep.record(f"load_{mod}", ok, msg)

        ok_calls = 0
        for _ in range(rpc_rounds):
            out = session.console_cmd("touch_led")
            ok_c, _ = validate_console_command_output("touch_led", out)
            if ok_c and "cmd_ret=0" in out:
                ok_calls += 1
        rep.record("rpc_stress_all_ok", ok_calls == rpc_rounds, {"ok": ok_calls, "rounds": rpc_rounds})

        time.sleep(irq_wait_s)
        irqs_out = session.console_cmd("irqs")
        rep.log_raw("irqs_under_load", irqs_out)
        ok_i, reason_i = validate_console_command_output("irqs", irqs_out)
        rep.record("irqs_output_semantic_ok", ok_i, reason_i)
        timer_hw = _parse_irq_hw_isr(irqs_out, "TIMER")
        rmt_hw = _parse_irq_hw_isr(irqs_out, "RMT_TX")
        gdma_hw = _parse_irq_hw_isr(irqs_out, "GDMA")
        rep.record(
            "hw_timer_irq_fired",
            timer_hw > 0,
            {"timer_hw_isr": timer_hw, "rmt_hw_isr": rmt_hw, "gdma_hw_isr": gdma_hw},
        )
        rep.record(
            "gdma_not_falsely_incremented_by_non_dma_rmt",
            gdma_hw == 0,
            {"rmt_hw_isr": rmt_hw, "gdma_hw_isr": gdma_hw},
        )

        # Unload driver stack & verify IRQ routes reclaimed to 0
        for mod in ("app_touch_led", "gt1151_touch", "ws2812_drv"):
            ok, msg = session.mdlc_unload(mod)
            rep.record(f"unload_{mod}", ok, msg)
        irqs_after = session.console_cmd("irqs")
        rep.log_raw("irqs_after_unload", irqs_after)
        ok_ia, _ = validate_console_command_output("irqs", irqs_after)
        rep.record("irqs_reclaimed_to_zero", ok_ia and ("0 active IRQ routes" in irqs_after), irqs_after.strip())

        # 2. Watchdog init timeout (`k1_hang_init`)
        hang_init = find_built_mdl(REPO_ROOT, "k1_hang_init", modules_dir).read_bytes()
        ok_hi, msg_hi = session.mdlc_load(hang_init, persist=False, timeout_s=8.0)
        rep.record(
            "watchdog_init_timeout_rolled_back",
            (not ok_hi) and ("timed out" in msg_hi.lower() or "timeout" in msg_hi.lower()),
            {"ok": ok_hi, "msg": msg_hi},
        )

        # 3. Watchdog command timeout (`k1_hang_cmd`)
        hang_cmd = find_built_mdl(REPO_ROOT, "k1_hang_cmd", modules_dir).read_bytes()
        ok_hc, msg_hc = session.mdlc_load(hang_cmd, persist=False)
        rep.record("load_k1_hang_cmd", ok_hc, msg_hc)
        out_hang = session.console_cmd("k1_hang", timeout_s=8.0)
        rep.log_raw("hang_cmd_out", out_hang)
        rep.record("watchdog_cmd_killed", "cmd_ret=-129" in out_hang, out_hang.strip())
        js_fault = session.query_json()
        rep.log_raw("json_after_hang_cmd", js_fault)
        fault_rec = js_fault["fault"]
        rep.record(
            "watchdog_fault_recorded",
            isinstance(fault_rec, dict) and fault_rec.get("reason") == "watchdog_timeout",
            fault_rec,
        )
        ok_u, msg_u = session.mdlc_unload("k1_hang_cmd")
        rep.record("unload_killed_k1_hang_cmd", ok_u, msg_u)
        session.console_cmd("fault clear")

        # 4. Final baseline & mdl_store unchanged
        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        rep.record("l2_end_json_schema_valid", len(validate_kernel_json_schema(js_end)) == 0, None)
        rep.record(
            "baseline_clean_after_l2",
            len(js_end["slots"]) == 0
            and len(js_end["services"]) == 0
            and js_end["rpc_pool"]["in_use"] == 0,
            {
                "slots": js_end["slots"],
                "services": js_end["services"],
                "rpc_pool": js_end["rpc_pool"],
            },
        )
        assert_persisted_unchanged(before_store, snapshot_persisted(js_end), rep, "mdl_store_unchanged_after_l2")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.7-B HIL L2 Hardware IRQ, RPC Stress & Watchdog Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--rpc-rounds", type=int, default=30)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    # Pre-serial fail-closed gate: NEVER open COM7 when L1 HIL evidence is missing or invalid!
    try:
        require_prior_stage(
            args.evidence_dir,
            "L1",
            expected_mode="HIL",
            expected_run_id=args.run_id,
            expected_device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
        )
    except Exception as exc:
        rep = StageReport(
            stage="L2",
            port=args.port,
            mode="HIL",
            run_id=args.run_id,
            device_mac=args.device_mac,
            git=git_head_info(REPO_ROOT),
        )
        rep.finalize(args.evidence_dir / "hil_l2_report.json", passed=False, error=str(exc))
        print(f"[L2] passed=False run_id={args.run_id} checks=0 error={str(exc)!r}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l2(
            sess,
            args.evidence_dir,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            modules_dir=args.modules_dir,
            rpc_rounds=args.rpc_rounds,
            port=args.port,
        )
    finally:
        sess.close()

    print(f"[L2] passed={rep.passed} run_id={rep.run_id} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
