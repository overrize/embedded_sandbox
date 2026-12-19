#!/usr/bin/env python3
"""K5.9-I Independent Non-Destructive RAM-Only 1000-Round Acceptance Script.

Separate from L2 (which injects watchdog hang faults and remains untouched with
full thresholds), this entrypoint verifies sustained non-destructive RAM-only
load -> execute (`k01`) -> named unload stability without resetting the board
or touching persisted user applications in `mdl_store`.

Strict Preconditions (fail-closed BEFORE opening serial port in HIL mode):
  1. Requires passing `hil_l1_report.json` with matching mode (`HIL`), `run_id`,
     `device_mac`, and `firmware.app_elf_sha256` (MOCK evidence strictly rejected).
  2. Live device pre-flight check MUST confirm:
     - Strict kernel JSON schema valid & `app_elf_sha256` matches L1
     - `safe_boot == True`, `auto_restore == False`, `persist_write == False`
     - Empty `slots`, empty `services`, `rpc_pool.in_use == 0`,
       `deferred_reclaim.pending == 0`, `deferred_reclaim.in_slot_retiring == 0`
     - `persist_bank` & `persisted_modules` (names, sizes, CRCs) identical to L1
  3. Built RV32 `k01_bench.mdl` passes binary header & payload CRC32 check.

Per-Round Execution:
  - RAM-only load (`persist=False`, NEVER `persist=True`)
  - Execute `k01` & validate strictly via `validate_k01_command_output`
    (positive `p50 == cmd_ret`, `fail == 0`, exact `trials`, monotonic cycles)
  - Strictly named RAM-only unload (`mdlc_unload("k01_bench")`, NEVER unload-all / `--forget`)
  - Stream every round to `ram1000_rounds.jsonl` + periodic atomic progress
    checkpoint `ram1000_checkpoint.json`
  - Fail-first: stop immediately on the first error, clean up ONLY this round's
    `k01_bench` (if loaded), verify residual state & `mdl_store` integrity.

Strict Acceptance Boundaries:
  - Short runs (`rounds < 1000`) NEVER count as 1000-round pass (`full_1000_rounds_completed=False`,
    `hil_1000_accepted=False`); CLI requires explicit `--allow-short-run` for `--rounds < 1000`.
  - `MOCK` mode NEVER poses as `HIL` (`hil_1000_accepted=False`, `hil_verified=False`).
  - Missing metrics are explicitly marked `"UNVERIFIED"` (never fabricated).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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
    VALID_READ_MODES,
    KernelSession,
    SerialKernelSession,
    StageReport,
    find_built_mdl,
    git_head_info,
    require_prior_stage,
    snapshot_persisted,
    validate_k01_command_output,
    validate_kernel_json_schema,
)

REQUIRED_FULL_ROUNDS = 1000
TARGET_MODULE_NAME = "k01_bench"
K01_SPEC = next(s for s in L1_MODULE_SPECS if s.file_stem == TARGET_MODULE_NAME)

HEAP_METRIC_KEYS: tuple[tuple[str, str], ...] = (
    ("iram", "free_bytes"),
    ("iram", "largest_block_bytes"),
    ("dram", "free_bytes"),
    ("dram", "largest_block_bytes"),
    ("dma", "free_bytes"),
    ("psram", "free_bytes"),
    ("psram", "largest_block_bytes"),
)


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
        return {"count": 0, "min": None, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "min": round(float(ordered[0]), 3),
        "p50": percentile_linear(ordered, 50.0),
        "p95": percentile_linear(ordered, 95.0),
        "p99": percentile_linear(ordered, 99.0),
        "max": round(float(ordered[-1]), 3),
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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
    """Extract required memory metrics; mark any missing/non-int field explicitly 'UNVERIFIED'."""
    mr = js.get("memory_regions")
    out: dict[str, int | str] = {}
    missing: list[str] = []
    for reg, field in HEAP_METRIC_KEYS:
        key = f"{reg}_{field}"
        val = None
        if isinstance(mr, dict) and isinstance(mr.get(reg), dict):
            val = mr[reg].get(field)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
        else:
            out[key] = "UNVERIFIED"
            missing.append(f"memory_regions.{reg}.{field}")
    return out, missing


def _extract_uptime_and_hb(js: dict[str, Any]) -> tuple[int | str, int | str, list[str]]:
    missing: list[str] = []
    up = js.get("uptime_ms")
    if not (isinstance(up, int) and not isinstance(up, bool) and up >= 0):
        up = "UNVERIFIED"
        missing.append("uptime_ms")
    hb_ticks: int | str = "UNVERIFIED"
    hb = js.get("heartbeat_1khz")
    if isinstance(hb, dict):
        t = hb.get("ticks")
        if isinstance(t, int) and not isinstance(t, bool) and t >= 0:
            hb_ticks = t
        else:
            missing.append("heartbeat_1khz.ticks")
    else:
        missing.append("heartbeat_1khz")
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


def _compute_verdict(
    *,
    mode: str,
    target_rounds: int,
    completed_rounds: int,
    failed_rounds: int,
    all_checks_passed: bool,
) -> tuple[bool, bool, str]:
    full_1000 = (
        target_rounds >= REQUIRED_FULL_ROUNDS
        and completed_rounds >= REQUIRED_FULL_ROUNDS
        and failed_rounds == 0
    )
    if not all_checks_passed or failed_rounds > 0 or completed_rounds != target_rounds:
        return full_1000, False, "FAILED"
    if mode == "HIL":
        if full_1000:
            return True, True, "HIL_1000_PASS"
        return False, False, "HIL_SHORT_RUN_NOT_1000"
    if full_1000:
        return True, False, "MOCK_1000_NOT_HIL"
    return False, False, "MOCK_SHORT_RUN_NOT_HIL"


def run_ram1000(
    session: KernelSession,
    evidence_dir: Path,
    *,
    rounds: int = REQUIRED_FULL_ROUNDS,
    k01_trials: int = 100,
    checkpoint_every: int = 50,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    out_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
    verify_module_header: bool = True,
) -> dict[str, Any]:
    """Execute independent non-destructive RAM-only K01 endurance rounds.

    Returns the structured report dict (also written to `hil_ram1000_report.json`).
    """
    if rounds < 1:
        raise ValueError(f"rounds must be >= 1, got {rounds}")
    if not (4 <= k01_trials <= 200):
        raise ValueError(f"k01_trials must be in [4, 200], got {k01_trials}")
    if checkpoint_every < 1:
        raise ValueError(f"checkpoint_every must be >= 1, got {checkpoint_every}")

    artifact_dir = out_dir if out_dir is not None else evidence_dir
    artifact_dir.mkdir(parents=True, exist_ok=True)
    out_path = artifact_dir / "hil_ram1000_report.json"
    rounds_jsonl_path = artifact_dir / "ram1000_rounds.jsonl"
    checkpoint_path = artifact_dir / "ram1000_checkpoint.json"

    rep = StageReport(
        stage="RAM1000",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    loaded_this_round = False
    completed_rounds = 0
    failed_rounds = 0
    first_failure_round: int | None = None
    load_ms_list: list[float] = []
    cmd_ms_list: list[float] = []
    unload_ms_list: list[float] = []
    total_ms_list: list[float] = []
    k01_p50_list: list[float] = []

    l1_persisted_snapshot: dict[str, Any] | None = None
    start_heap: dict[str, int | str] = {}
    min_heap: dict[str, int | str] = {}
    end_heap: dict[str, int | str] = {}
    missing_metrics: set[str] = set()
    start_uptime_ms: int | str = "UNVERIFIED"
    end_uptime_ms: int | str = "UNVERIFIED"
    prev_uptime_ms: int | None = None
    board_reset_detected = False
    start_hb_ticks: int | str = "UNVERIFIED"
    end_hb_ticks: int | str = "UNVERIFIED"
    module_meta: dict[str, Any] = {}
    cleanup_info: dict[str, Any] | None = None
    probed_rounds: list[int] = []

    def _cleanup_current_round() -> tuple[dict[str, Any], list[str]]:
        nonlocal loaded_this_round
        info: dict[str, Any] = {
            "module": TARGET_MODULE_NAME,
            "unload_attempted": False,
            "unload_ok": None,
            "unload_msg": "",
            "residual_clean": None,
            "persisted_unchanged": None,
        }
        errs: list[str] = []
        if loaded_this_round:
            info["unload_attempted"] = True
            try:
                ok_u, msg_u = session.mdlc_unload(TARGET_MODULE_NAME)
                info["unload_ok"] = ok_u
                info["unload_msg"] = msg_u
                if ok_u:
                    loaded_this_round = False
                else:
                    errs.append(f"cleanup named unload '{TARGET_MODULE_NAME}' failed: {msg_u!r}")
            except Exception as uexc:
                info["unload_ok"] = False
                info["unload_msg"] = str(uexc)
                errs.append(f"cleanup named unload '{TARGET_MODULE_NAME}' raised: {uexc}")
        try:
            js_after = session.query_json()
            clean_ok, clean_detail = _check_clean_runtime_state(js_after)
            info["residual_clean"] = clean_ok
            info["residual_detail"] = clean_detail
            if not clean_ok:
                errs.append(f"residual state not clean after cleanup: {clean_detail!r}")
            if l1_persisted_snapshot is not None:
                after_snap = snapshot_persisted(js_after)
                info["persisted_unchanged"] = (after_snap == l1_persisted_snapshot)
                if not info["persisted_unchanged"]:
                    errs.append("mdl_store persisted snapshot changed during failure cleanup!")
        except Exception as qexc:
            errs.append(f"post-cleanup json query failed: {qexc}")
        return info, errs

    def _update_watermarks(hmap: dict[str, int | str]) -> None:
        for k, v in hmap.items():
            if v == "UNVERIFIED":
                min_heap[k] = "UNVERIFIED"
            elif k not in min_heap or min_heap[k] == "UNVERIFIED":
                min_heap[k] = v
            else:
                assert isinstance(min_heap[k], int) and isinstance(v, int)
                if v < min_heap[k]:
                    min_heap[k] = v

    error_text = ""
    try:
        # 1. Strict same-device / same-firmware / same-run L1 precondition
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
        l1_persisted_snapshot = _extract_l1_persisted_snapshot(l1)
        rep.precondition_checked = (
            f"L1 PASSED (mode={mode} run_id={rep.run_id} mac={rep.device_mac} elf={expected_sha})"
        )

        # 2. Load & verify k01_bench.mdl before touching device
        k01_path = find_built_mdl(REPO_ROOT, TARGET_MODULE_NAME, modules_dir)
        k01_bytes = k01_path.read_bytes()
        if verify_module_header:
            module_meta = verify_mdl_against_spec(k01_path, K01_SPEC)
        else:
            module_meta = {
                "file": k01_path.name,
                "size_bytes": len(k01_bytes),
                "sha256": hashlib.sha256(k01_bytes).hexdigest(),
                "header_crc32": "0x00000000",
                "module_name": TARGET_MODULE_NAME,
                "cmd_name": "k01",
            }
        rep.record("k01_module_artifact_valid", True, module_meta)

        # 3. Pre-round live state gate: extract metrics first (marking any missing field 'UNVERIFIED')
        js_start = session.query_json()
        rep.log_raw("json_start", js_start)
        start_heap, miss_h0 = _extract_heap_metrics(js_start)
        start_uptime_ms, start_hb_ticks, miss_u0 = _extract_uptime_and_hb(js_start)
        missing_metrics.update(miss_h0)
        missing_metrics.update(miss_u0)
        _update_watermarks(start_heap)
        if isinstance(start_uptime_ms, int):
            prev_uptime_ms = start_uptime_ms

        schema_errs = validate_kernel_json_schema(js_start)
        rep.record(
            "ram1000_start_json_schema_valid",
            len(schema_errs) == 0 and len(miss_h0) == 0 and len(miss_u0) == 0,
            {"errors": schema_errs, "missing_metrics": sorted(set(miss_h0) | set(miss_u0))},
        )
        rep.firmware = {
            "build": js_start["build"],
            "kernel_profile": js_start["kernel_profile"],
            "app_elf_sha256": js_start["app_elf_sha256"],
        }
        rep.record(
            "ram1000_firmware_matches_l1",
            js_start["app_elf_sha256"].lower() == expected_sha.lower(),
            {"actual": js_start["app_elf_sha256"], "expected": expected_sha},
        )
        rep.record(
            "ram1000_safe_boot_readonly_active",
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
        rep.record("ram1000_start_slots_and_resources_clean", clean_start, clean_start_detail)

        start_store = snapshot_persisted(js_start)
        rep.record(
            "ram1000_start_store_matches_l1",
            start_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "start": start_store},
        )

        cmd_str = "k01" if k01_trials == 100 else f"k01 {k01_trials}"
        mod_crc32 = module_meta.get("header_crc32", "UNVERIFIED")

        # 4. Per-round RAM-only loop with streaming JSONL & atomic checkpoints (fail-first!)
        with rounds_jsonl_path.open("w", encoding="utf-8") as jf:
            for r in range(1, rounds + 1):
                t_round0 = time.perf_counter()
                row: dict[str, Any] = {
                    "round": r,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "module_name": TARGET_MODULE_NAME,
                    "module_crc32": mod_crc32,
                    "persist": False,
                    "load_ms": None,
                    "cmd_ms": None,
                    "unload_ms": None,
                    "round_total_ms": None,
                    "k01_trials": None,
                    "k01_fail": None,
                    "k01_min_cyc": None,
                    "k01_p50_cyc": None,
                    "k01_p95_cyc": None,
                    "k01_max_cyc": None,
                    "k01_cmd_ret": None,
                    "checkpoint_probed": False,
                    "uptime_ms": None,
                    "heartbeat_ticks": None,
                    "heap": None,
                    "ok": False,
                    "error": "",
                }

                # 4a. RAM-only load (persist=False ALWAYS)
                t0 = time.perf_counter()
                ok_load, msg_load = session.mdlc_load(k01_bytes, persist=False)
                row["load_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
                if not ok_load:
                    row["round_total_ms"] = round((time.perf_counter() - t_round0) * 1000.0, 3)
                    row["error"] = f"round {r} mdlc_load failed: {msg_load!r}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    failed_rounds += 1
                    first_failure_round = r
                    raise RuntimeError(row["error"])
                loaded_this_round = True

                # 4b. Execute k01 & strict K01 validation
                t1 = time.perf_counter()
                out = session.console_cmd(cmd_str)
                row["cmd_ms"] = round((time.perf_counter() - t1) * 1000.0, 3)
                ok_k01, reason_k01, parsed = validate_k01_command_output(out, expected_trials=k01_trials)
                if parsed is not None:
                    row["k01_trials"] = parsed["trials"]
                    row["k01_fail"] = parsed["fail"]
                    row["k01_min_cyc"] = parsed["min"]
                    row["k01_p50_cyc"] = parsed["p50"]
                    row["k01_p95_cyc"] = parsed["p95"]
                    row["k01_max_cyc"] = parsed["max"]
                    row["k01_cmd_ret"] = parsed["cmd_ret"]
                if not ok_k01:
                    row["round_total_ms"] = round((time.perf_counter() - t_round0) * 1000.0, 3)
                    row["error"] = f"round {r} k01 validation failed: {reason_k01} (raw={out.strip()!r})"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    failed_rounds += 1
                    first_failure_round = r
                    raise RuntimeError(row["error"])

                # 4c. Strictly named RAM-only unload
                t2 = time.perf_counter()
                ok_unload, msg_unload = session.mdlc_unload(TARGET_MODULE_NAME)
                row["unload_ms"] = round((time.perf_counter() - t2) * 1000.0, 3)
                if not ok_unload:
                    row["round_total_ms"] = round((time.perf_counter() - t_round0) * 1000.0, 3)
                    row["error"] = f"round {r} named mdlc_unload('{TARGET_MODULE_NAME}') failed: {msg_unload!r}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    failed_rounds += 1
                    first_failure_round = r
                    raise RuntimeError(row["error"])
                loaded_this_round = False

                row["round_total_ms"] = round((time.perf_counter() - t_round0) * 1000.0, 3)

                # 4d. Periodic / boundary checkpoint health probe
                should_probe = (r == 1) or (r == rounds) or (r % checkpoint_every == 0)
                if should_probe:
                    js_chk = session.query_json()
                    row["checkpoint_probed"] = True
                    probed_rounds.append(r)

                    chk_schema_errs = validate_kernel_json_schema(js_chk)
                    if chk_schema_errs:
                        row["error"] = f"round {r} checkpoint json schema invalid: {chk_schema_errs}"
                        jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                        jf.flush()
                        failed_rounds += 1
                        first_failure_round = r
                        raise RuntimeError(row["error"])

                    chk_up, chk_hb, miss_u = _extract_uptime_and_hb(js_chk)
                    chk_heap, miss_h = _extract_heap_metrics(js_chk)
                    missing_metrics.update(miss_u)
                    missing_metrics.update(miss_h)
                    _update_watermarks(chk_heap)
                    row["uptime_ms"] = chk_up
                    row["heartbeat_ticks"] = chk_hb
                    row["heap"] = chk_heap

                    if isinstance(chk_up, int):
                        if prev_uptime_ms is not None and chk_up < prev_uptime_ms:
                            board_reset_detected = True
                            row["error"] = (
                                f"round {r} board reset detected: uptime_ms dropped "
                                f"from {prev_uptime_ms} to {chk_up}"
                            )
                            jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                            jf.flush()
                            failed_rounds += 1
                            first_failure_round = r
                            raise RuntimeError(row["error"])
                        prev_uptime_ms = chk_up

                    if not (
                        js_chk["safe_boot"] is True
                        and js_chk["auto_restore"] is False
                        and js_chk["persist_write"] is False
                    ):
                        row["error"] = f"round {r} SAFE_BOOT flags changed mid-run!"
                        jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                        jf.flush()
                        failed_rounds += 1
                        first_failure_round = r
                        raise RuntimeError(row["error"])

                    chk_clean, chk_clean_detail = _check_clean_runtime_state(js_chk)
                    if not chk_clean:
                        row["error"] = f"round {r} post-unload state not clean: {chk_clean_detail!r}"
                        jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                        jf.flush()
                        failed_rounds += 1
                        first_failure_round = r
                        raise RuntimeError(row["error"])

                    if snapshot_persisted(js_chk) != l1_persisted_snapshot:
                        row["error"] = f"round {r} mdl_store persisted snapshot drifted from L1!"
                        jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                        jf.flush()
                        failed_rounds += 1
                        first_failure_round = r
                        raise RuntimeError(row["error"])

                    _atomic_write_json(
                        checkpoint_path,
                        {
                            "stage": "RAM1000",
                            "mode": mode,
                            "run_id": rep.run_id,
                            "target_rounds": rounds,
                            "completed_rounds": r,
                            "uptime_ms": chk_up,
                            "heartbeat_ticks": chk_hb,
                            "heap": chk_heap,
                            "min_heap_watermarks": dict(min_heap),
                            "timestamp_utc": row["timestamp_utc"],
                        },
                    )

                row["ok"] = True
                jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                jf.flush()

                completed_rounds += 1
                load_ms_list.append(float(row["load_ms"]))
                cmd_ms_list.append(float(row["cmd_ms"]))
                unload_ms_list.append(float(row["unload_ms"]))
                total_ms_list.append(float(row["round_total_ms"]))
                assert parsed is not None
                k01_p50_list.append(float(parsed["p50"]))

        rep.record(
            "ram1000_rounds_executed_zero_failures",
            completed_rounds == rounds and failed_rounds == 0,
            {"target_rounds": rounds, "completed_rounds": completed_rounds, "failed_rounds": failed_rounds},
        )

        # 5. Final end-state verification (extract metrics first so missing fields show 'UNVERIFIED')
        js_end = session.query_json()
        rep.log_raw("json_end", js_end)
        end_heap, miss_he = _extract_heap_metrics(js_end)
        end_uptime_ms, end_hb_ticks, miss_ue = _extract_uptime_and_hb(js_end)
        missing_metrics.update(miss_he)
        missing_metrics.update(miss_ue)
        _update_watermarks(end_heap)

        end_schema_errs = validate_kernel_json_schema(js_end)
        rep.record(
            "ram1000_end_json_schema_valid",
            len(end_schema_errs) == 0 and len(miss_he) == 0 and len(miss_ue) == 0,
            {"errors": end_schema_errs, "missing_metrics": sorted(set(miss_he) | set(miss_ue))},
        )

        if isinstance(end_uptime_ms, int) and prev_uptime_ms is not None and end_uptime_ms < prev_uptime_ms:
            board_reset_detected = True

        uptime_ok = (
            not board_reset_detected
            and isinstance(start_uptime_ms, int)
            and isinstance(end_uptime_ms, int)
            and end_uptime_ms >= start_uptime_ms
        )
        rep.record(
            "ram1000_uptime_monotonic_no_reset",
            uptime_ok,
            {
                "start_uptime_ms": start_uptime_ms,
                "end_uptime_ms": end_uptime_ms,
                "uptime_delta_ms": (
                    (end_uptime_ms - start_uptime_ms)
                    if isinstance(start_uptime_ms, int) and isinstance(end_uptime_ms, int)
                    else "UNVERIFIED"
                ),
                "start_hb_ticks": start_hb_ticks,
                "end_hb_ticks": end_hb_ticks,
                "board_reset_detected": board_reset_detected,
            },
        )

        clean_end, clean_end_detail = _check_clean_runtime_state(js_end)
        rep.record("ram1000_end_slots_and_resources_clean", clean_end, clean_end_detail)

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
            "ram1000_heap_watermarks_verified",
            len(missing_metrics) == 0 and len(heap_violations) == 0,
            {
                "start": start_heap,
                "min_observed": min_heap,
                "end": end_heap,
                "delta_end_minus_start": heap_deltas,
                "max_allowed_free_drop_bytes": max_heap_drift_bytes,
                "missing_metrics": sorted(missing_metrics),
                "violations": heap_violations,
            },
        )

        end_store = snapshot_persisted(js_end)
        rep.record(
            "ram1000_end_store_crc_unchanged",
            end_store == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "end": end_store},
        )

    except Exception as exc:
        error_text = str(exc)
        if loaded_this_round or first_failure_round is not None:
            cleanup_info, cleanup_errs = _cleanup_current_round()
            rep.log_raw("cleanup_on_failure", cleanup_info)
            if cleanup_errs:
                error_text = f"{error_text} | cleanup_errors={cleanup_errs}"
        # Record checkpoint reflecting exact fail-first stopping point
        if rounds_jsonl_path.exists():
            _atomic_write_json(
                checkpoint_path,
                {
                    "stage": "RAM1000",
                    "mode": mode,
                    "run_id": rep.run_id,
                    "target_rounds": rounds,
                    "completed_rounds": completed_rounds,
                    "failed_rounds": failed_rounds,
                    "first_failure_round": first_failure_round,
                    "error": error_text,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                },
            )

    all_checks_ok = (error_text == "") and len(rep.checks) > 0 and all(c["passed"] for c in rep.checks)
    full_1000, hil_1000_accepted, verdict = _compute_verdict(
        mode=mode,
        target_rounds=rounds,
        completed_rounds=completed_rounds,
        failed_rounds=failed_rounds,
        all_checks_passed=all_checks_ok,
    )

    rep.passed = all_checks_ok
    rep.error = error_text
    rep.finished_utc = datetime.now(timezone.utc).isoformat()

    report_dict: dict[str, Any] = {
        **rep.__dict__,
        "schema_version": "k5.9-i-ram1000-v1",
        "read_mode": getattr(session, "read_mode", "unknown"),
        "hil_verified": (mode == "HIL" and all_checks_ok),
        "full_1000_rounds_completed": full_1000,
        "hil_1000_accepted": hil_1000_accepted,
        "acceptance_verdict": verdict,
        "target_rounds": rounds,
        "required_full_rounds": REQUIRED_FULL_ROUNDS,
        "completed_rounds": completed_rounds,
        "failed_rounds": failed_rounds,
        "first_failure_round": first_failure_round,
        "k01_trials_per_round": k01_trials,
        "checkpoint_every": checkpoint_every,
        "probed_rounds_count": len(probed_rounds),
        "module": module_meta,
        "timing_ms": {
            "load_ms": summarize_distribution(load_ms_list),
            "cmd_ms": summarize_distribution(cmd_ms_list),
            "unload_ms": summarize_distribution(unload_ms_list),
            "round_total_ms": summarize_distribution(total_ms_list),
        },
        "k01_p50_cycles": summarize_distribution(k01_p50_list),
        "metrics_summary": {
            "start_uptime_ms": start_uptime_ms,
            "end_uptime_ms": end_uptime_ms,
            "board_reset_detected": board_reset_detected,
            "start_hb_ticks": start_hb_ticks,
            "end_hb_ticks": end_hb_ticks,
            "start_heap": start_heap,
            "min_heap_watermarks": min_heap,
            "end_heap": end_heap,
            "missing_metrics": sorted(missing_metrics),
        },
        "cleanup_on_failure": cleanup_info,
        "artifacts": {
            "rounds_jsonl": str(rounds_jsonl_path),
            "rounds_jsonl_sha256": _sha256_file(rounds_jsonl_path) if rounds_jsonl_path.exists() else None,
            "checkpoint_json": str(checkpoint_path),
        },
    }
    _atomic_write_json(out_path, report_dict)
    return report_dict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-I Independent Non-Destructive RAM-Only 1000-Round Acceptance (k01_bench)"
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--rounds", type=int, default=REQUIRED_FULL_ROUNDS)
    ap.add_argument(
        "--allow-short-run",
        action="store_true",
        help="Explicitly allow --rounds < 1000 for diagnostics (NEVER counts as 1000-round acceptance)",
    )
    ap.add_argument("--k01-trials", type=int, default=100)
    ap.add_argument("--checkpoint-every", type=int, default=50)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Optional isolated output directory (reads L1 from --evidence-dir without overwriting it)",
    )
    ap.add_argument("--read-mode", choices=VALID_READ_MODES, default="adaptive")
    args = ap.parse_args(argv)

    # Gate 0: Refuse accidental short runs unless explicitly acknowledged
    if args.rounds < REQUIRED_FULL_ROUNDS and not args.allow_short_run:
        print(
            f"[RAM1000] REFUSED: --rounds {args.rounds} < {REQUIRED_FULL_ROUNDS}. "
            "Short runs NEVER count as 1000-round acceptance; pass --allow-short-run only for diagnostic smoke."
        )
        return 2

    # Gate 1: Pre-serial fail-closed L1 HIL evidence-chain check (NEVER open COM7 without valid HIL L1!)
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
        k01_path = find_built_mdl(REPO_ROOT, TARGET_MODULE_NAME, args.modules_dir)
        verify_mdl_against_spec(k01_path, K01_SPEC)
    except Exception as exc:
        out_path = args.evidence_dir / "hil_ram1000_report.json"
        _atomic_write_json(
            out_path,
            {
                "schema_version": "k5.9-i-ram1000-v1",
                "stage": "RAM1000",
                "port": args.port,
                "mode": "HIL",
                "run_id": args.run_id,
                "device_mac": args.device_mac,
                "passed": False,
                "hil_verified": False,
                "full_1000_rounds_completed": False,
                "hil_1000_accepted": False,
                "acceptance_verdict": "PRECONDITION_FAILED",
                "target_rounds": args.rounds,
                "required_full_rounds": REQUIRED_FULL_ROUNDS,
                "completed_rounds": 0,
                "failed_rounds": 0,
                "error": str(exc),
                "checks": [],
                "finished_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
        print(f"[RAM1000] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    sess = SerialKernelSession(port=args.port, baud=args.baud, read_mode=args.read_mode)
    try:
        report = run_ram1000(
            sess,
            args.evidence_dir,
            rounds=args.rounds,
            k01_trials=args.k01_trials,
            checkpoint_every=args.checkpoint_every,
            max_heap_drift_bytes=args.max_heap_drift_bytes,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            modules_dir=args.modules_dir,
            out_dir=args.out_dir,
            port=args.port,
            mode="HIL",
        )
    finally:
        sess.close()

    print(
        f"[RAM1000] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"hil_1000_accepted={report['hil_1000_accepted']} "
        f"completed={report['completed_rounds']}/{report['target_rounds']} error={report['error']!r}"
    )
    return 0 if report["hil_1000_accepted"] else (0 if (args.allow_short_run and report["passed"]) else 1)


if __name__ == "__main__":
    sys.exit(main())
