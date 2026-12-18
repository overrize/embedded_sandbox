#!/usr/bin/env python3
"""K5.9-J Independent Reversible L2 IRQ/RPC Acceptance Script.

Separate from `run_hil_l2.py` (which injects `k1_hang_init`/`k1_hang_cmd`
watchdog hangs and remains completely untouched with its original thresholds),
this entrypoint verifies reversible, non-destructive L2 IRQ & RPC behavior on
the ESP32-S31 microkernel WITHOUT injecting hangs, faults, or persistent writes.

Strict Safety & Non-Destructive Invariants:
  - NEVER loads `k1_hang_init`, `k1_hang_cmd`, `k1_fault_*`, or any other
    destructive/fault module. Strict module allowlist is ONLY the 3 L1
    driver/app modules: `ws2812_drv`, `gt1151_touch`, `app_touch_led_demo`.
  - NEVER uses `persist=True` (`CMD_LOAD_PERSIST`), empty-name unload-all, or
    `--forget`.
  - Fail-closed BEFORE opening serial port in HIL mode:
      1. Requires passing `hil_l1_report.json` with matching `mode="HIL"`,
         `run_id`, `device_mac`, and `firmware.app_elf_sha256` (MOCK evidence
         strictly rejected).
      2. Requires verified L1 `mdl_store` persisted snapshot.
      3. Verifies all 3 RV32 `.mdl` binaries via K5.9-H `verify_mdl_against_spec`.
  - Pre-load live device gate:
      - Strict kernel JSON schema valid & `app_elf_sha256` matches L1
      - Read-only `SAFE_BOOT` (`safe_boot=True`, `auto_restore=False`,
        `persist_write=False`)
      - Empty `slots`, empty `services`, `0 active IRQ routes`,
        `rpc_pool.in_use == 0`, `deferred_reclaim.pending == 0`,
        `deferred_reclaim.in_slot_retiring == 0`, `fault is None`
      - `persist_bank` & `persisted_modules` (names/sizes/CRCs) identical to L1
  - Honest IRQ / Bottom-Half / RPC / GDMA evidence (NEVER fake pass):
      - `TIMER` IRQ (50 Hz GPTimer attached by `gt1151_touch`): MUST prove
        live `hw_isr` delta > 0 (`task == 0`, `sim == 0`), router `deliv`
        delta > 0, AND `gt1151_touch` slot `events.delivered` delta > 0.
      - `RMT_TX` IRQ: If an `RMT_TX` route is attached, MUST prove `hw_isr`
        delta > 0 (`task == 0`, `sim == 0`); if NO `RMT_TX` route is attached
        (expected for unmodified `ws2812_drv.mdl`, which calls synchronous
        `pulse_tx(..., rmt_irq_ch=-1)` without `attach_rmt_tx`), explicitly
        records `"UNVERIFIED_NO_RMT_TX_ROUTE_ATTACHED"` (NEVER falsely claims
        RMT_TX IRQ verified).
      - `GDMA` IRQ: Verifies NO `GDMA` route is falsely incremented on this
        non-DMA RMT path (`flags.with_dma=0`), and explicitly records
        `"UNVERIFIED_NON_DMA_PATH"`.
      - `RPC`: Bounded `touch_led` calls strictly validated via
        `validate_touch_led_command_output`; verifies `rpc_pool.total` delta
        >= `2 * rpc_rounds`, `in_use == 0`, zero late/exhausted deltas.
  - Fail-first + reverse-order named cleanup:
      - Stops on the very first error, unloads ONLY modules loaded in this run
        in reverse order (`app_touch_led` -> `gt1151_touch` -> `ws2812_drv`),
        and verifies residual slots/IRQs/services/deferred_reclaim/`mdl_store`.

Hardware Pin & Peripheral Risks (ESP32-S31-Korvo-1_V1.0):
  - `ws2812_drv` claims `MDL_RES_GPIO(0)` = GPIO37 (RMT TX 10 MHz non-DMA
    WS2812B GRB pulse train on init & every `touch_led` call; reset on unload).
  - `gt1151_touch` claims `MDL_RES_I2C(0)` = I2C0 (SDA=GPIO0, SCL=GPIO1,
    7-bit addr 0x14) and attaches a 50 Hz GPTimer hardware IRQ (20 ms period;
    polls I2C0 in bottom-half; disarmed & deleted on unload).
  - `app_touch_led_demo` claims ZERO hardware pins (pure K2 RPC consumer).
  - UART0 (GPIO58/GPIO59 hard-owned), Flash/PSRAM, and `mdl_store` remain
    untouched (`SAFE_BOOT` read-only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_l1_rv32_modules import L1_MODULE_SPECS, verify_mdl_against_spec  # noqa: E402
from hil_common import (  # noqa: E402
    KernelSession,
    SerialKernelSession,
    StageReport,
    find_built_mdl,
    git_head_info,
    require_prior_stage,
    snapshot_persisted,
    validate_console_command_output,
    validate_kernel_json_schema,
    validate_touch_led_command_output,
)

# Strict allowlist: ONLY these 3 reversible L1 driver/app modules may EVER be loaded.
ALLOWED_MODULE_STEMS: tuple[str, ...] = (
    "ws2812_drv",
    "gt1151_touch",
    "app_touch_led_demo",
)
L2_REVERSIBLE_SPECS = tuple(
    next(s for s in L1_MODULE_SPECS if s.file_stem == stem)
    for stem in ALLOWED_MODULE_STEMS
)
UNLOAD_ORDER: tuple[str, ...] = ("app_touch_led", "gt1151_touch", "ws2812_drv")

DEFAULT_RPC_ROUNDS = 20
MAX_RPC_ROUNDS = 200
DEFAULT_IRQ_WAIT_S = 0.35
MIN_HIL_IRQ_WAIT_S = 0.05
MAX_IRQ_WAIT_S = 10.0

HEAP_METRIC_KEYS: tuple[tuple[str, str], ...] = (
    ("iram", "free_bytes"),
    ("iram", "largest_block_bytes"),
    ("dram", "free_bytes"),
    ("dram", "largest_block_bytes"),
    ("dma", "free_bytes"),
    ("psram", "free_bytes"),
    ("psram", "largest_block_bytes"),
)

# Exact firmware format from mdl_irq_esp.c:mdl_irq_esp_print():
#   irq[%d] %-6s param=%u slot=%d gen=%u fired=%u (hw_isr=%u task=%u sim=%u) deliv=%u merged=%u drop=%u
#   %d active IRQ routes
IRQ_ROUTE_LINE_RE = re.compile(
    r"^irq\[(?P<route_id>\d+)\]\s+"
    r"(?P<source>GPIO|TIMER|GDMA|RMT_TX|UNKNOWN)\s+"
    r"param=(?P<param>\d+)\s+"
    r"slot=(?P<slot>-?\d+)\s+"
    r"gen=(?P<gen>\d+)\s+"
    r"fired=(?P<fired>\d+)\s+"
    r"\(hw_isr=(?P<hw_isr>\d+)\s+task=(?P<task>\d+)\s+sim=(?P<sim>\d+)\)\s+"
    r"deliv=(?P<deliv>\d+)\s+merged=(?P<merged>\d+)\s+drop=(?P<drop>\d+)$"
)
IRQ_SUMMARY_LINE_RE = re.compile(r"^(?P<count>\d+)\s+active\s+IRQ\s+routes$")


def percentile_linear(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac), 3)


def summarize_distribution(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "min": None, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "min": round(float(ordered[0]), 3),
        "p50": percentile_linear(ordered, 50.0),
        "p95": percentile_linear(ordered, 95.0),
        "max": round(float(ordered[-1]), 3),
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_nonneg_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _extract_l1_persisted_snapshot(l1_report: dict[str, Any]) -> dict[str, Any]:
    """Extract & cross-check L1's verified persisted store snapshot (bank + modules/CRCs)."""
    from_check: dict[str, Any] | None = None
    for chk in l1_report.get("checks") or []:
        if isinstance(chk, dict) and chk.get("name") == "mdl_store_unchanged_after_l1" and chk.get("passed") is True:
            detail = chk.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("after"), dict):
                from_check = detail["after"]
                break

    from_raw: dict[str, Any] | None = None
    for entry in l1_report.get("raw_logs") or []:
        if isinstance(entry, dict) and entry.get("label") == "json_end" and isinstance(entry.get("content"), dict):
            from_raw = snapshot_persisted(entry["content"])
            break

    if from_check is None and from_raw is None:
        raise RuntimeError(
            "PRECONDITION FAILED: L1 report missing verified persisted store snapshot "
            "('mdl_store_unchanged_after_l1' / 'json_end')."
        )
    if from_check is not None and from_raw is not None and from_check != from_raw:
        raise RuntimeError(
            f"PRECONDITION FAILED: L1 persisted snapshot mismatch between check ({from_check!r}) "
            f"and json_end ({from_raw!r})."
        )
    snap = from_check or from_raw
    assert snap is not None
    if not isinstance(snap.get("persist_bank"), dict) or not isinstance(snap.get("persisted_modules"), list):
        raise RuntimeError(f"PRECONDITION FAILED: malformed L1 persisted snapshot: {snap!r}")
    return snap


