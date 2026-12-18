#!/usr/bin/env python3
"""
ESP32-S31 Offline PC Performance Benchmark Tool (P1).

Strictly offline: NEVER opens a serial port, NEVER flashes or resets a device,
and NEVER substitutes simulated transport/device timings for real hardware.

Reuses existing repository components with zero duplicated build/pack logic:
  - mdl/tools/harness/core.py      (MdlHarness.check, _percentile)
  - mdl/tools/harness/targets.py   (TargetProfile, probe_toolchain)
  - mdl/tools/packer.py            (invoked through MdlHarness.check)
  - mdl/tools/mock_host/run.py     (invoked through MdlHarness.check)

Usage:
    python -m mdl.tools.harness.offline_bench --target esp32s31 --warm-runs 10 --json
    python -m mdl.tools.harness bench-offline --target esp32s31 --warm-runs 10 --out docs/evidence/p1_esp32s31_offline_bench.json --json
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from mdl.tools.harness.core import MdlHarness, _percentile  # noqa: E402
from mdl.tools.harness.dict_codec import DEFAULT_DICT_PATH, DictCodec, DictError  # noqa: E402
from mdl.tools.harness.targets import get_target, probe_toolchain  # noqa: E402
from mdl.tools.harness.transport import EXIT_ARG_ERROR, EXIT_BUILD_ERROR, EXIT_OK  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_ESP32S31_MODULES: tuple[str, ...] = (
    "mdl/tests/modules/hello/module.c",
    "mdl/tests/modules/k01_bench/module.c",
    "mdl/tests/modules/ws2812_drv/module.c",
    "mdl/tests/modules/gt1151_touch/module.c",
    "mdl/tests/modules/heap/module.c",
)

METRIC_KEYS: tuple[str, ...] = (
    "prepare_ms",
    "dict_encode_ms",
    "toolchain_probe_ms",
    "compile_ms",
    "link_ms",
    "compile_link_ms",
    "pack_ms",
    "mock_ms",
    "build_pack_ms",
    "total_ms",
)

ERROR_STAGE_MAP: dict[str, str] = {
    "invalid_input": "prepare",
    "unknown_target": "prepare",
    "dict_meta_error": "dict_encode",
    "toolchain_unavailable": "toolchain_probe",
    "mock_host_failed": "mock_host",
    "compile_error": "compile",
    "link_error": "link",
    "pack_error": "pack",
    "resource_conflict": "pack",
    "packer_arch_pending": "pack",
    "arch_mismatch": "pack",
}


def compute_percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute percentile via linear interpolation (reusing core._percentile).

    Returns None for empty input instead of fabricating 0.0.
    Raises ValueError if pct is outside [0, 100].
    """
    if pct < 0.0 or pct > 100.0:
        raise ValueError(f"Percentile must be in [0, 100], got {pct}")
    if not values:
        return None
    sorted_vals = sorted(float(v) for v in values)
    return _percentile(sorted_vals, float(pct))


