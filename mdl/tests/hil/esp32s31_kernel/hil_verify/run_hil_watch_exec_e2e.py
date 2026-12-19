#!/usr/bin/env python3
"""K5.9-N Optional Behavioral Save-to-Effective (< 2s) Verification Entrypoint.

Proves that saving modified module C source ACTUALLY compiles, mock-checks,
hot-replaces RAM-only on the board, and EXECUTES the new computation logic on
a fresh runtime challenge — NEVER substituting CRC32 + RUNNING for execution!

Preserves existing `watch-e2e` (`mdl/tools/harness/save_to_effective.py`) and
its 7-node CRC metrics completely untouched; adds an optional independent
behavioral acceptance layer on top of the SAME real infrastructure:
  - Dedicated zero-peripheral RV32 module: `mdl/tests/modules/live_exec_probe/module.c`
    (ZERO GPIO/I2C/RMT/Timer/DMA/Flash claims).
  - Mutates ONLY an isolated temporary copy of `module.c` on each cycle,
    changing the actual C computational logic across 4 distinct algebraic modes
    with per-cycle parameters (NEVER just a retained string!).
  - Reuses real `wait_for_file_save()` polling watcher, real `MdlHarness.push()`
    (`mock_host` + RV32 compile/pack + RAM-only `persist=False` MDLC push +
    CRC readback), and K5.9-L1 adaptive prompt-safe console reading on the SAME
    open serial handle (zero second port open, zero DTR/RTS reset).
  - After every hot-replace, sends `exec_probe <fresh_challenge>` and strictly
    verifies:
      * Single `LIVE_EXEC_OK: rev=<R> ch=<C> ans=<A> calls=1` preceding `cmd_ret=<A>`
      * `ans == expected_ans > 0` matches the NEW cycle's formula oracle AND differs
        from prior revisions' formulas on the same challenge
      * `calls == 1` (proves freshly replaced instance, not stale cached module)
      * Rejects old outputs, cached/replayed challenges, fake prompts, errors,
        truncation, and timeouts.
  - Reports separately:
      * `save_to_crc_verify_ms` (preserved old watch-e2e milestone)
      * `save_to_verified_answer_ms` (p50/p95/max, failures, per-round `< 2000 ms`)
      * `exec_cmd_ms` (challenge command round-trip)
      * Explicit `crc_is_not_execution_proof: true`.
  - Enforces same-device/same-firmware/same-run HIL L1, read-only `SAFE_BOOT`,
    empty slots/services/IRQs/deferred_reclaim, `mdl_store` CRC match before
    and after, and strictly named RAM-only unload of ONLY `live_exec_probe`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
for _p in (str(SCRIPT_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from hil_common import (  # noqa: E402
    ByteStreamKernelSession,
    StageReport,
    git_head_info,
    require_prior_stage,
    snapshot_persisted,
    validate_console_command_output,
    validate_kernel_json_schema,
)
from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import DictCodec  # noqa: E402
from mdl.tools.harness.save_to_effective import (  # noqa: E402
    BUDGET_E2E_MS,
    _snapshot_file,
    wait_for_file_save,
)
from mdl.tools.harness.transport import (  # noqa: E402
    SerialDeviceTransport,
    classify_transport,
    transport_open_telemetry,
)
from run_hil_l2_irq_rpc import parse_irqs_output  # noqa: E402
from run_hil_ram1000 import (  # noqa: E402
    HEAP_METRIC_KEYS,
    _atomic_write_json,
    _check_clean_runtime_state,
    _extract_heap_metrics,
    _extract_l1_persisted_snapshot,
    _extract_uptime_and_hb,
    _sha256_file,
    summarize_distribution,
)

PROBE_MODULE_NAME = "live_exec_probe"
PROBE_CMD_NAME = "exec_probe"
PROBE_SOURCE_PATH = REPO_ROOT / "mdl" / "tests" / "modules" / "live_exec_probe" / "module.c"
LOGIC_BEGIN_MARKER = "/* LIVE_EXEC_LOGIC_BEGIN */"
LOGIC_END_MARKER = "/* LIVE_EXEC_LOGIC_END */"

DEFAULT_CYCLES = 5
MAX_CYCLES = 50
DEFAULT_POLL_MS = 20.0
DEFAULT_EXEC_TIMEOUT_S = 2.0
FIXED_2S_BUDGET_MS = float(BUDGET_E2E_MS)


def _require_positive_finite(name: str, value: Any) -> float:
    """Strictly require a finite float > 0; reject bool, NaN, +/-Inf, 0, and negatives."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number > 0, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a finite number > 0, got {value!r}")
    return fval


def evaluate_round_latency_gates(raw_elapsed_ms: float, custom_budget_ms: float) -> dict[str, Any]:
    """Evaluate fixed strict <2000ms acceptance independently from optional custom budget.

    Rules:
      - `within_2s_budget` ALWAYS uses unrounded `raw_elapsed_ms < 2000.0` (strictly `<`).
      - `custom_budget_ms` MUST be finite and `> 0`; evaluated separately in `within_custom_budget`
        and NEVER relaxes or substitutes for the fixed 2s acceptance threshold.
    """
    cb = _require_positive_finite("budget_ms", custom_budget_ms)
    raw_ok = (
        not isinstance(raw_elapsed_ms, bool)
        and isinstance(raw_elapsed_ms, (int, float))
        and math.isfinite(float(raw_elapsed_ms))
        and float(raw_elapsed_ms) >= 0.0
    )
    raw_val = float(raw_elapsed_ms) if raw_ok else None
    return {
        "raw_elapsed_ms": raw_val,
        "fixed_2s_budget_ms": FIXED_2S_BUDGET_MS,
        "within_2s_budget": bool(raw_val is not None and raw_val < FIXED_2S_BUDGET_MS),
        "custom_budget_ms": cb,
        "within_custom_budget": bool(raw_val is not None and raw_val < cb),
    }

