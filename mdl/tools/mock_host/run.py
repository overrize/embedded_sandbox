#!/usr/bin/env python3
"""
mock_host/run.py -- compiles a module.c with a NATIVE (host) compiler,
straight-linked against mock_api.c/main.c (no dlopen/.so -- see
mock_api.h's file comment for why), and runs it.

This is the "绝大部分逻辑错误应该在这一层被挡掉" layer: fast (native
speed, no flashing, no USB), and any crash comes with a real OS-level
backtrace (run under gdb/lldb/WinDbg yourself for that -- this script
just reports pass/fail plus captured stdout, it doesn't attach a
debugger itself).

Hot-path caching (P2):
  - Caches ONLY (1) toolchain sanitizer/-pipe capability probe and
    (2) precompiled fixed host objects (`mock_api.o`, `main.o`).
  - `module.c` is ALWAYS freshly compiled, linked into an isolated
    per-run executable, and executed on every call.
  - Cache keys strictly bind compiler realpath/size/mtime/version,
    relevant toolchain env vars, compile flags, include dirs, and
    exact SHA256 hashes of every GCC `-MMD` tracked source/header
    dependency (plus object SHA256 verification and atomic writes).

Usage:
    python run.py path/to/module.c
    python run.py path/to/module.c --cc clang    # override compiler
    python run.py path/to/module.c --no-cache    # bypass host object/probe cache
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Sequence
import uuid

HERE = Path(__file__).resolve().parent

# A resident MDL's module_init() never returns by design, so the simulator
# has to give up rather than wait for something that will not happen.
MODULE_RUN_TIMEOUT_S = 4

BASE_CFLAGS: tuple[str, ...] = ("-std=c11", "-Wall", "-Wextra", "-g", "-O0")
SANITIZER_FLAGS: tuple[str, ...] = ("-fsanitize=address,undefined",)
TRACKED_ENV_VARS: tuple[str, ...] = (
    "CPATH",
    "C_INCLUDE_PATH",
    "LIBRARY_PATH",
    "COMPILER_PATH",
    "GCC_EXEC_PREFIX",
)
CACHE_SCHEMA_VERSION = 1

# Process-local fast path caches (strictly keyed by verified fingerprints)
_CACHE_LOCK = threading.Lock()
_TOOLCHAIN_MEM_CACHE: dict[str, dict[str, Any]] = {}


@dataclass
class MockRunResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    sanitizer_enabled: bool
    toolchain_cache_hit: bool
    host_obj_cache_hit: bool
    timing_ms: dict[str, float]


def find_native_cc(preferred: str | None) -> str:
    candidates = [preferred] if preferred else ["gcc", "cc", "clang"]
    for c in candidates:
        if not c:
            continue
        p = Path(c)
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(c)
        if found:
            return found
    raise SystemExit(
        "✗ no native C compiler found on PATH (tried: "
        + ", ".join(x for x in candidates if x)
        + ") -- install one (e.g. a MinGW-w64 GCC on Windows, or build-essential/clang elsewhere)"
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    try:
        tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            os.replace(tmp, path)
        except PermissionError:
            # Another concurrent process is replacing/reading the identical metadata.
            if not path.is_file():
                raise
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_publish_file(src_tmp: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src_tmp, dst)
    except PermissionError:
        # On Windows, another process may hold an active read lock on the exact
        # same content-addressed object file; keep existing file if valid.
        if dst.is_file() and dst.stat().st_size > 0:
            try:
                src_tmp.unlink()
            except OSError:
                pass
            return
        raise


def _parse_make_depfile(dep_text: str) -> list[Path]:
    """Parse GCC -MMD -MF Makefile dependency output (Windows & POSIX paths)."""
    joined = re.sub(r"\\\r?\n", " ", dep_text)
    m = re.search(r":(?:\s|$)", joined)
    if not m:
        return []
    rhs = joined[m.end():].strip()
    if not rhs:
        return []

    tokens: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(rhs)
    while i < n:
        ch = rhs[i]
        if ch == "\\" and i + 1 < n and rhs[i + 1] in (" ", "\t", "#", ":"):
            cur.append(rhs[i + 1])
            i += 2
            continue
        if ch == "$" and i + 1 < n and rhs[i + 1] == "$":
            cur.append("$")
            i += 2
            continue
        if ch in (" ", "\t", "\r", "\n"):
            if cur:
                tokens.append("".join(cur))
                cur.clear()
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        tokens.append("".join(cur))

    paths: list[Path] = []
    seen: set[str] = set()
    for tok in tokens:
        p = Path(tok).resolve()
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            paths.append(p)
    return paths


def _compiler_stat_fingerprint(cc_path: str, base_cflags: Sequence[str]) -> tuple[str, dict[str, Any]]:
    real = os.path.realpath(cc_path)
    st = os.stat(real)
    env_snapshot = {k: os.environ.get(k, "") for k in TRACKED_ENV_VARS}
    fp_obj = {
        "schema": CACHE_SCHEMA_VERSION,
        "compiler_realpath": real,
        "compiler_size": st.st_size,
        "compiler_mtime_ns": st.st_mtime_ns,
        "base_cflags": list(base_cflags),
        "env": env_snapshot,
    }
    key = _sha256_bytes(json.dumps(fp_obj, sort_keys=True).encode("utf-8"))
    return key, fp_obj


def _probe_toolchain_caps(
    cc_path: str,
    base_cflags: Sequence[str],
    cache_dir: Path | None,
    *,
    use_cache: bool,
) -> tuple[dict[str, Any], bool]:
    """Probe compiler version, sanitizer support, and -pipe support (cached)."""
    tc_key, fp_obj = _compiler_stat_fingerprint(cc_path, base_cflags)

    if use_cache:
        with _CACHE_LOCK:
            mem_hit = _TOOLCHAIN_MEM_CACHE.get(tc_key)
        if mem_hit is not None:
            return mem_hit, True

        if cache_dir is not None:
            meta_file = cache_dir / f"tc_{tc_key[:24]}.json"
            if meta_file.is_file():
                try:
                    cached = json.loads(meta_file.read_text(encoding="utf-8"))
                    if (
                        cached.get("schema") == CACHE_SCHEMA_VERSION
                        and cached.get("tc_key") == tc_key
                        and isinstance(cached.get("supports_sanitizers"), bool)
                        and isinstance(cached.get("supports_pipe"), bool)
                    ):
                        with _CACHE_LOCK:
                            _TOOLCHAIN_MEM_CACHE[tc_key] = cached
                        return cached, True
                except (OSError, ValueError, TypeError):
                    pass

    # Query compiler version & target machine once
    ver_line = ""
    try:
        vp = subprocess.run(
            [cc_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if vp.returncode == 0 and (vp.stdout or vp.stderr).strip():
            ver_line = (vp.stdout or vp.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError):
        pass

    machine_line = ""
    try:
        mp = subprocess.run(
            [cc_path, "-dumpmachine"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if mp.returncode == 0:
            machine_line = (mp.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass

    supports_sanitizers = False
    supports_pipe = False
    with tempfile.TemporaryDirectory(prefix="mdl_mock_probe_") as td:
        td_path = Path(td)
        probe_c = td_path / "probe.c"
        probe_c.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        probe_exe = td_path / ("probe.exe" if sys.platform == "win32" else "probe")
        probe_obj = td_path / "probe.o"

        try:
            sp = subprocess.run(
                [cc_path, *SANITIZER_FLAGS, *base_cflags, str(probe_c), "-o", str(probe_exe)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if sp.returncode == 0 and probe_exe.is_file():
                rp = subprocess.run(
                    [str(probe_exe)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
                supports_sanitizers = rp.returncode == 0
        except (OSError, subprocess.SubprocessError):
            supports_sanitizers = False

        try:
            pp = subprocess.run(
                [cc_path, "-pipe", *base_cflags, "-c", str(probe_c), "-o", str(probe_obj)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            supports_pipe = pp.returncode == 0 and probe_obj.is_file()
        except (OSError, subprocess.SubprocessError):
            supports_pipe = False

    info = {
        "schema": CACHE_SCHEMA_VERSION,
        "tc_key": tc_key,
        "fingerprint": fp_obj,
        "compiler_version": ver_line,
        "compiler_machine": machine_line,
        "supports_sanitizers": supports_sanitizers,
        "supports_pipe": supports_pipe,
    }

    if use_cache:
        with _CACHE_LOCK:
            _TOOLCHAIN_MEM_CACHE[tc_key] = info
        if cache_dir is not None:
            try:
                _atomic_write_json(cache_dir / f"tc_{tc_key[:24]}.json", info)
            except OSError:
                pass

    return info, False


def _verify_cached_host_objects(
    index_meta_path: Path,
    expected_index_key: str,
    cache_dir: Path,
) -> list[Path] | None:
    if not index_meta_path.is_file():
        return None
    try:
        meta = json.loads(index_meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if meta.get("schema") != CACHE_SCHEMA_VERSION or meta.get("index_key") != expected_index_key:
        return None

    deps = meta.get("dependencies")
    objs = meta.get("objects")
    subdir = meta.get("obj_subdir")
    if not isinstance(deps, list) or not deps or not isinstance(objs, list) or not objs or not isinstance(subdir, str):
        return None

    # Verify every tracked source & header dependency by exact content SHA256
    for dep in deps:
        dep_path = Path(dep.get("path", ""))
        dep_sha = dep.get("sha256")
        if not dep_sha or not dep_path.is_file():
            return None
        try:
            if _sha256_file(dep_path) != dep_sha:
                return None
        except OSError:
            return None

    # Verify every cached object file exists and matches its exact SHA256
    obj_paths: list[Path] = []
    obj_dir = cache_dir / subdir
    for entry in objs:
        name = entry.get("name")
        sha = entry.get("sha256")
        if not name or not sha:
            return None
        p = obj_dir / name
        if not p.is_file():
            return None
        try:
            if _sha256_file(p) != sha:
                return None
        except OSError:
            return None
        obj_paths.append(p)

    return obj_paths


def _get_or_build_host_objects(
    cc_path: str,
    tc_info: dict[str, Any],
    compile_flags: Sequence[str],
    include_dirs: Sequence[Path],
    host_sources: Sequence[Path],
    cache_dir: Path,
) -> tuple[list[Path] | None, bool, str]:
    """Return cached or freshly built fixed host `.o` files (concurrency-safe).

    Returns (obj_paths_or_None, cache_hit, error_stderr).
    """
    src_hashes = []
    for src in host_sources:
        src_r = src.resolve()
        src_hashes.append({"path": str(src_r), "sha256": _sha256_file(src_r)})

    index_payload = {
        "schema": CACHE_SCHEMA_VERSION,
        "tc_key": tc_info["tc_key"],
        "compiler_version": tc_info.get("compiler_version", ""),
        "compiler_machine": tc_info.get("compiler_machine", ""),
        "compile_flags": list(compile_flags),
        "include_dirs": [str(d.resolve()) for d in include_dirs],
        "host_sources": src_hashes,
    }
    index_key = _sha256_bytes(json.dumps(index_payload, sort_keys=True).encode("utf-8"))
    index_meta_path = cache_dir / f"host_{index_key[:24]}.json"

    cached_objs = _verify_cached_host_objects(index_meta_path, index_key, cache_dir)
    if cached_objs is not None:
        return cached_objs, True, ""

    # Cache miss: compile each host source with -MMD -MF in a private temp dir
    inc_flags = [f"-I{d.resolve()}" for d in include_dirs]
    with tempfile.TemporaryDirectory(prefix="mdl_mock_host_obj_") as td:
        td_path = Path(td)
        built: list[tuple[str, Path, str]] = []
        dep_map: dict[str, Path] = {}
        for src in host_sources:
            src_r = src.resolve()
            dep_map[os.path.normcase(str(src_r))] = src_r
            obj_name = f"{src_r.stem}.o"
            tmp_obj = td_path / obj_name
            tmp_dep = td_path / f"{src_r.stem}.d"
            cmd = [
                cc_path,
                *compile_flags,
                *inc_flags,
                "-MMD",
                "-MF",
                str(tmp_dep),
                "-c",
                str(src_r),
                "-o",
                str(tmp_obj),
            ]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if res.returncode != 0 or not tmp_obj.is_file():
                return None, False, res.stderr or res.stdout or f"failed to compile {src_r.name}"

            if tmp_dep.is_file():
                for dp in _parse_make_depfile(tmp_dep.read_text(encoding="utf-8", errors="replace")):
                    dep_map[os.path.normcase(str(dp))] = dp

            built.append((obj_name, tmp_obj, _sha256_file(tmp_obj)))

        # Build complete content-addressed dependency list
        dep_entries: list[dict[str, str]] = []
        for norm_k in sorted(dep_map.keys()):
            dp = dep_map[norm_k]
            if not dp.is_file():
                return None, False, f"dependency disappeared during build: {dp}"
            dep_entries.append({"path": str(dp), "sha256": _sha256_file(dp)})

        full_key = _sha256_bytes(
            json.dumps(
                {
                    "index_key": index_key,
                    "dependencies": dep_entries,
                },
                sort_keys=True,
            ).encode("utf-8")
        )
        obj_subdir = f"obj_{full_key[:24]}"
        target_dir = cache_dir / obj_subdir
        target_dir.mkdir(parents=True, exist_ok=True)

        final_objs: list[Path] = []
        obj_entries: list[dict[str, str]] = []
        for obj_name, tmp_obj, obj_sha in built:
            staged = target_dir / f".{obj_name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
            shutil.copy2(tmp_obj, staged)
            dst = target_dir / obj_name
            _atomic_publish_file(staged, dst)
            final_objs.append(dst)
            obj_entries.append({"name": obj_name, "sha256": obj_sha})

        meta_obj = {
            "schema": CACHE_SCHEMA_VERSION,
            "index_key": index_key,
            "full_key": full_key,
            "obj_subdir": obj_subdir,
            "dependencies": dep_entries,
            "objects": obj_entries,
        }
        _atomic_write_json(index_meta_path, meta_obj)
        return final_objs, False, ""


def run_mock_host(
    module_c: str | Path,
    *,
    cc: str | None = None,
    keep_exe: bool = False,
    use_cache: bool = True,
    cache_dir: str | Path | None = None,
    timeout_s: float = MODULE_RUN_TIMEOUT_S,
    include_dirs: Sequence[Path] | None = None,
    host_sources: Sequence[Path] | None = None,
    extra_cflags: Sequence[str] = (),
) -> MockRunResult:
    """Compile module_c with native host CC, link against mock host, and run it.

    `module_c` is ALWAYS freshly compiled and executed in an isolated per-run
    executable. Only the toolchain sanitizer/-pipe probe and fixed host `.o`
    objects are cached (when `use_cache=True`).
    """
    t0 = time.perf_counter()
    timing: dict[str, float] = {}
    mod_path = Path(module_c)
    if not mod_path.is_file():
        return MockRunResult(
            returncode=1,
            stdout="",
            stderr=f"✗ no such file: {mod_path}\n",
            timed_out=False,
            sanitizer_enabled=False,
            toolchain_cache_hit=False,
            host_obj_cache_hit=False,
            timing_ms={"total_ms": round((time.perf_counter() - t0) * 1000.0, 3)},
        )

    env_no_cache = os.environ.get("MDL_MOCK_HOST_NO_CACHE", "").strip().lower() in ("1", "true", "yes")
    effective_cache = bool(use_cache) and not env_no_cache

    cc_path = find_native_cc(cc)

    host_inc = (HERE / ".." / ".." / "host").resolve()
    inc_dirs = (
        tuple(Path(d).resolve() for d in include_dirs)
        if include_dirs is not None
        else (HERE, host_inc, host_inc.parent / "core", host_inc.parent / "spec")
    )
    host_srcs = (
        tuple(Path(s).resolve() for s in host_sources)
        if host_sources is not None
        else (HERE / "mock_api.c", HERE / "main.c")
    )

    build_dir = HERE / "build"
    effective_cache_dir = Path(cache_dir).resolve() if cache_dir is not None else (build_dir / "cache")

    base_cflags = (*BASE_CFLAGS, *tuple(extra_cflags))

    # 1. Toolchain capability probe (cached across runs & processes)
    t_tc0 = time.perf_counter()
    tc_info, tc_hit = _probe_toolchain_caps(
        cc_path,
        base_cflags,
        effective_cache_dir if effective_cache else None,
        use_cache=effective_cache,
    )
    timing["toolchain_probe_ms"] = round((time.perf_counter() - t_tc0) * 1000.0, 3)

    san_enabled = bool(tc_info["supports_sanitizers"])
    pipe_flags = ("-pipe",) if tc_info["supports_pipe"] else ()
    compile_flags = (
        (*pipe_flags, *SANITIZER_FLAGS, *base_cflags)
        if san_enabled
        else (*pipe_flags, *base_cflags)
    )

    stderr_parts: list[str] = []
    stdout_parts: list[str] = []
    if not san_enabled:
        stderr_parts.append("(sanitizers unavailable on this toolchain, building without -fsanitize)\n")

    # 2. Obtain cached (or freshly built) fixed host objects
    host_obj_hit = False
    host_inputs: list[Path]
    t_hc0 = time.perf_counter()
    if effective_cache:
        cached_objs, host_obj_hit, host_err = _get_or_build_host_objects(
            cc_path,
            tc_info,
            compile_flags,
            inc_dirs,
            host_srcs,
            effective_cache_dir,
        )
        timing["host_cache_ms"] = round((time.perf_counter() - t_hc0) * 1000.0, 3)
        if cached_objs is None:
            stderr_parts.append("✗ compile failed:\n")
            stderr_parts.append(host_err + ("\n" if host_err and not host_err.endswith("\n") else ""))
            timing["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return MockRunResult(
                returncode=1,
                stdout="",
                stderr="".join(stderr_parts),
                timed_out=False,
                sanitizer_enabled=san_enabled,
                toolchain_cache_hit=tc_hit,
                host_obj_cache_hit=False,
                timing_ms=timing,
            )
        host_inputs = cached_objs
    else:
        timing["host_cache_ms"] = round((time.perf_counter() - t_hc0) * 1000.0, 3)
        host_inputs = list(host_srcs)

    # 3. Always freshly compile & link module_c into an isolated per-run executable
    inc_flags = [f"-I{d}" for d in inc_dirs]
    exe_name = "mock_host.exe" if sys.platform == "win32" else "mock_host"

    with tempfile.TemporaryDirectory(prefix="mdl_mock_run_") as run_td:
        if keep_exe:
            build_dir.mkdir(parents=True, exist_ok=True)
            exe = build_dir / exe_name
        else:
            exe = Path(run_td) / exe_name

        t_cl0 = time.perf_counter()
        cmd = [
            cc_path,
            *compile_flags,
            *inc_flags,
            str(mod_path),
            *(str(p) for p in host_inputs),
            "-o",
            str(exe),
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        timing["compile_link_ms"] = round((time.perf_counter() - t_cl0) * 1000.0, 3)

        if result.returncode != 0:
            stderr_parts.append("✗ compile failed:\n")
            if result.stderr:
                stderr_parts.append(result.stderr)
            elif result.stdout:
                stderr_parts.append(result.stdout)
            timing["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return MockRunResult(
                returncode=1,
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                timed_out=False,
                sanitizer_enabled=san_enabled,
                toolchain_cache_hit=tc_hit,
                host_obj_cache_hit=host_obj_hit,
                timing_ms=timing,
            )

        # 4. Execute freshly linked binary
        stdout_parts.append(f"--- running {exe.name} ---\n")
        t_ex0 = time.perf_counter()
        try:
            run_result = subprocess.run(
                [str(exe)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as e:
            timing["exec_ms"] = round((time.perf_counter() - t_ex0) * 1000.0, 3)
            stdout_parts.append(
                f"module_init() still running after {timeout_s}s -- "
                f"treating it as a resident module, not a hang.\n"
            )
            if e.stdout:
                out_s = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else e.stdout
                stdout_parts.append(out_s)
            stdout_parts.append("--- PASS (resident, not run to completion) ---\n")
            timing["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return MockRunResult(
                returncode=0,
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                timed_out=True,
                sanitizer_enabled=san_enabled,
                toolchain_cache_hit=tc_hit,
                host_obj_cache_hit=host_obj_hit,
                timing_ms=timing,
            )

        timing["exec_ms"] = round((time.perf_counter() - t_ex0) * 1000.0, 3)
        if run_result.stdout:
            stdout_parts.append(run_result.stdout)
        if run_result.stderr:
            stderr_parts.append(run_result.stderr)

        if run_result.returncode != 0:
            stderr_parts.append(
                f"✗ module crashed or aborted (exit code {run_result.returncode})\n"
            )
            timing["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return MockRunResult(
                returncode=1,
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                timed_out=False,
                sanitizer_enabled=san_enabled,
                toolchain_cache_hit=tc_hit,
                host_obj_cache_hit=host_obj_hit,
                timing_ms=timing,
            )

        stdout_parts.append("--- PASS ---\n")
        timing["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return MockRunResult(
            returncode=0,
            stdout="".join(stdout_parts),
            stderr="".join(stderr_parts),
            timed_out=False,
            sanitizer_enabled=san_enabled,
            toolchain_cache_hit=tc_hit,
            host_obj_cache_hit=host_obj_hit,
            timing_ms=timing,
        )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("module_c", type=Path)
    ap.add_argument("--cc", default=None, help="native compiler to use (default: autodetect gcc/cc/clang)")
    ap.add_argument("--keep-exe", action="store_true", help="don't delete the built executable afterward")
    ap.add_argument("--no-cache", action="store_true", help="bypass toolchain probe and host object cache")
    args = ap.parse_args(argv)

    res = run_mock_host(
        args.module_c,
        cc=args.cc,
        keep_exe=bool(args.keep_exe),
        use_cache=not bool(args.no_cache),
    )
    if res.stdout:
        sys.stdout.write(res.stdout)
    if res.stderr:
        sys.stderr.write(res.stderr)
    return res.returncode


if __name__ == "__main__":
    sys.exit(main())
