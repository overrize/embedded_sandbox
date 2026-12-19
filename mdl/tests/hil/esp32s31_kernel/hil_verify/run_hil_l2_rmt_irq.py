#!/usr/bin/env python3
"""K5.9-K Independent Reversible L2 RMT TX-Done Hardware IRQ Verification Entrypoint.

Strictly separate from `run_hil_l1.py`, `run_hil_l2.py`, and `run_hil_l2_irq_rpc.py`
(all of which remain completely untouched). Verifies the genuine RMT peripheral
TX-Done hardware ISR -> K3 IRQ router -> module_event() bottom-half path on the
existing ESP32-S31 SAFE_BOOT microkernel ABI WITHOUT modifying host firmware or
existing drivers.

Strict Safety & Non-Destructive Invariants:
  - Strict single-module allowlist: ONLY `rmt_irq_probe` (RAM-only `persist=False`).
    NEVER loads `k1_hang_*`, `k1_fault_*`, `ws2812_drv`, or any persistent module.
  - `rmt_irq_probe` sends ZERO waveforms in `module_init()`; ONLY explicit
    `rmt_probe tx 1` commands transmit finite 24-symbol all-zero WS2812B
    off-waveforms (R=0, G=0, B=0; LED dark) on GPIO37 with `rmt_irq_ch=0`.
  - Fail-closed BEFORE opening serial port in HIL mode:
      1. Requires passing `hil_l1_report.json` with matching `mode="HIL"`,
         `run_id`, `device_mac`, and `firmware.app_elf_sha256` (MOCK strictly rejected).
      2. Requires verified L1 `mdl_store` persisted snapshot.
      3. Verifies `rmt_irq_probe.mdl` binary header (MDL0, ABI=10, RV32, CRC32,
         name/cmd, non-zero `evt_off`, `evt_queue_depth > 0`, `res_count >= 1`).
  - Pre-load live device gate:
      - Strict kernel JSON schema valid & `app_elf_sha256` matches L1
      - Read-only `SAFE_BOOT` (`safe_boot=True`, `auto_restore=False`, `persist_write=False`)
      - Empty `slots`, empty `services`, `0 active IRQ routes`, `rpc_pool.in_use == 0`,
        `deferred_reclaim.pending == 0`, `in_slot_retiring == 0`, `fault is None`
      - `persist_bank` & `persisted_modules` (names/sizes/CRCs) identical to L1
  - Multi-source strict verification (anti-false-pass):
      - `t0` baseline after load (before any `rmt_probe tx`): exact 1 `RMT_TX` route
        owned by `rmt_irq_probe` (`param == 0`), `fired == 0`, `hw_isr == 0`,
        `task == 0`, `sim == 0`, `deliv == 0`, module `bh == 0`, `tx_ok == 0`.
      - Bounded `rmt_probe tx 1` loop (`1..tx_rounds`), fail-first on first error.
      - `t1` cross-check across `irqs`, `rmt_probe stat`, and `json`:
          * Same `(route_id, slot, gen, param=0)` identity across `t0`, `t1`, `stat`
          * Real HW ISR delta `hw_isr_delta == tx_rounds` and `fired_delta == tx_rounds`
          * Zero non-HW origins (`task == 0`, `sim == 0` in both `irqs` and `stat`)
          * Same-route router `deliv_delta == tx_rounds`, `drop == 0`, `merged == 0`
          * Kernel `slots[rmt_irq_probe].events.delivered` delta == `tx_rounds`
          * Module bottom-half `bh` delta == `tx_rounds`, `bh_other == 0`, `syms > 0`
          * Zero false `GDMA` increment (`gdma.status == "UNVERIFIED_NON_DMA_PATH"`)
  - Fail-first + strictly named RAM-only unload (`mdlc_unload("rmt_irq_probe")`,
    NEVER empty-name unload-all or `--forget`) + post-unload verification of
    `0 active IRQ routes`, empty slots/services, zero deferred_reclaim, monotonic
    `uptime_ms`/heartbeat, heap watermarks, and unchanged `mdl_store` CRCs.

Hardware Pin & Peripheral Risks (ESP32-S31-Korvo-1_V1.0):
  - `rmt_irq_probe` claims `MDL_RES_GPIO(0)` = GPIO37 ONLY (RMT TX 10 MHz non-DMA).
  - Transmits ONLY on explicit `rmt_probe tx 1` commands: 24 bit-0 WS2812B symbols
    (R=0, G=0, B=0 off-waveform + 320 us low latch -> drives onboard RGB LED dark;
    no high-current illumination, no I2C/SPI/UART/GDMA activity).
  - Unloading closes RMT channel, unregisters ISR callback, disarms `RMT_TX` route,
    and releases GPIO37 claim. UART0 (GPIO58/59), Flash/PSRAM, and read-only
    `mdl_store` remain untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from build_l1_rv32_modules import L1ModuleSpec, verify_mdl_against_spec  # noqa: E402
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
)
from run_hil_l2_irq_rpc import (  # noqa: E402
    HEAP_METRIC_KEYS,
    _atomic_write_json,
    _check_clean_runtime_state,
    _extract_heap_metrics,
    _extract_l1_persisted_snapshot,
    _extract_slot_events,
    _extract_uptime_and_hb,
    _find_slot_by_name,
    parse_irqs_output,
    summarize_distribution,
)

PROBE_MODULE_STEM = "rmt_irq_probe"
PROBE_RUNTIME_NAME = "rmt_irq_probe"
PROBE_CMD_NAME = "rmt_probe"
PROBE_SOURCE_REL = "mdl/tests/modules/rmt_irq_probe/module.c"
RMT_IRQ_PROBE_SPEC = L1ModuleSpec(
    PROBE_MODULE_STEM,
    PROBE_SOURCE_REL,
    PROBE_RUNTIME_NAME,
    PROBE_CMD_NAME,
)

DEFAULT_TX_ROUNDS = 8
MAX_TX_ROUNDS = 32
DEFAULT_IRQ_WAIT_S = 0.15
MAX_IRQ_WAIT_S = 5.0

RMT_PROBE_TX_LINE_RE = re.compile(
    r"^RMT_PROBE_TX:\s+req=(?P<req>\d+)\s+ok=(?P<ok>\d+)\s+err=(?P<err>\d+)\s+tx_total=(?P<tx_total>\d+)$"
)
RMT_PROBE_STAT_LINE_RE = re.compile(
    r"^RMT_PROBE_STAT:\s+route=(?P<route>-?\d+)\s+ch=(?P<ch>\d+)\s+"
    r"tx_ok=(?P<tx_ok>\d+)\s+tx_err=(?P<tx_err>\d+)\s+"
    r"bh=(?P<bh>\d+)\s+bh_other=(?P<bh_other>\d+)\s+syms=(?P<syms>\d+)\s+"
    r"isr=(?P<isr>\d+)\s+task=(?P<task>\d+)\s+sim=(?P<sim>\d+)\s+"
    r"deliv=(?P<deliv>\d+)\s+drop=(?P<drop>\d+)$"
)
CMD_RET_LINE_RE = re.compile(r"^cmd_ret=(?P<ret>-?\d+)$")


def verify_probe_mdl_binary(mdl_path: Path) -> dict[str, Any]:
    """Verify RV32 header/CRC32/name/cmd PLUS non-zero evt_off & GPIO resource claim."""
    info = verify_mdl_against_spec(mdl_path, RMT_IRQ_PROBE_SPEC)
    raw = mdl_path.read_bytes()
    res_count = struct.unpack_from("<I", raw, 52)[0]
    evt_off, evt_depth, evt_rate = struct.unpack_from("<IHH", raw, 88)
    if evt_off == 0 or evt_depth == 0:
        raise ValueError(
            f"{mdl_path}: module_event() not packed in header (evt_off={evt_off}, evt_depth={evt_depth})"
        )
    if res_count < 1:
        raise ValueError(f"{mdl_path}: expected >=1 resource claim (MDL_RES_GPIO(0)), got res_count={res_count}")
    return {
        **info,
        "res_count": res_count,
        "evt_off": evt_off,
        "evt_queue_depth": evt_depth,
        "evt_rate_hz": evt_rate,
    }


def build_rmt_irq_probe_mdl(
    out_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Reproducibly compile & pack `rmt_irq_probe.mdl` offline for ESP32-S31 RV32."""
    from mdl.tools.harness.core import MdlHarness  # lazy import to keep unit-test startup light

    src_path = repo_root / PROBE_SOURCE_REL
    if not src_path.exists():
        raise FileNotFoundError(f"Missing probe module source: {src_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    h = MdlHarness()
    with tempfile.TemporaryDirectory(prefix="mdl_rmt_irq_probe_build_") as td:
        work_dir = Path(td) / PROBE_MODULE_STEM
        res = h.check(src_path, target="esp32s31", run_mock=False, keep_dir=work_dir)
        if not res.get("ok"):
            raise RuntimeError(
                f"Offline RV32 build failed for {PROBE_MODULE_STEM}: {res.get('error')}"
            )
        data = res.get("data") or {}
        if data.get("build_mode") != "real_toolchain":
            raise RuntimeError(
                f"Refusing non-real build_mode={data.get('build_mode')!r} for {PROBE_MODULE_STEM}"
            )
        built_mdl = Path(data["mdl_path"])
        if not built_mdl.exists():
            raise RuntimeError(f"Build succeeded for {PROBE_MODULE_STEM} but missing .mdl at {built_mdl}")
        dest = out_dir / f"{PROBE_MODULE_STEM}.mdl"
        shutil.copy2(built_mdl, dest)

    meta = verify_probe_mdl_binary(dest)
    manifest = {
        "schema_version": "k5.9-k-rmt-irq-probe-build-v1",
        "target": "esp32s31",
        "built_utc": datetime.now(timezone.utc).isoformat(),
        "source": PROBE_SOURCE_REL,
        "source_sha256": hashlib.sha256(src_path.read_bytes()).hexdigest(),
        "module": {**meta, "path": str(dest)},
    }
    _atomic_write_json(out_dir / "rmt_irq_probe_manifest.json", manifest)
    return manifest


def validate_rmt_probe_tx_output(
    raw: str,
    *,
    expected_req: int = 1,
) -> tuple[bool, str, dict[str, int] | None]:
    """Strictly validate `rmt_probe tx <N>` console output."""
    ok_base, reason_base = validate_console_command_output("rmt_probe", raw)
    if not ok_base:
        return False, reason_base, None
    if "RMT_PROBE_ERR:" in raw:
        return False, f"'rmt_probe tx' reported error: {raw.strip()!r}", None

    tx_matches: list[tuple[int, re.Match[str]]] = []
    ret_matches: list[tuple[int, re.Match[str]]] = []
    for idx, line in enumerate(raw.splitlines()):
        s = line.strip()
        if not s or s == ">":
            continue
        if s.startswith("RMT_PROBE_TX"):
            m = RMT_PROBE_TX_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated RMT_PROBE_TX line: {s!r}", None
            tx_matches.append((idx, m))
        elif s.startswith("cmd_ret"):
            m = CMD_RET_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated cmd_ret line: {s!r}", None
            ret_matches.append((idx, m))

    if len(tx_matches) != 1:
        return False, f"expected exactly 1 RMT_PROBE_TX line, got {len(tx_matches)}", None
    if len(ret_matches) != 1:
        return False, f"expected exactly 1 cmd_ret line, got {len(ret_matches)}", None
    if tx_matches[0][0] >= ret_matches[0][0]:
        return False, "RMT_PROBE_TX line must precede cmd_ret line", None

    tm = tx_matches[0][1]
    rm = ret_matches[0][1]
    parsed = {
        "req": int(tm.group("req")),
        "ok": int(tm.group("ok")),
        "err": int(tm.group("err")),
        "tx_total": int(tm.group("tx_total")),
        "cmd_ret": int(rm.group("ret")),
    }
    if parsed["req"] != expected_req:
        return False, f"req mismatch: expected {expected_req}, got {parsed['req']}", parsed
    if parsed["ok"] != expected_req or parsed["err"] != 0:
        return False, f"pulse_tx failures: ok={parsed['ok']} err={parsed['err']}", parsed
    if parsed["cmd_ret"] != 0:
        return False, f"non-zero cmd_ret={parsed['cmd_ret']}", parsed
    return True, "ok", parsed


def validate_rmt_probe_stat_output(raw: str) -> tuple[bool, str, dict[str, int] | None]:
    """Strictly validate `rmt_probe stat` console output."""
    ok_base, reason_base = validate_console_command_output("rmt_probe", raw)
    if not ok_base:
        return False, reason_base, None
    if "RMT_PROBE_ERR:" in raw:
        return False, f"'rmt_probe stat' reported error: {raw.strip()!r}", None

    stat_matches: list[tuple[int, re.Match[str]]] = []
    ret_matches: list[tuple[int, re.Match[str]]] = []
    for idx, line in enumerate(raw.splitlines()):
        s = line.strip()
        if not s or s == ">":
            continue
        if s.startswith("RMT_PROBE_STAT"):
            m = RMT_PROBE_STAT_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated RMT_PROBE_STAT line: {s!r}", None
            stat_matches.append((idx, m))
        elif s.startswith("cmd_ret"):
            m = CMD_RET_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated cmd_ret line: {s!r}", None
            ret_matches.append((idx, m))

    if len(stat_matches) != 1:
        return False, f"expected exactly 1 RMT_PROBE_STAT line, got {len(stat_matches)}", None
    if len(ret_matches) != 1:
        return False, f"expected exactly 1 cmd_ret line, got {len(ret_matches)}", None
    if stat_matches[0][0] >= ret_matches[0][0]:
        return False, "RMT_PROBE_STAT line must precede cmd_ret line", None

    sm = stat_matches[0][1]
    rm = ret_matches[0][1]
    parsed = {
        "route": int(sm.group("route")),
        "ch": int(sm.group("ch")),
        "tx_ok": int(sm.group("tx_ok")),
        "tx_err": int(sm.group("tx_err")),
        "bh": int(sm.group("bh")),
        "bh_other": int(sm.group("bh_other")),
        "syms": int(sm.group("syms")),
        "isr": int(sm.group("isr")),
        "task": int(sm.group("task")),
        "sim": int(sm.group("sim")),
        "deliv": int(sm.group("deliv")),
        "drop": int(sm.group("drop")),
        "cmd_ret": int(rm.group("ret")),
    }
    if parsed["route"] < 0:
        return False, f"invalid route handle {parsed['route']}", parsed
    if parsed["cmd_ret"] != 0:
        return False, f"non-zero cmd_ret={parsed['cmd_ret']}", parsed
    return True, "ok", parsed


def _compute_verdict(*, mode: str, all_checks_passed: bool) -> tuple[bool, str]:
    if not all_checks_passed:
        return False, "FAILED"
    if mode == "HIL":
        return True, "HIL_L2_RMT_IRQ_PASS"
    return False, "MOCK_L2_RMT_IRQ_NOT_HIL"


def run_l2_rmt_irq(
    session: KernelSession,
    evidence_dir: Path,
    *,
    tx_rounds: int = DEFAULT_TX_ROUNDS,
    irq_wait_s: float = DEFAULT_IRQ_WAIT_S,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
) -> dict[str, Any]:
    """Execute independent reversible L2 RMT TX-Done hardware IRQ verification."""
    if not (1 <= tx_rounds <= MAX_TX_ROUNDS):
        raise ValueError(f"tx_rounds must be in [1, {MAX_TX_ROUNDS}], got {tx_rounds}")
    if irq_wait_s < 0.0 or irq_wait_s > MAX_IRQ_WAIT_S:
        raise ValueError(f"irq_wait_s must be in [0.0, {MAX_IRQ_WAIT_S}], got {irq_wait_s}")

    evidence_dir.mkdir(parents=True, exist_ok=True)
    out_path = evidence_dir / "hil_l2_rmt_irq_report.json"

    rep = StageReport(
        stage="L2_RMT_IRQ",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    probe_loaded = False
    module_meta: dict[str, Any] = {}
    tx_cmd_ms_list: list[float] = []
    completed_tx_calls = 0
    failed_tx_call_index: int | None = None
    cleanup_info: dict[str, Any] | None = None
    l1_persisted_snapshot: dict[str, Any] | None = None

    start_heap: dict[str, int | str] = {}
    end_heap: dict[str, int | str] = {}
    missing_metrics: set[str] = set()
    start_uptime_ms: int | str = "UNVERIFIED"
    end_uptime_ms: int | str = "UNVERIFIED"
    start_hb_ticks: int | str = "UNVERIFIED"
    end_hb_ticks: int | str = "UNVERIFIED"

    rmt_evidence: dict[str, Any] = {"status": "UNVERIFIED"}
    gdma_evidence: dict[str, Any] = {"status": "UNVERIFIED"}
    unverified_items: list[str] = [
        "gdma_hw_irq_completion",
        "gpio_hw_irq_route",
        "physical_led_optical_verification",
        "l2_watchdog_hang_injection_and_recovery",
        "l3_fault_isolation_and_recovery",
    ]
    error_text = ""

    def _cleanup_probe_module() -> tuple[dict[str, Any], list[str]]:
        """Named RAM-only cleanup for `rmt_irq_probe` ONLY (NEVER unload-all / --forget)."""
        nonlocal probe_loaded
        steps: list[dict[str, Any]] = []
        errs: list[str] = []
        if probe_loaded:
            try:
                ok_u, msg_u = session.mdlc_unload(PROBE_RUNTIME_NAME)
                steps.append({"module": PROBE_RUNTIME_NAME, "ok": ok_u, "msg": msg_u})
                if not ok_u:
                    errs.append(f"unload '{PROBE_RUNTIME_NAME}' failed: {msg_u!r}")
                else:
                    probe_loaded = False
            except Exception as uexc:
                steps.append({"module": PROBE_RUNTIME_NAME, "ok": False, "error": str(uexc)})
                errs.append(f"unload '{PROBE_RUNTIME_NAME}' exception: {uexc}")

        residual_slots: Any = "UNVERIFIED"
        residual_irqs: Any = "UNVERIFIED"
        residual_store_unchanged: Any = "UNVERIFIED"
        try:
            js_after = session.query_json()
            residual_slots = [s.get("name") for s in (js_after.get("slots") or []) if isinstance(s, dict)]
            if residual_slots:
                errs.append(f"residual slots after cleanup: {residual_slots!r}")
            if l1_persisted_snapshot is not None:
                residual_store_unchanged = (snapshot_persisted(js_after) == l1_persisted_snapshot)
                if not residual_store_unchanged:
                    errs.append("mdl_store drifted after cleanup")
        except Exception as qexc:
            errs.append(f"post-cleanup json query failed: {qexc}")

        try:
            parsed_irqs = parse_irqs_output(session.console_cmd("irqs"))
            residual_irqs = parsed_irqs.get("active_routes")
            if not parsed_irqs.get("ok") or residual_irqs != 0:
                errs.append(f"residual IRQ routes after cleanup: {parsed_irqs!r}")
        except Exception as iexc:
            errs.append(f"post-cleanup irqs query failed: {iexc}")

        return (
            {
                "unload_steps": steps,
                "residual_slots": residual_slots,
                "residual_active_irq_routes": residual_irqs,
                "mdl_store_unchanged": residual_store_unchanged,
                "errors": errs,
            },
            errs,
        )

    try:
        # 1. Fail-closed L1 evidence-chain gate (same device, same firmware, same run)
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
            "l2_rmt_precondition_l1_verified",
            True,
            {
                "l1_run_id": prior_l1.get("run_id"),
                "l1_device_mac": prior_l1.get("device_mac"),
                "l1_elf_sha256": l1_elf_sha,
                "l1_persisted_modules": [m["name"] for m in l1_persisted_snapshot["persisted_modules"]],
            },
        )

        # 2. Verify strictly allowlisted `rmt_irq_probe.mdl` binary header + evt_off + resource claim
        probe_path = find_built_mdl(REPO_ROOT, PROBE_MODULE_STEM, modules_dir)
        module_meta = {**verify_probe_mdl_binary(probe_path), "path": str(probe_path)}
        probe_image = probe_path.read_bytes()
        rep.record("l2_rmt_probe_mdl_verified", True, module_meta)

        # 3. Pre-load live device gate: schema, firmware ID, read-only SAFE_BOOT, clean runtime, 0 IRQs, store match
        js_start = session.query_json()
        rep.log_raw("json_start", js_start)
        schema_errs = validate_kernel_json_schema(js_start)
        rep.record("l2_rmt_start_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})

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
            "l2_rmt_firmware_matches_l1",
            live_elf_sha == l1_elf_sha,
            {"live_elf_sha256": live_elf_sha, "l1_elf_sha256": l1_elf_sha},
        )
        rep.record(
            "l2_rmt_safe_boot_readonly_gate",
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
        rep.record("l2_rmt_start_runtime_clean", clean_start, clean_start_detail)

        raw_irqs_start = session.console_cmd("irqs")
        rep.log_raw("irqs_start", raw_irqs_start)
        irqs_start = parse_irqs_output(raw_irqs_start)
        rep.record(
            "l2_rmt_start_irqs_clean",
            irqs_start["ok"] is True and irqs_start["active_routes"] == 0 and len(irqs_start["routes"]) == 0,
            irqs_start,
        )

        start_store = snapshot_persisted(js_start)
        rep.record(
            "l2_rmt_start_store_matches_l1",
            start_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "start": start_store},
        )

        start_heap, miss_h = _extract_heap_metrics(js_start)
        start_uptime_ms, start_hb_ticks, miss_u = _extract_uptime_and_hb(js_start)
        missing_metrics.update(miss_h)
        missing_metrics.update(miss_u)
        rep.record(
            "l2_rmt_start_metrics_complete",
            len(miss_h) == 0 and len(miss_u) == 0,
            {"missing": sorted(missing_metrics), "heap": start_heap, "uptime_ms": start_uptime_ms},
        )

        # 4. RAM-only load of `rmt_irq_probe.mdl` (NEVER persist=True)
        t_ld = time.perf_counter()
        ok_ld, msg_ld = session.mdlc_load(probe_image, persist=False)
        ld_ms = round((time.perf_counter() - t_ld) * 1000.0, 3)
        rep.record(
            "l2_rmt_probe_ram_loaded",
            ok_ld,
            {"module": PROBE_RUNTIME_NAME, "persist": False, "msg": msg_ld, "load_ms": ld_ms},
        )
        probe_loaded = True

        # 5. Baseline t0 AFTER load and BEFORE any `rmt_probe tx` command (must be zero-firing!)
        js_t0 = session.query_json()
        rep.log_raw("json_t0", js_t0)
        schema_t0 = validate_kernel_json_schema(js_t0)
        rep.record("l2_rmt_t0_json_schema_valid", len(schema_t0) == 0, {"errors": schema_t0})

        slot_t0 = _find_slot_by_name(js_t0, PROBE_RUNTIME_NAME)
        rep.record(
            "l2_rmt_t0_slot_running_ram_only",
            slot_t0 is not None
            and slot_t0.get("state") == "RUNNING"
            and slot_t0.get("persisted") is False
            and len(js_t0["slots"]) == 1,
            {"slot": slot_t0, "slot_count": len(js_t0["slots"])},
        )
        assert slot_t0 is not None
        probe_slot_idx = slot_t0.get("i")
        t0_slot_deliv, t0_slot_lost = _extract_slot_events(slot_t0)
        if t0_slot_deliv == "UNVERIFIED":
            missing_metrics.add("slots[rmt_irq_probe].events.delivered")

        raw_irqs_t0 = session.console_cmd("irqs")
        rep.log_raw("irqs_t0", raw_irqs_t0)
        irqs_t0 = parse_irqs_output(raw_irqs_t0)
        rep.record("l2_rmt_t0_irqs_parsed", irqs_t0["ok"] is True, irqs_t0)

        t0_rmt_routes = [r for r in irqs_t0["routes"] if r["source"] == "RMT_TX"]
        t0_gdma_routes = [r for r in irqs_t0["routes"] if r["source"] == "GDMA"]

        raw_stat_t0 = session.console_cmd("rmt_probe stat")
        rep.log_raw("stat_t0", raw_stat_t0)
        ok_st0, reason_st0, stat_t0 = validate_rmt_probe_stat_output(raw_stat_t0)
        rep.record("l2_rmt_t0_stat_valid", ok_st0, {"reason": reason_st0, "stat": stat_t0})
        assert stat_t0 is not None

        t0_baseline_ok = (
            len(t0_rmt_routes) == 1
            and len(t0_gdma_routes) == 0
            and t0_rmt_routes[0]["param"] == 0
            and (probe_slot_idx is None or t0_rmt_routes[0]["slot"] == probe_slot_idx)
            and t0_rmt_routes[0]["route_id"] == stat_t0["route"]
            and t0_rmt_routes[0]["fired"] == 0
            and t0_rmt_routes[0]["hw_isr"] == 0
            and t0_rmt_routes[0]["task"] == 0
            and t0_rmt_routes[0]["sim"] == 0
            and t0_rmt_routes[0]["deliv"] == 0
            and stat_t0["ch"] == 0
            and stat_t0["tx_ok"] == 0
            and stat_t0["tx_err"] == 0
            and stat_t0["bh"] == 0
            and stat_t0["bh_other"] == 0
            and stat_t0["isr"] == 0
            and stat_t0["task"] == 0
            and stat_t0["sim"] == 0
            and stat_t0["deliv"] == 0
            and t0_slot_deliv == 0
        )
        rep.record(
            "l2_rmt_t0_zero_firing_baseline",
            t0_baseline_ok,
            {
                "irqs_t0_rmt_routes": t0_rmt_routes,
                "stat_t0": stat_t0,
                "slot_events_delivered_t0": t0_slot_deliv,
            },
        )
        r0 = t0_rmt_routes[0]

        # 6. Bounded explicit `rmt_probe tx 1` off-waveform loop (fail-first on first error)
        tx_samples: list[str] = []
        for idx in range(1, tx_rounds + 1):
            t_cmd = time.perf_counter()
            raw_tx = session.console_cmd("rmt_probe tx 1", timeout_s=3.0)
            cmd_ms = round((time.perf_counter() - t_cmd) * 1000.0, 3)
            ok_tx, reason_tx, parsed_tx = validate_rmt_probe_tx_output(raw_tx, expected_req=1)
            if not ok_tx or parsed_tx is None or parsed_tx["tx_total"] != idx:
                failed_tx_call_index = idx
                rep.log_raw(f"rmt_probe_tx_failed_{idx}", raw_tx)
                rep.record(
                    "l2_rmt_bounded_off_waveform_tx",
                    False,
                    {
                        "failed_at_call": idx,
                        "completed_calls": completed_tx_calls,
                        "target_calls": tx_rounds,
                        "reason": reason_tx if not ok_tx else f"tx_total mismatch (expected {idx}, got {parsed_tx})",
                        "parsed": parsed_tx,
                    },
                )
            completed_tx_calls += 1
            tx_cmd_ms_list.append(cmd_ms)
            if idx in (1, tx_rounds):
                tx_samples.append(raw_tx)

        rep.log_raw("rmt_probe_tx_samples", tx_samples)
        rep.record(
            "l2_rmt_bounded_off_waveform_tx",
            completed_tx_calls == tx_rounds,
            {
                "completed_calls": completed_tx_calls,
                "target_calls": tx_rounds,
                "cmd_ms": summarize_distribution(tx_cmd_ms_list),
            },
        )

        # 7. Brief settle wait then sample t1 across `rmt_probe stat`, `irqs`, and `json`
        if irq_wait_s > 0.0:
            time.sleep(irq_wait_s)

        raw_stat_t1 = session.console_cmd("rmt_probe stat")
        rep.log_raw("stat_t1", raw_stat_t1)
        ok_st1, reason_st1, stat_t1 = validate_rmt_probe_stat_output(raw_stat_t1)
        rep.record("l2_rmt_t1_stat_valid", ok_st1, {"reason": reason_st1, "stat": stat_t1})
        assert stat_t1 is not None

        raw_irqs_t1 = session.console_cmd("irqs")
        rep.log_raw("irqs_t1", raw_irqs_t1)
        irqs_t1 = parse_irqs_output(raw_irqs_t1)
        rep.record("l2_rmt_t1_irqs_parsed", irqs_t1["ok"] is True, irqs_t1)

        js_t1 = session.query_json()
        rep.log_raw("json_t1", js_t1)
        schema_t1 = validate_kernel_json_schema(js_t1)
        rep.record("l2_rmt_t1_json_schema_valid", len(schema_t1) == 0, {"errors": schema_t1})

        # 8. Cross-verify real HW ISR, same-route delivery, module BH counter, zero sim/task, zero GDMA
        t1_rmt_routes = [r for r in irqs_t1["routes"] if r["source"] == "RMT_TX"]
        slot_t1 = _find_slot_by_name(js_t1, PROBE_RUNTIME_NAME)
        t1_slot_deliv, t1_slot_lost = _extract_slot_events(slot_t1)
        if t1_slot_deliv == "UNVERIFIED":
            missing_metrics.add("slots[rmt_irq_probe].events.delivered")

        rmt_ok = False
        r1 = next(
            (
                r
                for r in t1_rmt_routes
                if r["route_id"] == r0["route_id"]
                and r["slot"] == r0["slot"]
                and r["gen"] == r0["gen"]
                and r["param"] == 0
            ),
            None,
        )
        if len(t1_rmt_routes) == 1 and r1 is not None:
            hw_isr_delta = r1["hw_isr"] - r0["hw_isr"]
            fired_delta = r1["fired"] - r0["fired"]
            router_deliv_delta = r1["deliv"] - r0["deliv"]
            bh_delta = stat_t1["bh"] - stat_t0["bh"]
            slot_bh_delta: int | str = (
                (t1_slot_deliv - t0_slot_deliv)
                if isinstance(t0_slot_deliv, int) and isinstance(t1_slot_deliv, int)
                else "UNVERIFIED"
            )
            same_route_id = (
                r1["route_id"] == r0["route_id"] == stat_t1["route"]
                and (slot_t1 is not None and r1["slot"] == slot_t1.get("i"))
            )
            zero_non_hw_origin = (
                r0["task"] == 0
                and r1["task"] == 0
                and r0["sim"] == 0
                and r1["sim"] == 0
                and stat_t1["task"] == 0
                and stat_t1["sim"] == 0
            )
            rmt_ok = (
                same_route_id
                and zero_non_hw_origin
                and hw_isr_delta == tx_rounds
                and fired_delta == tx_rounds
                and router_deliv_delta == tx_rounds
                and r1["drop"] == 0
                and r1["merged"] == 0
                and isinstance(slot_bh_delta, int)
                and slot_bh_delta == tx_rounds
                and bh_delta == tx_rounds
                and stat_t1["bh_other"] == 0
                and stat_t1["tx_ok"] == tx_rounds
                and stat_t1["tx_err"] == 0
                and stat_t1["syms"] > 0
                and stat_t1["isr"] == r1["hw_isr"]
                and stat_t1["deliv"] == r1["deliv"]
                and stat_t1["drop"] == 0
            )
            rmt_evidence = {
                "status": "VERIFIED_HW_ISR_AND_BOTTOM_HALF"
                if rmt_ok
                else ("UNVERIFIED" if slot_bh_delta == "UNVERIFIED" else "FAILED"),
                "route_id": r1["route_id"],
                "slot": r1["slot"],
                "gen": r1["gen"],
                "rmt_ch": r1["param"],
                "same_route_identity": same_route_id,
                "zero_non_hw_origin": zero_non_hw_origin,
                "tx_rounds": tx_rounds,
                "hw_isr_delta": hw_isr_delta,
                "fired_delta": fired_delta,
                "router_deliv_delta": router_deliv_delta,
                "slot_events_delivered_delta": slot_bh_delta,
                "module_bh_count_delta": bh_delta,
                "module_bh_other": stat_t1["bh_other"],
                "module_last_symbols": stat_t1["syms"],
                "t0_route": r0,
                "t1_route": r1,
                "stat_t0": stat_t0,
                "stat_t1": stat_t1,
                "slot_events_lost_t1": t1_slot_lost,
            }
        else:
            rmt_evidence = {
                "status": "FAILED",
                "reason": "RMT_TX route missing, duplicated, or changed (route_id/slot/gen) between t0 and t1",
                "t0_route": r0,
                "t1_rmt_routes": t1_rmt_routes,
                "stat_t1": stat_t1,
            }
        rep.record("l2_rmt_hw_isr_same_route_bh_verified", rmt_ok, rmt_evidence)

        t1_gdma = [r for r in irqs_t1["routes"] if r["source"] == "GDMA"]
        gdma_any = sum(r["fired"] + r["hw_isr"] + r["task"] + r["sim"] for r in t1_gdma)
        gdma_not_falsely_inc = (len(t1_gdma) == 0 and gdma_any == 0)
        gdma_evidence = {
            "status": "UNVERIFIED_NON_DMA_PATH" if gdma_not_falsely_inc else "FAILED_FALSE_GDMA_INCREMENT",
            "not_falsely_incremented": gdma_not_falsely_inc,
            "routes_t1": t1_gdma,
            "reason": (
                "ESP32-S31 RMT operates with flags.with_dma=0; GDMA completion IRQ is NOT exercised "
                "(explicitly UNVERIFIED) and MUST remain zero during non-DMA RMT TX."
            ),
        }
        rep.record("l2_rmt_gdma_not_falsely_incremented", gdma_not_falsely_inc, gdma_evidence)

        # 9. Strictly named RAM-only unload (`rmt_irq_probe`)
        ok_u, msg_u = session.mdlc_unload(PROBE_RUNTIME_NAME)
        rep.record("l2_rmt_named_unload", ok_u, {"module": PROBE_RUNTIME_NAME, "msg": msg_u})
        probe_loaded = False

        # 10. Post-unload reclamation: 0 active IRQ routes, empty slots/services, clean heap, store unchanged
        raw_irqs_end = session.console_cmd("irqs")
        rep.log_raw("irqs_end", raw_irqs_end)
        irqs_end = parse_irqs_output(raw_irqs_end)
        rep.record(
            "l2_rmt_end_irqs_reclaimed",
            irqs_end["ok"] is True and irqs_end["active_routes"] == 0 and len(irqs_end["routes"]) == 0,
            irqs_end,
        )

        raw_slots_end = session.console_cmd("slots")
        raw_svcs_end = session.console_cmd("services")
        rep.log_raw("slots_end", raw_slots_end)
        rep.log_raw("services_end", raw_svcs_end)
        ok_sl, reason_sl = validate_console_command_output("slots", raw_slots_end)
        ok_sv, reason_sv = validate_console_command_output("services", raw_svcs_end)
        rep.record(
            "l2_rmt_end_console_summaries_valid",
            ok_sl and ok_sv,
            {"slots": reason_sl, "services": reason_sv},
        )

        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        schema_end = validate_kernel_json_schema(js_end)
        rep.record("l2_rmt_end_json_schema_valid", len(schema_end) == 0, {"errors": schema_end})

        clean_end, clean_end_detail = _check_clean_runtime_state(js_end)
        rep.record("l2_rmt_end_runtime_clean", clean_end, clean_end_detail)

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
            "l2_rmt_uptime_and_hb_monotonic",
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
            "l2_rmt_end_heap_verified",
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
            "l2_rmt_end_store_crc_unchanged",
            end_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "end": end_store},
        )

    except Exception as exc:
        error_text = str(exc)
        if probe_loaded:
            cleanup_info, cleanup_errs = _cleanup_probe_module()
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
        "schema_version": "k5.9-k-l2-rmt-irq-v1",
        "hil_verified": (mode == "HIL" and all_checks_ok),
        "hil_l2_rmt_irq_accepted": hil_accepted,
        "acceptance_verdict": verdict,
        "allowed_modules": [PROBE_MODULE_STEM],
        "module": module_meta,
        "tx_rounds_target": tx_rounds,
        "tx_calls_completed": completed_tx_calls,
        "failed_tx_call_index": failed_tx_call_index,
        "irq_wait_s": irq_wait_s,
        "tx_cmd_ms": summarize_distribution(tx_cmd_ms_list),
        "rmt_tx_evidence": rmt_evidence,
        "gdma_evidence": gdma_evidence,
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
        description="K5.9-K Independent Reversible L2 RMT TX-Done Hardware IRQ Verification"
    )
    ap.add_argument(
        "--build-only",
        action="store_true",
        help="Offline-only: compile & pack rmt_irq_probe.mdl into --modules-dir and exit (never opens serial)",
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--tx-rounds", type=int, default=DEFAULT_TX_ROUNDS)
    ap.add_argument("--irq-wait-s", type=float, default=DEFAULT_IRQ_WAIT_S)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=REPO_ROOT / "mdl" / "build_rv32")
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    args = ap.parse_args(argv)

    if args.build_only:
        manifest = build_rmt_irq_probe_mdl(args.modules_dir)
        m = manifest["module"]
        print(
            f"[L2_RMT_IRQ][BUILD] OK {m['file']} size={m['size_bytes']}B "
            f"crc32={m['header_crc32']} sha256={m['sha256'][:12]} "
            f"evt_off={m['evt_off']} res={m['res_count']} -> {m['path']}"
        )
        return 0

    # Gate 0: Bounded parameters BEFORE precondition or serial open
    if not (1 <= args.tx_rounds <= MAX_TX_ROUNDS):
        print(f"[L2_RMT_IRQ] REFUSED: --tx-rounds {args.tx_rounds} out of range [1, {MAX_TX_ROUNDS}].")
        return 2
    if not (0.0 <= args.irq_wait_s <= MAX_IRQ_WAIT_S):
        print(f"[L2_RMT_IRQ] REFUSED: --irq-wait-s {args.irq_wait_s} out of range [0.0, {MAX_IRQ_WAIT_S}].")
        return 2

    # Gate 1: Fail-closed pre-serial L1 HIL evidence-chain & probe binary verification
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
        probe_path = find_built_mdl(REPO_ROOT, PROBE_MODULE_STEM, args.modules_dir)
        verify_probe_mdl_binary(probe_path)
    except Exception as exc:
        out_path = args.evidence_dir / "hil_l2_rmt_irq_report.json"
        _atomic_write_json(
            out_path,
            {
                "schema_version": "k5.9-k-l2-rmt-irq-v1",
                "stage": "L2_RMT_IRQ",
                "port": args.port,
                "mode": "HIL",
                "run_id": args.run_id,
                "device_mac": args.device_mac,
                "passed": False,
                "hil_verified": False,
                "hil_l2_rmt_irq_accepted": False,
                "acceptance_verdict": "PRECONDITION_FAILED",
                "error": str(exc),
                "checks": [],
                "finished_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
        print(f"[L2_RMT_IRQ] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        report = run_l2_rmt_irq(
            sess,
            args.evidence_dir,
            tx_rounds=args.tx_rounds,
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
        f"[L2_RMT_IRQ] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"hil_l2_rmt_irq_accepted={report['hil_l2_rmt_irq_accepted']} "
        f"tx={report['tx_calls_completed']}/{report['tx_rounds_target']} "
        f"rmt_tx={report['rmt_tx_evidence'].get('status')} "
        f"gdma={report['gdma_evidence'].get('status')} "
        f"error={report['error']!r}"
    )
    return 0 if report["hil_l2_rmt_irq_accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