LIVE_EXEC_OK_RE = re.compile(
    r"^LIVE_EXEC_OK:\s+rev=(?P<rev>\d+)\s+ch=(?P<ch>\d+)\s+ans=(?P<ans>\d+)\s+calls=(?P<calls>\d+)$"
)
CMD_RET_LINE_RE = re.compile(r"^cmd_ret=(?P<ret>-?\d+)$")


@dataclass(frozen=True)
class RoundLogicSpec:
    rev_id: int
    mode: int
    mult: int
    add: int
    xor_mask: int
    mix: int


def make_round_logic_spec(cycle: int) -> RoundLogicSpec:
    """Deterministic per-cycle distinct computational logic specification."""
    if cycle < 1:
        raise ValueError(f"cycle must be >= 1, got {cycle}")
    mode = (cycle - 1) % 4
    mult = 19 + (cycle * 14)
    add = 37 + (cycle * 23)
    xor_mask = (0x5A3C ^ ((cycle * 0x1357) & 0xFFFF)) & 0xFFFF
    mix = 11 + (cycle * 6)
    return RoundLogicSpec(
        rev_id=cycle,
        mode=mode,
        mult=mult,
        add=add,
        xor_mask=xor_mask,
        mix=mix,
    )


def compute_expected_answer(spec: RoundLogicSpec, challenge: int) -> int:
    """Bit-exact Python oracle matching the generated RV32 C `live_exec_compute()`."""
    if not (1 <= challenge <= 65535):
        raise ValueError(f"challenge must be in [1, 65535], got {challenge}")
    x = challenge & 0xFFFF
    if spec.mode == 0:
        v = ((x * spec.mult + spec.add) & 0xFFFFFFFF) ^ spec.xor_mask
        v = ((v + ((x >> 2) * spec.mix)) & 0x3FFFFFFF) + 1
    elif spec.mode == 1:
        sq = (x * x) % 65521
        v = ((sq * spec.mult + spec.add) & 0xFFFFFFFF) ^ spec.xor_mask
        v = ((v + (x * spec.mix)) & 0x3FFFFFFF) + 1
    elif spec.mode == 2:
        s1 = (x * spec.mult + spec.add) % 65521
        s2 = (s1 * spec.mix + spec.add + spec.rev_id) % 65521
        v = (((s1 * 131 + s2) & 0xFFFFFFFF) ^ spec.xor_mask) & 0x3FFFFFFF
        v = v + 1
    else:
        t = (x * spec.mult + spec.add) if (x & 1) else (x * spec.mix + spec.add + 19)
        v = (((t & 0xFFFFFFFF) ^ spec.xor_mask) + ((x >> 1) * (spec.mult + 3))) & 0x3FFFFFFF
        v = v + 1
    assert 1 <= v <= 0x7FFFFFFF
    return int(v)


def render_round_logic_c(spec: RoundLogicSpec) -> str:
    """Generate distinct C computational logic for the temporary source copy."""
    if spec.mode == 0:
        body = (
            "    uint32_t x = challenge & 0xFFFFu;\n"
            "    uint32_t v = ((x * LIVE_EXEC_MULT) + LIVE_EXEC_ADD) ^ LIVE_EXEC_XOR;\n"
            "    v = ((v + ((x >> 2) * LIVE_EXEC_MIX)) & 0x3FFFFFFFu) + 1u;\n"
            "    return v;"
        )
    elif spec.mode == 1:
        body = (
            "    uint32_t x = challenge & 0xFFFFu;\n"
            "    uint32_t sq = (x * x) % 65521u;\n"
            "    uint32_t v = ((sq * LIVE_EXEC_MULT) + LIVE_EXEC_ADD) ^ LIVE_EXEC_XOR;\n"
            "    v = ((v + (x * LIVE_EXEC_MIX)) & 0x3FFFFFFFu) + 1u;\n"
            "    return v;"
        )
    elif spec.mode == 2:
        body = (
            "    uint32_t x = challenge & 0xFFFFu;\n"
            "    uint32_t s1 = (x * LIVE_EXEC_MULT + LIVE_EXEC_ADD) % 65521u;\n"
            "    uint32_t s2 = (s1 * LIVE_EXEC_MIX + LIVE_EXEC_ADD + LIVE_EXEC_REV_ID) % 65521u;\n"
            "    uint32_t v = (((s1 * 131u + s2) ^ LIVE_EXEC_XOR) & 0x3FFFFFFFu) + 1u;\n"
            "    return v;"
        )
    else:
        body = (
            "    uint32_t x = challenge & 0xFFFFu;\n"
            "    uint32_t t = (x & 1u) ? (x * LIVE_EXEC_MULT + LIVE_EXEC_ADD)\n"
            "                          : (x * LIVE_EXEC_MIX + LIVE_EXEC_ADD + 19u);\n"
            "    uint32_t v = (((t ^ LIVE_EXEC_XOR) + ((x >> 1) * (LIVE_EXEC_MULT + 3u))) & 0x3FFFFFFFu) + 1u;\n"
            "    return v;"
        )
    return (
        f"{LOGIC_BEGIN_MARKER}\n"
        f"#define LIVE_EXEC_REV_ID  {spec.rev_id}u\n"
        f"#define LIVE_EXEC_MULT    {spec.mult}u\n"
        f"#define LIVE_EXEC_ADD     {spec.add}u\n"
        f"#define LIVE_EXEC_XOR     0x{spec.xor_mask:04X}u\n"
        f"#define LIVE_EXEC_MIX     {spec.mix}u\n\n"
        f"static uint32_t live_exec_compute(uint32_t challenge)\n"
        f"{{\n"
        f"{body}\n"
        f"}}\n"
        f"{LOGIC_END_MARKER}"
    )


