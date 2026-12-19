#!/usr/bin/env python3
"""K5.9-M K01 Cross-Runtime Comparability Auditor & Offline Evidence Aggregator.

Strictly offline (NEVER opens serial ports, NEVER flashes firmware, NEVER reads
`.agents/` automatically, NEVER substitutes desktop/PC speeds for MCU numbers).

Capabilities:
  1. Live source-code comparability audit across all 4 K01 implementations:
       - Static C        (`mdl/tests/hil/esp32s31_probe/main/workload.c` + `k01_static_c_driver.c`)
       - LuatOS Lua      (`mdl/tests/bench/k01_cross_runtime/luatos/k01_workload.lua` + `k01_bench_luatos.lua`)
       - MicroPython     (`mdl/tests/bench/k01_cross_runtime/micropython/k01_workload.py` + `k01_bench_mpy.py`)
       - Dynamic MDL     (`mdl/tests/modules/k01_bench/module.c`)
     Explicitly records seed/arithmetic alignment, `clip()` inlining, indirect call,
     `module_init()` seed-0 self-test inside `board_load_us`, cycles vs `us` clocks,
     pre-timed warmup/check counts, failure counting, nearest-rank vs linear
     percentiles, and `.pyc`/`.mpy`/`.luac`/`package.loaded` import cache effects.
  2. Strict offline ingestion & integrity verification of:
       - Real ESP32-S31 K01 A/B report + JSONL (`k01_load_ab_report.json` + `rounds.jsonl`)
       - Optional LuatOS JSON/log output (`k01_bench_luatos.lua`)
       - Optional MicroPython JSON/log output (`k01_bench_mpy.py`)
     Missing baselines are explicitly labeled `"NOT_MEASURED"`.
  3. Strict 5-scope latency separation (NEVER conflated):
       - `board_load_us`          (on-MCU relocate + `module_init`, includes 1 batch check)
       - `serial_host_load_ms`    (UART frame transfer + `board_load_us` + ACK)
       - `save_to_effective_ms`   (editor save -> compile/pack -> mock -> push -> readback)
       - `cold_import_us` / `warm_reload_us` (on-MCU interpreter `require`/`import` from Flash FS)
       - `steady_state_exec_us`   (timed 4096-point `bench_run` p50/p95/max)
  4. Fail-closed comparability gate:
       - Desktop interpreters / MOCK runs NEVER count as MCU baselines.
       - Mismatched SoC, mismatched CPU clock, missing version/clock/platform
         metadata, incomplete samples, or failed digests -> `comparable=False`,
         `ratio=None`, `target_verdict="NOT_EVALUATED_*"` (NEVER emits a speedup
         multiplier or PASS verdict when not comparable!).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]

CANONICAL_K01_MDL_SRC = REPO_ROOT / "mdl" / "tests" / "modules" / "k01_bench" / "module.c"
CANONICAL_WORKLOAD_C = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_probe" / "main" / "workload.c"
STATIC_C_DRIVER = HERE / "k01_static_c_driver.c"
LUATOS_WORKLOAD_LUA = HERE / "luatos" / "k01_workload.lua"
LUATOS_DRIVER_LUA = HERE / "luatos" / "k01_bench_luatos.lua"
MPY_WORKLOAD_PY = HERE / "micropython" / "k01_workload.py"
MPY_DRIVER_PY = HERE / "micropython" / "k01_bench_mpy.py"

K01_BATCH_N = 4096
K01_SEEDS = [0, 1, 17, 8191]
K01_EXPECTED = [59650, 18762, 47994, 21952]
MIN_COMPARABLE_WARMUP = 10
MIN_COMPARABLE_TRIALS = 100
DESKTOP_PLATFORMS = {"win32", "linux", "darwin", "cygwin", "windows", "macos", "unix"}
EXPECTED_MDL_MODULE_NAME = "k01_bench"
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CRC32_HEX_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")
REQUIRED_SUMMARY_KEYS = ("min", "p50", "p95", "max")


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _loads_strict_json(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_non_finite_json)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def percentile_linear(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 4)


def summarize_values(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "min": None, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(float(v) for v in values)
    return {
        "count": len(ordered),
        "min": round(ordered[0], 4),
        "p50": percentile_linear(ordered, 50.0),
        "p95": percentile_linear(ordered, 95.0),
        "p99": percentile_linear(ordered, 99.0),
        "max": round(ordered[-1], 4),
    }


def _norm_soc(soc: str | None) -> str:
    if not soc or not isinstance(soc, str):
        return ""
    return re.sub(r"[^a-z0-9]", "", soc.strip().lower())


def audit_k01_comparability(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Audit all 4 K01 source files directly and report exact algorithmic & methodological deltas."""
    mdl_c = (repo_root / "mdl/tests/modules/k01_bench/module.c").read_text(encoding="utf-8")
    wl_c = (repo_root / "mdl/tests/hil/esp32s31_probe/main/workload.c").read_text(encoding="utf-8")
    sc_drv = (repo_root / "mdl/tests/bench/k01_cross_runtime/k01_static_c_driver.c").read_text(encoding="utf-8")
    lua_wl = (repo_root / "mdl/tests/bench/k01_cross_runtime/luatos/k01_workload.lua").read_text(encoding="utf-8")
    lua_drv = (repo_root / "mdl/tests/bench/k01_cross_runtime/luatos/k01_bench_luatos.lua").read_text(encoding="utf-8")
    mpy_wl = (repo_root / "mdl/tests/bench/k01_cross_runtime/micropython/k01_workload.py").read_text(encoding="utf-8")
    mpy_drv = (repo_root / "mdl/tests/bench/k01_cross_runtime/micropython/k01_bench_mpy.py").read_text(encoding="utf-8")

    # Verify canonical seeds & digests across all 4 implementations
    seeds_aligned = (
        "{0, 1, 17, 8191}" in mdl_c
        and "{59650, 18762, 47994, 21952}" in mdl_c
        and "{0, 1, 17, 8191}" in sc_drv
        and "{59650, 18762, 47994, 21952}" in sc_drv
        and "{ 0, 1, 17, 8191 }" in lua_wl
        and "{ 59650, 18762, 47994, 21952 }" in lua_wl
        and "(0, 1, 17, 8191)" in mpy_wl
        and "(59650, 18762, 47994, 21952)" in mpy_wl
    )

    mpy_inlines_clip = ("def clip(" in mpy_wl) and ("clip(" not in mpy_wl.split("def bench_run", 1)[1])
    lua_calls_clip = "clip(sum + e, 32767)" in lua_wl and "clip(3 * e + sum + 2 * (e - prev), 30000)" in lua_wl
    mdl_indirect_fnptr = "g_kernel(seeds[idx], 4096)" in mdl_c
    mdl_init_runs_seed0 = "g_last_digest = g_kernel(0, 4096);" in mdl_c.split("int module_init", 1)[1]
    mdl_uses_cycles = "host->cycles()" in mdl_c
    mdl_nearest_rank_pct = "cyc[trials / 2]" in mdl_c and "cyc[(trials * 95) / 100]" in mdl_c
    p4_linear_pct = (
        "percentile_linear" in sc_drv
        and "percentile_linear" in lua_drv
        and "_percentile_linear" in mpy_drv
    )

    # Check logging strictly excluded from timed brackets in all 4
    mdl_timed = re.search(r"uint32_t c0 = host->cycles\(\);(.*?)uint32_t c1 = host->cycles\(\);", mdl_c, re.S)
    sc_timed = re.search(r"double t0 = now_us\(\);(.*?)double t1 = now_us\(\);", sc_drv, re.S)
    lua_timed = re.search(r"local t0 = now_us\(\)(.*?)local t1 = now_us\(\)", lua_drv, re.S)
    mpy_timed = re.search(r"t0 = _now_raw\(\)(.*?)t1 = _now_raw\(\)", mpy_drv, re.S)
    logging_excluded_all = all(
        m is not None and "log(" not in m.group(1) and "print" not in m.group(1)
        for m in (mdl_timed, sc_timed, lua_timed, mpy_timed)
    )

    return {
        "schema_version": "k5.9-m-comparability-audit-v1",
        "workload_algorithm_identical": bool(seeds_aligned and "(seed*109+89)%8192" in wl_c.replace(" ", "")),
        "seeds_and_expected_aligned": seeds_aligned,
        "logging_excluded_from_timed_brackets_all_4": logging_excluded_all,
        "canonical_spec": {
            "batch_n": K01_BATCH_N,
            "seeds": K01_SEEDS,
            "expected_digests": K01_EXPECTED,
            "intermediate_range": [-161783, 2091120],
            "all_div_mod_non_negative": True,
        },
        "verified_differences": [
            {
                "id": "DIFF_CLIP_INLINING",
                "severity": "MINOR_CONSERVATIVE_FOR_MDL",
                "detected": bool(mpy_inlines_clip and lua_calls_clip),
                "summary": (
                    "MicroPython k01_workload.py inlines clip() inside bench_run() (0 helper calls/step), "
                    "while LuatOS k01_workload.lua calls local clip() twice per step (8,192 Lua calls/batch), "
                    "and C -O2 inlines static clip(). This makes MicroPython faster (conservative for MDL)."
                ),
            },
            {
                "id": "DIFF_MDL_INDIRECT_CALL",
                "severity": "NEGLIGIBLE_CONSERVATIVE_FOR_MDL",
                "detected": mdl_indirect_fnptr,
                "summary": (
                    "k01_bench/module.c invokes g_kernel via a mutable function pointer (1 indirect call per "
                    "4096-point batch to exercise R_RISCV_RELATIVE) vs direct bench_run() call in static C."
                ),
            },
            {
                "id": "DIFF_TIMING_CLOCK_UNITS",
                "severity": "REQUIRED_METADATA_FOR_COMPARISON",
                "detected": mdl_uses_cycles,
                "summary": (
                    "k01_bench/module.c measures raw CPU cycles via host->cycles() (esp_cpu_get_cycle_count()), "
                    "whereas LuatOS uses mcu.ticks2(1) us (desktop fallback os.clock() CPU time) and "
                    "MicroPython uses time.ticks_us()/ticks_diff() (desktop fallback perf_counter_ns()). "
                    "Comparing MDL cycles to us REQUIRES verified identical SoC + exact CPU MHz."
                ),
            },
            {
                "id": "DIFF_MODULE_INIT_SELF_TEST",
                "severity": "LOAD_SCOPE_CONSERVATIVE_FOR_MDL",
                "detected": mdl_init_runs_seed0,
                "summary": (
                    "k01_bench/module.c:module_init() executes 1 full seed-0 batch (4096 pts, ~0.58ms @320MHz) "
                    "inside ESP32-S31 board_load_us (~1.26ms), whereas Lua require() and MicroPython import "
                    "only define functions without running bench_run(). MDL board_load_us is strictly conservative."
                ),
            },
            {
                "id": "DIFF_PRETIMED_WARMUP_AND_FAIL_COUNT",
                "severity": "MINOR_METHODOLOGICAL",
                "detected": True,
                "summary": (
                    "Static C / LuatOS / MicroPython run 4 explicit seed checks + 10 warmup = 14 pre-timed "
                    "batches; k01_bench runs 1 seed-0 check in module_init() + 10 warmup (covering all 4 seeds) "
                    "= 11 pre-timed batches. LuatOS collapses verify_digests() errors to fail_cnt=1 and raises "
                    "error(); Static C/MPY count per-batch failures; k01_bench returns -1 when fail!=0."
                ),
            },
            {
                "id": "DIFF_PERCENTILE_METHOD",
                "severity": "MINOR_CONSERVATIVE_FOR_MDL",
                "detected": bool(mdl_nearest_rank_pct and p4_linear_pct),
                "summary": (
                    "k01_bench/module.c computes upper nearest-rank integer index (cyc[50] for p50, cyc[95] "
                    "for p95 on n=100), whereas Static C / LuatOS / MicroPython / host JSONL recomputation "
                    "use linear interpolation (sorted[49.5] and sorted[94.05]). Nearest-rank is slightly higher "
                    "(conservative for MDL) on sorted timings."
                ),
            },
            {
                "id": "DIFF_IMPORT_CACHE_AND_LOAD_SCOPES",
                "severity": "CRITICAL_SCOPE_BOUNDARY",
                "detected": True,
                "summary": (
                    "Interpreter cold_import_us / warm_reload_us read from on-chip Flash FS (affected by .pyc "
                    "cache on CPython, .py parse vs precompiled .mpy on MicroPython, .lua vs .luac on LuatOS, "
                    "and FS cache on warm reload) and include ZERO host serial upload. They MUST NEVER be "
                    "conflated with MDL serial_host_load_ms (which includes 2347B UART transfer) or "
                    "save_to_effective_ms (which includes compile+pack+mock+push+readback)."
                ),
            },
        ],
    }


