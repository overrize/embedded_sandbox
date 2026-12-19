#!/usr/bin/env python3
"""K5.9-L Independent Same-Board K01 RAM Load A/B Benchmark (legacy vs adaptive).

Measures and strictly separates THREE distinct latency scopes without modifying
firmware, persisted user apps, or existing L1/L2/RAM1000 evidence:
  1. Host transport & load round-trip (`host_load_ms` = `tx_write_flush_ms` +
     `rx_wait_ms`, alongside `theoretical_min_wire_ms` at configured baud).
  2. Board-side load latency (`board_load_us` / `board_load_ms`), read directly
     from live ESP32-S31 `json["slots"][k01_bench]["load_us"]` (relocation +
     `module_init()` only; marked `"UNVERIFIED"` if missing).
  3. Save-to-effective latency (`save_to_effective_status =
     "NOT_MEASURED_IN_RAM_LOAD_AB"`): explicitly NOT conflated with RAM load
     (includes file save -> debounce -> compile/pack -> mock -> serial push ->
     readback, measured separately via `watch-e2e`).

Evidence Isolation & Safety Gates:
  - Reads L1 HIL precondition strictly read-only from `--evidence-dir`.
  - Writes each A/B invocation into a fresh, unique isolated run directory
    under `--out-dir` (`ab_<UTC>_<id>/{legacy,adaptive}/rounds.jsonl` +
    `k01_load_ab_report.json`); NEVER overwrites L1 or prior run evidence.
  - Pre-serial fail-closed L1 HIL gate (same device MAC, same firmware ELF
    SHA256, same run_id; MOCK strictly rejected) & `k01_bench.mdl` header check.
  - Read-only `SAFE_BOOT`, empty runtime/IRQ/deferred_reclaim, `mdl_store` CRC
    verified before and after BOTH arms.
  - RAM-only (`persist=False`) load of `k01_bench` ONLY; fail-first + strictly
    named `mdlc_unload("k01_bench")` cleanup on any error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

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
    validate_k01_command_output,
    validate_kernel_json_schema,
)
from run_hil_l2_irq_rpc import parse_irqs_output  # noqa: E402
from run_hil_ram1000 import (  # noqa: E402
    HEAP_METRIC_KEYS,
    K01_SPEC,
    TARGET_MODULE_NAME,
    _atomic_write_json,
    _check_clean_runtime_state,
    _extract_heap_metrics,
    _extract_l1_persisted_snapshot,
    _extract_uptime_and_hb,
    _sha256_file,
    summarize_distribution,
)

DEFAULT_AB_ROUNDS = 20
MAX_AB_ROUNDS = 200
AB_ARM_ORDER: tuple[str, ...] = ("legacy", "adaptive")


def _extract_k01_board_load_us(js: dict[str, Any]) -> int | str:
    for s in js.get("slots") or []:
        if isinstance(s, dict) and s.get("name") == TARGET_MODULE_NAME:
            lu = s.get("load_us")
            if isinstance(lu, int) and not isinstance(lu, bool) and lu >= 0:
                return lu
            return "UNVERIFIED"
    return "UNVERIFIED"


def _run_single_arm(
    *,
    arm_mode: str,
    session: KernelSession,
    arm_dir: Path,
    k01_bytes: bytes,
    k01_crc32: str,
    rounds: int,
    k01_trials: int,
    baud: int,
    l1_elf_sha: str,
    l1_persisted_snapshot: dict[str, Any],
    max_heap_drift_bytes: int,
    rep: StageReport,
) -> dict[str, Any]:
    arm_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = arm_dir / "rounds.jsonl"
    cmd_str = "k01" if k01_trials == 100 else f"k01 {k01_trials}"
    frame_bytes = 9 + len(k01_bytes) + 4  # MDLC header (9B) + payload + CRC32 (4B)
    theoretical_min_wire_ms = round((frame_bytes * 10.0 / float(baud)) * 1000.0, 3)

    # Pre-arm live device gate
    js_start = session.query_json()
    rep.log_raw(f"{arm_mode}_json_start", js_start)
    schema_errs = validate_kernel_json_schema(js_start)
    rep.record(f"ab_{arm_mode}_start_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})
    rep.record(
        f"ab_{arm_mode}_firmware_matches_l1",
        str(js_start["app_elf_sha256"]).lower() == l1_elf_sha,
        {"live": js_start["app_elf_sha256"], "l1": l1_elf_sha},
    )
    rep.record(
        f"ab_{arm_mode}_safe_boot_readonly",
        js_start["safe_boot"] is True
        and js_start["auto_restore"] is False
        and js_start["persist_write"] is False,
        {
            "safe_boot": js_start["safe_boot"],
            "auto_restore": js_start["auto_restore"],
            "persist_write": js_start["persist_write"],
        },
    )
    clean_s, clean_s_detail = _check_clean_runtime_state(js_start)
    rep.record(f"ab_{arm_mode}_start_runtime_clean", clean_s, clean_s_detail)

    irqs_start = parse_irqs_output(session.console_cmd("irqs"))
    rep.record(
        f"ab_{arm_mode}_start_irqs_clean",
        irqs_start["ok"] is True and irqs_start["active_routes"] == 0,
        irqs_start,
    )
    rep.record(
        f"ab_{arm_mode}_start_store_matches_l1",
        snapshot_persisted(js_start) == l1_persisted_snapshot,
        {"l1": l1_persisted_snapshot, "start": snapshot_persisted(js_start)},
    )
    start_heap, miss_sh = _extract_heap_metrics(js_start)
    start_up, start_hb, miss_su = _extract_uptime_and_hb(js_start)

    host_load_ms_list: list[float] = []
    tx_ms_list: list[float] = []
    rx_wait_ms_list: list[float] = []
    read_calls_list: list[float] = []
    board_load_ms_list: list[float] = []
    cmd_ms_list: list[float] = []
    unload_ms_list: list[float] = []
    core_round_ms_list: list[float] = []
    missing_board_load_us = 0
    loaded_now = False
    completed = 0

    try:
        with jsonl_path.open("w", encoding="utf-8") as jf:
            for r in range(1, rounds + 1):
                row: dict[str, Any] = {
                    "arm": arm_mode,
                    "round": r,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "module_name": TARGET_MODULE_NAME,
                    "module_crc32": k01_crc32,
                    "persist": False,
                    "frame_bytes": frame_bytes,
                    "theoretical_min_wire_ms": theoretical_min_wire_ms,
                    "host_load_ms": None,
                    "host_tx_write_flush_ms": None,
                    "host_rx_wait_ms": None,
                    "host_load_read_calls": None,
                    "board_load_us": "UNVERIFIED",
                    "board_load_ms": "UNVERIFIED",
                    "cmd_ms": None,
                    "unload_ms": None,
                    "round_core_ms": None,
                    "k01_p50_cyc": None,
                    "ok": False,
                    "error": "",
                }

                # 1. RAM-only load (persist=False ALWAYS)
                t0 = time.perf_counter()
                ok_ld, msg_ld = session.mdlc_load(k01_bytes, persist=False)
                load_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                row["host_load_ms"] = load_ms
                t_info = getattr(session, "last_mdlc_timing", None)
                if isinstance(t_info, dict) and t_info:
                    row["host_tx_write_flush_ms"] = t_info.get("tx_write_flush_ms")
                    row["host_rx_wait_ms"] = t_info.get("rx_wait_ms")
                    row["host_load_read_calls"] = t_info.get("read_calls")
                if not ok_ld:
                    row["error"] = f"{arm_mode} round {r} mdlc_load failed: {msg_ld!r}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    raise RuntimeError(row["error"])
                loaded_now = True

                # 2. Read live board-side load_us directly from ESP32-S31 slot JSON
                js_loaded = session.query_json()
                b_us = _extract_k01_board_load_us(js_loaded)
                row["board_load_us"] = b_us
                if isinstance(b_us, int):
                    b_ms = round(b_us / 1000.0, 3)
                    row["board_load_ms"] = b_ms
                    board_load_ms_list.append(b_ms)
                else:
                    missing_board_load_us += 1

                # 3. Execute k01 & strictly validate
                t1 = time.perf_counter()
                out_k01 = session.console_cmd(cmd_str)
                cmd_ms = round((time.perf_counter() - t1) * 1000.0, 3)
                row["cmd_ms"] = cmd_ms
                ok_k01, reason_k01, parsed = validate_k01_command_output(out_k01, expected_trials=k01_trials)
                if not ok_k01 or parsed is None:
                    row["error"] = f"{arm_mode} round {r} k01 failed: {reason_k01}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    raise RuntimeError(row["error"])
                row["k01_p50_cyc"] = parsed["p50"]

                # 4. Strictly named RAM-only unload
                t2 = time.perf_counter()
                ok_un, msg_un = session.mdlc_unload(TARGET_MODULE_NAME)
                unload_ms = round((time.perf_counter() - t2) * 1000.0, 3)
                row["unload_ms"] = unload_ms
                if not ok_un:
                    row["error"] = f"{arm_mode} round {r} named unload failed: {msg_un!r}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    raise RuntimeError(row["error"])
                loaded_now = False

                core_ms = round(load_ms + cmd_ms + unload_ms, 3)
                row["round_core_ms"] = core_ms
                row["ok"] = True
                jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                jf.flush()

                completed += 1
                host_load_ms_list.append(load_ms)
                if isinstance(row["host_tx_write_flush_ms"], (int, float)):
                    tx_ms_list.append(float(row["host_tx_write_flush_ms"]))
                if isinstance(row["host_rx_wait_ms"], (int, float)):
                    rx_wait_ms_list.append(float(row["host_rx_wait_ms"]))
                if isinstance(row["host_load_read_calls"], (int, float)):
                    read_calls_list.append(float(row["host_load_read_calls"]))
                cmd_ms_list.append(cmd_ms)
                unload_ms_list.append(unload_ms)
                core_round_ms_list.append(core_ms)
    except Exception:
        if loaded_now:
            try:
                session.mdlc_unload(TARGET_MODULE_NAME)
            except Exception:
                pass
        raise

    # Post-arm verification
    js_end = session.query_json()
    rep.log_raw(f"{arm_mode}_json_end", js_end)
    end_schema = validate_kernel_json_schema(js_end)
    rep.record(f"ab_{arm_mode}_end_json_schema_valid", len(end_schema) == 0, {"errors": end_schema})
    clean_e, clean_e_detail = _check_clean_runtime_state(js_end)
    rep.record(f"ab_{arm_mode}_end_runtime_clean", clean_e, clean_e_detail)
    irqs_end = parse_irqs_output(session.console_cmd("irqs"))
    rep.record(
        f"ab_{arm_mode}_end_irqs_clean",
        irqs_end["ok"] is True and irqs_end["active_routes"] == 0,
        irqs_end,
    )

    end_up, end_hb, miss_eu = _extract_uptime_and_hb(js_end)
    end_heap, miss_eh = _extract_heap_metrics(js_end)
    up_ok = (
        isinstance(start_up, int)
        and isinstance(end_up, int)
        and end_up >= start_up
        and isinstance(start_hb, int)
        and isinstance(end_hb, int)
        and end_hb >= start_hb
    )
    rep.record(
        f"ab_{arm_mode}_uptime_monotonic",
        up_ok,
        {"start_up": start_up, "end_up": end_up, "start_hb": start_hb, "end_hb": end_hb},
    )

    heap_violations: list[str] = []
    for reg, field in HEAP_METRIC_KEYS:
        k = f"{reg}_{field}"
        sv = start_heap.get(k, "UNVERIFIED")
        ev = end_heap.get(k, "UNVERIFIED")
        if isinstance(sv, int) and isinstance(ev, int):
            if field == "free_bytes" and (ev - sv) < -max_heap_drift_bytes:
                heap_violations.append(f"{k} dropped by {sv - ev}B")
        else:
            heap_violations.append(f"{k} is UNVERIFIED")
    rep.record(
        f"ab_{arm_mode}_heap_verified",
        len(miss_sh) == 0 and len(miss_su) == 0 and len(miss_eh) == 0 and len(miss_eu) == 0 and len(heap_violations) == 0,
        {"start": start_heap, "end": end_heap, "violations": heap_violations},
    )
    rep.record(
        f"ab_{arm_mode}_end_store_crc_unchanged",
        snapshot_persisted(js_end) == l1_persisted_snapshot,
        {"l1": l1_persisted_snapshot, "end": snapshot_persisted(js_end)},
    )

    return {
        "read_mode": arm_mode,
        "rounds_completed": completed,
        "frame_bytes": frame_bytes,
        "theoretical_min_wire_ms": theoretical_min_wire_ms,
        "host_load_ms": summarize_distribution(host_load_ms_list),
        "host_tx_write_flush_ms": summarize_distribution(tx_ms_list),
        "host_rx_wait_ms": summarize_distribution(rx_wait_ms_list),
        "host_load_read_calls": summarize_distribution(read_calls_list),
        "board_load_ms": (
            summarize_distribution(board_load_ms_list)
            if board_load_ms_list and missing_board_load_us == 0
            else {"status": "UNVERIFIED", "missing_rounds": missing_board_load_us}
        ),
        "cmd_ms": summarize_distribution(cmd_ms_list),
        "unload_ms": summarize_distribution(unload_ms_list),
        "round_core_ms": summarize_distribution(core_round_ms_list),
        "rounds_jsonl": str(jsonl_path),
        "rounds_jsonl_sha256": _sha256_file(jsonl_path),
    }


def run_k01_load_ab(
    session_factory: Callable[[str], KernelSession],
    evidence_dir: Path,
    out_dir: Path,
    *,
    rounds: int = DEFAULT_AB_ROUNDS,
    k01_trials: int = 100,
    baud: int = 921600,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    modules_dir: Path | None = None,
    port: str = "COM7",
    mode: str = "HIL",
    verify_module_header: bool = True,
) -> dict[str, Any]:
    """Run controlled same-board A/B (`legacy` vs `adaptive`) in an isolated output dir."""
    if not (1 <= rounds <= MAX_AB_ROUNDS):
        raise ValueError(f"rounds must be in [1, {MAX_AB_ROUNDS}], got {rounds}")
    if not (4 <= k01_trials <= 200):
        raise ValueError(f"k01_trials must be in [4, 200], got {k01_trials}")

    ab_run_tag = f"ab_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    isolated_dir = out_dir / ab_run_tag
    if isolated_dir.exists():
        raise RuntimeError(f"Refusing to overwrite existing isolated A/B dir: {isolated_dir}")
    isolated_dir.mkdir(parents=True, exist_ok=False)
    report_path = isolated_dir / "k01_load_ab_report.json"

    rep = StageReport(
        stage="K01_LOAD_AB",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    arms: dict[str, Any] = {}
    comparison: dict[str, Any] = {}
    error_text = ""

    try:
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
        rep.firmware = {"app_elf_sha256": l1_elf_sha}
        rep.record(
            "ab_precondition_l1_verified",
            True,
            {
                "l1_run_id": prior_l1.get("run_id"),
                "l1_device_mac": prior_l1.get("device_mac"),
                "l1_elf_sha256": l1_elf_sha,
            },
        )

        k01_path = find_built_mdl(REPO_ROOT, TARGET_MODULE_NAME, modules_dir)
        if verify_module_header:
            mod_meta = verify_mdl_against_spec(k01_path, K01_SPEC)
            k01_crc32 = mod_meta["header_crc32"]
        else:
            mod_meta = {"path": str(k01_path), "size_bytes": k01_path.stat().st_size}
            k01_crc32 = "UNVERIFIED"
        k01_bytes = k01_path.read_bytes()
        rep.record("ab_k01_mdl_verified", True, {**mod_meta, "path": str(k01_path)})

        for arm_mode in AB_ARM_ORDER:
            sess = session_factory(arm_mode)
            try:
                arms[arm_mode] = _run_single_arm(
                    arm_mode=arm_mode,
                    session=sess,
                    arm_dir=isolated_dir / arm_mode,
                    k01_bytes=k01_bytes,
                    k01_crc32=k01_crc32,
                    rounds=rounds,
                    k01_trials=k01_trials,
                    baud=baud,
                    l1_elf_sha=l1_elf_sha,
                    l1_persisted_snapshot=l1_persisted_snapshot,
                    max_heap_drift_bytes=max_heap_drift_bytes,
                    rep=rep,
                )
            finally:
                sess.close()

        leg = arms["legacy"]
        adp = arms["adaptive"]
        leg_load_p50 = leg["host_load_ms"]["p50"]
        adp_load_p50 = adp["host_load_ms"]["p50"]
        leg_core_p50 = leg["round_core_ms"]["p50"]
        adp_core_p50 = adp["round_core_ms"]["p50"]
        comparison = {
            "host_load_p50_legacy_ms": leg_load_p50,
            "host_load_p50_adaptive_ms": adp_load_p50,
            "host_load_p50_delta_ms": (
                round(adp_load_p50 - leg_load_p50, 3)
                if leg_load_p50 is not None and adp_load_p50 is not None
                else None
            ),
            "round_core_p50_legacy_ms": leg_core_p50,
            "round_core_p50_adaptive_ms": adp_core_p50,
            "round_core_p50_delta_ms": (
                round(adp_core_p50 - leg_core_p50, 3)
                if leg_core_p50 is not None and adp_core_p50 is not None
                else None
            ),
        }

    except Exception as exc:
        error_text = str(exc)

    all_ok = (error_text == "") and len(rep.checks) > 0 and all(c["passed"] for c in rep.checks)
    hil_accepted = (mode == "HIL" and all_ok)
    verdict = (
        "HIL_K01_LOAD_AB_PASS"
        if hil_accepted
        else ("MOCK_K01_LOAD_AB_NOT_HIL" if all_ok else "FAILED")
    )

    rep.passed = all_ok
    rep.error = error_text
    rep.finished_utc = datetime.now(timezone.utc).isoformat()

    report_dict: dict[str, Any] = {
        **rep.__dict__,
        "schema_version": "k5.9-l-k01-load-ab-v1",
        "ab_run_tag": ab_run_tag,
        "isolated_output_dir": str(isolated_dir),
        "hil_verified": hil_accepted,
        "hil_k01_load_ab_accepted": hil_accepted,
        "acceptance_verdict": verdict,
        "rounds_per_arm": rounds,
        "k01_trials": k01_trials,
        "baud": baud,
        "metric_scope_separation": {
            "transport_and_host_load": "arms.<mode>.host_load_ms = host_tx_write_flush_ms + host_rx_wait_ms (RAM MDLC round-trip)",
            "board_side_load": "arms.<mode>.board_load_ms from live ESP32-S31 slots[k01_bench].load_us (relocation + module_init only)",
            "save_to_effective_status": "NOT_MEASURED_IN_RAM_LOAD_AB",
            "save_to_effective_note": (
                "Save-to-effective includes file save -> debounce -> RV32 compile/pack -> mock -> serial push -> "
                "readback verify (measured separately via watch-e2e; NEVER conflated with RAM load latency)."
            ),
        },
        "arms": arms,
        "comparison": comparison,
    }
    _atomic_write_json(report_path, report_dict)
    return report_dict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-L Isolated Same-Board K01 RAM Load A/B Benchmark (legacy vs adaptive)"
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--rounds", type=int, default=DEFAULT_AB_ROUNDS)
    ap.add_argument("--k01-trials", type=int, default=100)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--modules-dir", type=Path, default=None)
    ap.add_argument(
        "--evidence-dir",
        type=Path,
        required=True,
        help="Read-only directory containing prior passing HIL L1 report (NEVER overwritten)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Parent directory where a unique isolated ab_<UTC>_<id> run folder will be created",
    )
    args = ap.parse_args(argv)

    if not (1 <= args.rounds <= MAX_AB_ROUNDS):
        print(f"[K01_LOAD_AB] REFUSED: --rounds {args.rounds} out of range [1, {MAX_AB_ROUNDS}].")
        return 2
    if not (4 <= args.k01_trials <= 200):
        print(f"[K01_LOAD_AB] REFUSED: --k01-trials {args.k01_trials} out of range [4, 200].")
        return 2

    # Pre-serial fail-closed gate (NEVER open serial port on missing/MOCK/mismatched L1 or bad .mdl)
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
        print(f"[K01_LOAD_AB] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    def _open_arm(arm_mode: str) -> KernelSession:
        return SerialKernelSession(port=args.port, baud=args.baud, read_mode=arm_mode)

    report = run_k01_load_ab(
        _open_arm,
        args.evidence_dir,
        args.out_dir,
        rounds=args.rounds,
        k01_trials=args.k01_trials,
        baud=args.baud,
        max_heap_drift_bytes=args.max_heap_drift_bytes,
        run_id=args.run_id,
        device_mac=args.device_mac,
        expected_elf_sha256=args.expected_elf_sha256,
        modules_dir=args.modules_dir,
        port=args.port,
        mode="HIL",
    )
    cmp_d = report.get("comparison") or {}
    print(
        f"[K01_LOAD_AB] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"legacy_load_p50={cmp_d.get('host_load_p50_legacy_ms')}ms "
        f"adaptive_load_p50={cmp_d.get('host_load_p50_adaptive_ms')}ms "
        f"delta={cmp_d.get('host_load_p50_delta_ms')}ms "
        f"out={report['isolated_output_dir']} error={report['error']!r}"
    )
    return 0 if report["hil_k01_load_ab_accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