def mutate_temp_source_with_logic(base_source: str, spec: RoundLogicSpec) -> str:
    """Replace ONLY the delimited LIVE_EXEC_LOGIC block in a temporary copy."""
    b_idx = base_source.find(LOGIC_BEGIN_MARKER)
    e_idx = base_source.find(LOGIC_END_MARKER)
    if b_idx < 0 or e_idx < 0 or e_idx <= b_idx:
        raise ValueError("Source template missing LIVE_EXEC_LOGIC_BEGIN/END markers")
    e_end = e_idx + len(LOGIC_END_MARKER)
    return base_source[:b_idx] + render_round_logic_c(spec) + base_source[e_end:]


def choose_fresh_challenge(
    spec: RoundLogicSpec,
    *,
    prev_spec: RoundLogicSpec | None,
    used_challenges: set[int],
    used_answers: set[int],
    salt: int = 0,
) -> tuple[int, int]:
    """Select a fresh positive challenge whose expected answer is provably unique."""
    base = 1300 + ((spec.rev_id * 977 + salt) % 50000)
    for offset in range(1000):
        ch = 1000 + ((base + offset * 37) % 60000)
        if ch in used_challenges:
            continue
        ans = compute_expected_answer(spec, ch)
        if ans in used_answers:
            continue
        if prev_spec is not None and compute_expected_answer(prev_spec, ch) == ans:
            continue
        return ch, ans
    raise RuntimeError("Failed to generate a unique fresh challenge")


def validate_live_exec_output(
    raw: str,
    *,
    expected_rev: int,
    expected_challenge: int,
    expected_ans: int,
    expected_calls: int = 1,
    forbidden_old_answers: set[int] | None = None,
) -> tuple[bool, str, dict[str, int] | None]:
    """Strictly validate `exec_probe <challenge>` output; reject stale/cached/fake-prompt replies."""
    ok_base, reason_base = validate_console_command_output("exec_probe", raw)
    if not ok_base:
        return False, reason_base, None
    if "LIVE_EXEC_ERR:" in raw:
        return False, f"'exec_probe' reported LIVE_EXEC_ERR: {raw.strip()!r}", None

    ok_matches: list[tuple[int, re.Match[str]]] = []
    ret_matches: list[tuple[int, re.Match[str]]] = []
    for idx, line in enumerate(raw.splitlines()):
        s = line.strip()
        if not s or s == ">":
            continue
        if s.startswith("LIVE_EXEC_OK"):
            m = LIVE_EXEC_OK_RE.match(s)
            if not m:
                return False, f"malformed or truncated LIVE_EXEC_OK line: {s!r}", None
            ok_matches.append((idx, m))
        elif s.startswith("cmd_ret"):
            m = CMD_RET_LINE_RE.match(s)
            if not m:
                return False, f"malformed or truncated cmd_ret line: {s!r}", None
            ret_matches.append((idx, m))

    if len(ok_matches) != 1:
        return False, f"expected exactly 1 LIVE_EXEC_OK line, got {len(ok_matches)}", None
    if len(ret_matches) != 1:
        return False, f"expected exactly 1 cmd_ret line, got {len(ret_matches)}", None
    if ok_matches[0][0] >= ret_matches[0][0]:
        return False, "LIVE_EXEC_OK line must precede cmd_ret line", None

    om = ok_matches[0][1]
    rm = ret_matches[0][1]
    parsed = {
        "rev": int(om.group("rev")),
        "ch": int(om.group("ch")),
        "ans": int(om.group("ans")),
        "calls": int(om.group("calls")),
        "cmd_ret": int(rm.group("ret")),
    }
    if parsed["rev"] != expected_rev:
        return False, f"stale/wrong rev: expected {expected_rev}, got {parsed['rev']}", parsed
    if parsed["ch"] != expected_challenge:
        return False, f"cached/wrong challenge: expected {expected_challenge}, got {parsed['ch']}", parsed
    if forbidden_old_answers and parsed["ans"] in forbidden_old_answers:
        return False, f"stale/cached old answer detected: ans={parsed['ans']}", parsed
    if parsed["ans"] != expected_ans:
        return False, f"answer mismatch: expected {expected_ans}, got {parsed['ans']}", parsed
    if parsed["cmd_ret"] <= 0 or parsed["cmd_ret"] != expected_ans:
        return False, f"cmd_ret mismatch: expected {expected_ans}, got {parsed['cmd_ret']}", parsed
    if parsed["calls"] != expected_calls:
        return (
            False,
            f"calls={parsed['calls']} != expected {expected_calls} (module not freshly hot-replaced)",
            parsed,
        )
    return True, "ok", parsed