def summarize_series(values: Sequence[float]) -> dict[str, Any]:
    """Summarize a timing series with count/min/avg/p50/p95/max."""
    if not values:
        return {
            "count": 0,
            "min_ms": None,
            "avg_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
        }
    sorted_vals = sorted(float(v) for v in values)
    return {
        "count": len(sorted_vals),
        "min_ms": round(sorted_vals[0], 3),
        "avg_ms": round(sum(sorted_vals) / len(sorted_vals), 3),
        "p50_ms": compute_percentile(sorted_vals, 50.0),
        "p95_ms": compute_percentile(sorted_vals, 95.0),
        "max_ms": round(sorted_vals[-1], 3),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _infer_failed_stage(error_code: str | None) -> str:
    if not error_code:
        return "unknown"
    return ERROR_STAGE_MAP.get(error_code, "unknown")


def _extract_timing(raw_timing: dict[str, Any], *, run_mock: bool) -> dict[str, float | None]:
    def _opt(key: str) -> float | None:
        v = raw_timing.get(key)
        return round(float(v), 3) if v is not None else None

    prepare_ms = _opt("prepare")
    dict_encode_ms = _opt("dict_encode")
    probe_ms = _opt("toolchain_probe")
    compile_ms = _opt("compile")
    link_ms = _opt("link")
    pack_ms = _opt("pack")
    mock_ms = _opt("mock_host") if run_mock else None
    total_ms = _opt("total")

    compile_link_ms: float | None = None
    if compile_ms is not None and link_ms is not None:
        compile_link_ms = round(compile_ms + link_ms, 3)

    build_pack_ms: float | None = None
    if compile_ms is not None and link_ms is not None and pack_ms is not None:
        build_pack_ms = round(
            (prepare_ms or 0.0) + (dict_encode_ms or 0.0) + compile_ms + link_ms + pack_ms,
            3,
        )

    return {
        "prepare_ms": prepare_ms,
        "dict_encode_ms": dict_encode_ms,
        "toolchain_probe_ms": probe_ms,
        "compile_ms": compile_ms,
        "link_ms": link_ms,
        "compile_link_ms": compile_link_ms,
        "pack_ms": pack_ms,
        "mock_ms": mock_ms,
        "build_pack_ms": build_pack_ms,
        "total_ms": total_ms,
    }


def _git_info(repo_root: Path) -> dict[str, Any]:
    commit = None
    dirty = None
    try:
        p = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if p.returncode == 0:
            commit = p.stdout.strip() or None
        s = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if s.returncode == 0:
            dirty = bool(s.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return {"git_commit": commit, "git_dirty": dirty}


def _host_gcc_info() -> dict[str, Any]:
    for cand in ("gcc", "cc", "clang"):
        found = shutil.which(cand)
        if found:
            ver = None
            try:
                p = subprocess.run(
                    [found, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
                if p.returncode == 0 and (p.stdout or p.stderr).strip():
                    ver = (p.stdout or p.stderr).strip().splitlines()[0]
            except (OSError, subprocess.SubprocessError):
                pass
            return {"host_cc_name": cand, "host_cc_path": found, "host_cc_version": ver}
    return {"host_cc_name": None, "host_cc_path": None, "host_cc_version": None}


def collect_environment_info(target_name: str, *, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    profile = get_target(target_name)
    tc_probe = probe_toolchain(profile, query_version=True)
    git = _git_info(repo_root)
    host_cc = _host_gcc_info()
    return {
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": git["git_commit"],
        "git_dirty": git["git_dirty"],
        "os_system": platform.system(),
        "os_release": platform.release(),
        "os_platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count_logical": os.cpu_count(),
        "python_version": sys.version.splitlines()[0],
        "target": profile.name,
        "target_chip": profile.chip,
        "target_arch": profile.arch_name,
        "target_arch_id": profile.arch_id,
        "cross_gcc_found": tc_probe["found"],
        "cross_gcc_runnable": tc_probe["runnable"],
        "cross_gcc_path": tc_probe["compiler_path"],
        "cross_gcc_version": tc_probe["version"],
        "cross_gcc_probe_error": tc_probe["probe_error"],
        **host_cc,
        "offline_only": True,
        "serial_port_opened": False,
    }


def _build_save_to_effective_gap() -> dict[str, Any]:
    return {
        "target_goal": "save-to-effective < 2000 ms",
        "status": "UNVERIFIED_OFFLINE_ONLY",
        "simulated_device_latency_used": False,
        "measured_in_p1": [
            "PC prepare & dict metadata encode",
            "PC cross-toolchain probe (riscv32-esp-elf-gcc --version)",
            "PC native mock_host build & run (optional; includes MinGW ASan probe fallback)",
            "PC RV32 PIC cross-compile (riscv32-esp-elf-gcc -c)",
            "PC RV32 shared link (riscv32-esp-elf-gcc -shared)",
            "PC .mdl binary pack & CRC32 (mdl/tools/packer.py)",
        ],
        "missing_for_end_to_end_2s": [
            "Editor/file-watcher save debounce latency (if using watch.py)",
            "PC-to-ESP32-S31 USB/UART serial framing & payload transmission latency",
            "Device MDLC receive, CRC32 check, IRAM/DRAM alloc, R_RISCV_RELATIVE relocation, esp_cache_msync + fence.i",
            "Optional Flash persist write (mdl_store MDB1 bank write/erase when --persist is enabled)",
            "Device module_init() execution, RESP_OK ACK return, and host readback confirmation (inspect/slots)",
        ],
        "note": (
            "PC offline measurements alone cannot claim save-to-effective < 2s. "
            "USB/serial transfer and real ESP32-S31 load/ack latency must be measured on hardware (HIL)."
        ),
    }


def _build_comparison_methodology() -> dict[str, Any]:
    """Comparable measurement definitions for future HIL runs (zero fabricated numbers)."""
    return {
        "fabricated_numbers_present": False,
        "mdl_reference_workload": {
            "module": "mdl/tests/modules/k01_bench/module.c",
            "kernel": "bench_run(seed, 4096) integer control/DSP loop",
            "verification_seeds": [0, 1, 17, 8191],
            "expected_digests": [59650, 18762, 47994, 21952],
            "warmup_batches": 10,
            "timed_batches": 100,
        },
        "luatos_same_workload_throughput": {
            "status": "NOT_MEASURED_YET",
            "measured_value": None,
            "comparable_protocol": (
                "Run the exact k01_bench integer loop (n=4096, 4 verification seeds with identical "
                "expected digests [59650, 18762, 47994, 21952], 10 warmup + 100 timed batches) "
                "on identical SoC clock/board (or explicitly record chip/clock parity if LuatOS runs "
                "on an alternate ESP32 target). Report per-batch latency min/p50/p95/max (us), "
                "throughput (batches/s), heap delta, and script push-to-run latency."
            ),
        },
        "micropython_import_latency": {
            "status": "NOT_MEASURED_YET",
            "measured_value": None,
            "comparable_protocol": (
                "Implement the identical k01_bench workload as both source .py and precompiled .mpy "
                "(mpy-cross). Separately measure: (1) PC mpy-cross compile time (for .mpy), "
                "(2) serial transfer to device VFS/RAM, (3) cold `import` latency via time.ticks_us() "
                "(parse/load/module-level init), (4) warm reload latency (sys.modules eviction + "
                "gc.collect() + re-import), and (5) steady-state 100-batch throughput + gc.mem_alloc() delta."
            ),
        },
        "static_c_baseline": {
            "status": "NOT_MEASURED_YET",
            "measured_value": None,
            "comparable_protocol": (
                "Compile the identical k01_bench C kernel directly into an ESP-IDF app using the same "
                "riscv32-esp-elf-gcc version and -O2 optimization on ESP32-S31. Compare two axes: "
                "(1) Edit-to-effective iteration time: touch single .c file -> incremental `idf.py build` "
                "+ `esptool write-flash` + chip reset-to-ready vs MDL PC compile/link/pack + live hot-load "
                "without reset; (2) Compute overhead ratio: static C bench_run cycles (1.00x baseline) "
                "vs MDL RV32 PIC dynamic module cycles."
            ),
        },
    }


def _collect_artifact_info(work_dir: Path, check_data: dict[str, Any]) -> dict[str, Any]:
    manifest = check_data.get("manifest") or {}
    mdl_path_str = check_data.get("mdl_path")
    mdl_path = Path(mdl_path_str) if mdl_path_str else (work_dir / "module.mdl")
    obj_path = work_dir / "module.o"
    so_path = work_dir / "module.so"

    art: dict[str, Any] = {
        "mdl_size_bytes": mdl_path.stat().st_size if mdl_path.is_file() else check_data.get("_image_bytes_len"),
        "mdl_sha256": _sha256_file(mdl_path) if mdl_path.is_file() else None,
        "mdl_crc32": manifest.get("crc32"),
        "obj_size_bytes": obj_path.stat().st_size if obj_path.is_file() else None,
        "obj_sha256": _sha256_file(obj_path) if obj_path.is_file() else None,
        "so_size_bytes": so_path.stat().st_size if so_path.is_file() else None,
        "so_sha256": _sha256_file(so_path) if so_path.is_file() else None,
        "text_size_bytes": manifest.get("text_size"),
        "data_size_bytes": manifest.get("data_size"),
        "bss_size_bytes": manifest.get("bss_size"),
        "got_count": manifest.get("got_count"),
        "reloc_count": manifest.get("reloc_count"),
        "abi_ver": manifest.get("abi_ver"),
        "arch": manifest.get("arch"),
        "dict_meta_size_bytes": check_data.get("dict_meta_size_bytes"),
    }
    return art


def _summarize_stage_metrics(samples: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key in METRIC_KEYS:
        vals = [
            float(s["timing_ms"][key])
            for s in samples
            if s.get("ok") and s.get("timing_ms", {}).get(key) is not None
        ]
        out[key] = summarize_series(vals)
    return out


def _resolve_module_path(raw: str, repo_root: Path) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p
    cand = repo_root / p
    if cand.exists():
        return cand
    return p.resolve()


def _module_label(raw: str, resolved: Path) -> str:
    if resolved.name == "module.c" and resolved.parent.name:
        return resolved.parent.name
    if resolved.is_dir():
        return resolved.name
    return resolved.stem or raw


def run_offline_benchmark(
    modules: Sequence[str] | None = None,
    *,
    target: str = "esp32s31",
    warm_runs: int = 10,
    run_mock: bool = True,
    dict_path: str | Path = DEFAULT_DICT_PATH,
    repo_root: Path = REPO_ROOT,
    check_fn: Callable[..., dict[str, Any]] | None = None,
    env_info: dict[str, Any] | None = None,
    cli_command: str | None = None,
) -> dict[str, Any]:
    """Run offline PC benchmark across one or more modules.

    Separates cold (iteration 0) vs warm (iterations 1..warm_runs) runs, using
    fresh isolated build directories per iteration so compiler/linker/packer run
    from scratch every time. Never opens any serial device.
    """
    if warm_runs < 0:
        raise ValueError(f"warm_runs must be >= 0, got {warm_runs}")

    mod_list = list(modules) if modules is not None else list(DEFAULT_ESP32S31_MODULES)
    if not mod_list:
        raise ValueError("At least one module source must be provided.")

    # Validate target upfront
    profile = get_target(target)
    codec = DictCodec.load(dict_path)
    harness = MdlHarness(transport=None, dict_codec=codec)
    runner = check_fn or harness.check
    environment = env_info if env_info is not None else collect_environment_info(profile.name, repo_root=repo_root)

    all_samples: list[dict[str, Any]] = []
    all_failures: list[dict[str, Any]] = []
    module_reports: list[dict[str, Any]] = []

    for raw_mod in mod_list:
        resolved = _resolve_module_path(raw_mod, repo_root)
        label = _module_label(raw_mod, resolved)
        try:
            rel_source = str(resolved.relative_to(repo_root)).replace("\\", "/")
        except ValueError:
            rel_source = str(resolved).replace("\\", "/")

        src_file_for_hash = resolved / "module.c" if resolved.is_dir() else resolved
        src_exists = src_file_for_hash.is_file()
        src_sha256 = _sha256_file(src_file_for_hash) if src_exists else None
        src_size = src_file_for_hash.stat().st_size if src_exists else None

        mod_samples: list[dict[str, Any]] = []
        mod_failures: list[dict[str, Any]] = []
        mdl_hashes: list[str] = []
        canonical_artifact: dict[str, Any] | None = None

        total_iters = 1 + warm_runs
        for idx in range(total_iters):
            run_kind = "cold" if idx == 0 else "warm"
            with tempfile.TemporaryDirectory(prefix=f"mdl_p1_{label}_{run_kind}_{idx}_") as tmp_dir:
                work_dir = Path(tmp_dir)
                try:
                    res = runner(
                        str(resolved),
                        target=profile.name,
                        run_mock=run_mock,
                        synthetic=False,
                        against_device=False,
                        keep_dir=work_dir,
                    )
                except Exception as exc:  # pragma: no cover - defensive guard
                    res = {
                        "ok": False,
                        "action": "check",
                        "timing_ms": {},
                        "error": {
                            "code": "unexpected_exception",
                            "exit_code": EXIT_BUILD_ERROR,
                            "message": f"{type(exc).__name__}: {exc}",
                        },
                    }

                ok = bool(res.get("ok"))
                timing = _extract_timing(res.get("timing_ms") or {}, run_mock=run_mock)
                err = res.get("error") or {}
                error_code = None if ok else str(err.get("code") or "unknown_error")
                error_message = None if ok else str(err.get("message") or "Unknown error")
                failed_stage = None if ok else _infer_failed_stage(error_code)

                artifact: dict[str, Any] | None = None
                if ok:
                    data = res.get("data") or {}
                    artifact = _collect_artifact_info(work_dir, data)
                    if artifact.get("mdl_sha256"):
                        mdl_hashes.append(str(artifact["mdl_sha256"]))
                    if canonical_artifact is None:
                        canonical_artifact = artifact

                sample = {
                    "module": label,
                    "source": rel_source,
                    "run_kind": run_kind,
                    "iteration": idx,
                    "ok": ok,
                    "error_code": error_code,
                    "failed_stage": failed_stage,
                    "error_message": error_message,
                    "timing_ms": timing,
                    "artifact": artifact,
                }
                mod_samples.append(sample)
                all_samples.append(sample)
                if not ok:
                    failure_entry = {
                        "module": label,
                        "source": rel_source,
                        "run_kind": run_kind,
                        "iteration": idx,
                        "error_code": error_code,
                        "failed_stage": failed_stage,
                        "error_message": error_message,
                        "timing_ms": timing,
                    }
                    mod_failures.append(failure_entry)
                    all_failures.append(failure_entry)

        cold_sample = mod_samples[0]
        warm_samples = mod_samples[1:]
        succeeded = sum(1 for s in mod_samples if s["ok"])
        failed = len(mod_samples) - succeeded
        unique_mdl_hashes = sorted(set(mdl_hashes))

        artifact_summary: dict[str, Any] | None = None
        if canonical_artifact is not None:
            artifact_summary = {
                **canonical_artifact,
                "mdl_sha256_deterministic": (len(unique_mdl_hashes) == 1) if unique_mdl_hashes else None,
                "unique_mdl_sha256_count": len(unique_mdl_hashes),
            }

        module_reports.append(
            {
                "module": label,
                "source": rel_source,
                "source_size_bytes": src_size,
                "source_sha256": src_sha256,
                "run_mock": run_mock,
                "cold_runs": 1,
                "warm_runs_requested": warm_runs,
                "total_samples": len(mod_samples),
                "succeeded": succeeded,
                "failed": failed,
                "ok": failed == 0 and succeeded > 0,
                "cold_sample": {
                    "ok": cold_sample["ok"],
                    "error_code": cold_sample["error_code"],
                    "failed_stage": cold_sample["failed_stage"],
                    "timing_ms": cold_sample["timing_ms"],
                },
                "warm_stats": _summarize_stage_metrics(warm_samples),
                "all_succeeded_stats": _summarize_stage_metrics(mod_samples),
                "artifact": artifact_summary,
                "failures": mod_failures,
            }
        )

    cold_samples_all = [s for s in all_samples if s["run_kind"] == "cold"]
    warm_samples_all = [s for s in all_samples if s["run_kind"] == "warm"]
    samples_succeeded = sum(1 for s in all_samples if s["ok"])
    samples_failed = len(all_samples) - samples_succeeded
    modules_passed = sum(1 for m in module_reports if m["ok"])
    modules_failed = len(module_reports) - modules_passed
    all_ok = samples_failed == 0 and samples_succeeded > 0

    report: dict[str, Any] = {
        "schema_version": "mdl.p1.offline_bench.v1",
        "ok": all_ok,
        "action": "bench_offline",
        "exit_code": EXIT_OK if all_ok else EXIT_BUILD_ERROR,
        "command": cli_command,
        "environment": environment,
        "config": {
            "target": profile.name,
            "warm_runs": warm_runs,
            "run_mock": run_mock,
            "modules": [m["source"] for m in module_reports],
            "percentile_method": "linear_interpolation_inc (idx = pct/100 * (n - 1), via core._percentile)",
            "cold_definition": (
                "First invocation (iteration 0) per module in a fresh temporary work directory within "
                "this benchmark process (user-space; OS filesystem page cache is not privileged-purged)."
            ),
            "warm_definition": (
                "Subsequent N invocations (iterations 1..N) per module, each in a fresh isolated temporary "
                "directory so gcc/ld/packer rebuild from source every time without reusing .o/.so/.mdl."
            ),
        },
        "summary": {
            "modules_total": len(module_reports),
            "modules_passed": modules_passed,
            "modules_failed": modules_failed,
            "samples_total": len(all_samples),
            "samples_succeeded": samples_succeeded,
            "samples_failed": samples_failed,
            "aggregate_cold_stats": _summarize_stage_metrics(cold_samples_all),
            "aggregate_warm_stats": _summarize_stage_metrics(warm_samples_all),
        },
        "modules": module_reports,
        "failures": all_failures,
        "samples": all_samples,
        "save_to_effective_gap": _build_save_to_effective_gap(),
        "future_comparison_methodology": _build_comparison_methodology(),
    }
    return report


def format_human_report(report: dict[str, Any]) -> str:
    env = report.get("environment") or {}
    summary = report.get("summary") or {}
    status = "PASS" if report.get("ok") else "FAIL"
    lines = [
        f"[{status}] ESP32-S31 Offline PC Benchmark (target={env.get('target')}, "
        f"commit={env.get('git_commit')}, mock={report.get('config', {}).get('run_mock')})",
        f"  toolchain : {env.get('cross_gcc_version') or env.get('cross_gcc_path')}",
        f"  host_cc   : {env.get('host_cc_version') or env.get('host_cc_path')}",
        f"  samples   : {summary.get('samples_succeeded')}/{summary.get('samples_total')} succeeded, "
        f"{summary.get('samples_failed')} failed",
    ]
    for m in report.get("modules") or []:
        art = m.get("artifact") or {}
        cold_t = (m.get("cold_sample") or {}).get("timing_ms") or {}
        ws = m.get("warm_stats") or {}
        c_p50 = (ws.get("compile_ms") or {}).get("p50_ms")
        c_p95 = (ws.get("compile_ms") or {}).get("p95_ms")
        l_p50 = (ws.get("link_ms") or {}).get("p50_ms")
        p_p50 = (ws.get("pack_ms") or {}).get("p50_ms")
        mk_p50 = (ws.get("mock_ms") or {}).get("p50_ms")
        bp_p50 = (ws.get("build_pack_ms") or {}).get("p50_ms")
        bp_p95 = (ws.get("build_pack_ms") or {}).get("p95_ms")
        tot_p50 = (ws.get("total_ms") or {}).get("p50_ms")
        tot_p95 = (ws.get("total_ms") or {}).get("p95_ms")
        m_status = "OK" if m.get("ok") else "FAIL"
        lines.append(
            f"  [{m_status}] {m['module']} ({art.get('mdl_size_bytes')}B .mdl, "
            f"sha256={str(art.get('mdl_sha256') or '')[:12]}): "
            f"cold_compile={cold_t.get('compile_ms')}ms cold_total={cold_t.get('total_ms')}ms | "
            f"warm p50/p95: compile={c_p50}/{c_p95}ms link={l_p50}ms pack={p_p50}ms "
            f"mock={mk_p50}ms build+pack={bp_p50}/{bp_p95}ms total={tot_p50}/{tot_p95}ms"
        )
    if report.get("failures"):
        lines.append(f"  FAILURES ({len(report['failures'])}):")
        for f in report["failures"][:10]:
            lines.append(
                f"    - {f['module']} [{f['run_kind']}#{f['iteration']}] "
                f"{f['failed_stage']}/{f['error_code']}: {f['error_message']}"
            )
    gap = report.get("save_to_effective_gap") or {}
    lines.append(f"  NOTE: {gap.get('note')}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="mdl-bench-offline",
        description="ESP32-S31 offline PC performance benchmark (compile/link/pack/mock; never opens serial).",
    )
    ap.add_argument("--target", default="esp32s31", help="Target profile (default: esp32s31).")
    ap.add_argument(
        "--modules",
        nargs="+",
        default=None,
        help="Module .c file(s) or directories to benchmark (default: 5 compilable ESP32-S31 modules).",
    )
    ap.add_argument(
        "--warm-runs",
        type=int,
        default=10,
        help="Number of warm iterations per module after the cold run (default: 10).",
    )
    ap.add_argument(
        "--no-mock",
        action="store_true",
        help="Skip native mock_host build/run stage.",
    )
    ap.add_argument(
        "--dict",
        dest="dict_path",
        default=str(DEFAULT_DICT_PATH),
        help="Path to dictionary JSON (default: mdl/spec/dict_v1.json).",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="Optional output path to write the full JSON report.",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON report to stdout.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = ap.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_ARG_ERROR
        return code

    cli_cmd = "python -m mdl.tools.harness.offline_bench " + " ".join(raw_argv)
    try:
        report = run_offline_benchmark(
            modules=args.modules,
            target=args.target,
            warm_runs=args.warm_runs,
            run_mock=not bool(args.no_mock),
            dict_path=args.dict_path,
            cli_command=cli_cmd.strip(),
        )
    except (ValueError, KeyError, DictError, OSError) as exc:
        err_obj = {
            "schema_version": "mdl.p1.offline_bench.v1",
            "ok": False,
            "action": "bench_offline",
            "exit_code": EXIT_ARG_ERROR,
            "error": {
                "code": "invalid_arguments",
                "message": str(exc),
            },
        }
        if args.json:
            sys.stdout.write(json.dumps(err_obj, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stderr.write(f"[ERROR] {exc}\n")
        return EXIT_ARG_ERROR

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_human_report(report) + "\n")

    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
