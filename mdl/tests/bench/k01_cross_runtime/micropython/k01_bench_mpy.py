"""
K01 Cross-Runtime Benchmark Driver for MicroPython MCU & Desktop Python.

Separates:
  1. Cold `import k01_workload` latency + heap delta (`gc.mem_alloc()` on MicroPython)
  2. Warm reload (`del sys.modules[...]` + `gc.collect()` + re-`import`) latency
  3. Steady-state 100-batch `bench_run` throughput (10 warmup + 100 timed;
     ZERO logging inside timed brackets)

Explicitly distinguishes runtime environment (NEVER conflates CPython with MicroPython MCU):
  - BOARD_MICROPYTHON_MCU       (sys.implementation.name == 'micropython' on MCU platform)
  - DESKTOP_MICROPYTHON_UNIX    (sys.implementation.name == 'micropython' on desktop OS)
  - DESKTOP_CPYTHON_INTERPRETER (CPython desktop interpreter; algorithmic/offline check only)
"""

import gc
import json
import sys
import time

# Ensure sibling k01_workload.py/.mpy is importable when invoked from any CWD
if hasattr(sys, "path"):
    try:
        _here = __file__.rsplit("/", 1)[0].rsplit("\\", 1)[0]
        if _here and _here not in sys.path:
            sys.path.insert(0, _here)
    except Exception:
        pass


def _detect_env():
    impl = getattr(sys, "implementation", None)
    impl_name = getattr(impl, "name", "unknown")
    plat = getattr(sys, "platform", "unknown")
    if impl_name == "micropython":
        is_desktop = plat in ("linux", "darwin", "win32", "cygwin")
        if is_desktop:
            return "DESKTOP_MICROPYTHON_UNIX", False, impl_name, plat
        return "BOARD_MICROPYTHON_MCU", True, impl_name, plat
    return "DESKTOP_CPYTHON_INTERPRETER", False, impl_name, plat


def _has_ticks_us():
    return hasattr(time, "ticks_us") and hasattr(time, "ticks_diff")


def _now_raw():
    if _has_ticks_us():
        return time.ticks_us()
    if hasattr(time, "perf_counter_ns"):
        return time.perf_counter_ns()
    return int(time.monotonic() * 1000000)


def _diff_us(t1, t0):
    if _has_ticks_us():
        return float(time.ticks_diff(t1, t0))
    if hasattr(time, "perf_counter_ns"):
        return (t1 - t0) / 1000.0
    return float(t1 - t0)


def _gc_mem_alloc():
    if hasattr(gc, "mem_alloc"):
        return int(gc.mem_alloc())
    return None


def _percentile_linear(sorted_vals, pct):
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return round(sorted_vals[0], 3)
    idx = (pct / 100.0) * (n - 1)
    lo = int(idx)
    hi = lo + 1 if lo + 1 < n else lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)
    return round(val, 3)


def run_benchmark(warmup_n=10, trials_n=100, inject_bad_expected=False):
    exec_env, is_board_mcu, impl_name, plat = _detect_env()

    # 1. Cold import (evict if already present, collect garbage, measure import ONLY)
    if "k01_workload" in sys.modules:
        del sys.modules["k01_workload"]
    gc.collect()
    mem0 = _gc_mem_alloc()
    t_imp0 = _now_raw()
    import k01_workload as wl  # noqa: E402
    t_imp1 = _now_raw()
    mem1 = _gc_mem_alloc()
    cold_import_us = round(_diff_us(t_imp1, t_imp0), 3)
    heap_delta = (mem1 - mem0) if (mem0 is not None and mem1 is not None) else None

    # 2. Warm reload (evict + GC + re-import)
    del sys.modules["k01_workload"]
    gc.collect()
    t_rel0 = _now_raw()
    import k01_workload as wl  # noqa: E402
    t_rel1 = _now_raw()
    warm_reload_us = round(_diff_us(t_rel1, t_rel0), 3)

    expected = list(wl.EXPECTED)
    if inject_bad_expected:
        expected[0] = expected[0] + 1

    # 3. Canonical 4-seed verification + warmup (outside timed brackets)
    observed = []
    fail_cnt = 0
    for idx in range(4):
        d = wl.bench_run(wl.SEEDS[idx], wl.BATCH_N)
        observed.append(d)
        if d != expected[idx]:
            fail_cnt += 1

    for w in range(warmup_n):
        idx = w & 3
        d = wl.bench_run(wl.SEEDS[idx], wl.BATCH_N)
        if d != expected[idx]:
            fail_cnt += 1

    # 4. Steady-state timed batches (ZERO logging inside timed window)
    samples = []
    bench_fn = wl.bench_run
    seeds = wl.SEEDS
    batch_n = wl.BATCH_N
    for t in range(trials_n):
        idx = t & 3
        seed = seeds[idx]
        t0 = _now_raw()
        d = bench_fn(seed, batch_n)
        t1 = _now_raw()
        samples.append(_diff_us(t1, t0))
        if d != expected[idx]:
            fail_cnt += 1

    samples.sort()
    min_us = round(samples[0], 3)
    avg_us = round(sum(samples) / len(samples), 3)
    p50_us = _percentile_linear(samples, 50.0)
    p95_us = _percentile_linear(samples, 95.0)
    max_us = round(samples[-1], 3)
    batches_s = round(1000000.0 / p50_us, 2) if p50_us > 0.0 else 0.0
    points_s = round(batch_n * 1000000.0 / p50_us, 2) if p50_us > 0.0 else 0.0

    result = {
        "runtime": "micropython" if impl_name == "micropython" else "cpython_running_mpy_sample",
        "implementation": impl_name,
        "platform": plat,
        "execution_env": exec_env,
        "is_board_mcu": is_board_mcu,
        "batch_n": batch_n,
        "warmup_batches": warmup_n,
        "timed_batches": trials_n,
        "logging_excluded_from_timing": True,
        "import_timing_us": {
            "cold_import_us": cold_import_us,
            "warm_reload_us": warm_reload_us,
            "heap_delta_bytes": heap_delta,
        },
        "seeds": list(seeds),
        "expected_digests": list(wl.EXPECTED),
        "observed_digests": observed,
        "digest_ok": fail_cnt == 0,
        "fail_count": fail_cnt,
        "steady_state_batch_us": {
            "min": min_us,
            "avg": avg_us,
            "p50": p50_us,
            "p95": p95_us,
            "max": max_us,
        },
        "steady_state_throughput": {
            "batches_per_s_p50": batches_s,
            "points_per_s_p50": points_s,
        },
    }
    print(json.dumps(result))
    return 0 if fail_cnt == 0 else 1


def _main():
    warmup_n = 10
    trials_n = 100
    bad = False
    argv = getattr(sys, "argv", [])
    i = 1
    while i < len(argv):
        if argv[i] == "--warmup" and i + 1 < len(argv):
            warmup_n = int(argv[i + 1])
            i += 2
        elif argv[i] == "--trials" and i + 1 < len(argv):
            trials_n = int(argv[i + 1])
            i += 2
        elif argv[i] == "--inject-bad-expected":
            bad = True
            i += 1
        else:
            i += 1
    rc = run_benchmark(warmup_n=warmup_n, trials_n=trials_n, inject_bad_expected=bad)
    if hasattr(sys, "exit"):
        sys.exit(rc)


if __name__ == "__main__":
    _main()