class SerialTransportConsoleBridge:
    """Reuses SerialDeviceTransport's single open handle with K5.9-L1 adaptive prompt-safe reading.

    NEVER opens a second serial port handle and NEVER triggers DTR/RTS reset.
    """

    def __init__(self, transport: SerialDeviceTransport) -> None:
        self._transport = transport

    def console_cmd(self, cmd: str, timeout_s: float = 2.0) -> str:
        with self._transport._lock:
            self._transport._open()
            ser = self._transport._ser
            assert ser is not None
            prev_timeout = getattr(ser, "timeout", None)
            try:
                sess = ByteStreamKernelSession(ser, read_mode="adaptive")
                return sess.console_cmd(cmd, timeout_s=timeout_s)
            finally:
                if prev_timeout is not None and hasattr(ser, "timeout"):
                    try:
                        ser.timeout = prev_timeout
                    except Exception:
                        pass

    def query_json(self, timeout_s: float = 2.0) -> dict[str, Any]:
        with self._transport._lock:
            self._transport._open()
            ser = self._transport._ser
            assert ser is not None
            prev_timeout = getattr(ser, "timeout", None)
            try:
                sess = ByteStreamKernelSession(ser, read_mode="adaptive")
                return sess.query_json(timeout_s=timeout_s)
            finally:
                if prev_timeout is not None and hasattr(ser, "timeout"):
                    try:
                        ser.timeout = prev_timeout
                    except Exception:
                        pass

    def named_unload(self, module_name: str) -> tuple[bool, str]:
        res = self._transport.unload(module_name, forget_persist=False)
        return True, str(res.get("device_response") or "ok")


