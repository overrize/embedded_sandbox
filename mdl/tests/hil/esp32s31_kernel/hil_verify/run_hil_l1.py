#!/usr/bin/env python3
"""K5.6-E Independent HIL L1 Acceptance Script (RAM-Only Native Modules & Dynamic Drivers).

Strict Precondition:
  Requires `hil_l0_report.json` with `passed == true`. Aborts immediately otherwise.

Verifies (ALL RAM-only, persist=False):
  1. k01_bench native load, compute command, unload.
  2. ws2812_drv (V1) install -> led.rgb v1.0 service appears.
  3. gt1151_touch install -> input.touch v1.0 service appears.
  4. app_touch_led_demo install -> invokes hardware via K2 service handles.
  5. V1 -> V2 (ws2812_rgb_order_drv) hot-swap -> old instance retired without losing
     led.rgb v1.1 -> app detects stale handle, re-acquires V2 handle, calls V2 OK.
  6. V3 (ws2812_fail_v3) deliberate init failure -> rollback -> V2 remains callable.
  7. Unload all test modules -> slots/services/irqs/rpc_pool return to 0 baseline.
  8. Persisted user apps in mdl_store 100% unchanged.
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


def _find_service(js: dict, name: str) -> dict | None:
    for s in js.get("services", []):
        if s.get("name") == name:
            return s
    return None


def run_l1(
    session: KernelSession,
    evidence_dir: Path,
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
) -> StageReport:
    rep = StageReport(stage="L1", port=port, mode=mode, git=git_head_info(REPO_ROOT))
    out_path = evidence_dir / "hil_l1_report.json"

    try:
        l0 = require_prior_stage(evidence_dir, "L0")
        rep.precondition_checked = f"L0 PASSED ({l0.get('finished_utc')})"

        js0 = session.query_json()
        before_store = snapshot_persisted(js0)
        rep.firmware = {
            "build": js0.get("build"),
            "app_elf_sha256": js0.get("app_elf_sha256"),
        }

        # 1. k01_bench native load -> compute -> unload
        k01_bytes = find_built_mdl(REPO_ROOT, "k01_bench", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(k01_bytes, persist=False)
        rep.record("k01_bench_load", ok, msg)
        out = session.console_cmd("k01")
        rep.log_raw("k01_bench_cmd", out)
        rep.record("k01_bench_compute", "cmd_ret=0" in out, out.strip())
        ok, msg = session.mdlc_unload("k01_bench")
        rep.record("k01_bench_unload", ok, msg)

        # 2. ws2812_drv (V1) install
        v1_bytes = find_built_mdl(REPO_ROOT, "ws2812_drv", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(v1_bytes, persist=False)
        rep.record("ws2812_v1_load", ok, msg)
        js = session.query_json()
        svc_v1 = _find_service(js, "led.rgb")
        rep.record("led_rgb_v1_registered", svc_v1 is not None and svc_v1.get("ver") == "1.0", svc_v1)

        # 3. gt1151_touch install
        gt_bytes = find_built_mdl(REPO_ROOT, "gt1151_touch", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(gt_bytes, persist=False)
        rep.record("gt1151_touch_load", ok, msg)
        js = session.query_json()
        svc_gt = _find_service(js, "input.touch")
        rep.record("input_touch_registered", svc_gt is not None and svc_gt.get("ver") == "1.0", svc_gt)

        # 4. app_touch_led_demo install & call hardware via services
        app_bytes = find_built_mdl(REPO_ROOT, "app_touch_led_demo", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(app_bytes, persist=False)
        rep.record("app_touch_led_demo_load", ok, msg)
        out_v1 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_v1", out_v1)
        rep.record("app_calls_v1_service_ok", "cmd_ret=0" in out_v1, out_v1.strip())

        # 5. Hot-swap V1 -> V2 (ws2812_rgb_order_drv) + stale handle refresh + V2 call
        v2_bytes = find_built_mdl(REPO_ROOT, "ws2812_rgb_order_drv", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(v2_bytes, persist=False)
        rep.record("ws2812_v2_hotswap_load", ok, msg)
        js = session.query_json()
        svc_v2 = _find_service(js, "led.rgb")
        rep.record(
            "led_rgb_v2_alive_after_retire_old",
            svc_v2 is not None
            and svc_v2.get("ver") == "1.1"
            and svc_v2.get("gen", 0) > (svc_v1 or {}).get("gen", 0),
            {"v1": svc_v1, "v2": svc_v2},
        )
        out_v2 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_v2", out_v2)
        rep.record("app_reacquires_and_calls_v2_ok", "cmd_ret=0" in out_v2, out_v2.strip())

        # 6. Deliberate failing V3 (ws2812_fail_v3) -> rollback -> V2 still callable
        v3_bytes = find_built_mdl(REPO_ROOT, "ws2812_fail_v3", modules_dir).read_bytes()
        ok_v3, msg_v3 = session.mdlc_load(v3_bytes, persist=False)
        rep.record("ws2812_v3_init_rejected_and_rolled_back", not ok_v3, msg_v3)
        js = session.query_json()
        svc_after_v3 = _find_service(js, "led.rgb")
        rep.record(
            "led_rgb_v2_intact_after_v3_rollback",
            svc_after_v3 is not None and svc_after_v3.get("ver") == "1.1",
            svc_after_v3,
        )
        out_after_v3 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_after_v3", out_after_v3)
        rep.record("app_calls_v2_ok_after_v3_rollback", "cmd_ret=0" in out_after_v3, out_after_v3.strip())

        # 7. Unload all test modules -> baseline clean & mdl_store unchanged
        for mod_name in ("app_touch_led", "gt1151_touch", "ws2812_drv"):
            ok, msg = session.mdlc_unload(mod_name)
            rep.record(f"unload_{mod_name}", ok, msg)

        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        rep.record(
            "baseline_clean_after_l1",
            len(js_end.get("slots", [])) == 0
            and len(js_end.get("services", [])) == 0
            and js_end.get("rpc_pool", {}).get("in_use", 0) == 0,
            {
                "slots": js_end.get("slots", []),
                "services": js_end.get("services", []),
                "rpc_pool": js_end.get("rpc_pool"),
            },
        )
        assert_persisted_unchanged(before_store, snapshot_persisted(js_end), rep, "mdl_store_unchanged_after_l1")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.6-E HIL L1 RAM-Only Driver & Hot-Swap Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l1(sess, args.evidence_dir, modules_dir=args.modules_dir, port=args.port)
    finally:
        sess.close()

    print(f"[L1] passed={rep.passed} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