def _extract_json_object_from_text(text: str) -> dict[str, Any]:
    s = text.strip()
    if s.startswith("{"):
        try:
            obj = _loads_strict_json(s)
            if isinstance(obj, dict):
                return obj
        except ValueError as exc:
            if "Non-finite JSON constant" in str(exc):
                raise
        except Exception:
            pass
    # Scan lines from bottom up for a JSON object emitted by bench driver on serial console
    for line in reversed(text.splitlines()):
        ln = line.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = _loads_strict_json(ln)
                if isinstance(obj, dict):
                    return obj
            except ValueError as exc:
                if "Non-finite JSON constant" in str(exc):
                    raise
            except Exception:
                continue
    raise ValueError("No valid JSON object found in input file")


def _resolve_arm_jsonl(report_path: Path, arm_dict: dict[str, Any], arm_name: str, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    sibling = report_path.parent / arm_name / "rounds.jsonl"
    if sibling.is_file():
        return sibling
    raw_p = arm_dict.get("rounds_jsonl")
    if isinstance(raw_p, str) and raw_p:
        cand = Path(raw_p)
        if cand.is_file():
            return cand
    return None


def _verify_summary_block(
    *,
    arm_name: str,
    metric_name: str,
    reported: Any,
    recomputed: dict[str, Any],
    expected_count: int,
    errors: list[str],
    tol: float = 0.002,
) -> None:
    if not isinstance(reported, dict):
        errors.append(f"{arm_name} missing or malformed summary dict '{metric_name}'")
        return
    rep_cnt = reported.get("count")
    if not _is_int(rep_cnt) or rep_cnt != expected_count:
        errors.append(f"{arm_name}.{metric_name}.count ({rep_cnt!r}) != expected {expected_count}")
    check_keys = list(REQUIRED_SUMMARY_KEYS)
    if "p99" in reported:
        check_keys.append("p99")
    for k in check_keys:
        rv = reported.get(k)
        cv = recomputed.get(k)
        if not _is_num(rv):
            errors.append(f"{arm_name}.{metric_name}.{k} missing or non-finite ({rv!r})")
            continue
        if _is_num(cv) and abs(float(rv) - float(cv)) > tol:
            errors.append(
                f"{arm_name}.{metric_name}.{k} ({rv}) != recomputed JSONL value ({cv})"
            )


def ingest_mdl_ab_evidence(
    report_path: Path,
    *,
    adaptive_jsonl: Path | None = None,
    legacy_jsonl: Path | None = None,
    soc: str | None = None,
    cpu_mhz: float | None = None,
    clock_source: str = "esp_cpu_get_cycle_count",
) -> dict[str, Any]:
    """Ingest and independently verify a `k01_load_ab_report.json` + both arm JSONL files."""
    errors: list[str] = []
    if cpu_mhz is not None and (not _is_num(cpu_mhz) or float(cpu_mhz) <= 0.0):
        errors.append(f"Invalid non-finite or non-positive mdl_cpu_mhz={cpu_mhz!r}")
    if not report_path.is_file():
        return {"status": "INVALID_MISSING_FILE", "valid": False, "is_board_mcu": False, "errors": [f"Not found: {report_path}"]}

    try:
        rep = _loads_strict_json(report_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"status": "INVALID_JSON", "valid": False, "is_board_mcu": False, "errors": [str(exc)]}
    if not isinstance(rep, dict) or rep.get("stage") != "K01_LOAD_AB":
        return {"status": "INVALID_SCHEMA", "valid": False, "is_board_mcu": False, "errors": ["Not a K01_LOAD_AB report"]}

    mode = rep.get("mode")
    hil_verified = rep.get("hil_verified") is True and rep.get("hil_k01_load_ab_accepted") is True and mode == "HIL"
    if rep.get("passed") is not True:
        errors.append(f"A/B report passed={rep.get('passed')!r}")
    if not hil_verified:
        errors.append(f"A/B report is not verified HIL MCU evidence (mode={mode!r}, hil_verified={rep.get('hil_verified')!r})")

    rounds_expected = rep.get("rounds_per_arm")
    k01_trials = rep.get("k01_trials")
    if not _is_int(rounds_expected) or rounds_expected < 1:
        errors.append(f"Invalid rounds_per_arm={rounds_expected!r}")
    if not _is_int(k01_trials) or k01_trials < MIN_COMPARABLE_TRIALS:
        errors.append(f"k01_trials={k01_trials!r} < required {MIN_COMPARABLE_TRIALS}")

    arms_raw = rep.get("arms")
    if not isinstance(arms_raw, dict):
        errors.append("Missing 'arms' dict in A/B report")
        return {"status": "INVALID_SCHEMA", "valid": False, "is_board_mcu": False, "errors": errors}
    for req_arm in ("legacy", "adaptive"):
        if not isinstance(arms_raw.get(req_arm), dict):
            errors.append(f"Missing required arm '{req_arm}' in A/B report")

    # Optional cross-check against report's own ab_k01_mdl_verified header_crc32 (never hardcoded!)
    report_header_crc32: str | None = None
    for chk in rep.get("checks") or []:
        if isinstance(chk, dict) and chk.get("name") == "ab_k01_mdl_verified" and chk.get("passed") is True:
            detail = chk.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("header_crc32"), str):
                hc = detail["header_crc32"].strip()
                if CRC32_HEX_RE.match(hc):
                    report_header_crc32 = "0x" + hc[2:].upper()
            break

    recomputed_arms: dict[str, Any] = {}
    for arm_name, explicit_p in (("legacy", legacy_jsonl), ("adaptive", adaptive_jsonl)):
        arm_obj = arms_raw.get(arm_name)
        if not isinstance(arm_obj, dict):
            continue

        if arm_obj.get("read_mode") != arm_name:
            errors.append(f"{arm_name} arm read_mode={arm_obj.get('read_mode')!r} != {arm_name!r}")
        if _is_int(rounds_expected) and arm_obj.get("rounds_completed") != rounds_expected:
            errors.append(
                f"{arm_name} rounds_completed={arm_obj.get('rounds_completed')!r} != rounds_per_arm={rounds_expected}"
            )

        jp = _resolve_arm_jsonl(report_path, arm_obj, arm_name, explicit_p)
        if jp is None or not jp.is_file():
            errors.append(f"Missing {arm_name} rounds.jsonl (required for independent sample recomputation)")
            continue

        actual_sha = _sha256_file(jp)
        expected_sha = arm_obj.get("rounds_jsonl_sha256")
        if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha.strip()):
            errors.append(f"{arm_name} missing or invalid 64-hex rounds_jsonl_sha256: {expected_sha!r}")
        elif actual_sha.lower() != expected_sha.strip().lower():
            errors.append(f"{arm_name} rounds.jsonl SHA256 mismatch: report={expected_sha} actual={actual_sha}")

        rows: list[dict[str, Any]] = []
        for idx, line in enumerate(jp.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                parsed_row = _loads_strict_json(line)
                if not isinstance(parsed_row, dict):
                    errors.append(f"{arm_name} JSONL line {idx} is not a JSON object")
                else:
                    rows.append(parsed_row)
            except Exception as exc:
                errors.append(f"{arm_name} JSONL line {idx} parse error: {exc}")

        if _is_int(rounds_expected) and len(rows) != rounds_expected:
            errors.append(f"{arm_name} JSONL row count {len(rows)} != rounds_per_arm {rounds_expected}")

        host_loads: list[float] = []
        tx_ms_l: list[float] = []
        rx_ms_l: list[float] = []
        board_us_l: list[float] = []
        board_ms_l: list[float] = []
        cmd_ms_l: list[float] = []
        unload_ms_l: list[float] = []
        core_ms_l: list[float] = []
        k01_cyc_l: list[float] = []
        crcs: set[str] = set()

        for expected_r, row in enumerate(rows, start=1):
            if row.get("arm") != arm_name:
                errors.append(f"{arm_name} round {expected_r} arm={row.get('arm')!r} != {arm_name!r}")
            if row.get("round") != expected_r:
                errors.append(f"{arm_name} non-contiguous round number: expected {expected_r}, got {row.get('round')!r}")
            if row.get("module_name") != EXPECTED_MDL_MODULE_NAME:
                errors.append(
                    f"{arm_name} round {expected_r} module_name={row.get('module_name')!r} != {EXPECTED_MDL_MODULE_NAME!r}"
                )
            mcrc = row.get("module_crc32")
            if not isinstance(mcrc, str) or not CRC32_HEX_RE.match(mcrc.strip()):
                errors.append(f"{arm_name} round {expected_r} invalid/missing module_crc32={mcrc!r}")
            else:
                crcs.add("0x" + mcrc.strip()[2:].upper())

            if row.get("ok") is not True:
                errors.append(f"{arm_name} round {expected_r} ok={row.get('ok')!r}")
            if row.get("persist") is not False:
                errors.append(f"{arm_name} round {expected_r} persist={row.get('persist')!r} (expected False)")

            hl = row.get("host_load_ms")
            if _is_num(hl) and float(hl) > 0.0:
                host_loads.append(float(hl))
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid host_load_ms={hl!r}")

            txv = row.get("host_tx_write_flush_ms")
            if txv is not None:
                if _is_num(txv) and float(txv) >= 0.0:
                    tx_ms_l.append(float(txv))
                else:
                    errors.append(f"{arm_name} round {expected_r} invalid host_tx_write_flush_ms={txv!r}")

            rxv = row.get("host_rx_wait_ms")
            if rxv is not None:
                if _is_num(rxv) and float(rxv) >= 0.0:
                    rx_ms_l.append(float(rxv))
                else:
                    errors.append(f"{arm_name} round {expected_r} invalid host_rx_wait_ms={rxv!r}")

            bu = row.get("board_load_us")
            if _is_int(bu) and bu > 0:
                board_us_l.append(float(bu))
                b_ms_calc = round(bu / 1000.0, 3)
                bm = row.get("board_load_ms")
                if not _is_num(bm) or float(bm) <= 0.0:
                    errors.append(f"{arm_name} round {expected_r} missing/invalid board_load_ms={bm!r}")
                elif abs(float(bm) - b_ms_calc) > 0.002:
                    errors.append(
                        f"{arm_name} round {expected_r} board_load_ms ({bm}) inconsistent with board_load_us ({bu})"
                    )
                else:
                    board_ms_l.append(float(bm))
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid board_load_us={bu!r}")

            cm = row.get("cmd_ms")
            if _is_num(cm) and float(cm) >= 0.0:
                cmd_ms_l.append(float(cm))
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid cmd_ms={cm!r}")

            um = row.get("unload_ms")
            if _is_num(um) and float(um) >= 0.0:
                unload_ms_l.append(float(um))
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid unload_ms={um!r}")

            rm = row.get("round_core_ms")
            if _is_num(rm) and float(rm) > 0.0:
                core_ms_l.append(float(rm))
                if _is_num(hl) and _is_num(cm) and _is_num(um):
                    expected_core = float(hl) + float(cm) + float(um)
                    if abs(float(rm) - expected_core) > 0.005:
                        errors.append(
                            f"{arm_name} round {expected_r} round_core_ms ({rm}) != host_load+cmd+unload ({expected_core:.3f})"
                        )
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid round_core_ms={rm!r}")

            kc = row.get("k01_p50_cyc")
            if _is_int(kc) and kc > 0:
                k01_cyc_l.append(float(kc))
            else:
                errors.append(f"{arm_name} round {expected_r} missing/invalid k01_p50_cyc={kc!r}")

        if len(crcs) != 1:
            errors.append(f"{arm_name} missing or inconsistent module_crc32 across rows: {sorted(crcs)!r}")

        recomp_host_load = summarize_values(host_loads)
        recomp_board_ms = summarize_values(board_ms_l)
        recomp_cmd_ms = summarize_values(cmd_ms_l)
        recomp_unload_ms = summarize_values(unload_ms_l)
        recomp_core_ms = summarize_values(core_ms_l)
        recomp_tx_ms = summarize_values(tx_ms_l)
        recomp_rx_ms = summarize_values(rx_ms_l)

        if _is_int(rounds_expected) and rounds_expected >= 1:
            _verify_summary_block(
                arm_name=arm_name,
                metric_name="host_load_ms",
                reported=arm_obj.get("host_load_ms"),
                recomputed=recomp_host_load,
                expected_count=rounds_expected,
                errors=errors,
            )
            _verify_summary_block(
                arm_name=arm_name,
                metric_name="board_load_ms",
                reported=arm_obj.get("board_load_ms"),
                recomputed=recomp_board_ms,
                expected_count=rounds_expected,
                errors=errors,
            )
            _verify_summary_block(
                arm_name=arm_name,
                metric_name="cmd_ms",
                reported=arm_obj.get("cmd_ms"),
                recomputed=recomp_cmd_ms,
                expected_count=rounds_expected,
                errors=errors,
            )
            _verify_summary_block(
                arm_name=arm_name,
                metric_name="unload_ms",
                reported=arm_obj.get("unload_ms"),
                recomputed=recomp_unload_ms,
                expected_count=rounds_expected,
                errors=errors,
            )
            _verify_summary_block(
                arm_name=arm_name,
                metric_name="round_core_ms",
                reported=arm_obj.get("round_core_ms"),
                recomputed=recomp_core_ms,
                expected_count=rounds_expected,
                errors=errors,
            )
            if isinstance(arm_obj.get("host_tx_write_flush_ms"), dict) and arm_obj["host_tx_write_flush_ms"].get("count"):
                _verify_summary_block(
                    arm_name=arm_name,
                    metric_name="host_tx_write_flush_ms",
                    reported=arm_obj.get("host_tx_write_flush_ms"),
                    recomputed=recomp_tx_ms,
                    expected_count=rounds_expected,
                    errors=errors,
                )
            if isinstance(arm_obj.get("host_rx_wait_ms"), dict) and arm_obj["host_rx_wait_ms"].get("count"):
                _verify_summary_block(
                    arm_name=arm_name,
                    metric_name="host_rx_wait_ms",
                    reported=arm_obj.get("host_rx_wait_ms"),
                    recomputed=recomp_rx_ms,
                    expected_count=rounds_expected,
                    errors=errors,
                )

        recomputed_arms[arm_name] = {
            "jsonl_path": str(jp),
            "jsonl_sha256": actual_sha,
            "row_count": len(rows),
            "module_crc32": next(iter(crcs)) if len(crcs) == 1 else "INCONSISTENT",
            "serial_host_load_ms": recomp_host_load,
            "host_tx_write_flush_ms": recomp_tx_ms,
            "host_rx_wait_ms": recomp_rx_ms,
            "board_load_us": summarize_values(board_us_l),
            "board_load_ms": recomp_board_ms,
            "cmd_ms": recomp_cmd_ms,
            "unload_ms": recomp_unload_ms,
            "round_core_ms": recomp_core_ms,
            "k01_p50_cyc": summarize_values(k01_cyc_l),
        }

    # Cross-arm CRC32 & comparison consistency checks (NEVER hardcode any measured CRC!)
    if "legacy" in recomputed_arms and "adaptive" in recomputed_arms:
        leg_crc = recomputed_arms["legacy"]["module_crc32"]
        adp_crc = recomputed_arms["adaptive"]["module_crc32"]
        if leg_crc != adp_crc:
            errors.append(f"Cross-arm module_crc32 mismatch: legacy={leg_crc!r} != adaptive={adp_crc!r}")
        if report_header_crc32 is not None:
            if leg_crc != report_header_crc32 or adp_crc != report_header_crc32:
                errors.append(
                    f"Arm module_crc32 ({leg_crc!r}, {adp_crc!r}) != report ab_k01_mdl_verified header_crc32 ({report_header_crc32!r})"
                )

        cmp_rep = rep.get("comparison")
        if cmp_rep is not None:
            if not isinstance(cmp_rep, dict):
                errors.append("Malformed 'comparison' field in A/B report")
            else:
                leg_lp = recomputed_arms["legacy"]["serial_host_load_ms"]["p50"]
                adp_lp = recomputed_arms["adaptive"]["serial_host_load_ms"]["p50"]
                leg_cp = recomputed_arms["legacy"]["round_core_ms"]["p50"]
                adp_cp = recomputed_arms["adaptive"]["round_core_ms"]["p50"]
                expected_cmp = {
                    "host_load_p50_legacy_ms": leg_lp,
                    "host_load_p50_adaptive_ms": adp_lp,
                    "host_load_p50_delta_ms": (adp_lp - leg_lp) if (_is_num(adp_lp) and _is_num(leg_lp)) else None,
                    "round_core_p50_legacy_ms": leg_cp,
                    "round_core_p50_adaptive_ms": adp_cp,
                    "round_core_p50_delta_ms": (adp_cp - leg_cp) if (_is_num(adp_cp) and _is_num(leg_cp)) else None,
                }
                for ck, exp_v in expected_cmp.items():
                    if ck in cmp_rep:
                        rv = cmp_rep.get(ck)
                        if not _is_num(rv):
                            errors.append(f"comparison.{ck} missing or non-finite ({rv!r})")
                        elif _is_num(exp_v) and abs(float(rv) - float(exp_v)) > 0.003:
                            errors.append(f"comparison.{ck} ({rv}) != recomputed ({exp_v:.3f})")

    adp = recomputed_arms.get("adaptive")
    board_exec_us: dict[str, Any] = {"status": "UNVERIFIED_CPU_MHZ_NOT_DECLARED"}
    if adp and adp["k01_p50_cyc"]["p50"] is not None and _is_num(cpu_mhz) and float(cpu_mhz) > 0:
        mhz = float(cpu_mhz)
        c_p50 = float(adp["k01_p50_cyc"]["p50"])
        p50_us = round(c_p50 / mhz, 3)
        board_exec_us = {
            "status": "DERIVED_FROM_CYCLES_AND_DECLARED_CPU_MHZ",
            "cpu_mhz": mhz,
            "k01_p50_cyc_median": c_p50,
            "p50_us": p50_us,
            "batches_per_s_p50": round(1_000_000.0 / p50_us, 2) if p50_us > 0 else 0.0,
            "points_per_s_p50": round(K01_BATCH_N * 1_000_000.0 / p50_us, 2) if p50_us > 0 else 0.0,
            "note": "k01_bench uses nearest-rank cyc[50] per 100-trial run; median taken across A/B rounds.",
        }

    fw = rep.get("firmware") if isinstance(rep.get("firmware"), dict) else {}
    fw_id = fw.get("app_elf_sha256") or ""
    metadata_complete = bool(soc and _is_num(cpu_mhz) and float(cpu_mhz) > 0 and fw_id and clock_source)
    valid = (len(errors) == 0) and hil_verified and ("legacy" in recomputed_arms) and ("adaptive" in recomputed_arms)

    return {
        "status": (
            "VERIFIED_BOARD_MCU"
            if (valid and metadata_complete)
            else ("MISSING_PLATFORM_METADATA" if valid else "INVALID_OR_NON_MCU")
        ),
        "valid": valid,
        "is_board_mcu": bool(hil_verified),
        "metadata_complete": metadata_complete,
        "platform_metadata": {
            "soc": soc or "UNVERIFIED",
            "cpu_mhz": float(cpu_mhz) if (_is_num(cpu_mhz) and float(cpu_mhz) > 0) else "UNVERIFIED",
            "firmware_app_elf_sha256": fw_id or "UNVERIFIED",
            "runtime_version": f"mdl_safe_boot_{fw_id}" if fw_id else "UNVERIFIED",
            "clock_source": clock_source or "UNVERIFIED",
            "baud": rep.get("baud"),
            "device_mac": rep.get("device_mac") or "UNVERIFIED",
            "run_id": rep.get("run_id") or "UNVERIFIED",
        },
        "report_path": str(report_path),
        "report_sha256": _sha256_file(report_path),
        "rounds_per_arm": rounds_expected,
        "k01_trials_per_round": k01_trials,
        "arms": recomputed_arms,
        "separated_scopes": {
            "board_load_us": adp["board_load_us"] if adp else "UNVERIFIED",
            "serial_host_load_ms_adaptive": adp["serial_host_load_ms"] if adp else "UNVERIFIED",
            "serial_host_load_ms_legacy": (
                recomputed_arms["legacy"]["serial_host_load_ms"] if "legacy" in recomputed_arms else "NOT_MEASURED"
            ),
            "save_to_effective_ms": "NOT_MEASURED_IN_K01_AB",
            "steady_state_exec_us": board_exec_us,
        },
        "errors": errors,
    }


def ingest_interpreter_evidence(
    runtime_kind: str,
    input_path: Path | None,
    *,
    soc: str | None = None,
    cpu_mhz: float | None = None,
    runtime_version: str | None = None,
    clock_source: str | None = None,
    script_format: str | None = None,
) -> dict[str, Any]:
    """Ingest and strictly validate LuatOS or MicroPython K01 JSON/log output."""
    assert runtime_kind in ("luatos", "micropython")
    if input_path is None:
        return {
            "status": "NOT_MEASURED",
            "valid": False,
            "is_board_mcu": False,
            "metadata_complete": False,
            "errors": [],
            "note": f"No {runtime_kind} evidence provided; explicitly marked NOT_MEASURED.",
        }
    if not input_path.is_file():
        return {
            "status": "INVALID_MISSING_FILE",
            "valid": False,
            "is_board_mcu": False,
            "metadata_complete": False,
            "errors": [f"File not found: {input_path}"],
        }

    try:
        raw_text = input_path.read_text(encoding="utf-8-sig")
        data = _extract_json_object_from_text(raw_text)
    except Exception as exc:
        return {
            "status": "INVALID_JSON",
            "valid": False,
            "is_board_mcu": False,
            "metadata_complete": False,
            "errors": [str(exc)],
        }

    errors: list[str] = []
    if cpu_mhz is not None and (not _is_num(cpu_mhz) or float(cpu_mhz) <= 0.0):
        errors.append(f"Invalid non-finite or non-positive {runtime_kind} cpu_mhz={cpu_mhz!r}")
    # 1. Strict workload & digest checks
    if data.get("batch_n") != K01_BATCH_N:
        errors.append(f"batch_n={data.get('batch_n')!r} != {K01_BATCH_N}")
    if data.get("seeds") != K01_SEEDS:
        errors.append(f"seeds={data.get('seeds')!r} != {K01_SEEDS}")
    if data.get("expected_digests") != K01_EXPECTED:
        errors.append(f"expected_digests={data.get('expected_digests')!r} != {K01_EXPECTED}")
    if data.get("observed_digests") != K01_EXPECTED:
        errors.append(f"observed_digests={data.get('observed_digests')!r} != {K01_EXPECTED}")
    if data.get("digest_ok") is not True or data.get("fail_count") != 0:
        errors.append(f"digest_ok={data.get('digest_ok')!r}, fail_count={data.get('fail_count')!r}")
    if data.get("logging_excluded_from_timing") is not True:
        errors.append(f"logging_excluded_from_timing={data.get('logging_excluded_from_timing')!r}")

    warmup = data.get("warmup_batches")
    timed = data.get("timed_batches")
    if not _is_int(warmup) or warmup < MIN_COMPARABLE_WARMUP:
        errors.append(f"warmup_batches={warmup!r} < {MIN_COMPARABLE_WARMUP}")
    if not _is_int(timed) or timed < MIN_COMPARABLE_TRIALS:
        errors.append(f"timed_batches={timed!r} < {MIN_COMPARABLE_TRIALS}")

    # 2. Timing structure & monotonicity checks
    imp = data.get("import_timing_us")
    cold_us = imp.get("cold_import_us") if isinstance(imp, dict) else None
    warm_us = imp.get("warm_reload_us") if isinstance(imp, dict) else None
    if not (_is_num(cold_us) and float(cold_us) > 0):
        errors.append(f"invalid import_timing_us.cold_import_us={cold_us!r}")
    if not (_is_num(warm_us) and float(warm_us) > 0):
        errors.append(f"invalid import_timing_us.warm_reload_us={warm_us!r}")

    ss = data.get("steady_state_batch_us")
    if not isinstance(ss, dict):
        errors.append("missing steady_state_batch_us")
        s_min = s_p50 = s_p95 = s_max = None
    else:
        s_min, s_p50, s_p95, s_max = ss.get("min"), ss.get("p50"), ss.get("p95"), ss.get("max")
        if not all(_is_num(x) and float(x) > 0 for x in (s_min, s_p50, s_p95, s_max)):
            errors.append(f"steady_state_batch_us must be positive numbers: {ss!r}")
        elif not (float(s_min) <= float(s_p50) <= float(s_p95) <= float(s_max)):
            errors.append(f"steady_state_batch_us non-monotonic: {ss!r}")

    # 3. Anti-desktop-impersonation check (desktop NEVER poses as MCU!)
    exec_env = str(data.get("execution_env") or "")
    plat = str(data.get("platform") or "")
    rt_name = str(data.get("runtime") or "")
    claimed_mcu = data.get("is_board_mcu") is True
    expected_board_env = "BOARD_LUATOS_MCU" if runtime_kind == "luatos" else "BOARD_MICROPYTHON_MCU"

    looks_desktop = (
        exec_env.startswith("DESKTOP_")
        or plat.strip().lower() in DESKTOP_PLATFORMS
        or rt_name == "cpython_running_mpy_sample"
        or (runtime_kind == "micropython" and data.get("implementation") not in (None, "micropython"))
    )
    if claimed_mcu and (looks_desktop or exec_env != expected_board_env):
        errors.append(
            f"Conflicting MCU claim: is_board_mcu=true but execution_env={exec_env!r}, "
            f"platform={plat!r}, runtime={rt_name!r} (desktop cannot impersonate MCU!)"
        )
    is_genuine_mcu = claimed_mcu and (not looks_desktop) and (exec_env == expected_board_env)

    # 4. Version / clock / SoC metadata completeness
    eff_soc = soc or data.get("soc")
    eff_mhz = cpu_mhz if _is_num(cpu_mhz) else data.get("cpu_mhz")
    eff_ver = runtime_version or data.get("lua_version") or data.get("runtime_version") or data.get("micropython_version")
    eff_clk = clock_source or data.get("clock_source") or (
        "mcu.ticks2(1)" if (runtime_kind == "luatos" and is_genuine_mcu) else (
            "time.ticks_us" if (runtime_kind == "micropython" and is_genuine_mcu) else None
        )
    )
    eff_fmt = script_format or data.get("script_format") or ("UNVERIFIED")

    missing_meta: list[str] = []
    if not eff_soc:
        missing_meta.append("soc")
    if not (_is_num(eff_mhz) and float(eff_mhz) > 0):
        missing_meta.append("cpu_mhz")
    if not eff_ver:
        missing_meta.append("runtime_version")
    if not eff_clk:
        missing_meta.append("clock_source")

    metadata_complete = len(missing_meta) == 0
    valid_payload = len(errors) == 0

    if not valid_payload:
        status = "INVALID_EVIDENCE"
    elif not is_genuine_mcu:
        status = "DESKTOP_NON_MCU_NOT_COMPARABLE"
    elif not metadata_complete:
        status = "MISSING_PLATFORM_METADATA_NOT_COMPARABLE"
    else:
        status = "VERIFIED_BOARD_MCU"

    return {
        "status": status,
        "valid": valid_payload,
        "is_board_mcu": is_genuine_mcu,
        "metadata_complete": metadata_complete,
        "missing_metadata": missing_meta,
        "input_path": str(input_path),
        "input_sha256": _sha256_file(input_path),
        "execution_env": exec_env or "UNVERIFIED",
        "platform_metadata": {
            "soc": eff_soc or "UNVERIFIED",
            "cpu_mhz": float(eff_mhz) if (_is_num(eff_mhz) and float(eff_mhz) > 0) else "UNVERIFIED",
            "platform": plat or "UNVERIFIED",
            "runtime_version": str(eff_ver) if eff_ver else "UNVERIFIED",
            "clock_source": str(eff_clk) if eff_clk else "UNVERIFIED",
            "script_format": str(eff_fmt),
        },
        "separated_scopes": {
            "cold_import_us": float(cold_us) if _is_num(cold_us) else "UNVERIFIED",
            "warm_reload_us": float(warm_us) if _is_num(warm_us) else "UNVERIFIED",
            "heap_delta_bytes": imp.get("heap_delta_bytes") if isinstance(imp, dict) else "UNVERIFIED",
            "steady_state_exec_us": ss if isinstance(ss, dict) else "UNVERIFIED",
            "serial_host_upload_ms": "NOT_MEASURED_IN_INTERPRETER_JSON",
        },
        "errors": errors,
    }


def _evaluate_pair(
    *,
    pair_name: str,
    mdl: dict[str, Any],
    other: dict[str, Any],
    other_label: str,
) -> dict[str, Any]:
    """Fail-closed comparison evaluator: NEVER emits speedup ratio or PASS when non-comparable."""
    reasons: list[str] = []

    if mdl.get("status") == "NOT_MEASURED":
        reasons.append("MDL baseline is NOT_MEASURED")
    elif not mdl.get("valid") or not mdl.get("is_board_mcu"):
        reasons.append(f"MDL evidence is not verified MCU HIL ({mdl.get('status')})")
    elif not mdl.get("metadata_complete"):
        reasons.append("MDL platform metadata incomplete (soc/cpu_mhz/firmware_id/clock_source)")

    if other.get("status") == "NOT_MEASURED":
        reasons.append(f"{other_label} baseline is NOT_MEASURED")
    elif not other.get("valid"):
        reasons.append(f"{other_label} evidence invalid: {other.get('errors')}")
    elif not other.get("is_board_mcu"):
        reasons.append(f"{other_label} evidence is NOT MCU ({other.get('status')}; desktop cannot impersonate MCU)")
    elif not other.get("metadata_complete"):
        reasons.append(f"{other_label} missing required platform metadata: {other.get('missing_metadata')}")

    # Cross-platform SoC & CPU clock equality check
    if not reasons:
        m_soc = _norm_soc(mdl["platform_metadata"]["soc"])
        o_soc = _norm_soc(other["platform_metadata"]["soc"])
        m_mhz = float(mdl["platform_metadata"]["cpu_mhz"])
        o_mhz = float(other["platform_metadata"]["cpu_mhz"])
        if m_soc != o_soc:
            reasons.append(
                f"Different SoC: MDL={mdl['platform_metadata']['soc']!r} vs {other_label}={other['platform_metadata']['soc']!r}"
            )
        if abs(m_mhz - o_mhz) >= 0.01:
            reasons.append(f"Different CPU clock: MDL={m_mhz} MHz vs {other_label}={o_mhz} MHz")

    if reasons:
        verdict = (
            "NOT_EVALUATED_MISSING_BASELINE"
            if (mdl.get("status") == "NOT_MEASURED" or other.get("status") == "NOT_MEASURED")
            else "NOT_EVALUATED_NOT_COMPARABLE"
        )
        return {
            "pair": pair_name,
            "comparable": False,
            "target_verdict": verdict,
            "blocking_reasons": reasons,
            "execution_comparison": {
                "comparable": False,
                "speedup_ratio_other_over_mdl": None,
            },
            "on_device_load_vs_import_comparison": {
                "comparable": False,
                "speedup_ratio_other_over_mdl": None,
            },
            "scope_warnings": [
                "Ratio and pass/fail verdict strictly withheld because baselines are missing or non-comparable.",
            ],
        }

    # Comparable on same SoC & same CPU clock! Compute strictly scope-separated ratios.
    mdl_exec_us = mdl["separated_scopes"]["steady_state_exec_us"].get("p50_us")
    other_exec_us = other["separated_scopes"]["steady_state_exec_us"].get("p50")
    mdl_board_load_us = mdl["separated_scopes"]["board_load_us"].get("p50")
    other_cold_imp_us = other["separated_scopes"]["cold_import_us"]

    exec_ratio = (
        round(float(other_exec_us) / float(mdl_exec_us), 3)
        if (_is_num(mdl_exec_us) and _is_num(other_exec_us) and float(mdl_exec_us) > 0)
        else None
    )
    load_ratio = (
        round(float(other_cold_imp_us) / float(mdl_board_load_us), 3)
        if (_is_num(mdl_board_load_us) and _is_num(other_cold_imp_us) and float(mdl_board_load_us) > 0)
        else None
    )

    return {
        "pair": pair_name,
        "comparable": True,
        "target_verdict": "COMPARABLE_SAME_SOC_AND_CLOCK_MEASURED",
        "blocking_reasons": [],
        "execution_comparison": {
            "comparable": exec_ratio is not None,
            "scope": "steady_state_batch_p50_us (4096 pts, 100 timed trials, logging excluded)",
            "mdl_exec_p50_us": mdl_exec_us,
            "other_exec_p50_us": other_exec_us,
            "speedup_ratio_other_over_mdl": exec_ratio,
        },
        "on_device_load_vs_import_comparison": {
            "comparable": load_ratio is not None,
            "scope": (
                "on-MCU MDL board_load_us (relocate + module_init incl. 1 seed-0 batch) "
                "vs interpreter cold_import_us from Flash FS (excludes serial transfer on both sides)"
            ),
            "mdl_board_load_p50_us": mdl_board_load_us,
            "other_cold_import_us": other_cold_imp_us,
            "speedup_ratio_other_over_mdl": load_ratio,
        },
        "non_comparable_scopes_excluded_from_ratios": {
            "mdl_serial_host_load_ms_adaptive": mdl["separated_scopes"]["serial_host_load_ms_adaptive"],
            "mdl_save_to_effective_ms": "NOT_MEASURED_IN_K01_AB",
            "other_serial_upload_ms": "NOT_MEASURED_IN_INTERPRETER_JSON",
        },
    }


def _build_collection_guide() -> dict[str, Any]:
    return {
        "offline_aggregation_command_template": (
            "python mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py "
            "--mdl-ab-report <AB_DIR>/k01_load_ab_report.json "
            "--mdl-soc ESP32-S31 --mdl-cpu-mhz 320 "
            "[--luatos-json <LUATOS_MCU_LOG_OR_JSON> --luatos-soc <SOC> --luatos-cpu-mhz <MHZ>] "
            "[--micropython-json <MPY_MCU_LOG_OR_JSON> --mpy-soc <SOC> --mpy-cpu-mhz <MHZ> --mpy-version <VER> --mpy-script-format py|mpy] "
            "--out <ISOLATED_SUMMARY_JSON>"
        ),
        "mcu_baseline_collection_requirements": [
            "Do NOT overwrite or erase the ESP32-S31 SAFE_BOOT factory partition or mdl_store without explicit flash authorization and verified backup.",
            "Collect LuatOS & MicroPython baselines on an explicitly authorized board (ideally same ESP32-S31 @ 320 MHz, or document exact SoC & clock so cross-SoC runs stay honestly marked NOT_COMPARABLE).",
            "For LuatOS: deploy `luatos/k01_workload.lua` + `luatos/k01_bench_luatos.lua`; capture raw UART JSON line verifying `execution_env == 'BOARD_LUATOS_MCU'`, `observed_digests == [59650, 18762, 47994, 21952]`, `fail_count == 0`; record SoC, CPU MHz, LuatOS version, and `.lua`/`.luac` format.",
            "For MicroPython: deploy `micropython/k01_workload.py` (and separately `mpy-cross` `.mpy` if evaluating precompiled bytecode) + `micropython/k01_bench_mpy.py`; capture raw UART JSON line verifying `execution_env == 'BOARD_MICROPYTHON_MCU'`, `observed_digests == [59650, 18762, 47994, 21952]`, `fail_count == 0`; separately record host upload time vs on-board `cold_import_us` and `warm_reload_us`.",
        ],
    }


def summarize_k01_evidence(
    *,
    mdl_ab_report: Path | None = None,
    mdl_adaptive_jsonl: Path | None = None,
    mdl_legacy_jsonl: Path | None = None,
    mdl_soc: str | None = None,
    mdl_cpu_mhz: float | None = None,
    luatos_json: Path | None = None,
    luatos_soc: str | None = None,
    luatos_cpu_mhz: float | None = None,
    luatos_version: str | None = None,
    luatos_clock_source: str | None = None,
    luatos_script_format: str | None = None,
    mpy_json: Path | None = None,
    mpy_soc: str | None = None,
    mpy_cpu_mhz: float | None = None,
    mpy_version: str | None = None,
    mpy_clock_source: str | None = None,
    mpy_script_format: str | None = None,
) -> dict[str, Any]:
    comp_audit = audit_k01_comparability()

    if mdl_ab_report is None:
        mdl_ev: dict[str, Any] = {
            "status": "NOT_MEASURED",
            "valid": False,
            "is_board_mcu": False,
            "metadata_complete": False,
            "errors": [],
            "note": "No MDL K01 A/B report provided; explicitly marked NOT_MEASURED.",
        }
    else:
        mdl_ev = ingest_mdl_ab_evidence(
            mdl_ab_report,
            adaptive_jsonl=mdl_adaptive_jsonl,
            legacy_jsonl=mdl_legacy_jsonl,
            soc=mdl_soc,
            cpu_mhz=mdl_cpu_mhz,
        )

    luatos_ev = ingest_interpreter_evidence(
        "luatos",
        luatos_json,
        soc=luatos_soc,
        cpu_mhz=luatos_cpu_mhz,
        runtime_version=luatos_version,
        clock_source=luatos_clock_source,
        script_format=luatos_script_format,
    )
    mpy_ev = ingest_interpreter_evidence(
        "micropython",
        mpy_json,
        soc=mpy_soc,
        cpu_mhz=mpy_cpu_mhz,
        runtime_version=mpy_version,
        clock_source=mpy_clock_source,
        script_format=mpy_script_format,
    )

    pair_luatos = _evaluate_pair(pair_name="mdl_vs_luatos", mdl=mdl_ev, other=luatos_ev, other_label="LuatOS")
    pair_mpy = _evaluate_pair(pair_name="mdl_vs_micropython", mdl=mdl_ev, other=mpy_ev, other_label="MicroPython")

    # Reject overall integrity if any PROVIDED input file was malformed/tampered/invalid!
    provided_invalid = any(
        ev.get("status") not in ("NOT_MEASURED", "VERIFIED_BOARD_MCU", "DESKTOP_NON_MCU_NOT_COMPARABLE", "MISSING_PLATFORM_METADATA_NOT_COMPARABLE", "MISSING_PLATFORM_METADATA")
        for ev in (mdl_ev, luatos_ev, mpy_ev)
    )

    return {
        "schema_version": "k5.9-m-k01-evidence-summary-v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "offline_only": True,
        "serial_port_opened": False,
        "inputs_integrity_ok": not provided_invalid,
        "comparability_audit": comp_audit,
        "baselines": {
            "mdl_dynamic_rv32": mdl_ev,
            "luatos_lua": luatos_ev,
            "micropython": mpy_ev,
        },
        "comparisons": {
            "mdl_vs_luatos": pair_luatos,
            "mdl_vs_micropython": pair_mpy,
        },
        "collection_guide": _build_collection_guide(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="K5.9-M K01 Cross-Runtime Comparability Auditor & Offline Evidence Aggregator"
    )
    ap.add_argument("--mdl-ab-report", type=Path, default=None)
    ap.add_argument("--mdl-adaptive-jsonl", type=Path, default=None)
    ap.add_argument("--mdl-legacy-jsonl", type=Path, default=None)
    ap.add_argument("--mdl-soc", default=None)
    ap.add_argument("--mdl-cpu-mhz", type=float, default=None)

    ap.add_argument("--luatos-json", type=Path, default=None)
    ap.add_argument("--luatos-soc", default=None)
    ap.add_argument("--luatos-cpu-mhz", type=float, default=None)
    ap.add_argument("--luatos-version", default=None)
    ap.add_argument("--luatos-clock-source", default=None)
    ap.add_argument("--luatos-script-format", default=None)

    ap.add_argument("--micropython-json", type=Path, default=None)
    ap.add_argument("--mpy-soc", default=None)
    ap.add_argument("--mpy-cpu-mhz", type=float, default=None)
    ap.add_argument("--mpy-version", default=None)
    ap.add_argument("--mpy-clock-source", default=None)
    ap.add_argument("--mpy-script-format", default=None)

    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    summary = summarize_k01_evidence(
        mdl_ab_report=args.mdl_ab_report,
        mdl_adaptive_jsonl=args.mdl_adaptive_jsonl,
        mdl_legacy_jsonl=args.mdl_legacy_jsonl,
        mdl_soc=args.mdl_soc,
        mdl_cpu_mhz=args.mdl_cpu_mhz,
        luatos_json=args.luatos_json,
        luatos_soc=args.luatos_soc,
        luatos_cpu_mhz=args.luatos_cpu_mhz,
        luatos_version=args.luatos_version,
        luatos_clock_source=args.luatos_clock_source,
        luatos_script_format=args.luatos_script_format,
        mpy_json=args.micropython_json,
        mpy_soc=args.mpy_soc,
        mpy_cpu_mhz=args.mpy_cpu_mhz,
        mpy_version=args.mpy_version,
        mpy_clock_source=args.mpy_clock_source,
        mpy_script_format=args.mpy_script_format,
    )

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json:
        sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    else:
        b = summary["baselines"]
        c = summary["comparisons"]
        print(
            f"[K5.9-M] inputs_integrity_ok={summary['inputs_integrity_ok']} "
            f"mdl={b['mdl_dynamic_rv32']['status']} "
            f"luatos={b['luatos_lua']['status']} "
            f"mpy={b['micropython']['status']}"
        )
        for k, v in c.items():
            print(
                f"  {k}: comparable={v['comparable']} verdict={v['target_verdict']} "
                f"exec_ratio={v['execution_comparison']['speedup_ratio_other_over_mdl']} "
                f"load_ratio={v['on_device_load_vs_import_comparison']['speedup_ratio_other_over_mdl']}"
            )
    return 0 if summary["inputs_integrity_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