def run_watch_exec_e2e(
    harness: MdlHarness,
    console_bridge: Any,
    evidence_dir: Path,
    out_dir: Path,
    *,
    source_path: Path = PROBE_SOURCE_PATH,
    cycles: int = DEFAULT_CYCLES,
    poll_ms: float = DEFAULT_POLL_MS,
    save_timeout_s: float = 30.0,
    exec_timeout_s: float = DEFAULT_EXEC_TIMEOUT_S,
    budget_ms: float = BUDGET_E2E_MS,
    max_heap_drift_bytes: int = 4096,
    run_id: str = "",
    device_mac: str = "",
    expected_elf_sha256: str = "",
    port: str = "COM7",
    mode: str = "HIL",
    challenge_salt: int | None = None,
) -> dict[str, Any]:
    """Execute behavioral save-to-verified-answer hot-swap acceptance in an isolated directory."""
    if isinstance(cycles, bool) or not isinstance(cycles, int) or not (1 <= cycles <= MAX_CYCLES):
        raise ValueError(f"cycles must be an int in [1, {MAX_CYCLES}], got {cycles!r}")
    poll_ms = _require_positive_finite("poll_ms", poll_ms)
    save_timeout_s = _require_positive_finite("save_timeout_s", save_timeout_s)
    exec_timeout_s = _require_positive_finite("exec_timeout_s", exec_timeout_s)
    custom_budget_ms = _require_positive_finite("budget_ms", budget_ms)
    if isinstance(max_heap_drift_bytes, bool) or not isinstance(max_heap_drift_bytes, int) or max_heap_drift_bytes < 0:
        raise ValueError(f"max_heap_drift_bytes must be an int >= 0, got {max_heap_drift_bytes!r}")
    if not source_path.is_file():
        raise FileNotFoundError(f"Probe module source not found: {source_path}")

    run_tag = f"watch_exec_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    isolated_dir = out_dir / run_tag
    isolated_dir.mkdir(parents=True, exist_ok=False)
    rounds_jsonl_path = isolated_dir / "rounds.jsonl"
    report_path = isolated_dir / "watch_exec_e2e_report.json"

    rep = StageReport(
        stage="WATCH_EXEC_E2E",
        port=port,
        mode=mode,
        run_id=run_id,
        device_mac=device_mac,
        git=git_head_info(REPO_ROOT),
    )

    dev = harness.transport
    tclass = classify_transport(dev)
    salt = challenge_salt if challenge_salt is not None else (int(time.time_ns() // 1_000_000) & 0x7FFF)
    base_src_text = source_path.read_text(encoding="utf-8")
    base_src_sha256 = hashlib.sha256(base_src_text.encode("utf-8")).hexdigest()

    module_loaded = False
    l1_persisted_snapshot: dict[str, Any] | None = None
    start_heap: dict[str, int | str] = {}
    end_heap: dict[str, int | str] = {}
    start_uptime_ms: int | str = "UNVERIFIED"
    end_uptime_ms: int | str = "UNVERIFIED"
    start_hb_ticks: int | str = "UNVERIFIED"
    end_hb_ticks: int | str = "UNVERIFIED"
    cleanup_info: dict[str, Any] | None = None

    rounds_records: list[dict[str, Any]] = []
    save_to_crc_list: list[float] = []
    save_to_answer_list: list[float] = []
    exec_cmd_ms_list: list[float] = []
    error_text = ""

    def _named_cleanup_probe() -> tuple[dict[str, Any], list[str]]:
        nonlocal module_loaded
        errs: list[str] = []
        unloaded_ok = False
        unload_msg = ""
        if module_loaded:
            try:
                unloaded_ok, unload_msg = console_bridge.named_unload(PROBE_MODULE_NAME)
                if not unloaded_ok:
                    errs.append(f"named_unload('{PROBE_MODULE_NAME}') failed: {unload_msg!r}")
                else:
                    module_loaded = False
            except Exception as uexc:
                unload_msg = str(uexc)
                errs.append(f"named_unload('{PROBE_MODULE_NAME}') exception: {uexc}")

        residual_slots: Any = "UNVERIFIED"
        residual_irqs: Any = "UNVERIFIED"
        store_unchanged: Any = "UNVERIFIED"
        try:
            js_after = console_bridge.query_json(timeout_s=exec_timeout_s)
            residual_slots = [s.get("name") for s in (js_after.get("slots") or []) if isinstance(s, dict)]
            if residual_slots:
                errs.append(f"residual slots after unload: {residual_slots!r}")
            if l1_persisted_snapshot is not None:
                store_unchanged = (snapshot_persisted(js_after) == l1_persisted_snapshot)
                if not store_unchanged:
                    errs.append("mdl_store drifted after cleanup")
        except Exception as qexc:
            errs.append(f"post-cleanup json failed: {qexc}")

        try:
            parsed_irqs = parse_irqs_output(console_bridge.console_cmd("irqs", timeout_s=exec_timeout_s))
            residual_irqs = parsed_irqs.get("active_routes")
            if not parsed_irqs.get("ok") or residual_irqs != 0:
                errs.append(f"residual IRQ routes after cleanup: {parsed_irqs!r}")
        except Exception as iexc:
            errs.append(f"post-cleanup irqs failed: {iexc}")

        return (
            {
                "module": PROBE_MODULE_NAME,
                "unloaded_ok": unloaded_ok,
                "unload_msg": unload_msg,
                "residual_slots": residual_slots,
                "residual_active_irq_routes": residual_irqs,
                "mdl_store_unchanged": store_unchanged,
                "errors": errs,
            },
            errs,
        )

    try:
        # 1. Fail-closed L1 evidence-chain gate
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
            "watch_exec_precondition_l1_verified",
            True,
            {
                "l1_run_id": prior_l1.get("run_id"),
                "l1_device_mac": prior_l1.get("device_mac"),
                "l1_elf_sha256": l1_elf_sha,
            },
        )

        # 2. Pre-run live device gates: schema, firmware ID, read-only SAFE_BOOT, clean runtime, 0 IRQs, store match
        js_start = console_bridge.query_json(timeout_s=exec_timeout_s)
        rep.log_raw("json_start", js_start)
        schema_errs = validate_kernel_json_schema(js_start)
        rep.record("watch_exec_start_json_schema_valid", len(schema_errs) == 0, {"errors": schema_errs})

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
            "watch_exec_firmware_matches_l1",
            live_elf_sha == l1_elf_sha,
            {"live": live_elf_sha, "l1": l1_elf_sha},
        )
        rep.record(
            "watch_exec_safe_boot_readonly",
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
        rep.record("watch_exec_start_runtime_clean", clean_s, clean_s_detail)

        irqs_start = parse_irqs_output(console_bridge.console_cmd("irqs", timeout_s=exec_timeout_s))
        rep.record(
            "watch_exec_start_irqs_clean",
            irqs_start["ok"] is True and irqs_start["active_routes"] == 0,
            irqs_start,
        )
        rep.record(
            "watch_exec_start_store_matches_l1",
            snapshot_persisted(js_start) == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "start": snapshot_persisted(js_start)},
        )
        start_heap, miss_sh = _extract_heap_metrics(js_start)
        start_uptime_ms, start_hb_ticks, miss_su = _extract_uptime_and_hb(js_start)
        rep.record(
            "watch_exec_start_metrics_complete",
            len(miss_sh) == 0 and len(miss_su) == 0,
            {"missing": sorted(set(miss_sh) | set(miss_su))},
        )

        failed_pre = [c["name"] for c in rep.checks if not c["passed"]]
        if failed_pre:
            raise RuntimeError(f"Pre-run safety gate(s) failed (zero pushes executed): {failed_pre}")

        # 3. Isolated temporary copy save -> watch -> mock -> compile/pack -> RAM push -> challenge execution loop
        poll_s = poll_ms / 1000.0
        used_challenges: set[int] = set()
        used_answers: set[int] = set()
        prev_spec: RoundLogicSpec | None = None
        prev_crc32: str | None = None

        with tempfile.TemporaryDirectory(prefix="mdl_watch_exec_probe_") as td, rounds_jsonl_path.open(
            "w", encoding="utf-8"
        ) as jf:
            tmp_dir = Path(td) / PROBE_MODULE_NAME
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_mod = tmp_dir / "module.c"
            tmp_mod.write_text(base_src_text, encoding="utf-8", newline="\n")
            baseline = _snapshot_file(tmp_mod)

            for cyc in range(1, cycles + 1):
                spec = make_round_logic_spec(cyc)
                challenge, expected_ans = choose_fresh_challenge(
                    spec,
                    prev_spec=prev_spec,
                    used_challenges=used_challenges,
                    used_answers=used_answers,
                    salt=salt,
                )
                mutated_src = mutate_temp_source_with_logic(base_src_text, spec)
                save_perf_box: dict[str, Any] = {"t": None, "err": None}

                def _writer(src_txt: str = mutated_src, c: int = cyc) -> None:
                    try:
                        time.sleep(max(0.005, poll_s * 0.5))
                        tmp_w = tmp_mod.parent / f".module.c.tmp.{c}"
                        with tmp_w.open("w", encoding="utf-8", newline="\n") as fh:
                            fh.write(src_txt)
                            fh.flush()
                        for attempt in range(40):
                            try:
                                save_perf_box["t"] = time.perf_counter()
                                tmp_w.replace(tmp_mod)
                                break
                            except PermissionError:
                                save_perf_box["t"] = None
                                if attempt == 39:
                                    raise
                                time.sleep(0.005)
                    except Exception as wexc:
                        save_perf_box["err"] = str(wexc)

                wt = threading.Thread(target=_writer, daemon=True)
                wt.start()
                save_ev = wait_for_file_save(
                    tmp_mod,
                    baseline,
                    poll_interval_s=poll_s,
                    timeout_s=save_timeout_s,
                    save_perf_ref=lambda: save_perf_box["t"],
                )
                wt.join(timeout=2.0)
                if save_perf_box["err"]:
                    raise RuntimeError(f"cycle {cyc} temp source write failed: {save_perf_box['err']}")
                if save_ev is not None and save_ev.get("save_perf_s") is None and save_perf_box["t"] is not None:
                    save_ev = dict(save_ev)
                    save_ev["save_perf_s"] = float(save_perf_box["t"])
                    save_ev["detect_ms"] = max(
                        0.0,
                        round((float(save_ev["detect_perf_s"]) - float(save_perf_box["t"])) * 1000.0, 3),
                    )

                row: dict[str, Any] = {
                    "cycle": cyc,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "rev_id": spec.rev_id,
                    "logic_mode": spec.mode,
                    "challenge": challenge,
                    "expected_answer": expected_ans,
                    "previous_rev_answer_for_challenge": (
                        compute_expected_answer(prev_spec, challenge) if prev_spec is not None else None
                    ),
                    "persist": False,
                    "crc32_before": prev_crc32,
                    "crc32_after": None,
                    "crc_changed": False,
                    "push_ok": False,
                    "behavior_verified": False,
                    "fixed_2s_budget_ms": FIXED_2S_BUDGET_MS,
                    "within_2s_budget": False,
                    "custom_budget_ms": custom_budget_ms,
                    "within_custom_budget": False,
                    "detect_ms": None,
                    "mock_ms": None,
                    "compile_pack_ms": None,
                    "transfer_ms": None,
                    "verify_ms": None,
                    "save_to_crc_verify_ms": None,
                    "exec_cmd_ms": None,
                    "save_to_verified_answer_raw_ms": None,
                    "save_to_verified_answer_ms": None,
                    "parsed_exec": None,
                    "ok": False,
                    "error": "",
                }

                if save_ev is None or save_ev.get("save_perf_s") is None:
                    row["error"] = f"cycle {cyc} watcher save_wait_timeout"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    rounds_records.append(row)
                    raise RuntimeError(row["error"])

                baseline = save_ev["snapshot"]
                save_perf_s = float(save_ev["save_perf_s"])
                row["detect_ms"] = round(float(save_ev["detect_ms"]), 3)

                # Real watch-e2e pipeline: mock_host -> RV32 compile/pack -> RAM-only push -> CRC readback
                push_res = harness.push(
                    tmp_mod,
                    target="esp32s31",
                    name=PROBE_MODULE_NAME,
                    persist=False,
                    run_mock=True,
                    synthetic=False,
                )
                push_done_perf_s = time.perf_counter()
                row["save_to_crc_verify_ms"] = round((push_done_perf_s - save_perf_s) * 1000.0, 3)

                t_raw = push_res.get("timing_ms") or {}
                row["mock_ms"] = t_raw.get("mock_host")
                row["compile_pack_ms"] = t_raw.get("compile_pack")
                row["transfer_ms"] = t_raw.get("transfer")
                row["verify_ms"] = t_raw.get("verify")

                if not push_res.get("ok"):
                    err_obj = push_res.get("error") or {}
                    row["error"] = f"cycle {cyc} harness.push failed: {err_obj.get('code')}: {err_obj.get('message')}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    rounds_records.append(row)
                    raise RuntimeError(row["error"])

                module_loaded = True
                row["push_ok"] = True
                pdata = push_res.get("data") or {}
                raw_crc = (
                    (pdata.get("readback_verified") or {}).get("crc32")
                    or (pdata.get("module") or {}).get("crc32")
                    or (pdata.get("manifest") or {}).get("crc32")
                    or pdata.get("crc32")
                )
                new_crc = str(raw_crc).strip().upper() if raw_crc else None
                if not new_crc or not new_crc.startswith("0X") or len(new_crc) != 10:
                    row["error"] = f"cycle {cyc} missing unambiguous readback CRC32 ({raw_crc!r})"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    rounds_records.append(row)
                    raise RuntimeError(row["error"])
                row["crc32_after"] = new_crc
                row["crc_changed"] = (prev_crc32 is None) or (new_crc != prev_crc32)
                if prev_crc32 is not None and new_crc == prev_crc32:
                    row["error"] = f"cycle {cyc} CRC32 did not change after logic mutation ({new_crc})"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    rounds_records.append(row)
                    raise RuntimeError(row["error"])

                # Behavioral execution proof: invoke live challenge on the newly hot-replaced module!
                t_exec0 = time.perf_counter()
                raw_exec = console_bridge.console_cmd(f"{PROBE_CMD_NAME} {challenge}", timeout_s=exec_timeout_s)
                exec_done_perf_s = time.perf_counter()
                raw_exec_cmd_ms = (exec_done_perf_s - t_exec0) * 1000.0
                raw_answer_ms = (exec_done_perf_s - save_perf_s) * 1000.0
                row["exec_cmd_ms"] = round(raw_exec_cmd_ms, 3)
                row["save_to_verified_answer_raw_ms"] = raw_answer_ms
                row["save_to_verified_answer_ms"] = round(raw_answer_ms, 3)

                ok_exec, reason_exec, parsed_exec = validate_live_exec_output(
                    raw_exec,
                    expected_rev=spec.rev_id,
                    expected_challenge=challenge,
                    expected_ans=expected_ans,
                    expected_calls=1,
                    forbidden_old_answers=used_answers,
                )
                row["parsed_exec"] = parsed_exec
                if not ok_exec:
                    rep.log_raw(f"cycle_{cyc}_failed_exec_raw", raw_exec)
                    row["error"] = f"cycle {cyc} behavioral exec verification failed: {reason_exec}"
                    jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    jf.flush()
                    rounds_records.append(row)
                    raise RuntimeError(row["error"])

                gates = evaluate_round_latency_gates(raw_answer_ms, custom_budget_ms)
                row["behavior_verified"] = True
                row["within_2s_budget"] = gates["within_2s_budget"]
                row["within_custom_budget"] = gates["within_custom_budget"]
                row["ok"] = True
                jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                jf.flush()
                rounds_records.append(row)

                save_to_crc_list.append(float(row["save_to_crc_verify_ms"]))
                save_to_answer_list.append(float(row["save_to_verified_answer_ms"]))
                exec_cmd_ms_list.append(float(row["exec_cmd_ms"]))
                used_challenges.add(challenge)
                used_answers.add(expected_ans)
                prev_spec = spec
                prev_crc32 = new_crc

        rep.record(
            "watch_exec_all_cycles_behavior_verified",
            len(rounds_records) == cycles and all(r["behavior_verified"] for r in rounds_records),
            {"cycles_completed": len(rounds_records), "target_cycles": cycles},
        )

        # 4. Verify repository source was NEVER modified!
        after_src_sha256 = hashlib.sha256(source_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        rep.record(
            "watch_exec_repo_source_untouched",
            after_src_sha256 == base_src_sha256,
            {"before_sha256": base_src_sha256, "after_sha256": after_src_sha256},
        )

        # 5. Strictly named RAM-only unload of ONLY `live_exec_probe`
        ok_u, msg_u = console_bridge.named_unload(PROBE_MODULE_NAME)
        rep.record("watch_exec_named_unload_probe", ok_u, {"module": PROBE_MODULE_NAME, "msg": msg_u})
        module_loaded = False

        # 6. Post-unload live verification: 0 IRQs, empty slots/services, monotonic uptime, heap, store unchanged
        irqs_end = parse_irqs_output(console_bridge.console_cmd("irqs", timeout_s=exec_timeout_s))
        rep.record(
            "watch_exec_end_irqs_clean",
            irqs_end["ok"] is True and irqs_end["active_routes"] == 0,
            irqs_end,
        )
        js_end = console_bridge.query_json(timeout_s=exec_timeout_s)
        rep.log_raw("json_end", js_end)
        end_schema = validate_kernel_json_schema(js_end)
        rep.record("watch_exec_end_json_schema_valid", len(end_schema) == 0, {"errors": end_schema})
        clean_e, clean_e_detail = _check_clean_runtime_state(js_end)
        rep.record("watch_exec_end_runtime_clean", clean_e, clean_e_detail)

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
            "watch_exec_uptime_monotonic_no_reset",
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
            "watch_exec_end_heap_verified",
            len(miss_eu) == 0 and len(miss_eh) == 0 and len(heap_violations) == 0,
            {"start": start_heap, "end": end_heap, "violations": heap_violations},
        )
        rep.record(
            "watch_exec_end_store_crc_unchanged",
            snapshot_persisted(js_end) == l1_persisted_snapshot,
            {"l1": l1_persisted_snapshot, "end": snapshot_persisted(js_end)},
        )

    except Exception as exc:
        error_text = str(exc)
        if module_loaded:
            cleanup_info, cleanup_errs = _named_cleanup_probe()
            rep.log_raw("cleanup_on_failure", cleanup_info)
            if cleanup_errs:
                error_text = f"{error_text} | cleanup_errors={cleanup_errs}"

    passed_cycles = sum(1 for r in rounds_records if r["ok"] and r["behavior_verified"])
    failed_cycles = cycles - passed_cycles
    under_2s_cycles = sum(1 for r in rounds_records if r["ok"] and r["within_2s_budget"])
    within_custom_cycles = sum(1 for r in rounds_records if r["ok"] and r["within_custom_budget"])
    all_functional_ok = (
        error_text == ""
        and len(rep.checks) > 0
        and all(c["passed"] for c in rep.checks)
        and passed_cycles == cycles
    )
    all_under_2s = all_functional_ok and (under_2s_cycles == cycles)
    all_within_custom = all_functional_ok and (within_custom_cycles == cycles)

    tele = transport_open_telemetry(dev)
    hil_verified = bool(
        all_functional_ok
        and mode == "HIL"
        and tclass == "physical_serial"
        and tele.get("serial_port_opened") is True
    )
    hil_under_2s_accepted = bool(hil_verified and all_under_2s)

    if not all_functional_ok:
        verdict = "FAILED"
    elif mode == "HIL" and tclass == "physical_serial":
        verdict = "HIL_WATCH_EXEC_E2E_PASS_UNDER_2S" if hil_under_2s_accepted else "HIL_WATCH_EXEC_E2E_OVER_2S"
    else:
        verdict = "MOCK_WATCH_EXEC_E2E_NOT_HIL"

    rep.passed = all_functional_ok
    rep.error = error_text
    rep.finished_utc = datetime.now(timezone.utc).isoformat()

    report_dict: dict[str, Any] = {
        **rep.__dict__,
        "schema_version": "k5.9-n-watch-exec-e2e-v1",
        "run_tag": run_tag,
        "isolated_output_dir": str(isolated_dir),
        "transport_class": tclass,
        "transport_telemetry": tele,
        "crc_is_not_execution_proof": True,
        "custom_budget_cannot_relax_2s_acceptance": True,
        "hil_verified": hil_verified,
        "hil_watch_exec_under_2s_accepted": hil_under_2s_accepted,
        "acceptance_verdict": verdict,
        "fixed_2s_budget_ms": FIXED_2S_BUDGET_MS,
        "custom_budget_ms": custom_budget_ms,
        "budget_ms": custom_budget_ms,
        "cycles_target": cycles,
        "cycles_behavior_passed": passed_cycles,
        "cycles_failed": failed_cycles,
        "cycles_under_2s": under_2s_cycles,
        "all_cycles_under_2s": all_under_2s,
        "cycles_within_custom_budget": within_custom_cycles,
        "all_cycles_within_custom_budget": all_within_custom,
        "latency_metrics_ms": {
            "save_to_crc_verify_ms_legacy_metric": summarize_distribution(save_to_crc_list),
            "save_to_verified_answer_ms": summarize_distribution(save_to_answer_list),
            "exec_cmd_ms": summarize_distribution(exec_cmd_ms_list),
        },
        "rounds_jsonl": str(rounds_jsonl_path),
        "rounds_jsonl_sha256": _sha256_file(rounds_jsonl_path) if rounds_jsonl_path.exists() else None,
        "cleanup_on_failure": cleanup_info,
    }
    _atomic_write_json(report_path, report_dict)
    return report_dict


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-N Optional Behavioral Save-to-Verified-Answer (< 2s) Verification"
    )
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--cycles", type=int, default=DEFAULT_CYCLES)
    ap.add_argument("--poll-ms", type=float, default=DEFAULT_POLL_MS)
    ap.add_argument("--budget-ms", type=float, default=BUDGET_E2E_MS)
    ap.add_argument("--exec-timeout-s", type=float, default=DEFAULT_EXEC_TIMEOUT_S)
    ap.add_argument("--max-heap-drift-bytes", type=int, default=4096)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--device-mac", default="")
    ap.add_argument("--expected-elf-sha256", default="")
    ap.add_argument("--source", type=Path, default=PROBE_SOURCE_PATH)
    ap.add_argument(
        "--evidence-dir",
        type=Path,
        required=True,
        help="Read-only directory containing passing HIL L1 report (NEVER overwritten)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Parent directory where a unique isolated watch_exec_<UTC>_<id> folder is created",
    )
    args = ap.parse_args(argv)

    if not (1 <= args.cycles <= MAX_CYCLES):
        print(f"[WATCH_EXEC_E2E] REFUSED: --cycles {args.cycles} out of range [1, {MAX_CYCLES}].")
        return 2
    try:
        _require_positive_finite("--poll-ms", args.poll_ms)
        _require_positive_finite("--budget-ms", args.budget_ms)
        _require_positive_finite("--exec-timeout-s", args.exec_timeout_s)
    except ValueError as exc:
        print(f"[WATCH_EXEC_E2E] REFUSED: {exc}")
        return 2
    if args.max_heap_drift_bytes < 0:
        print(f"[WATCH_EXEC_E2E] REFUSED: --max-heap-drift-bytes must be >= 0, got {args.max_heap_drift_bytes}.")
        return 2

    # Pre-serial fail-closed gate (NEVER opens COM7 without passing HIL L1 & valid source template!)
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
        if not args.source.is_file():
            raise FileNotFoundError(f"Probe source not found: {args.source}")
        src_txt = args.source.read_text(encoding="utf-8")
        mutate_temp_source_with_logic(src_txt, make_round_logic_spec(1))
    except Exception as exc:
        print(f"[WATCH_EXEC_E2E] PRECONDITION FAILED (serial NOT opened): {exc}")
        return 1

    transport = SerialDeviceTransport(port=args.port, baud=args.baud, target="esp32s31")
    codec = DictCodec.load()
    harness = MdlHarness(transport=transport, dict_codec=codec)
    bridge = SerialTransportConsoleBridge(transport)
    try:
        report = run_watch_exec_e2e(
            harness,
            bridge,
            args.evidence_dir,
            args.out_dir,
            source_path=args.source,
            cycles=args.cycles,
            poll_ms=args.poll_ms,
            exec_timeout_s=args.exec_timeout_s,
            budget_ms=args.budget_ms,
            max_heap_drift_bytes=args.max_heap_drift_bytes,
            run_id=args.run_id,
            device_mac=args.device_mac,
            expected_elf_sha256=args.expected_elf_sha256,
            port=args.port,
            mode="HIL",
        )
    finally:
        transport.close()

    st = report["latency_metrics_ms"]["save_to_verified_answer_ms"]
    print(
        f"[WATCH_EXEC_E2E] verdict={report['acceptance_verdict']} passed={report['passed']} "
        f"cycles={report['cycles_behavior_passed']}/{report['cycles_target']} "
        f"under_2s={report['cycles_under_2s']}/{report['cycles_target']} "
        f"within_custom={report['cycles_within_custom_budget']}/{report['cycles_target']}"
        f"(budget={report['custom_budget_ms']}ms) "
        f"save_to_answer_p50={st.get('p50')}ms p95={st.get('p95')}ms max={st.get('max')}ms "
        f"out={report['isolated_output_dir']} error={report['error']!r}"
    )
    return 0 if report["hil_watch_exec_under_2s_accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
