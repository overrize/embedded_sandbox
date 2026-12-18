#!/usr/bin/env python3
"""
P4 K01 Cross-Runtime Offline Correctness Verifier & Local Runtime Probe.

Strictly offline:
  - NEVER downloads dependencies.
  - NEVER opens a serial port or touches hardware.
  - NEVER substitutes PC host/desktop speeds for ESP32-S31 MCU board numbers.
  - Explicitly distinguishes: HOST_NATIVE_STATIC_C, HOST_NATIVE_MDL_MOCK,
    DESKTOP_CPYTHON_INTERPRETER, DESKTOP_LUA_INTERPRETER,
    DESKTOP_MICROPYTHON_UNIX, RV32_BUILD_ONLY_NO_BOARD, MISSING_LOCAL_RUNTIME,
    and BOARD_MCU (NOT_MEASURED_ON_BOARD).

Usage:
    python mdl/tests/bench/k01_cross_runtime/verify_k01_cross_runtime.py --out docs/evidence/p4_k01_cross_runtime_offline.json --json
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mdl.tools.harness.targets import get_target, probe_toolchain  # noqa: E402

CANONICAL_K01_MDL_SRC = REPO_ROOT / "mdl" / "tests" / "modules" / "k01_bench" / "module.c"
CANONICAL_WORKLOAD_C = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_probe" / "main" / "workload.c"
STATIC_C_DRIVER = HERE / "k01_static_c_driver.c"
LUATOS_WORKLOAD_LUA = HERE / "luatos" / "k01_workload.lua"
LUATOS_DRIVER_LUA = HERE / "luatos" / "k01_bench_luatos.lua"
MPY_WORKLOAD_PY = HERE / "micropython" / "k01_workload.py"
MPY_DRIVER_PY = HERE / "micropython" / "k01_bench_mpy.py"

K01_BATCH_N = 4096
K01_SEEDS = (0, 1, 17, 8191)
K01_EXPECTED = (59650, 18762, 47994, 21952)
INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1
MPY_SMALL_INT30_MIN = -(1 << 29)
MPY_SMALL_INT30_MAX = (1 << 29) - 1


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_k01_arithmetic_bounds() -> dict[str, Any]:
    """Exhaustively track min/max of every intermediate across all 4 seeds x 4096 steps."""
    bounds = {
        "seed_mul_add": [1 << 60, -(1 << 60)],
        "x": [1 << 60, -(1 << 60)],
        "e": [1 << 60, -(1 << 60)],
        "sum_pre_clip": [1 << 60, -(1 << 60)],
        "y_pre_clip": [1 << 60, -(1 << 60)],
        "h_pre_mod": [1 << 60, -(1 << 60)],
    }
    observed_digests: list[int] = []
    any_negative_div_mod_operand = False

    def _upd(key: str, val: int) -> None:
        if val < bounds[key][0]:
            bounds[key][0] = val
        if val > bounds[key][1]:
            bounds[key][1] = val

    for seed_init in K01_SEEDS:
        seed = seed_init
        a = 0
        b = 0
        prev = 0
        total = 0
        h = 0
        for i in range(K01_BATCH_N):
            raw_seed = seed * 109 + 89
            _upd("seed_mul_add", raw_seed)
            if raw_seed < 0:
                any_negative_div_mod_operand = True
            seed = raw_seed % 8192
            x = seed - 4096
            _upd("x", x)
            e = (((i // 128) % 2) * 2 - 1) * 2048 - (x + 2 * a + b)
            _upd("e", e)
            b = a
            a = x
            raw_sum = total + e
            _upd("sum_pre_clip", raw_sum)
            total = 32767 if raw_sum > 32767 else (-32767 if raw_sum < -32767 else raw_sum)
            raw_y = 3 * e + total + 2 * (e - prev)
            _upd("y_pre_clip", raw_y)
            y = 30000 if raw_y > 30000 else (-30000 if raw_y < -30000 else raw_y)
            prev = e
            raw_h = h * 31 + y + 30000
            _upd("h_pre_mod", raw_h)
            if raw_h < 0:
                any_negative_div_mod_operand = True
            h = raw_h % 65521
        observed_digests.append(h)

    global_min = min(v[0] for v in bounds.values())
    global_max = max(v[1] for v in bounds.values())
    fits_int32 = (global_min >= INT32_MIN) and (global_max <= INT32_MAX)
    fits_mpy_small_int30 = (global_min >= MPY_SMALL_INT30_MIN) and (global_max <= MPY_SMALL_INT30_MAX)
    fits_f32_exact_int = (abs(global_min) < (1 << 24)) and (abs(global_max) < (1 << 24))
    digests_match = tuple(observed_digests) == K01_EXPECTED

    return {
        "ok": bool(digests_match and fits_int32 and not any_negative_div_mod_operand),
        "batch_n": K01_BATCH_N,
        "seeds": list(K01_SEEDS),
        "expected_digests": list(K01_EXPECTED),
        "observed_digests": observed_digests,
        "digests_match": digests_match,
        "intermediate_bounds": {k: {"min": v[0], "max": v[1]} for k, v in bounds.items()},
        "global_min": global_min,
        "global_max": global_max,
        "fits_signed_int32_no_overflow": fits_int32,
        "fits_micropython_30bit_small_int": fits_mpy_small_int30,
        "fits_lua32_float_exact_int": fits_f32_exact_int,
        "all_div_mod_dividends_non_negative": not any_negative_div_mod_operand,
    }


def _check_lua_static_contract() -> dict[str, Any]:
    """Static contract verification for Lua files when no local Lua interpreter is installed."""
    wl_text = LUATOS_WORKLOAD_LUA.read_text(encoding="utf-8")
    drv_text = LUATOS_DRIVER_LUA.read_text(encoding="utf-8")
    required_wl_tokens = (
        "M.BATCH_N  = 4096",
        "0, 1, 17, 8191",
        "59650, 18762, 47994, 21952",
        "(seed * 109 + 89) % 8192",
        "(i // 128) % 2",
        "clip(sum + e, 32767)",
        "clip(3 * e + sum + 2 * (e - prev), 30000)",
        "(h * 31 + y + 30000) % 65521",
    )
    missing_wl = [tok for tok in required_wl_tokens if tok not in wl_text]
    has_separate_import = ("cold_import_us" in drv_text) and ("warm_reload_us" in drv_text)
    has_env_split = ("BOARD_LUATOS_MCU" in drv_text) and ("DESKTOP_LUA_INTERPRETER" in drv_text)
    # Verify ZERO `print(` inside the timed `local t0 = now_us() ... local t1 = now_us()` block
    timed_block_m = re.search(r"local t0 = now_us\(\)(.*?)local t1 = now_us\(\)", drv_text, flags=re.S)
    no_log_in_timed = bool(timed_block_m is not None and "print(" not in timed_block_m.group(1) and "log." not in timed_block_m.group(1))
    no_log_in_kernel = ("print(" not in wl_text) and ("log." not in wl_text)

    return {
        "static_contract_ok": bool(not missing_wl and has_separate_import and has_env_split and no_log_in_timed and no_log_in_kernel),
        "missing_workload_tokens": missing_wl,
        "has_separate_import_and_reload": has_separate_import,
        "has_board_vs_desktop_env_split": has_env_split,
        "no_logging_in_timed_window": no_log_in_timed,
        "no_logging_in_kernel": no_log_in_kernel,
        "executed_in_lua_vm": False,
    }


def run_host_static_c(*, trials: int = 100, warmup: int = 10) -> dict[str, Any]:
    cc = shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")
    if not cc:
        return {"status": "MISSING_LOCAL_RUNTIME", "ok": False, "is_board_mcu": False}

    with tempfile.TemporaryDirectory(prefix="p4_static_c_") as td:
        exe = Path(td) / ("k01_static_c.exe" if sys.platform == "win32" else "k01_static_c")
        cmd = [
            cc,
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(STATIC_C_DRIVER),
            str(CANONICAL_WORKLOAD_C),
            "-o",
            str(exe),
        ]
        cproc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if cproc.returncode != 0:
            return {
                "status": "COMPILE_FAILED",
                "ok": False,
                "is_board_mcu": False,
                "compiler": cc,
                "stderr": cproc.stderr.strip(),
            }
        rproc = subprocess.run(
            [str(exe), "--warmup", str(warmup), "--trials", str(trials)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if rproc.returncode != 0:
            return {
                "status": "EXEC_FAILED",
                "ok": False,
                "is_board_mcu": False,
                "compiler": cc,
                "returncode": rproc.returncode,
                "stdout": rproc.stdout.strip(),
                "stderr": rproc.stderr.strip(),
            }
        parsed = json.loads(rproc.stdout.strip().splitlines()[-1])
        return {
            "status": "EXECUTED_HOST_NATIVE_OK",
            "ok": bool(parsed.get("digest_ok") and parsed.get("fail_count") == 0),
            "compiler": cc,
            "reused_workload_c": str(CANONICAL_WORKLOAD_C.relative_to(REPO_ROOT)).replace("\\", "/"),
            "is_board_mcu": False,
            "not_board_warning": "Host PC native binary only; MUST NOT be used as ESP32-S31 MCU speed.",
            "result": parsed,
        }


def run_host_mdl_mock() -> dict[str, Any]:
    mock_run_py = REPO_ROOT / "mdl" / "tools" / "mock_host" / "run.py"
    spec = importlib.util.spec_from_file_location("p4_mock_host_runner", mock_run_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    res = mod.run_mock_host(CANONICAL_K01_MDL_SRC)
    banner_ok = "k01_bench v1 ready" in res.stdout
    return {
        "status": "EXECUTED_HOST_MOCK_OK" if (res.returncode == 0 and banner_ok) else "EXEC_FAILED",
        "ok": bool(res.returncode == 0 and banner_ok),
        "execution_env": "HOST_NATIVE_MDL_MOCK",
        "is_board_mcu": False,
        "returncode": res.returncode,
        "init_seed0_digest_verified": banner_ok,
        "timing_ms": res.timing_ms,
    }


def run_rv32_static_c_compile_check() -> dict[str, Any]:
    profile = get_target("esp32s31")
    probe = probe_toolchain(profile, query_version=True)
    if not probe["found"] or not probe["runnable"]:
        return {
            "status": "TOOLCHAIN_NOT_RUNNABLE",
            "ok": False,
            "execution_env": "RV32_BUILD_ONLY_NO_BOARD",
            "is_board_mcu": False,
            "board_executed": False,
            "probe_error": probe.get("probe_error"),
        }
    with tempfile.TemporaryDirectory(prefix="p4_rv32_static_c_") as td:
        obj = Path(td) / "workload.o"
        cmd = [
            probe["compiler_path"],
            "-march=rv32imafcb_zicsr_zifencei",
            "-mabi=ilp32f",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-c",
            str(CANONICAL_WORKLOAD_C),
            "-o",
            str(obj),
        ]
        cproc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if cproc.returncode != 0 or not obj.is_file():
            return {
                "status": "COMPILE_FAILED",
                "ok": False,
                "execution_env": "RV32_BUILD_ONLY_NO_BOARD",
                "is_board_mcu": False,
                "board_executed": False,
                "stderr": cproc.stderr.strip(),
            }
        return {
            "status": "RV32_COMPILE_ONLY_OK",
            "ok": True,
            "execution_env": "RV32_BUILD_ONLY_NO_BOARD",
            "is_board_mcu": False,
            "board_executed": False,
            "compiler": probe["compiler_path"],
            "compiler_version": probe["version"],
            "obj_size_bytes": obj.stat().st_size,
            "obj_sha256": _sha256_file(obj),
        }


def run_desktop_cpython_mpy_sample(*, trials: int = 100, warmup: int = 10) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(MPY_DRIVER_PY), "--warmup", str(warmup), "--trials", str(trials)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        return {
            "status": "EXEC_FAILED",
            "ok": False,
            "execution_env": "DESKTOP_CPYTHON_INTERPRETER",
            "is_board_mcu": False,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    return {
        "status": "EXECUTED_DESKTOP_CPYTHON_OK",
        "ok": bool(parsed.get("digest_ok") and parsed.get("fail_count") == 0),
        "execution_env": parsed.get("execution_env"),
        "is_board_mcu": False,
        "not_board_warning": (
            "Executed on desktop CPython interpreter for algorithmic digest & import/steady-state "
            "structure verification ONLY; MUST NOT be presented as MicroPython or ESP32-S31 MCU speed."
        ),
        "result": parsed,
    }


def probe_and_run_micropython(*, trials: int = 100, warmup: int = 10) -> dict[str, Any]:
    mpy_bin = shutil.which("micropython")
    mpy_cross = shutil.which("mpy-cross")
    if not mpy_bin:
        return {
            "status": "MISSING_LOCAL_RUNTIME",
            "ok": True,
            "executed": False,
            "is_board_mcu": False,
            "probed_binaries": {"micropython": None, "mpy-cross": mpy_cross},
            "note": "No local `micropython` executable installed; skipped without downloading dependencies.",
        }
    proc = subprocess.run(
        [mpy_bin, str(MPY_DRIVER_PY), "--warmup", str(warmup), "--trials", str(trials)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        return {
            "status": "EXEC_FAILED",
            "ok": False,
            "executed": True,
            "is_board_mcu": False,
            "probed_binaries": {"micropython": mpy_bin, "mpy-cross": mpy_cross},
            "stderr": proc.stderr.strip(),
        }
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    return {
        "status": "EXECUTED_DESKTOP_MICROPYTHON_OK",
        "ok": bool(parsed.get("digest_ok") and parsed.get("fail_count") == 0),
        "executed": True,
        "execution_env": parsed.get("execution_env"),
        "is_board_mcu": False,
        "probed_binaries": {"micropython": mpy_bin, "mpy-cross": mpy_cross},
        "result": parsed,
    }


def probe_and_run_lua() -> dict[str, Any]:
    probed = {name: shutil.which(name) for name in ("luatos", "lua", "lua54", "lua53", "luac", "luajit")}
    lua_bin = probed["lua"] or probed["lua54"] or probed["lua53"]
    static_chk = _check_lua_static_contract()
    if not lua_bin:
        return {
            "status": "MISSING_LOCAL_RUNTIME",
            "ok": bool(static_chk["static_contract_ok"]),
            "executed": False,
            "is_board_mcu": False,
            "probed_binaries": probed,
            "static_contract": static_chk,
            "note": (
                "No local Lua 5.3+ or LuatOS interpreter installed; static contract checked only "
                "(skipped execution without downloading dependencies)."
            ),
        }
    proc = subprocess.run(
        [lua_bin, str(LUATOS_DRIVER_LUA)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        return {
            "status": "EXEC_FAILED",
            "ok": False,
            "executed": True,
            "is_board_mcu": False,
            "probed_binaries": probed,
            "static_contract": static_chk,
            "stderr": proc.stderr.strip(),
        }
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    return {
        "status": "EXECUTED_DESKTOP_LUA_OK",
        "ok": bool(parsed.get("digest_ok") and parsed.get("fail_count") == 0),
        "executed": True,
        "execution_env": parsed.get("execution_env"),
        "is_board_mcu": False,
        "probed_binaries": probed,
        "static_contract": static_chk,
        "result": parsed,
    }


def _minimal_board_hil_steps() -> dict[str, Any]:
    return {
        "board_measured_in_p4": False,
        "pc_speed_substituted_for_board": False,
        "common_requirements": [
            "Record exact SoC model, CPU clock MHz, firmware version/commit, and compiler/interpreter version.",
            "Run K01 workload with batch_n=4096, seeds=[0,1,17,8191], expected=[59650,18762,47994,21952], 10 warmup + 100 timed trials.",
            "Keep timing brackets strictly around `bench_run` (zero console/UART print inside timed loop).",
            "Report import/load/flash latency separately from steady-state throughput (batch_us p50/p95/max & points/s).",
        ],
        "static_c_esp_idf": {
            "status": "NOT_MEASURED_IN_P4",
            "steps": [
                "1. Reuse `mdl/tests/hil/esp32s31_probe` (which links `main/workload.c` directly at -O2) after explicit board flash authorization.",
                "2. Measure incremental `idf.py build` (touch `workload.c`) + `esptool write-flash` + boot-to-ready time for edit-to-effective baseline.",
                "3. Capture `K01_SUMMARY` (`elapsed_us`, `cycles`, `points_s`) from serial console and compare 1:1 against MDL `k01_bench.mdl` `k01 100`.",
            ],
        },
        "luatos_mcu": {
            "status": "NOT_MEASURED_IN_P4",
            "steps": [
                "1. Deploy `mdl/tests/bench/k01_cross_runtime/luatos/k01_workload.lua` and `k01_bench_luatos.lua` to an authorized LuatOS target board (note exact SoC/clock if not ESP32-S31).",
                "2. Measure script push-to-ready time separately from on-board `cold_import_us`, `warm_reload_us`, `heap_delta_bytes`, and 100-batch steady-state `steady_state_batch_us`.",
                "3. Verify `execution_env == \"BOARD_LUATOS_MCU\"`, `digest_ok == true`, and `observed_digests == [59650, 18762, 47994, 21952]`.",
            ],
        },
        "micropython_mcu": {
            "status": "NOT_MEASURED_IN_P4",
            "steps": [
                "1. Copy `mdl/tests/bench/k01_cross_runtime/micropython/k01_workload.py` (and optional `mpy-cross` compiled `k01_workload.mpy`) plus `k01_bench_mpy.py` to an authorized MicroPython board (note exact SoC/clock if not ESP32-S31).",
                "2. Separately record PC `mpy-cross` time (if `.mpy`), serial upload time, and on-board JSON output (`cold_import_us`, `warm_reload_us`, `heap_delta_bytes`, 100-batch `steady_state_batch_us`).",
                "3. Verify `execution_env == \"BOARD_MICROPYTHON_MCU\"`, `digest_ok == true`, and `observed_digests == [59650, 18762, 47994, 21952]`.",
            ],
        },
    }


def run_all_checks(*, trials: int = 100, warmup: int = 10) -> dict[str, Any]:
    git_commit = None
    git_dirty = None
    try:
        p = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=5)
        if p.returncode == 0:
            git_commit = p.stdout.strip()
        s = subprocess.run(["git", "status", "--porcelain"], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=5)
        if s.returncode == 0:
            git_dirty = bool(s.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass

    bounds = verify_k01_arithmetic_bounds()
    static_c = run_host_static_c(trials=trials, warmup=warmup)
    mdl_mock = run_host_mdl_mock()
    rv32_compile = run_rv32_static_c_compile_check()
    cpython_mpy = run_desktop_cpython_mpy_sample(trials=trials, warmup=warmup)
    mpy_rt = probe_and_run_micropython(trials=trials, warmup=warmup)
    lua_rt = probe_and_run_lua()

    artifact_files = {
        "canonical_k01_mdl_c": CANONICAL_K01_MDL_SRC,
        "canonical_workload_c": CANONICAL_WORKLOAD_C,
        "static_c_driver": STATIC_C_DRIVER,
        "luatos_workload_lua": LUATOS_WORKLOAD_LUA,
        "luatos_driver_lua": LUATOS_DRIVER_LUA,
        "micropython_workload_py": MPY_WORKLOAD_PY,
        "micropython_driver_py": MPY_DRIVER_PY,
    }
    artifacts = {
        k: {
            "path": str(v.relative_to(REPO_ROOT)).replace("\\", "/"),
            "size_bytes": v.stat().st_size,
            "sha256": _sha256_file(v),
        }
        for k, v in artifact_files.items()
    }

    # All locally runnable checks MUST pass; missing external runtimes are recorded honestly
    # (never fabricated) while static contracts must still pass.
    all_available_ok = bool(
        bounds["ok"]
        and static_c["ok"]
        and mdl_mock["ok"]
        and cpython_mpy["ok"]
        and mpy_rt["ok"]
        and lua_rt["ok"]
        and (rv32_compile["ok"] or rv32_compile["status"] == "TOOLCHAIN_NOT_RUNNABLE")
    )

    return {
        "schema_version": "mdl.p4.k01_cross_runtime_offline.v1",
        "ok": all_available_ok,
        "offline_only": True,
        "serial_port_opened": False,
        "board_mcu_measured": False,
        "pc_speed_substituted_for_board": False,
        "environment": {
            "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "git_commit": git_commit,
            "git_dirty": git_dirty,
            "os_platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count_logical": os.cpu_count(),
            "python_version": sys.version.splitlines()[0],
        },
        "specification": {
            "batch_n": K01_BATCH_N,
            "warmup_batches": warmup,
            "timed_batches": trials,
            "seeds": list(K01_SEEDS),
            "expected_digests": list(K01_EXPECTED),
            "arithmetic_width": "signed 32-bit int (int32_t); zero overflow; all / and % dividends >= 0",
            "logging_excluded_from_timing": True,
            "import_and_steady_state_separated": True,
        },
        "arithmetic_bounds_proof": bounds,
        "artifacts": artifacts,
        "local_runtime_checks": {
            "host_native_static_c": static_c,
            "host_native_mdl_mock": mdl_mock,
            "rv32_static_c_compile_only": rv32_compile,
            "desktop_cpython_mpy_sample": cpython_mpy,
            "micropython_runtime": mpy_rt,
            "luatos_lua_runtime": lua_rt,
        },
        "board_hil_steps": _minimal_board_hil_steps(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="P4 K01 cross-runtime offline verifier & runtime probe.")
    ap.add_argument("--warmup", type=int, default=10, help="Warmup batches (default: 10).")
    ap.add_argument("--trials", type=int, default=100, help="Steady-state timed batches (default: 100).")
    ap.add_argument("--out", default=None, help="Optional JSON report output path.")
    ap.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    args = ap.parse_args(argv)

    report = run_all_checks(trials=args.trials, warmup=args.warmup)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        chk = report["local_runtime_checks"]
        print(f"[{'PASS' if report['ok'] else 'FAIL'}] P4 K01 Cross-Runtime Offline Verification (board_mcu_measured=False)")
        print(f"  bounds_proof          : ok={report['arithmetic_bounds_proof']['ok']} range=[{report['arithmetic_bounds_proof']['global_min']}, {report['arithmetic_bounds_proof']['global_max']}]")
        for k, v in chk.items():
            print(f"  {k:26s}: status={v.get('status')} ok={v.get('ok')} is_board_mcu={v.get('is_board_mcu')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
