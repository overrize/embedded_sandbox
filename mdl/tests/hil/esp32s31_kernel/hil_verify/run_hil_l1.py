#!/usr/bin/env python3
"""K5.7-B Independent HIL L1 Acceptance Script (RAM-Only Modules, Drivers & Safe-Boot Persist Reject).

Strict Precondition:
  Requires `hil_l0_report.json` with matching mode, run_id, device_mac, firmware
  app_elf_sha256, and passed == True. MOCK evidence is strictly rejected in HIL mode.

Verifies (ALL RAM-only, persist=False, plus explicit persist-write rejection moved from L0):
  0. Safe-boot rejects CMD_LOAD_PERSIST cleanly without altering mdl_store.
  1. k01_bench native load, compute command (`k01`), unload.
  2. ws2812_drv (V1) install -> led.rgb v1.0 service appears.
  3. gt1151_touch install -> input.touch v1.0 service appears.
  4. app_touch_led install -> invokes hardware via K2 service handles (`touch_led`).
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
    validate_k01_command_output,
    validate_kernel_json_schema,
    validate_touch_led_command_output,
)

# Strict allowlist and reverse dependency order for L1 RAM-only named cleanup.
# NEVER pass empty name (unload-all) and NEVER invoke --forget.
L1_NAMED_UNLOAD_ORDER: tuple[str, ...] = (
    "app_touch_led",
    "gt1151_touch",
    "ws2812_drv",
    "k01_bench",
)


def _find_service(js: dict, name: str) -> dict | None:
    for s in js["services"]:
        if s["name"] == name:
            return s
    return None


def run_l1(
    session: KernelSession,
    evidence_dir: Path,
    *,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
) -> StageReport:
    rep = StageReport(
        stage="L1",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )
    out_path = evidence_dir / "hil_l1_report.json"
    loaded_test_modules: set[str] = set()
    before_store: dict | None = None

    def _named_cleanup_on_failure() -> tuple[dict, list[str]]:
        """Best-effort strictly NAMED RAM-only cleanup for any L1 test modules left loaded."""
        targets = [m for m in L1_NAMED_UNLOAD_ORDER if m in loaded_test_modules]
        cleanup_info: dict = {
            "attempted_named_unloads": [],
            "residual_slots": None,
            "persisted_unchanged": None,
        }
        cleanup_errs: list[str] = []
        for mod_name in targets:
            try:
                ok_u, msg_u = session.mdlc_unload(mod_name)
                cleanup_info["attempted_named_unloads"].append(
                    {"module": mod_name, "ok": ok_u, "msg": msg_u}
                )
                if ok_u:
                    loaded_test_modules.discard(mod_name)
                else:
                    cleanup_errs.append(f"cleanup unload '{mod_name}' failed: {msg_u!r}")
            except Exception as uexc:
                cleanup_info["attempted_named_unloads"].append(
                    {"module": mod_name, "ok": False, "msg": str(uexc)}
                )
                cleanup_errs.append(f"cleanup unload '{mod_name}' raised: {uexc}")

        if targets:
            try:
                js_clean = session.query_json()
                cleanup_info["residual_slots"] = js_clean.get("slots")
                cleanup_info["deferred_reclaim"] = js_clean.get("deferred_reclaim")
                if before_store is not None:
                    after_store = snapshot_persisted(js_clean)
                    cleanup_info["persisted_unchanged"] = (before_store == after_store)
                    if not cleanup_info["persisted_unchanged"]:
                        cleanup_errs.append("mdl_store changed during failure cleanup!")
                if js_clean.get("slots"):
                    cleanup_errs.append(f"residual slots remain after cleanup: {js_clean.get('slots')!r}")
            except Exception as qexc:
                cleanup_errs.append(f"post-cleanup json query failed: {qexc}")
        return cleanup_info, cleanup_errs

    try:
        l0 = require_prior_stage(
            evidence_dir,
            "L0",
            expected_mode=mode,
            expected_run_id=run_id,
            expected_device_mac=device_mac,
            expected_elf_sha256=expected_elf_sha256,
        )
        rep.run_id = l0["run_id"]
        rep.device_mac = l0["device_mac"]
        expected_sha = expected_elf_sha256 or l0["firmware"]["app_elf_sha256"]
        rep.precondition_checked = f"L0 PASSED (mode={mode} run_id={rep.run_id} mac={rep.device_mac})"

        js0 = session.query_json()
        schema_errs = validate_kernel_json_schema(js0)
        rep.record("l1_initial_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})
        rep.firmware = {
            "build": js0["build"],
            "app_elf_sha256": js0["app_elf_sha256"],
        }
        rep.record(
            "l1_firmware_matches_l0",
            js0["app_elf_sha256"].lower() == expected_sha.lower(),
            {"actual": js0["app_elf_sha256"], "expected": expected_sha},
        )
        before_store = snapshot_persisted(js0)

        # 0. Safe-boot persist-write rejection test (moved out of pure-query L0 into L1!)
        k01_bytes = find_built_mdl(REPO_ROOT, "k01_bench", modules_dir).read_bytes()
        ok_p, msg_p = session.mdlc_load(k01_bytes, persist=True)
        if ok_p:
            loaded_test_modules.add("k01_bench")
        rep.record(
            "safe_boot_rejects_persist_load",
            (not ok_p) and ("read-only" in msg_p.lower() or "safe-boot" in msg_p.lower()),
            {"ok": ok_p, "msg": msg_p},
        )

        # 1. k01_bench native load -> compute (strict positive p50 == cmd_ret, fail=0, trials=100) -> unload
        ok, msg = session.mdlc_load(k01_bytes, persist=False)
        if ok:
            loaded_test_modules.add("k01_bench")
        rep.record("k01_bench_load", ok, msg)
        out = session.console_cmd("k01")
        rep.log_raw("k01_bench_cmd", out)
        ok_c, reason_c, k01_parsed = validate_k01_command_output(out, expected_trials=100)
        rep.record(
            "k01_bench_compute",
            ok_c,
            {"reason": reason_c, "parsed": k01_parsed, "raw": out.strip()},
        )
        ok, msg = session.mdlc_unload("k01_bench")
        if ok:
            loaded_test_modules.discard("k01_bench")
        rep.record("k01_bench_unload", ok, msg)

        # 2. ws2812_drv (V1) install
        v1_bytes = find_built_mdl(REPO_ROOT, "ws2812_drv", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(v1_bytes, persist=False)
        if ok:
            loaded_test_modules.add("ws2812_drv")
        rep.record("ws2812_v1_load", ok, msg)
        js = session.query_json()
        rep.record("json_after_v1_schema_valid", len(validate_kernel_json_schema(js)) == 0, None)
        svc_v1 = _find_service(js, "led.rgb")
        rep.record("led_rgb_v1_registered", svc_v1 is not None and svc_v1["ver"] == "1.0", svc_v1)

        # 3. gt1151_touch install
        gt_bytes = find_built_mdl(REPO_ROOT, "gt1151_touch", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(gt_bytes, persist=False)
        if ok:
            loaded_test_modules.add("gt1151_touch")
        rep.record("gt1151_touch_load", ok, msg)
        js = session.query_json()
        svc_gt = _find_service(js, "input.touch")
        rep.record("input_touch_registered", svc_gt is not None and svc_gt["ver"] == "1.0", svc_gt)

        # 4. app_touch_led install & call hardware via services
        app_bytes = find_built_mdl(REPO_ROOT, "app_touch_led_demo", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(app_bytes, persist=False)
        if ok:
            loaded_test_modules.add("app_touch_led")
        rep.record("app_touch_led_load", ok, msg)
        out_v1 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_v1", out_v1)
        ok_c, reason_c, tl_v1 = validate_touch_led_command_output(out_v1)
        rep.record("app_calls_v1_service_ok", ok_c, {"reason": reason_c, "parsed": tl_v1, "raw": out_v1.strip()})

        # 5. Hot-swap V1 -> V2 (ws2812_rgb_order_drv) + stale handle refresh + V2 call
        v2_bytes = find_built_mdl(REPO_ROOT, "ws2812_rgb_order_drv", modules_dir).read_bytes()
        ok, msg = session.mdlc_load(v2_bytes, persist=False)
        if ok:
            loaded_test_modules.add("ws2812_drv")
        rep.record("ws2812_v2_hotswap_load", ok, msg)
        js = session.query_json()
        svc_v2 = _find_service(js, "led.rgb")
        rep.record(
            "led_rgb_v2_alive_after_retire_old",
            svc_v2 is not None and svc_v2["ver"] == "1.1" and svc_v2["gen"] > svc_v1["gen"],
            {"v1": svc_v1, "v2": svc_v2},
        )
        out_v2 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_v2", out_v2)
        ok_c, reason_c, tl_v2 = validate_touch_led_command_output(out_v2)
        rep.record("app_reacquires_and_calls_v2_ok", ok_c, {"reason": reason_c, "parsed": tl_v2, "raw": out_v2.strip()})

        # 6. Deliberate failing V3 (ws2812_fail_v3) -> rollback -> V2 still callable
        v3_bytes = find_built_mdl(REPO_ROOT, "ws2812_fail_v3", modules_dir).read_bytes()
        ok_v3, msg_v3 = session.mdlc_load(v3_bytes, persist=False)
        rep.record(
            "ws2812_v3_init_rejected_and_rolled_back",
            (not ok_v3) and ("-42" in msg_v3) and ("rolled back" in msg_v3.lower()),
            {"ok": ok_v3, "msg": msg_v3},
        )
        js = session.query_json()
        svc_after_v3 = _find_service(js, "led.rgb")
        rep.record(
            "led_rgb_v2_intact_after_v3_rollback",
            svc_after_v3 is not None and svc_after_v3["ver"] == "1.1",
            svc_after_v3,
        )
        out_after_v3 = session.console_cmd("touch_led")
        rep.log_raw("touch_led_after_v3", out_after_v3)
        ok_c, reason_c, tl_v3 = validate_touch_led_command_output(out_after_v3)
        rep.record(
            "app_calls_v2_ok_after_v3_rollback",
            ok_c,
            {"reason": reason_c, "parsed": tl_v3, "raw": out_after_v3.strip()},
        )

        # 7. Unload all test modules -> baseline clean & mdl_store unchanged
        for mod_name in ("app_touch_led", "gt1151_touch", "ws2812_drv"):
            ok, msg = session.mdlc_unload(mod_name)
            if ok:
                loaded_test_modules.discard(mod_name)
            rep.record(f"unload_{mod_name}", ok, msg)

        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        rep.record("l1_end_json_schema_valid", len(validate_kernel_json_schema(js_end)) == 0, None)
        dr_end = js_end["deferred_reclaim"]
        rep.record(
            "baseline_clean_after_l1",
            len(js_end["slots"]) == 0
            and len(js_end["services"]) == 0
            and js_end["rpc_pool"]["in_use"] == 0
            and dr_end["pending"] == 0
            and dr_end["in_slot_retiring"] == 0,
            {
                "slots": js_end["slots"],
                "services": js_end["services"],
                "rpc_pool": js_end["rpc_pool"],
                "deferred_reclaim": dr_end,
            },
        )
        assert_persisted_unchanged(before_store, snapshot_persisted(js_end), rep, "mdl_store_unchanged_after_l1")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        err_msg = str(exc)
        if loaded_test_modules:
            cleanup_info, cleanup_errs = _named_cleanup_on_failure()
            rep.log_raw("cleanup_on_failure", cleanup_info)
            if cleanup_errs:
                err_msg = f"{err_msg} | cleanup_errors={cleanup_errs}"
        rep.finalize(out_path, passed=False, error=err_msg)
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.7-B HIL L1 RAM-Only Driver & Hot-Swap Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    # Pre-serial fail-closed gate: NEVER open COM7 when L0 HIL evidence is missing or invalid!
    try:
        require_prior_stage(
            args.evidence_dir,
            "L0",
            expected_mode="HIL",
            expected_run_id=args.run_id,
            expected_device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
        )
    except Exception as exc:
        rep = StageReport(
            stage="L1",
            port=args.port,
            mode="HIL",
            run_id=args.run_id,
            device_mac=args.device_mac,
            git=git_head_info(REPO_ROOT),
        )
        rep.finalize(args.evidence_dir / "hil_l1_report.json", passed=False, error=str(exc))
        print(f"[L1] passed=False run_id={args.run_id} checks=0 error={str(exc)!r}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l1(
            sess,
            args.evidence_dir,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            modules_dir=args.modules_dir,
            port=args.port,
        )
    finally:
        sess.close()

    print(f"[L1] passed={rep.passed} run_id={rep.run_id} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