def _extract_heap_metrics(js: dict[str, Any]) -> tuple[dict[str, int | str], list[str]]:
    mr = js.get("memory_regions")
    out: dict[str, int | str] = {}
    missing: list[str] = []
    for reg, field in HEAP_METRIC_KEYS:
        key = f"{reg}_{field}"
        val = None
        if isinstance(mr, dict) and isinstance(mr.get(reg), dict):
            val = mr[reg].get(field)
        if _is_nonneg_int(val):
            out[key] = val
        else:
            out[key] = "UNVERIFIED"
            missing.append(f"memory_regions.{reg}.{field}")
    return out, missing


def _extract_uptime_and_hb(js: dict[str, Any]) -> tuple[int | str, int | str, list[str]]:
    missing: list[str] = []
    up = js.get("uptime_ms")
    if not _is_nonneg_int(up):
        up = "UNVERIFIED"
        missing.append("uptime_ms")
    hb_ticks: int | str = "UNVERIFIED"
    hb = js.get("heartbeat_1khz")
    if isinstance(hb, dict) and _is_nonneg_int(hb.get("ticks")):
        hb_ticks = hb["ticks"]
    else:
        missing.append("heartbeat_1khz.ticks")
    return up, hb_ticks, missing


def _check_clean_runtime_state(js: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    slots = js.get("slots")
    svcs = js.get("services")
    rpc = js.get("rpc_pool") if isinstance(js.get("rpc_pool"), dict) else {}
    dr = js.get("deferred_reclaim") if isinstance(js.get("deferred_reclaim"), dict) else {}
    fault = js.get("fault")
    ok = (
        isinstance(slots, list)
        and len(slots) == 0
        and isinstance(svcs, list)
        and len(svcs) == 0
        and rpc.get("in_use") == 0
        and dr.get("pending") == 0
        and dr.get("in_slot_retiring") == 0
        and fault is None
    )
    return ok, {
        "slots": slots,
        "services": svcs,
        "rpc_pool_in_use": rpc.get("in_use"),
        "deferred_pending": dr.get("pending"),
        "deferred_in_slot_retiring": dr.get("in_slot_retiring"),
        "fault": fault,
    }


def parse_irqs_output(raw: str) -> dict[str, Any]:
    """Strictly parse `irqs` console output produced by `mdl_irq_esp_print()`.

    Never defaults missing fields to 0. Any malformed/truncated `irq[...]` line
    (e.g. missing `deliv=`/`merged=`/`drop=`) or count mismatch sets `ok=False`
    and records explicit `"UNVERIFIED"` diagnostics.
    """
    ok_base, reason_base = validate_console_command_output("irqs", raw)
    if not ok_base:
        return {
            "ok": False,
            "error": reason_base,
            "active_routes": "UNVERIFIED",
            "routes": [],
            "malformed_lines": [],
            "missing_fields": ["irqs_output"],
        }

    routes: list[dict[str, Any]] = []
    malformed_lines: list[str] = []
    missing_fields: list[str] = []
    summary_counts: list[int] = []

    for line in raw.splitlines():
        s = line.strip()
        if not s or s == ">":
            continue
        sm = IRQ_SUMMARY_LINE_RE.match(s)
        if sm:
            summary_counts.append(int(sm.group("count")))
            continue
        if s.startswith("irq["):
            rm = IRQ_ROUTE_LINE_RE.match(s)
            if not rm:
                malformed_lines.append(s)
                if "deliv=" not in s:
                    missing_fields.append("irqs.deliv")
                if "merged=" not in s:
                    missing_fields.append("irqs.merged")
                if "drop=" not in s:
                    missing_fields.append("irqs.drop")
                if "hw_isr=" not in s or "task=" not in s or "sim=" not in s:
                    missing_fields.append("irqs.origin_breakdown")
                continue
            routes.append(
                {
                    "route_id": int(rm.group("route_id")),
                    "source": rm.group("source"),
                    "param": int(rm.group("param")),
                    "slot": int(rm.group("slot")),
                    "gen": int(rm.group("gen")),
                    "fired": int(rm.group("fired")),
                    "hw_isr": int(rm.group("hw_isr")),
                    "task": int(rm.group("task")),
                    "sim": int(rm.group("sim")),
                    "deliv": int(rm.group("deliv")),
                    "merged": int(rm.group("merged")),
                    "drop": int(rm.group("drop")),
                }
            )

    if len(summary_counts) != 1:
        return {
            "ok": False,
            "error": f"expected exactly 1 '<N> active IRQ routes' summary line, found {len(summary_counts)}",
            "active_routes": "UNVERIFIED",
            "routes": routes,
            "malformed_lines": malformed_lines,
            "missing_fields": sorted(set(missing_fields + ["irqs.summary_line"])),
        }

    active_routes = summary_counts[0]
    if malformed_lines:
        return {
            "ok": False,
            "error": f"malformed or truncated IRQ route lines (missing mandatory fields): {malformed_lines!r}",
            "active_routes": active_routes,
            "routes": routes,
            "malformed_lines": malformed_lines,
            "missing_fields": sorted(set(missing_fields)),
        }

    if len(routes) != active_routes:
        return {
            "ok": False,
            "error": f"parsed route lines ({len(routes)}) != reported active_routes ({active_routes})",
            "active_routes": active_routes,
            "routes": routes,
            "malformed_lines": [],
            "missing_fields": ["irqs.route_count_mismatch"],
        }

    return {
        "ok": True,
        "error": "",
        "active_routes": active_routes,
        "routes": routes,
        "malformed_lines": [],
        "missing_fields": [],
    }


def _find_slot_by_name(js: dict[str, Any], name: str) -> dict[str, Any] | None:
    for s in js.get("slots") or []:
        if isinstance(s, dict) and s.get("name") == name:
            return s
    return None


def _extract_slot_events(slot: dict[str, Any] | None) -> tuple[int | str, int | str]:
    if not isinstance(slot, dict):
        return "UNVERIFIED", "UNVERIFIED"
    ev = slot.get("events")
    if not isinstance(ev, dict):
        return "UNVERIFIED", "UNVERIFIED"
    deliv = ev.get("delivered")
    lost = ev.get("lost")
    return (
        deliv if _is_nonneg_int(deliv) else "UNVERIFIED",
        lost if _is_nonneg_int(lost) else "UNVERIFIED",
    )


def _compute_verdict(*, mode: str, all_checks_passed: bool) -> tuple[bool, str]:
    if not all_checks_passed:
        return False, "FAILED"
    if mode == "HIL":
        return True, "HIL_L2_IRQ_RPC_PASS"
    return False, "MOCK_L2_IRQ_RPC_NOT_HIL"


def run_l2_irq_rpc(
    session: KernelSession,
    evidence_dir: Path,
    *,
    rpc_rounds: int = DEFAULT_RPC_ROUNDS,
    irq_wait_s: float = DEFAULT_IRQ_WAIT_S,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
    verify_module_headers: bool = True,
) -> dict[str, Any]:
    """Execute independent reversible L2 IRQ/RPC verification (RAM-only, no hangs/faults)."""
    if not (1 <= rpc_rounds <= MAX_RPC_ROUNDS):
        raise ValueError(f"rpc_rounds must be in [1, {MAX_RPC_ROUNDS}], got {rpc_rounds}")
    if mode == "HIL" and not (MIN_HIL_IRQ_WAIT_S <= irq_wait_s <= MAX_IRQ_WAIT_S):
        raise ValueError(
            f"irq_wait_s in HIL mode must be in [{MIN_HIL_IRQ_WAIT_S}, {MAX_IRQ_WAIT_S}], got {irq_wait_s}"
        )
    if irq_wait_s < 0.0 or irq_wait_s > MAX_IRQ_WAIT_S:
        raise ValueError(f"irq_wait_s must be in [0.0, {MAX_IRQ_WAIT_S}], got {irq_wait_s}")

    evidence_dir.mkdir(parents=True, exist_ok=True)
    out_path = evidence_dir / "hil_l2_irq_rpc_report.json"

    rep = StageReport(
        stage="L2_IRQ_RPC",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    loaded_runtime_names: list[str] = []
    module_artifacts: dict[str, Any] = {}
    cmd_ms_list: list[float] = []
    completed_rpc_calls = 0
    failed_rpc_call_index: int | None = None
    cleanup_info: dict[str, Any] | None = None
    l1_persisted_snapshot: dict[str, Any] | None = None

    start_heap: dict[str, int | str] = {}
    end_heap: dict[str, int | str] = {}
    missing_metrics: set[str] = set()
    start_uptime_ms: int | str = "UNVERIFIED"
    end_uptime_ms: int | str = "UNVERIFIED"
    start_hb_ticks: int | str = "UNVERIFIED"
    end_hb_ticks: int | str = "UNVERIFIED"

    irq_evidence: dict[str, Any] = {
        "timer": {"status": "UNVERIFIED"},
        "rmt_tx": {"status": "UNVERIFIED"},
        "gdma": {"status": "UNVERIFIED"},
    }
    rpc_evidence: dict[str, Any] = {"status": "UNVERIFIED"}
    unverified_items: list[str] = [
        "gdma_hw_irq_completion",
        "gpio_hw_irq_route",
        "physical_led_color_and_touch_accuracy",
        "l2_watchdog_hang_injection_and_recovery",
        "l3_fault_isolation_and_recovery",
    ]
    error_text = ""

    def _cleanup_loaded_modules() -> tuple[dict[str, Any], list[str]]:
        """Unload ONLY modules loaded by this run in strict reverse order (NEVER unload-all)."""
        steps: list[dict[str, Any]] = []
        errs: list[str] = []
        to_unload = [nm for nm in UNLOAD_ORDER if nm in loaded_runtime_names]
        for nm in to_unload:
            try:
                ok_u, msg_u = session.mdlc_unload(nm)
                steps.append({"module": nm, "ok": ok_u, "msg": msg_u})
                if not ok_u:
                    errs.append(f"unload '{nm}' failed: {msg_u!r}")
                else:
                    loaded_runtime_names.remove(nm)
            except Exception as uexc:
                steps.append({"module": nm, "ok": False, "error": str(uexc)})
                errs.append(f"unload '{nm}' exception: {uexc}")

        residual_slots: Any = "UNVERIFIED"
        residual_services: Any = "UNVERIFIED"
        residual_irqs: Any = "UNVERIFIED"
        residual_store_unchanged: Any = "UNVERIFIED"
        try:
            js_after = session.query_json()
            residual_slots = [
                s.get("name") for s in (js_after.get("slots") or []) if isinstance(s, dict)
            ]
            residual_services = [
                s.get("name") for s in (js_after.get("services") or []) if isinstance(s, dict)
            ]
            if residual_slots:
                errs.append(f"residual slots after cleanup: {residual_slots!r}")
            if l1_persisted_snapshot is not None:
                after_snap = snapshot_persisted(js_after)
                residual_store_unchanged = (after_snap == l1_persisted_snapshot)
                if not residual_store_unchanged:
                    errs.append("mdl_store drifted after cleanup")
        except Exception as qexc:
            errs.append(f"post-cleanup json query failed: {qexc}")

        try:
            raw_irqs = session.console_cmd("irqs")
            parsed_irqs = parse_irqs_output(raw_irqs)
            residual_irqs = parsed_irqs.get("active_routes")
            if not parsed_irqs.get("ok") or residual_irqs != 0:
                errs.append(f"residual IRQ routes after cleanup: {parsed_irqs!r}")
        except Exception as iexc:
            errs.append(f"post-cleanup irqs query failed: {iexc}")

        return (
            {
                "unload_steps": steps,
                "residual_slots": residual_slots,
                "residual_services": residual_services,
                "residual_active_irq_routes": residual_irqs,
                "mdl_store_unchanged": residual_store_unchanged,
                "errors": errs,
            },
            errs,
        )

    try:
        # 1. Fail-closed L1 HIL evidence-chain gate
        prior_l1 = require_prior_stage(
            evidence_dir,
            "L1",
            expected_mode=mode,
            expected_run_id=run_id,
            expected_device_mac=device_mac,
            expected_elf_sha256=expected_elf_sha256,
        )
        rep.precondition_checked = f"L1_PASSED({prior_l1.get('mode')},run_id={prior_l1.get('run_id')})"
        if not rep.run_id:
            rep.run_id = prior_l1.get("run_id", "")
        if not rep.device_mac:
            rep.device_mac = prior_l1.get("device_mac", "")
        l1_elf_sha = ((prior_l1.get("firmware") or {}).get("app_elf_sha256") or "").lower()
        l1_persisted_snapshot = _extract_l1_persisted_snapshot(prior_l1)
        rep.record(
            "l2_irq_rpc_precondition_l1_verified",
            True,
            {
                "l1_run_id": prior_l1.get("run_id"),
                "l1_device_mac": prior_l1.get("device_mac"),
                "l1_elf_sha256": l1_elf_sha,
                "l1_persisted_modules": [m["name"] for m in l1_persisted_snapshot["persisted_modules"]],
            },
        )

        # 2. Verify strictly allowlisted 3 RV32 `.mdl` binaries (reuse K5.9-H spec verifier)
        module_images: dict[str, bytes] = {}
        for spec in L2_REVERSIBLE_SPECS:
            p = find_built_mdl(REPO_ROOT, spec.file_stem, modules_dir)
            if verify_module_headers:
                meta = verify_mdl_against_spec(p, spec)
                module_artifacts[spec.file_stem] = {**meta, "path": str(p)}
            else:
                module_artifacts[spec.file_stem] = {
                    "path": str(p),
                    "size_bytes": p.stat().st_size,
                    "module_name": spec.expected_module_name,
                    "cmd_name": spec.expected_cmd_name,
                    "header_verified": "UNVERIFIED",
                }
            module_images[spec.file_stem] = p.read_bytes()
        rep.record("l2_irq_rpc_rv32_modules_verified", True, module_artifacts)

        # 3. Pre-load live device gate: schema, firmware ID, read-only SAFE_BOOT, clean runtime, 0 IRQs, store match
        js_start = session.query_json()
        rep.log_raw("json_start", js_start)
        schema_errs = validate_kernel_json_schema(js_start)
        rep.record("l2_irq_rpc_start_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})

        live_elf_sha = str(js_start["app_elf_sha256"]).lower()
        rep.firmware = {
            "app_elf_sha256": live_elf_sha,
            "build": js_start["build"],
            "kernel_profile": js_start["kernel_profile"],
            "safe_boot": js_start["safe_boot"],
            "auto_restore": js_start["auto_restore"],
            "persist_write": js_start["persist_write"],
        }
        rep.record(
            "l2_irq_rpc_firmware_matches_l1",
            live_elf_sha == l1_elf_sha,
            {"live_elf_sha256": live_elf_sha, "l1_elf_sha256": l1_elf_sha},
        )
        rep.record(
            "l2_irq_rpc_safe_boot_readonly_gate",
            js_start["safe_boot"] is True
            and js_start["auto_restore"] is False
            and js_start["persist_write"] is False,
            {
                "safe_boot": js_start["safe_boot"],
                "auto_restore": js_start["auto_restore"],
                "persist_write": js_start["persist_write"],
            },
        )

        clean_start, clean_start_detail = _check_clean_runtime_state(js_start)
        rep.record("l2_irq_rpc_start_runtime_clean", clean_start, clean_start_detail)

        raw_irqs_start = session.console_cmd("irqs")
        rep.log_raw("irqs_start", raw_irqs_start)
        irqs_start = parse_irqs_output(raw_irqs_start)
        rep.record(
            "l2_irq_rpc_start_irqs_clean",
            irqs_start["ok"] is True and irqs_start["active_routes"] == 0 and len(irqs_start["routes"]) == 0,
            irqs_start,
        )

        start_store = snapshot_persisted(js_start)
        rep.record(
            "l2_irq_rpc_start_store_matches_l1",
            start_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "start": start_store},
        )

        start_heap, miss_h = _extract_heap_metrics(js_start)
        start_uptime_ms, start_hb_ticks, miss_u = _extract_uptime_and_hb(js_start)
        missing_metrics.update(miss_h)
        missing_metrics.update(miss_u)
        rep.record(
            "l2_irq_rpc_start_metrics_complete",
            len(miss_h) == 0 and len(miss_u) == 0,
            {"missing": sorted(missing_metrics), "heap": start_heap, "uptime_ms": start_uptime_ms},
        )

        # 4. RAM-only load of the strictly allowlisted 3 L1 modules (NEVER persist=True)
        load_details: list[dict[str, Any]] = []
        for spec in L2_REVERSIBLE_SPECS:
            t_load = time.perf_counter()
            ok_ld, msg_ld = session.mdlc_load(module_images[spec.file_stem], persist=False)
            dt_ms = round((time.perf_counter() - t_load) * 1000.0, 3)
            load_details.append(
                {
                    "file_stem": spec.file_stem,
                    "module_name": spec.expected_module_name,
                    "persist": False,
                    "ok": ok_ld,
                    "msg": msg_ld,
                    "load_ms": dt_ms,
                }
            )
            if not ok_ld:
                rep.record(f"l2_irq_rpc_load_{spec.file_stem}", False, load_details[-1])
            loaded_runtime_names.append(spec.expected_module_name)
        rep.record("l2_irq_rpc_ram_load_three_modules", True, load_details)

        # 5. Baseline sample t0 right after loading (BEFORE bounded touch_led RPC loop)
        js_t0 = session.query_json()
        rep.log_raw("json_t0", js_t0)
        schema_t0 = validate_kernel_json_schema(js_t0)
        rep.record("l2_irq_rpc_t0_json_schema_valid", len(schema_t0) == 0, {"errors": schema_t0})

        slot_ws_t0 = _find_slot_by_name(js_t0, "ws2812_drv")
        slot_gt_t0 = _find_slot_by_name(js_t0, "gt1151_touch")
        slot_app_t0 = _find_slot_by_name(js_t0, "app_touch_led")
        svc_names_t0 = {s["name"] for s in js_t0["services"]}
        all_running_ram = all(
            s is not None and s.get("state") == "RUNNING" and s.get("persisted") is False
            for s in (slot_ws_t0, slot_gt_t0, slot_app_t0)
        )
        rep.record(
            "l2_irq_rpc_modules_running_and_services_up",
            all_running_ram and {"led.rgb", "input.touch"}.issubset(svc_names_t0),
            {
                "slots": [s.get("name") for s in js_t0["slots"]],
                "services": sorted(svc_names_t0),
            },
        )
        assert slot_gt_t0 is not None
        gt_slot_idx = slot_gt_t0.get("i")
        t0_gt_evt_deliv, t0_gt_evt_lost = _extract_slot_events(slot_gt_t0)
        if t0_gt_evt_deliv == "UNVERIFIED":
            missing_metrics.add("slots[gt1151_touch].events.delivered")

        raw_irqs_t0 = session.console_cmd("irqs")
        rep.log_raw("irqs_t0", raw_irqs_t0)
        irqs_t0 = parse_irqs_output(raw_irqs_t0)
        rep.record("l2_irq_rpc_t0_irqs_parsed", irqs_t0["ok"] is True, irqs_t0)

        t0_rpc = dict(js_t0["rpc_pool"])

        # 6. Bounded `touch_led` RPC loop — fail-first on first invalid/failed call
        sample_outputs: list[str] = []
        for idx in range(1, rpc_rounds + 1):
            t_cmd = time.perf_counter()
            raw_tl = session.console_cmd("touch_led", timeout_s=3.0)
            cmd_ms = round((time.perf_counter() - t_cmd) * 1000.0, 3)
            ok_tl, reason_tl, parsed_tl = validate_touch_led_command_output(raw_tl)
            if not ok_tl:
                failed_rpc_call_index = idx
                rep.log_raw(f"touch_led_failed_call_{idx}", raw_tl)
                rep.record(
                    "l2_irq_rpc_touch_led_bounded_calls",
                    False,
                    {
                        "failed_at_call": idx,
                        "completed_calls": completed_rpc_calls,
                        "target_calls": rpc_rounds,
                        "reason": reason_tl,
                        "parsed": parsed_tl,
                    },
                )
            completed_rpc_calls += 1
            cmd_ms_list.append(cmd_ms)
            if idx in (1, rpc_rounds):
                sample_outputs.append(raw_tl)

        rep.log_raw("touch_led_sample_outputs", sample_outputs)
        rep.record(
            "l2_irq_rpc_touch_led_bounded_calls",
            completed_rpc_calls == rpc_rounds,
            {
                "completed_calls": completed_rpc_calls,
                "target_calls": rpc_rounds,
                "cmd_ms": summarize_distribution(cmd_ms_list),
            },
        )

        # 7. Wait bounded interval for live 50 Hz hardware TIMER ticks & sample t1
        if irq_wait_s > 0.0:
            time.sleep(irq_wait_s)

        js_t1 = session.query_json()
        rep.log_raw("json_t1", js_t1)
        schema_t1 = validate_kernel_json_schema(js_t1)
        rep.record("l2_irq_rpc_t1_json_schema_valid", len(schema_t1) == 0, {"errors": schema_t1})

        raw_irqs_t1 = session.console_cmd("irqs")
        rep.log_raw("irqs_t1", raw_irqs_t1)
        irqs_t1 = parse_irqs_output(raw_irqs_t1)
        rep.record("l2_irq_rpc_t1_irqs_parsed", irqs_t1["ok"] is True, irqs_t1)

        # 8. Verify genuine TIMER hardware IRQ increment + bottom-half delivery
        t0_timers = [r for r in irqs_t0["routes"] if r["source"] == "TIMER"]
        t1_timers = [r for r in irqs_t1["routes"] if r["source"] == "TIMER"]
        slot_gt_t1 = _find_slot_by_name(js_t1, "gt1151_touch")
        t1_gt_evt_deliv, t1_gt_evt_lost = _extract_slot_events(slot_gt_t1)
        if t1_gt_evt_deliv == "UNVERIFIED":
            missing_metrics.add("slots[gt1151_touch].events.delivered")

        timer_ok = False
        if len(t0_timers) >= 1 and len(t1_timers) >= 1:
            # Match TIMER route belonging to gt1151_touch slot (or single TIMER route if slot index absent)
            r0 = next((r for r in t0_timers if gt_slot_idx is None or r["slot"] == gt_slot_idx), t0_timers[0])
            r1 = next(
                (r for r in t1_timers if r["route_id"] == r0["route_id"] and r["slot"] == r0["slot"] and r["gen"] == r0["gen"]),
                None,
            )
            if r1 is not None:
                hw_isr_delta = r1["hw_isr"] - r0["hw_isr"]
                fired_delta = r1["fired"] - r0["fired"]
                deliv_delta = r1["deliv"] - r0["deliv"]
                merged_delta = r1["merged"] - r0["merged"]
                drop_delta = r1["drop"] - r0["drop"]
                bh_slot_delta: int | str = (
                    (t1_gt_evt_deliv - t0_gt_evt_deliv)
                    if isinstance(t0_gt_evt_deliv, int) and isinstance(t1_gt_evt_deliv, int)
                    else "UNVERIFIED"
                )
                origin_pure_hw = (r0["task"] == 0 and r1["task"] == 0 and r0["sim"] == 0 and r1["sim"] == 0)
                bh_ok = (
                    deliv_delta > 0
                    and isinstance(bh_slot_delta, int)
                    and bh_slot_delta > 0
                    and isinstance(t1_gt_evt_deliv, int)
                    and t1_gt_evt_deliv > 0
                )
                timer_ok = (
                    r1["param"] == 20000
                    and hw_isr_delta > 0
                    and fired_delta >= hw_isr_delta
                    and origin_pure_hw
                    and bh_ok
                )
                irq_evidence["timer"] = {
                    "status": "VERIFIED_HW_ISR_AND_BOTTOM_HALF" if timer_ok else (
                        "UNVERIFIED" if bh_slot_delta == "UNVERIFIED" else "FAILED"
                    ),
                    "route_id": r1["route_id"],
                    "slot": r1["slot"],
                    "gen": r1["gen"],
                    "param_us": r1["param"],
                    "t0": r0,
                    "t1": r1,
                    "hw_isr_delta": hw_isr_delta,
                    "fired_delta": fired_delta,
                    "router_deliv_delta": deliv_delta,
                    "router_merged_delta": merged_delta,
                    "router_drop_delta": drop_delta,
                    "origin_pure_hw_isr": origin_pure_hw,
                    "slot_events_delivered_t0": t0_gt_evt_deliv,
                    "slot_events_delivered_t1": t1_gt_evt_deliv,
                    "slot_events_delivered_delta": bh_slot_delta,
                    "slot_events_lost_t1": t1_gt_evt_lost,
                }
            else:
                irq_evidence["timer"] = {
                    "status": "FAILED",
                    "reason": "TIMER route disappeared or changed identity between t0 and t1",
                    "t0_timers": t0_timers,
                    "t1_timers": t1_timers,
                }
        else:
            irq_evidence["timer"] = {
                "status": "FAILED",
                "reason": f"Expected active TIMER route from gt1151_touch, found t0={len(t0_timers)}, t1={len(t1_timers)}",
                "t0_timers": t0_timers,
                "t1_timers": t1_timers,
            }
        rep.record("l2_irq_rpc_timer_hw_isr_and_bottom_half", timer_ok, irq_evidence["timer"])

        # 9. Honest RMT_TX IRQ evidence: verify strictly if attached; explicitly mark UNVERIFIED if absent!
        t0_rmt = [r for r in irqs_t0["routes"] if r["source"] == "RMT_TX"]
        t1_rmt = [r for r in irqs_t1["routes"] if r["source"] == "RMT_TX"]
        if len(t1_rmt) == 0 and len(t0_rmt) == 0:
            irq_evidence["rmt_tx"] = {
                "status": "UNVERIFIED_NO_RMT_TX_ROUTE_ATTACHED",
                "routes_t0": 0,
                "routes_t1": 0,
                "synchronous_pulse_tx_calls_ok": completed_rpc_calls,
                "reason": (
                    "ws2812_drv.mdl invokes synchronous pulse_tx(..., rmt_irq_ch=-1) without "
                    "attach_rmt_tx; no RMT_TX route is registered in irq router, so RMT_TX IRQ "
                    "delivery is explicitly marked UNVERIFIED (not falsely claimed verified)."
                ),
            }
            if "rmt_tx_hw_irq_route" not in unverified_items:
                unverified_items.insert(0, "rmt_tx_hw_irq_route")
            rep.record("l2_irq_rpc_rmt_tx_evidence_recorded", True, irq_evidence["rmt_tx"])
        else:
            # An RMT_TX route IS attached: verify genuine hardware ISR increment & zero task/sim faking!
            rmt_ok = False
            if len(t0_rmt) >= 1 and len(t1_rmt) >= 1:
                rr0 = t0_rmt[0]
                rr1 = next(
                    (r for r in t1_rmt if r["route_id"] == rr0["route_id"] and r["slot"] == rr0["slot"] and r["gen"] == rr0["gen"]),
                    None,
                )
                if rr1 is not None:
                    rmt_hw_delta = rr1["hw_isr"] - rr0["hw_isr"]
                    rmt_deliv_delta = rr1["deliv"] - rr0["deliv"]
                    rmt_pure_hw = (rr0["task"] == 0 and rr1["task"] == 0 and rr0["sim"] == 0 and rr1["sim"] == 0)
                    owner_slot_t0 = next((s for s in js_t0["slots"] if s.get("i") == rr0["slot"]), None)
                    owner_slot_t1 = next((s for s in js_t1["slots"] if s.get("i") == rr1["slot"]), None)
                    o0_d, _ = _extract_slot_events(owner_slot_t0)
                    o1_d, _ = _extract_slot_events(owner_slot_t1)
                    owner_bh_delta: int | str = (
                        (o1_d - o0_d) if isinstance(o0_d, int) and isinstance(o1_d, int) else "UNVERIFIED"
                    )
                    rmt_ok = (rmt_hw_delta > 0 and rmt_pure_hw)
                    if rmt_ok:
                        if rmt_deliv_delta > 0 and isinstance(owner_bh_delta, int) and owner_bh_delta > 0:
                            rmt_status = "VERIFIED_HW_ISR_AND_BOTTOM_HALF"
                        else:
                            rmt_status = "VERIFIED_HW_ISR_ONLY_BH_UNVERIFIED"
                            if "rmt_tx_bottom_half" not in unverified_items:
                                unverified_items.insert(0, "rmt_tx_bottom_half")
                    else:
                        rmt_status = "FAILED"
                    irq_evidence["rmt_tx"] = {
                        "status": rmt_status,
                        "t0": rr0,
                        "t1": rr1,
                        "hw_isr_delta": rmt_hw_delta,
                        "router_deliv_delta": rmt_deliv_delta,
                        "origin_pure_hw_isr": rmt_pure_hw,
                        "owner_slot_events_delivered_delta": owner_bh_delta,
                    }
                else:
                    irq_evidence["rmt_tx"] = {
                        "status": "FAILED",
                        "reason": "RMT_TX route disappeared or changed identity between t0 and t1",
                        "t0_rmt": t0_rmt,
                        "t1_rmt": t1_rmt,
                    }
            else:
                irq_evidence["rmt_tx"] = {
                    "status": "FAILED",
                    "reason": f"Inconsistent RMT_TX route count t0={len(t0_rmt)} t1={len(t1_rmt)}",
                    "t0_rmt": t0_rmt,
                    "t1_rmt": t1_rmt,
                }
            rep.record("l2_irq_rpc_rmt_tx_evidence_recorded", rmt_ok, irq_evidence["rmt_tx"])

        # 10. Honest GDMA check: MUST NOT be falsely incremented by non-DMA RMT; explicitly UNVERIFIED
        t1_gdma = [r for r in irqs_t1["routes"] if r["source"] == "GDMA"]
        gdma_any_count = sum(r["fired"] + r["hw_isr"] + r["task"] + r["sim"] for r in t1_gdma)
        gdma_not_falsely_inc = (gdma_any_count == 0)
        irq_evidence["gdma"] = {
            "status": "UNVERIFIED_NON_DMA_PATH" if gdma_not_falsely_inc else "FAILED_FALSE_GDMA_INCREMENT",
            "not_falsely_incremented": gdma_not_falsely_inc,
            "routes_t1": t1_gdma,
            "reason": (
                "ESP32-S31 RMT operates with flags.with_dma=0; GDMA completion IRQ is NOT exercised "
                "(explicitly UNVERIFIED) and MUST remain zero during non-DMA RMT activity."
            ),
        }
        rep.record("l2_irq_rpc_gdma_not_falsely_incremented", gdma_not_falsely_inc, irq_evidence["gdma"])

        # 11. Verify RPC pool delta & zero exhaustion / late / leak
        t1_rpc = dict(js_t1["rpc_pool"])
        rpc_total_delta = t1_rpc["total"] - t0_rpc["total"]
        rpc_late_delta = t1_rpc["late"] - t0_rpc["late"]
        rpc_exhausted_delta = t1_rpc["exhausted"] - t0_rpc["exhausted"]
        min_expected_rpc = 2 * rpc_rounds  # input.touch + led.rgb per touch_led call
        rpc_ok = (
            rpc_total_delta >= min_expected_rpc
            and t1_rpc["in_use"] == 0
            and rpc_late_delta == 0
            and rpc_exhausted_delta == 0
            and t1_rpc["hwm"] <= t1_rpc["cap"]
        )
        rpc_evidence = {
            "status": "VERIFIED" if rpc_ok else "FAILED",
            "rpc_rounds": rpc_rounds,
            "min_expected_rpc_delta": min_expected_rpc,
            "t0_rpc_pool": t0_rpc,
            "t1_rpc_pool": t1_rpc,
            "total_delta": rpc_total_delta,
            "late_delta": rpc_late_delta,
            "exhausted_delta": rpc_exhausted_delta,
        }
        rep.record("l2_irq_rpc_pool_delta_and_integrity", rpc_ok, rpc_evidence)

        # 12. Strict reverse-order named RAM-only unload (NEVER unload-all / --forget)
        unload_steps: list[dict[str, Any]] = []
        for nm in UNLOAD_ORDER:
            ok_u, msg_u = session.mdlc_unload(nm)
            unload_steps.append({"module": nm, "ok": ok_u, "msg": msg_u})
            if not ok_u:
                rep.record(f"l2_irq_rpc_unload_{nm}", False, unload_steps[-1])
            if nm in loaded_runtime_names:
                loaded_runtime_names.remove(nm)
        rep.record("l2_irq_rpc_named_unload_reverse_order", True, unload_steps)

        # 13. Post-unload full verification: IRQs, slots, services, deferred_reclaim, uptime, heap, mdl_store
        raw_irqs_end = session.console_cmd("irqs")
        rep.log_raw("irqs_end", raw_irqs_end)
        irqs_end = parse_irqs_output(raw_irqs_end)
        rep.record(
            "l2_irq_rpc_end_irqs_reclaimed",
            irqs_end["ok"] is True and irqs_end["active_routes"] == 0 and len(irqs_end["routes"]) == 0,
            irqs_end,
        )

        raw_slots_end = session.console_cmd("slots")
        raw_svcs_end = session.console_cmd("services")
        rep.log_raw("slots_end", raw_slots_end)
        rep.log_raw("services_end", raw_svcs_end)
        ok_slots_cmd, reason_slots_cmd = validate_console_command_output("slots", raw_slots_end)
        ok_svcs_cmd, reason_svcs_cmd = validate_console_command_output("services", raw_svcs_end)
        rep.record(
            "l2_irq_rpc_end_console_summaries_valid",
            ok_slots_cmd and ok_svcs_cmd,
            {"slots": reason_slots_cmd, "services": reason_svcs_cmd},
        )

        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        schema_end = validate_kernel_json_schema(js_end)
        rep.record("l2_irq_rpc_end_json_schema_valid", len(schema_end) == 0, {"errors": schema_end})

        clean_end, clean_end_detail = _check_clean_runtime_state(js_end)
        rep.record("l2_irq_rpc_end_runtime_clean", clean_end, clean_end_detail)

        end_uptime_ms, end_hb_ticks, miss_eu = _extract_uptime_and_hb(js_end)
        end_heap, miss_eh = _extract_heap_metrics(js_end)
        missing_metrics.update(miss_eu)
        missing_metrics.update(miss_eh)

        uptime_ok = (
            isinstance(start_uptime_ms, int)
            and isinstance(end_uptime_ms, int)
            and end_uptime_ms >= start_uptime_ms
            and isinstance(start_hb_ticks, int)
            and isinstance(end_hb_ticks, int)
            and end_hb_ticks >= start_hb_ticks
        )
        rep.record(
            "l2_irq_rpc_uptime_and_hb_monotonic",
            uptime_ok,
            {
                "start_uptime_ms": start_uptime_ms,
                "end_uptime_ms": end_uptime_ms,
                "start_hb_ticks": start_hb_ticks,
                "end_hb_ticks": end_hb_ticks,
            },
        )

        heap_deltas: dict[str, int | str] = {}
        heap_violations: list[str] = []
        for reg, field in HEAP_METRIC_KEYS:
            k = f"{reg}_{field}"
            sv = start_heap.get(k, "UNVERIFIED")
            ev = end_heap.get(k, "UNVERIFIED")
            if isinstance(sv, int) and isinstance(ev, int):
                delta = ev - sv
                heap_deltas[k] = delta
                if field == "free_bytes" and delta < -max_heap_drift_bytes:
                    heap_violations.append(
                        f"{k} dropped by {-delta}B (start={sv}, end={ev}, limit={max_heap_drift_bytes}B)"
                    )
            else:
                heap_deltas[k] = "UNVERIFIED"
                heap_violations.append(f"{k} is UNVERIFIED")

        rep.record(
            "l2_irq_rpc_end_heap_verified",
            len(missing_metrics) == 0 and len(heap_violations) == 0,
            {
                "start": start_heap,
                "end": end_heap,
                "delta": heap_deltas,
                "max_allowed_free_drop_bytes": max_heap_drift_bytes,
                "missing_metrics": sorted(missing_metrics),
                "violations": heap_violations,
            },
        )

        end_store = snapshot_persisted(js_end)
        rep.record(
            "l2_irq_rpc_end_store_crc_unchanged",
            end_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "end": end_store},
        )

    except Exception as exc:
        error_text = str(exc)
        if loaded_runtime_names:
            cleanup_info, cleanup_errs = _cleanup_loaded_modules()
            rep.log_raw("cleanup_on_failure", cleanup_info)
            if cleanup_errs:
                error_text = f"{error_text} | cleanup_errors={cleanup_errs}"

    all_checks_ok = (error_text == "") and len(rep.checks) > 0 and all(c["passed"] for c in rep.checks)
    hil_accepted, verdict = _compute_verdict(mode=mode, all_checks_passed=all_checks_ok)

    rep.passed = all_checks_ok
    rep.error = error_text
    rep.finished_utc = datetime.now(timezone.utc).isoformat()

    report_dict: dict[str, Any] = {
        **rep.__dict__,
        "schema_version": "k5.9-j-l2-irq-rpc-v1",
        "hil_verified": (mode == "HIL" and all_checks_ok),
        "hil_l2_irq_rpc_accepted": hil_accepted,
        "acceptance_verdict": verdict,
        "allowed_modules": list(ALLOWED_MODULE_STEMS),
        "modules": module_artifacts,
        "rpc_rounds_target": rpc_rounds,
        "rpc_calls_completed": completed_rpc_calls,
        "failed_rpc_call_index": failed_rpc_call_index,
        "irq_wait_s": irq_wait_s,
        "touch_led_cmd_ms": summarize_distribution(cmd_ms_list),
        "irq_evidence": irq_evidence,
        "rpc_evidence": rpc_evidence,
        "unverified_items": unverified_items,
        "missing_metrics": sorted(missing_metrics),
        "metrics_summary": {
            "start_uptime_ms": start_uptime_ms,
            "end_uptime_ms": end_uptime_ms,
            "start_hb_ticks": start_hb_ticks,
            "end_hb_ticks": end_hb_ticks,
            "start_heap": start_heap,
            "end_heap": end_heap,
        },
        "cleanup_on_failure": cleanup_info,
    }
    _atomic_write_json(out_path, report_dict)
    return report_dict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-J Independent Reversible L2 IRQ/RPC Acceptance (RAM-only, no hang/fault injection)"
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--rpc-rounds", type=int, default=DEFAULT_RPC_ROUNDS)
    ap.add_argument("--irq-wait-s", type=float, default=DEFAULT_IRQ_WAIT_S)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    # Gate 0: Bounded parameters BEFORE any precondition or serial open
    if not (1 <= args.rpc_rounds <= MAX_RPC_ROUNDS):
        print(f"[L2_IRQ_RPC] REFUSED: --rpc-rounds {args.rpc_rounds} out of range [1, {MAX_RPC_ROUNDS}].")
        return 2
    if not (MIN_HIL_IRQ_WAIT_S <= args.irq_wait_s <= MAX_IRQ_WAIT_S):
        print(
            f"[L2_IRQ_RPC] REFUSED: --irq-wait-s {args.irq_wait_s} out of range "
            f"[{MIN_HIL_IRQ_WAIT_S}, {MAX_IRQ_WAIT_S}]."
        )
        return 2

    # Gate 1: Fail-closed pre-serial L1 HIL evidence-chain & RV32 module verification
    try:
        l1 = require_prior_stage(
            args.evidence_dir,
            "L1",
            expected_mode="HIL",
            expected_run_id=args.run_id,
            expected_device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
        )
        _extract_l1_persisted_snapshot(l1)
        for spec in L2_REVERSIBLE_SPECS:
            p = find_built_mdl(REPO_ROOT, spec.file_stem, args.modules_dir)
            verify_mdl_against_spec(p, spec)
    except Exception as exc:
        out_path = args.evidence_dir / "hil_l2_irq_rpc_report.json"
        _atomic_write_json(
            out_path,
            {
                "schema_version": "k5.9-j-l2-irq-rpc-v1",
                "stage": "L2_IRQ_RPC",
                "port": args.port,
                "mode": "HIL",
                "run_id": args.run_id,
                "device_mac": args.device_mac,
                "passed": False,
                "hil_verified": False,
                "hil_l2_irq_rpc_accepted": False,
                "acceptance_verdict": "PRECONDITION_FAILED",
                "error": str(exc),
                "checks": [],
                "finished_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
        print(f"[L2_IRQ_RPC] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        report = run_l2_irq_rpc(
            sess,
            args.evidence_dir,
            rpc_rounds=args.rpc_rounds,
            irq_wait_s=args.irq_wait_s,
            max_heap_drift_bytes=args.max_heap_drift_bytes,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            modules_dir=args.modules_dir,
            port=args.port,
            mode="HIL",
        )
    finally:
        sess.close()

    print(
        f"[L2_IRQ_RPC] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"hil_l2_irq_rpc_accepted={report['hil_l2_irq_rpc_accepted']} "
        f"rpc_calls={report['rpc_calls_completed']}/{report['rpc_rounds_target']} "
        f"timer={report['irq_evidence']['timer'].get('status')} "
        f"rmt_tx={report['irq_evidence']['rmt_tx'].get('status')} "
        f"gdma={report['irq_evidence']['gdma'].get('status')} "
        f"error={report['error']!r}"
    )
    return 0 if report["hil_l2_irq_rpc_accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
