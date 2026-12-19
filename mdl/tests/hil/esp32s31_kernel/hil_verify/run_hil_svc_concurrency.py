#!/usr/bin/env python3
"""K5.9-Q Reversible RAM-Only Concurrent Service Bus Verification (ESP32-S31 SAFE_BOOT).

Proves genuine simultaneous in-flight RPC overlap across TWO independent consumer
modules (`svc_conc_a`, `svc_conc_b`) calling one pure-compute service provider
(`svc_conc_prov`, service `"bench.conc_calc"` v1.0) on the unmodified ESP32-S31
SAFE_BOOT ABI v10 microkernel:
  - ZERO host firmware modifications, ZERO external hardware peripherals
    (no GPIO/I2C/RMT/SPI/UART/Flash), ZERO busy-wait (uses FreeRTOS vTaskDelay
    via `host->delay_ms`), ZERO fault injection, RAM-only (`persist=False`).
  - Single open serial handle; reuses K5.9-J fail-closed L1, empty-slot,
    firmware identity, read-only SAFE_BOOT 3-flag, `mdl_store` CRC, and
    reverse-order named cleanup/resource-reclaim gates.
  - NEVER accepts historical `rpc_pool.hwm` or bare `rpc_pool.total` counts as
    concurrency proof! Requires direct per-run simultaneous in-flight evidence:
      1. Exact per-call `[ts, te]` interval overlap between Consumer A and B
         from THIS run's monotonic `uptime_ms` timestamps (`interval_overlap_pairs >= 2`).
      2. Strict in-flight queue overlap (`strict_in_flight_queue_overlaps >= 1`):
         one consumer entered `svc->call()` while the other was ALREADY inside
         Provider's `svc_handler` (`se_other <= ts_this < sx_other <= se_this`),
         proving simultaneous residence in `s_rpc_pool` + provider `work_q`.
      3. Interleaved provider execution (`switches >= 2`, bijective `prov_seq 1..2N`).
      4. Strict per-call ownership & pure-compute oracle verification (zero
         cross-client mixup, zero missing/duplicate/timeout calls, zero late/exhausted).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
for _p in (str(SCRIPT_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from build_l1_rv32_modules import L1ModuleSpec, verify_mdl_against_spec  # noqa: E402
from hil_common import (  # noqa: E402
    KernelSession,
    SerialKernelSession,
    StageReport,
    git_head_info,
    require_prior_stage,
    snapshot_persisted,
    validate_console_command_output,
    validate_kernel_json_schema,
)
from mdl.tools.harness.core import MdlHarness  # noqa: E402
from run_hil_l2_irq_rpc import (  # noqa: E402
    HEAP_METRIC_KEYS,
    _atomic_write_json,
    _check_clean_runtime_state,
    _extract_heap_metrics,
    _extract_l1_persisted_snapshot,
    _extract_uptime_and_hb,
    parse_irqs_output,
)

CONC_MODULE_SPECS: tuple[L1ModuleSpec, ...] = (
    L1ModuleSpec("svc_conc_prov", "mdl/tests/modules/svc_conc_prov/module.c", "svc_conc_prov", "conc_p"),
    L1ModuleSpec("svc_conc_a", "mdl/tests/modules/svc_conc_a/module.c", "svc_conc_a", "conc_a"),
    L1ModuleSpec("svc_conc_b", "mdl/tests/modules/svc_conc_b/module.c", "svc_conc_b", "conc_b"),
)
UNLOAD_ORDER: tuple[str, ...] = ("svc_conc_b", "svc_conc_a", "svc_conc_prov")

DEFAULT_CALLS_PER_CONSUMER = 8
MAX_CALLS_PER_CONSUMER = 16
DEFAULT_YIELD_MS = 30
DEFAULT_PERIOD_MS = 35
DEFAULT_MIN_OVERLAP_PAIRS = 2
DEFAULT_COMPLETION_TIMEOUT_S = 6.0

CONC_PROV_RE = re.compile(
    r"^CONC_PROV:\s+handled=(?P<handled>\d+)\s+c1=(?P<c1>\d+)\s+c2=(?P<c2>\d+)\s+switches=(?P<switches>\d+)$"
)
CONC_ARM_RE = re.compile(
    r"^CONC_ARM:\s+cid=(?P<cid>[12])\s+target=(?P<target>\d+)\s+yield_ms=(?P<yield_ms>\d+)\s+period_ms=(?P<period_ms>\d+)$"
)
CONC_STAT_RE = re.compile(
    r"^CONC_STAT:\s+cid=(?P<cid>[12])\s+target=(?P<target>\d+)\s+done=(?P<done>\d+)\s+"
    r"ok=(?P<ok>\d+)\s+fail=(?P<fail>\d+)\s+timeout=(?P<timeout>\d+)\s+"
    r"mismatch=(?P<mismatch>\d+)\s+timer_active=(?P<timer_active>[01])$"
)
CONC_REC_RE = re.compile(
    r"^CONC_REC:\s+cid=(?P<cid>[12])\s+seq=(?P<seq>\d+)\s+arg=(?P<arg>\d+)\s+"
    r"rcid=(?P<rcid>\d+)\s+rseq=(?P<rseq>\d+)\s+ans=(?P<ans>\d+)\s+"
    r"ts=(?P<ts>\d+)\s+te=(?P<te>\d+)\s+se=(?P<se>\d+)\s+sx=(?P<sx>\d+)\s+"
    r"pseq=(?P<pseq>\d+)\s+rc=(?P<rc>-?\d+)$"
)
CMD_RET_RE = re.compile(r"^cmd_ret=(?P<ret>-?\d+)$")


def conc_calc_formula(cid: int, seq: int, arg: int) -> int:
    """Bit-exact Python oracle matching `conc_calc_formula()` in svc_conc_{prov,a,b}/module.c."""
    x = arg & 0xFFFF
    mult = 24 if cid == 1 else 31
    mix = 29 if cid == 1 else 43
    xor_m = 0x6B4D if cid == 1 else 0x7C5E
    v = (((x * mult) + (seq * 31) + 13) & 0xFFFFFFFF) ^ xor_m
    v = ((v + ((x >> 1) * mix)) & 0x3FFFFFFF) + 1
    return int(v)


def expected_arg_for(cid: int, seq: int) -> int:
    return (1000 + seq * 37) if cid == 1 else (5000 + seq * 53)


def build_conc_rv32_modules(
    out_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
    harness: MdlHarness | None = None,
) -> dict[str, Any]:
    """Compile & pack all 3 K5.9-Q RV32 modules offline using real toolchain."""
    h = harness or MdlHarness()
    out_dir.mkdir(parents=True, exist_ok=True)
    built: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mdl_k59q_build_") as td:
        work = Path(td)
        for spec in CONC_MODULE_SPECS:
            src = repo_root / spec.source_rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing K5.9-Q source: {src}")
            res = h.check(src, target="esp32s31", run_mock=False, keep_dir=work / spec.file_stem)
            if not res.get("ok"):
                raise RuntimeError(f"Failed to build '{spec.file_stem}': {res.get('error')}")
            data = res.get("data") or {}
            if data.get("build_mode") != "real_toolchain":
                raise RuntimeError(f"Refusing non-real build_mode={data.get('build_mode')!r} for '{spec.file_stem}'")
            dst = out_dir / f"{spec.file_stem}.mdl"
            shutil.copy2(Path(data["mdl_path"]), dst)
            info = verify_mdl_against_spec(dst, spec)
            info["file_stem"] = spec.file_stem
            built.append(info)
    manifest = {
        "schema_version": "k5.9-q-rv32-modules-v1",
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": "esp32s31",
        "modules": built,
    }
    _atomic_write_json(out_dir / "k59q_modules_manifest.json", manifest)
    return manifest


def parse_conc_prov_output(raw: str) -> dict[str, Any]:
    ok_b, reason_b = validate_console_command_output("conc_p", raw)
    if not ok_b:
        return {"ok": False, "error": reason_b}
    if "CONC_ERR:" in raw or "CONC_PROV_ERR:" in raw:
        return {"ok": False, "error": f"provider reported error: {raw.strip()!r}"}
    m_prov = None
    cmd_ret = None
    for ln in raw.splitlines():
        s = ln.strip()
        mp = CONC_PROV_RE.match(s)
        if mp:
            m_prov = mp
        mr = CMD_RET_RE.match(s)
        if mr:
            cmd_ret = int(mr.group("ret"))
    if m_prov is None or cmd_ret != 0:
        return {"ok": False, "error": f"malformed conc_p output: {raw.strip()!r}"}
    return {
        "ok": True,
        "handled": int(m_prov.group("handled")),
        "c1": int(m_prov.group("c1")),
        "c2": int(m_prov.group("c2")),
        "switches": int(m_prov.group("switches")),
        "cmd_ret": cmd_ret,
    }


def parse_conc_arm_output(cmd: str, raw: str, *, expected_cid: int, expected_target: int) -> dict[str, Any]:
    ok_b, reason_b = validate_console_command_output(cmd, raw)
    if not ok_b:
        return {"ok": False, "error": reason_b}
    if "CONC_ERR:" in raw:
        return {"ok": False, "error": f"{cmd} reported error: {raw.strip()!r}"}
    m_arm = None
    cmd_ret = None
    for ln in raw.splitlines():
        s = ln.strip()
        ma = CONC_ARM_RE.match(s)
        if ma:
            m_arm = ma
        mr = CMD_RET_RE.match(s)
        if mr:
            cmd_ret = int(mr.group("ret"))
    if m_arm is None or cmd_ret != 0:
        return {"ok": False, "error": f"malformed {cmd} arm output: {raw.strip()!r}"}
    cid = int(m_arm.group("cid"))
    target = int(m_arm.group("target"))
    if cid != expected_cid or target != expected_target:
        return {"ok": False, "error": f"{cmd} arm mismatch: cid={cid}/{expected_cid} target={target}/{expected_target}"}
    return {
        "ok": True,
        "cid": cid,
        "target": target,
        "yield_ms": int(m_arm.group("yield_ms")),
        "period_ms": int(m_arm.group("period_ms")),
        "cmd_ret": cmd_ret,
    }


def parse_conc_consumer_stat(cmd: str, raw: str, *, expected_cid: int) -> dict[str, Any]:
    ok_b, reason_b = validate_console_command_output(cmd, raw)
    if not ok_b:
        return {"ok": False, "error": reason_b}
    if "CONC_ERR:" in raw:
        return {"ok": False, "error": f"{cmd} reported error: {raw.strip()!r}"}
    stat_m = None
    cmd_ret = None
    recs: list[dict[str, int]] = []
    for ln in raw.splitlines():
        s = ln.strip()
        ms = CONC_STAT_RE.match(s)
        if ms:
            stat_m = ms
            continue
        mr_rec = CONC_REC_RE.match(s)
        if mr_rec:
            recs.append({k: int(v) for k, v in mr_rec.groupdict().items()})
            continue
        mret = CMD_RET_RE.match(s)
        if mret:
            cmd_ret = int(mret.group("ret"))
    if stat_m is None or cmd_ret != 0:
        return {"ok": False, "error": f"malformed {cmd} stat output: {raw.strip()!r}"}
    cid = int(stat_m.group("cid"))
    if cid != expected_cid:
        return {"ok": False, "error": f"unexpected cid={cid} (expected {expected_cid})"}
    return {
        "ok": True,
        "cid": cid,
        "target": int(stat_m.group("target")),
        "done": int(stat_m.group("done")),
        "ok_count": int(stat_m.group("ok")),
        "fail_count": int(stat_m.group("fail")),
        "timeout_count": int(stat_m.group("timeout")),
        "mismatch_count": int(stat_m.group("mismatch")),
        "timer_active": int(stat_m.group("timer_active")),
        "records": recs,
        "cmd_ret": cmd_ret,
    }


def analyze_concurrency_evidence(
    stat_a: dict[str, Any],
    stat_b: dict[str, Any],
    prov: dict[str, Any],
    *,
    expected_calls_each: int,
    rpc_start: dict[str, int],
    rpc_end: dict[str, int],
    min_overlap_pairs: int = DEFAULT_MIN_OVERLAP_PAIRS,
    min_strict_queue_overlaps: int = 1,
    live_in_use_samples: list[int] | None = None,
) -> dict[str, Any]:
    """Strictly verify THIS-RUN simultaneous in-flight overlap, ownership, and zero loss/timeout.

    Explicitly NEVER uses historical `rpc_pool.hwm` or bare `rpc_pool.total` as overlap proof!
    """
    violations: list[str] = []

    if not stat_a.get("ok"):
        violations.append(f"consumer A stat parse failed: {stat_a.get('error')}")
    if not stat_b.get("ok"):
        violations.append(f"consumer B stat parse failed: {stat_b.get('error')}")
    if not prov.get("ok"):
        violations.append(f"provider stat parse failed: {prov.get('error')}")
    if violations:
        return {
            "passed": False,
            "violations": violations,
            "historical_hwm_not_used_as_proof": True,
            "total_count_not_used_as_proof": True,
        }

    # 1. Per-consumer counts, zero timeout/fail/mismatch, timer auto-detached
    for label, cid, st in (("A", 1, stat_a), ("B", 2, stat_b)):
        if st["target"] != expected_calls_each:
            violations.append(f"consumer {label} target={st['target']} != {expected_calls_each}")
        if st["done"] != expected_calls_each or st["ok_count"] != expected_calls_each:
            violations.append(f"consumer {label} done={st['done']} ok={st['ok_count']} != {expected_calls_each}")
        if st["fail_count"] != 0 or st["timeout_count"] != 0 or st["mismatch_count"] != 0:
            violations.append(
                f"consumer {label} errors: fail={st['fail_count']} timeout={st['timeout_count']} mismatch={st['mismatch_count']}"
            )
        if st["timer_active"] != 0:
            violations.append(f"consumer {label} timer still active after completion")
        recs = st.get("records") or []
        if len(recs) != expected_calls_each:
            violations.append(f"consumer {label} emitted {len(recs)} records != {expected_calls_each}")

        seen_seqs: set[int] = set()
        for r in recs:
            seq = r["seq"]
            if r["cid"] != cid:
                violations.append(f"consumer {label} record cid={r['cid']} != {cid}")
            if seq in seen_seqs or not (1 <= seq <= expected_calls_each):
                violations.append(f"consumer {label} duplicate/out-of-range seq={seq}")
            seen_seqs.add(seq)
            exp_arg = expected_arg_for(cid, seq)
            exp_ans = conc_calc_formula(cid, seq, exp_arg)
            if r["rc"] != 0:
                violations.append(f"consumer {label} seq={seq} non-zero rc={r['rc']}")
            if r["arg"] != exp_arg:
                violations.append(f"consumer {label} seq={seq} arg={r['arg']} != {exp_arg}")
            if r["rcid"] != cid or r["rseq"] != seq:
                violations.append(
                    f"consumer {label} seq={seq} cross-client/seq ownership mismatch: rcid={r['rcid']} rseq={r['rseq']}"
                )
            if r["ans"] != exp_ans:
                violations.append(f"consumer {label} seq={seq} answer mismatch: got={r['ans']} expected={exp_ans}")
            if not (r["ts"] <= r["se"] <= r["sx"] <= r["te"]):
                violations.append(
                    f"consumer {label} seq={seq} non-monotonic call timestamps ts={r['ts']} se={r['se']} sx={r['sx']} te={r['te']}"
                )

    recs_a = stat_a.get("records") or []
    recs_b = stat_b.get("records") or []

    # 2. Provider completeness & bijective prov_seq 1..2N + interleaved switches
    expected_total = 2 * expected_calls_each
    if prov["handled"] != expected_total or prov["c1"] != expected_calls_each or prov["c2"] != expected_calls_each:
        violations.append(
            f"provider counts mismatch: handled={prov['handled']} c1={prov['c1']} c2={prov['c2']} (expected {expected_total}/{expected_calls_each}/{expected_calls_each})"
        )
    all_pseqs = [r["pseq"] for r in recs_a] + [r["pseq"] for r in recs_b]
    if sorted(all_pseqs) != list(range(1, expected_total + 1)):
        violations.append(f"provider prov_seq not bijective 1..{expected_total}: {sorted(all_pseqs)!r}")

    # Independently recompute switches from prov_seq ordering!
    ordered_by_pseq = sorted(
        [(r["pseq"], 1) for r in recs_a] + [(r["pseq"], 2) for r in recs_b],
        key=lambda x: x[0],
    )
    recomputed_switches = sum(
        1 for i in range(1, len(ordered_by_pseq)) if ordered_by_pseq[i][1] != ordered_by_pseq[i - 1][1]
    )
    if prov["switches"] != recomputed_switches:
        violations.append(f"provider switches={prov['switches']} != recomputed {recomputed_switches}")
    if recomputed_switches < 2:
        violations.append(
            f"provider execution was NOT interleaved between consumers (switches={recomputed_switches} < 2; serial execution rejected!)"
        )

    # 3. THIS-RUN direct simultaneous in-flight overlap proof (NEVER uses hwm or total alone!)
    interval_overlap_pairs = 0
    strict_in_flight_queue_overlaps = 0
    max_overlap_ms = 0
    max_queue_wait_ms = 0
    overlap_examples: list[dict[str, int]] = []

    for ra in recs_a:
        for rb in recs_b:
            ov = min(ra["te"], rb["te"]) - max(ra["ts"], rb["ts"])
            if ov > 0:
                interval_overlap_pairs += 1
                if ov > max_overlap_ms:
                    max_overlap_ms = ov
                # Strict queue-overlap proof: one consumer entered svc->call() WHILE the other
                # was actively inside Provider's handler (se <= ts < sx) and waited until >= sx!
                b_queued_during_a = (ra["se"] <= rb["ts"] < ra["sx"] <= rb["se"])
                a_queued_during_b = (rb["se"] <= ra["ts"] < rb["sx"] <= ra["se"])
                if b_queued_during_a or a_queued_during_b:
                    strict_in_flight_queue_overlaps += 1
                    qwait = (rb["se"] - rb["ts"]) if b_queued_during_a else (ra["se"] - ra["ts"])
                    if qwait > max_queue_wait_ms:
                        max_queue_wait_ms = qwait
                    if len(overlap_examples) < 5:
                        overlap_examples.append(
                            {
                                "a_seq": ra["seq"],
                                "b_seq": rb["seq"],
                                "overlap_ms": ov,
                                "queue_wait_ms": qwait,
                                "a_ts": ra["ts"],
                                "a_se": ra["se"],
                                "a_sx": ra["sx"],
                                "a_te": ra["te"],
                                "b_ts": rb["ts"],
                                "b_se": rb["se"],
                                "b_sx": rb["sx"],
                                "b_te": rb["te"],
                            }
                        )

    if interval_overlap_pairs < min_overlap_pairs:
        violations.append(
            f"insufficient THIS-RUN interval overlap pairs: {interval_overlap_pairs} < {min_overlap_pairs} "
            f"(historical rpc_pool.hwm and total count are NOT accepted as concurrency proof)"
        )
    if strict_in_flight_queue_overlaps < min_strict_queue_overlaps:
        violations.append(
            f"insufficient THIS-RUN strict in-flight queue overlaps: {strict_in_flight_queue_overlaps} < {min_strict_queue_overlaps} "
            f"(no proof both consumers were simultaneously in-flight in s_rpc_pool/provider queue)"
        )

    # 4. RPC pool delta integrity (necessary sanity check, NOT concurrency proof!)
    rpc_total_delta = int(rpc_end.get("total", 0)) - int(rpc_start.get("total", 0))
    rpc_late_delta = int(rpc_end.get("late", 0)) - int(rpc_start.get("late", 0))
    rpc_exh_delta = int(rpc_end.get("exhausted", 0)) - int(rpc_start.get("exhausted", 0))
    rpc_end_in_use = int(rpc_end.get("in_use", -1))

    if rpc_total_delta != expected_total:
        violations.append(f"rpc_pool.total delta={rpc_total_delta} != expected {expected_total}")
    if rpc_late_delta != 0:
        violations.append(f"rpc_pool.late delta={rpc_late_delta} != 0")
    if rpc_exh_delta != 0:
        violations.append(f"rpc_pool.exhausted delta={rpc_exh_delta} != 0")
    if rpc_end_in_use != 0:
        violations.append(f"rpc_pool.in_use after completion={rpc_end_in_use} != 0")

    samples = list(live_in_use_samples or [])
    return {
        "passed": len(violations) == 0,
        "violations": violations,
        "historical_hwm_not_used_as_proof": True,
        "total_count_not_used_as_proof": True,
        "expected_calls_each": expected_calls_each,
        "expected_total_calls": expected_total,
        "recomputed_switches": recomputed_switches,
        "interval_overlap_pairs": interval_overlap_pairs,
        "strict_in_flight_queue_overlaps": strict_in_flight_queue_overlaps,
        "max_overlap_ms": max_overlap_ms,
        "max_queue_wait_ms": max_queue_wait_ms,
        "overlap_examples": overlap_examples,
        "live_in_use_samples": samples,
        "live_in_use_max_sampled": max(samples) if samples else None,
        "rpc_pool_deltas": {
            "total_delta": rpc_total_delta,
            "late_delta": rpc_late_delta,
            "exhausted_delta": rpc_exh_delta,
            "end_in_use": rpc_end_in_use,
            "start_hwm_informational_only": rpc_start.get("hwm"),
            "end_hwm_informational_only": rpc_end.get("hwm"),
        },
    }


def run_svc_concurrency(
    sess: KernelSession,
    evidence_dir: Path,
    mdl_dir: Path,
    out_dir: Path,
    *,
    calls_per_consumer: int = DEFAULT_CALLS_PER_CONSUMER,
    yield_ms: int = DEFAULT_YIELD_MS,
    period_ms: int = DEFAULT_PERIOD_MS,
    min_overlap_pairs: int = DEFAULT_MIN_OVERLAP_PAIRS,
    completion_timeout_s: float = DEFAULT_COMPLETION_TIMEOUT_S,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    port: str = "COM7",
    mode: str = "HIL",
) -> dict[str, Any]:
    """Run reversible RAM-only dual-consumer concurrent service bus verification on ONE serial handle."""
    if not (2 <= calls_per_consumer <= MAX_CALLS_PER_CONSUMER):
        raise ValueError(f"calls_per_consumer must be in [2, {MAX_CALLS_PER_CONSUMER}], got {calls_per_consumer}")
    if not (1 <= yield_ms <= 80):
        raise ValueError(f"yield_ms must be in [1, 80], got {yield_ms}")
    if not (5 <= period_ms <= 200):
        raise ValueError(f"period_ms must be in [5, 200], got {period_ms}")

    run_tag = f"svc_conc_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    isolated_dir = out_dir / run_tag
    isolated_dir.mkdir(parents=True, exist_ok=False)
    report_path = isolated_dir / "svc_concurrency_report.json"

    rep = StageReport(
        stage="SVC_CONCURRENCY",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    loaded_modules: list[str] = []
    l1_persisted_snapshot: dict[str, Any] | None = None
    start_heap: dict[str, int | str] = {}
    end_heap: dict[str, int | str] = {}
    start_uptime_ms: int | str = "UNVERIFIED"
    end_uptime_ms: int | str = "UNVERIFIED"
    start_hb_ticks: int | str = "UNVERIFIED"
    end_hb_ticks: int | str = "UNVERIFIED"
    analysis: dict[str, Any] | None = None
    cleanup_info: dict[str, Any] | None = None
    error_text = ""

    def _reverse_named_cleanup() -> tuple[dict[str, Any], list[str]]:
        errs: list[str] = []
        # Best-effort disarm any armed consumer timers before unload
        for mod_name, stop_cmd in (("svc_conc_b", "conc_b x"), ("svc_conc_a", "conc_a x")):
            if mod_name in loaded_modules:
                try:
                    sess.console_cmd(stop_cmd, timeout_s=1.5)
                except Exception:
                    pass
        unloaded: list[dict[str, Any]] = []
        for mod_name in UNLOAD_ORDER:
            if mod_name not in loaded_modules:
                continue
            try:
                ok_u, msg_u = sess.mdlc_unload(mod_name, timeout_s=5.0)
                unloaded.append({"module": mod_name, "ok": ok_u, "msg": msg_u})
                if not ok_u:
                    errs.append(f"unload '{mod_name}' failed: {msg_u!r}")
                else:
                    loaded_modules.remove(mod_name)
            except Exception as uexc:
                unloaded.append({"module": mod_name, "ok": False, "msg": str(uexc)})
                errs.append(f"unload '{mod_name}' exception: {uexc}")
        return {"unloaded": unloaded, "errors": errs}, errs

    try:
        # 1. Fail-closed L1 evidence-chain & binary verification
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

        mdl_bins: dict[str, bytes] = {}
        mdl_meta: dict[str, Any] = {}
        for spec in CONC_MODULE_SPECS:
            p = mdl_dir / f"{spec.file_stem}.mdl"
            if not p.is_file():
                raise FileNotFoundError(f"Missing K5.9-Q RV32 binary: {p}")
            mdl_meta[spec.file_stem] = verify_mdl_against_spec(p, spec)
            mdl_bins[spec.file_stem] = p.read_bytes()
        rep.record("svc_conc_binaries_verified", True, mdl_meta)

        # 2. Pre-load live device gates (single serial handle)
        js_start = sess.query_json(timeout_s=3.0)
        rep.log_raw("json_start", js_start)
        schema_errs = validate_kernel_json_schema(js_start)
        rep.record("svc_conc_start_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})

        live_elf_sha = str(js_start["app_elf_sha256"]).lower()
        rep.firmware = {
            "app_elf_sha256": live_elf_sha,
            "build": js_start["build"],
            "kernel_profile": js_start["kernel_profile"],
            "safe_boot": js_start["safe_boot"],
            "auto_restore": js_start["auto_restore"],
            "persist_write": js_start["persist_write"],
        }
        rep.record("svc_conc_firmware_matches_l1", live_elf_sha == l1_elf_sha, {"live": live_elf_sha, "l1": l1_elf_sha})
        rep.record(
            "svc_conc_safe_boot_readonly",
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
        rep.record("svc_conc_start_runtime_clean", clean_s, clean_s_detail)

        irqs_start = parse_irqs_output(sess.console_cmd("irqs", timeout_s=2.0))
        rep.record("svc_conc_start_irqs_clean", irqs_start["ok"] is True and irqs_start["active_routes"] == 0, irqs_start)
        rep.record(
            "svc_conc_start_store_matches_l1",
            snapshot_persisted(js_start) == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "start": snapshot_persisted(js_start)},
        )
        start_heap, miss_sh = _extract_heap_metrics(js_start)
        start_uptime_ms, start_hb_ticks, miss_su = _extract_uptime_and_hb(js_start)
        rep.record(
            "svc_conc_start_metrics_complete",
            len(miss_sh) == 0 and len(miss_su) == 0,
            {"missing": sorted(set(miss_sh) | set(miss_su))},
        )
        failed_pre = [c["name"] for c in rep.checks if not c["passed"]]
        if failed_pre:
            raise RuntimeError(f"Pre-load safety gate(s) failed (zero loads executed): {failed_pre}")

        rpc_start = dict(js_start["rpc_pool"])

        # 3. Load RAM-only provider + two independent consumers (persist=False!)
        for spec in CONC_MODULE_SPECS:
            ok_l, msg_l = sess.mdlc_load(mdl_bins[spec.file_stem], persist=False, timeout_s=10.0)
            rep.record(f"svc_conc_load_{spec.file_stem}", ok_l, {"msg": msg_l, "persist": False})
            if not ok_l:
                raise RuntimeError(f"Failed to load '{spec.file_stem}': {msg_l}")
            loaded_modules.append(spec.expected_module_name)

        # 4. Arm Consumer A then immediately Consumer B for bounded overlapping calls
        arm_a_raw = sess.console_cmd(f"conc_a arm {calls_per_consumer} {yield_ms} {period_ms}", timeout_s=2.0)
        arm_b_raw = sess.console_cmd(f"conc_b arm {calls_per_consumer} {yield_ms} {period_ms}", timeout_s=2.0)
        arm_a = parse_conc_arm_output("conc_a", arm_a_raw, expected_cid=1, expected_target=calls_per_consumer)
        arm_b = parse_conc_arm_output("conc_b", arm_b_raw, expected_cid=2, expected_target=calls_per_consumer)
        rep.record("svc_conc_consumers_armed", bool(arm_a["ok"] and arm_b["ok"]), {"a": arm_a, "b": arm_b})
        if not (arm_a["ok"] and arm_b["ok"]):
            raise RuntimeError(f"Failed to arm consumers: a={arm_a} b={arm_b}")

        # 5. Mid-run live `json` sampling (single handle) during active overlap window, then wait completion
        live_in_use_samples: list[int] = []
        est_window_s = max(0.15, (calls_per_consumer * yield_ms * 2.0) / 1000.0)
        sample_sleep_s = min(0.12, est_window_s * 0.25)
        for _ in range(2):
            time.sleep(sample_sleep_s)
            try:
                js_mid = sess.query_json(timeout_s=2.0)
                mid_in_use = (js_mid.get("rpc_pool") or {}).get("in_use")
                if isinstance(mid_in_use, int) and not isinstance(mid_in_use, bool):
                    live_in_use_samples.append(mid_in_use)
            except Exception:
                pass

        deadline = time.monotonic() + completion_timeout_s
        stat_a: dict[str, Any] = {"ok": False, "done": 0, "timer_active": 1}
        stat_b: dict[str, Any] = {"ok": False, "done": 0, "timer_active": 1}
        raw_a_final = ""
        raw_b_final = ""
        while time.monotonic() < deadline:
            raw_a_final = sess.console_cmd("conc_a stat", timeout_s=2.0)
            raw_b_final = sess.console_cmd("conc_b stat", timeout_s=2.0)
            stat_a = parse_conc_consumer_stat("conc_a", raw_a_final, expected_cid=1)
            stat_b = parse_conc_consumer_stat("conc_b", raw_b_final, expected_cid=2)
            if (
                stat_a.get("ok")
                and stat_b.get("ok")
                and stat_a["done"] >= calls_per_consumer
                and stat_b["done"] >= calls_per_consumer
                and stat_a["timer_active"] == 0
                and stat_b["timer_active"] == 0
            ):
                break
            time.sleep(0.05)

        rep.log_raw("conc_a_stat", raw_a_final)
        rep.log_raw("conc_b_stat", raw_b_final)
        raw_p_final = sess.console_cmd("conc_p stat", timeout_s=2.0)
        rep.log_raw("conc_p_stat", raw_p_final)
        prov_stat = parse_conc_prov_output(raw_p_final)

        js_after_run = sess.query_json(timeout_s=3.0)
        rep.log_raw("json_after_run", js_after_run)
        rpc_end = dict(js_after_run.get("rpc_pool") or {})

        # 6. Strict THIS-RUN overlap, ownership, zero loss/timeout analysis
        analysis = analyze_concurrency_evidence(
            stat_a,
            stat_b,
            prov_stat,
            expected_calls_each=calls_per_consumer,
            rpc_start=rpc_start,
            rpc_end=rpc_end,
            min_overlap_pairs=min_overlap_pairs,
            live_in_use_samples=live_in_use_samples,
        )
        rep.record("svc_conc_overlap_and_ownership_verified", analysis["passed"], analysis)
        if not analysis["passed"]:
            raise RuntimeError(f"Concurrency verification failed: {analysis['violations']}")

        # 7. Reverse-order strictly named RAM unload (svc_conc_b -> svc_conc_a -> svc_conc_prov)
        cleanup_info, cleanup_errs = _reverse_named_cleanup()
        rep.record("svc_conc_reverse_named_unload", len(cleanup_errs) == 0, cleanup_info)
        if cleanup_errs:
            raise RuntimeError(f"Cleanup unload failed: {cleanup_errs}")

        # 8. Post-unload zero-residue & store integrity verification
        irqs_end = parse_irqs_output(sess.console_cmd("irqs", timeout_s=2.0))
        rep.record("svc_conc_end_irqs_zero", irqs_end["ok"] is True and irqs_end["active_routes"] == 0, irqs_end)

        js_end = sess.query_json(timeout_s=3.0)
        rep.log_raw("json_end", js_end)
        end_schema = validate_kernel_json_schema(js_end)
        rep.record("svc_conc_end_json_schema_valid", len(end_schema) == 0, {"errors": end_schema})
        clean_e, clean_e_detail = _check_clean_runtime_state(js_end)
        rep.record("svc_conc_end_runtime_zero_residue", clean_e, clean_e_detail)

        end_uptime_ms, end_hb_ticks, miss_eu = _extract_uptime_and_hb(js_end)
        end_heap, miss_eh = _extract_heap_metrics(js_end)
        up_ok = (
            isinstance(start_uptime_ms, int)
            and isinstance(end_uptime_ms, int)
            and end_uptime_ms >= start_uptime_ms
            and isinstance(start_hb_ticks, int)
            and isinstance(end_hb_ticks, int)
            and end_hb_ticks >= start_hb_ticks
        )
        rep.record(
            "svc_conc_uptime_monotonic_no_reset",
            up_ok,
            {
                "start_uptime_ms": start_uptime_ms,
                "end_uptime_ms": end_uptime_ms,
                "start_hb_ticks": start_hb_ticks,
                "end_hb_ticks": end_hb_ticks,
            },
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
            "svc_conc_end_heap_verified",
            len(miss_eu) == 0 and len(miss_eh) == 0 and len(heap_violations) == 0,
            {"start": start_heap, "end": end_heap, "violations": heap_violations},
        )
        rep.record(
            "svc_conc_end_store_crc_unchanged",
            snapshot_persisted(js_end) == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "end": snapshot_persisted(js_end)},
        )

    except Exception as exc:
        error_text = str(exc)
        if loaded_modules:
            cinfo, cerrs = _reverse_named_cleanup()
            cleanup_info = cinfo
            rep.log_raw("cleanup_on_failure", cinfo)
            if cerrs:
                error_text = f"{error_text} | cleanup_errors={cerrs}"

    all_passed = error_text == "" and len(rep.checks) > 0 and all(c["passed"] for c in rep.checks)
    is_real_hil = mode == "HIL" and isinstance(sess, SerialKernelSession)
    if not all_passed:
        verdict = "FAILED"
    elif is_real_hil:
        verdict = "HIL_SVC_CONCURRENCY_PASS"
    else:
        verdict = "MOCK_SVC_CONCURRENCY_NOT_HIL"

    rep.passed = all_passed
    rep.error = error_text
    rep.finished_utc = datetime.now(timezone.utc).isoformat()

    report_dict: dict[str, Any] = {
        **rep.__dict__,
        "schema_version": "k5.9-q-svc-concurrency-v1",
        "run_tag": run_tag,
        "isolated_output_dir": str(isolated_dir),
        "hil_verified": bool(all_passed and is_real_hil),
        "acceptance_verdict": verdict,
        "historical_hwm_not_used_as_proof": True,
        "total_count_not_used_as_proof": True,
        "params": {
            "calls_per_consumer": calls_per_consumer,
            "yield_ms": yield_ms,
            "period_ms": period_ms,
            "min_overlap_pairs": min_overlap_pairs,
        },
        "concurrency_analysis": analysis,
        "cleanup": cleanup_info,
    }
    _atomic_write_json(report_path, report_dict)
    return report_dict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-Q Reversible RAM-Only Concurrent Service Bus Verification (ESP32-S31 SAFE_BOOT)"
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--calls", type=int, default=DEFAULT_CALLS_PER_CONSUMER)
    ap.add_argument("--yield-ms", type=int, default=DEFAULT_YIELD_MS)
    ap.add_argument("--period-ms", type=int, default=DEFAULT_PERIOD_MS)
    ap.add_argument("--min-overlap-pairs", type=int, default=DEFAULT_MIN_OVERLAP_PAIRS)
    ap.add_argument("--timeout-s", type=float, default=DEFAULT_COMPLETION_TIMEOUT_S)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--mdl-dir", type=Path, required=True, help="Directory holding (or receiving via --build-modules) RV32 .mdl files")
    ap.add_argument("--build-modules", action="store_true", help="Compile & pack the 3 K5.9-Q RV32 .mdl modules offline into --mdl-dir")
    ap.add_argument("--build-only", action="store_true", help="Only build & verify RV32 .mdl files offline (never opens serial)")
    ap.add_argument("--evidence-dir", type=Path, default=None, help="Read-only directory containing passing HIL L1 report")
    ap.add_argument("--out-dir", type=Path, default=None, help="Parent directory for isolated svc_conc_<UTC>_<id> output")
    args = ap.parse_args(argv)

    if args.build_modules or args.build_only:
        manifest = build_conc_rv32_modules(args.mdl_dir)
        print(
            f"[SVC_CONCURRENCY] built {len(manifest['modules'])} RV32 modules into {args.mdl_dir}: "
            + ", ".join(f"{m['file_stem']}={m['header_crc32']}({m['size_bytes']}B)" for m in manifest["modules"])
        )
        if args.build_only:
            return 0

    if args.evidence_dir is None or args.out_dir is None:
        print("[SVC_CONCURRENCY] REFUSED: --evidence-dir and --out-dir are required unless --build-only.")
        return 2
    if not (2 <= args.calls <= MAX_CALLS_PER_CONSUMER):
        print(f"[SVC_CONCURRENCY] REFUSED: --calls {args.calls} out of range [2, {MAX_CALLS_PER_CONSUMER}].")
        return 2
    if not (1 <= args.yield_ms <= 80) or not (5 <= args.period_ms <= 200):
        print("[SVC_CONCURRENCY] REFUSED: --yield-ms must be in [1, 80] and --period-ms in [5, 200].")
        return 2

    # Pre-serial fail-closed gate (NEVER opens COM7 without passing HIL L1 and verified RV32 .mdl binaries!)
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
        for spec in CONC_MODULE_SPECS:
            p = args.mdl_dir / f"{spec.file_stem}.mdl"
            if not p.is_file():
                raise FileNotFoundError(f"Missing K5.9-Q RV32 binary: {p} (run with --build-modules)")
            verify_mdl_against_spec(p, spec)
    except Exception as exc:
        print(f"[SVC_CONCURRENCY] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    sess = SerialKernelSession(args.port, args.baud, read_mode="adaptive")
    try:
        report = run_svc_concurrency(
            sess,
            args.evidence_dir,
            args.mdl_dir,
            args.out_dir,
            calls_per_consumer=args.calls,
            yield_ms=args.yield_ms,
            period_ms=args.period_ms,
            min_overlap_pairs=args.min_overlap_pairs,
            completion_timeout_s=args.timeout_s,
            max_heap_drift_bytes=args.max_heap_drift_bytes,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            port=args.port,
            mode="HIL",
        )
    finally:
        sess.close()

    ca = report.get("concurrency_analysis") or {}
    print(
        f"[SVC_CONCURRENCY] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"overlap_pairs={ca.get('interval_overlap_pairs')} strict_queue_overlaps={ca.get('strict_in_flight_queue_overlaps')} "
        f"switches={ca.get('recomputed_switches')} live_in_use_max={ca.get('live_in_use_max_sampled')} "
        f"out={report['isolated_output_dir']} error={report['error']!r}"
    )
    return 0 if report["hil_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
