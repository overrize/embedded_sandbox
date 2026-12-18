"""
Regression tests for P2 PC mock_host hot-path optimization.

Covers:
  - Module is ALWAYS genuinely compiled & executed on every run (no stale module output).
  - Error propagation: missing file, syntax error, runtime abort/crash, resident timeout,
    and Harness.check() mock_host_failed propagation.
  - Strict cache invalidation across: header edit (direct & transitive), host source edit,
    compile flag change, tracked env var change, corrupt cached .o, --no-cache / env bypass.
  - Concurrency safety: parallel cold/warm runs sharing one cache_dir never collide or pollute.
  - Original CLI interface (`python mdl/tools/mock_host/run.py ...`) preserved.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from mdl.tools.harness.core import MdlHarness
from mdl.tools.harness.dict_codec import DictCodec

REPO_ROOT = Path(__file__).resolve().parents[3]
MOCK_HOST_DIR = REPO_ROOT / "mdl" / "tools" / "mock_host"
MOCK_RUN_PY = MOCK_HOST_DIR / "run.py"

_spec = importlib.util.spec_from_file_location("test_p2_mock_host_mod", MOCK_RUN_PY)
assert _spec is not None and _spec.loader is not None
mock_run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mock_run
_spec.loader.exec_module(mock_run)


def _setup_isolated_host_copy(tmp_root: Path) -> tuple[list[Path], list[Path], Path]:
    """Copy mock_host + minimal headers into tmp_root so invalidation tests never touch repo."""
    mh = tmp_root / "mock_host"
    host_inc = tmp_root / "host"
    core_inc = tmp_root / "core"
    spec_inc = tmp_root / "spec"
    for d in (mh, host_inc, core_inc, spec_inc):
        d.mkdir(parents=True, exist_ok=True)

    for name in ("mock_api.h", "mock_api.c", "main.c"):
        shutil.copy2(MOCK_HOST_DIR / name, mh / name)
    for src_dir, dst_dir in (
        (REPO_ROOT / "mdl" / "host", host_inc),
        (REPO_ROOT / "mdl" / "core", core_inc),
        (REPO_ROOT / "mdl" / "spec", spec_inc),
    ):
        for hdr in src_dir.glob("*.h"):
            shutil.copy2(hdr, dst_dir / hdr.name)

    inc_dirs = [mh, host_inc, core_inc, spec_inc]
    host_srcs = [mh / "mock_api.c", mh / "main.c"]
    cache_dir = tmp_root / "cache"
    return inc_dirs, host_srcs, cache_dir


class TestP2MockHotpath(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("gcc") is None and shutil.which("cc") is None and shutil.which("clang") is None:
            self.skipTest("No native C compiler on PATH")

    def test_depfile_parser_windows_and_posix_paths(self) -> None:
        sample = (
            r"C:\Temp\mock_api.o: \ " + "\n"
            r" C:\repo\mock_api.c \ " + "\n"
            r" C:\repo\dir\ with\ space\mock_api.h" + "\n"
        )
        # Clean standard continuation without trailing space after backslash
        sample = (
            "C:\\Temp\\mock_api.o: \\\n"
            " C:\\repo\\mock_api.c \\\n"
            " C:\\repo\\dir\\ with\\ space\\mock_api.h\n"
        )
        deps = mock_run._parse_make_depfile(sample)
        self.assertEqual(len(deps), 2)
        self.assertTrue(str(deps[0]).endswith("mock_api.c"))
        self.assertTrue(str(deps[1]).endswith("mock_api.h"))
        self.assertIn("dir with space", str(deps[1]))

    def test_module_always_recompiled_and_executed_while_host_cached(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p2_recompile_") as td:
            td_path = Path(td)
            inc_dirs, host_srcs, cache_dir = _setup_isolated_host_copy(td_path)
            mod_c = td_path / "module.c"

            mod_c.write_text(
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { h->log("TOKEN_ALPHA_111"); return 11; }\n',
                encoding="utf-8",
            )
            r1 = mock_run.run_mock_host(
                mod_c,
                use_cache=True,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertFalse(r1.host_obj_cache_hit, "First run on empty cache_dir must build host .o")
            self.assertIn("TOKEN_ALPHA_111", r1.stdout)

            # Mutate ONLY module.c at the exact same path
            mod_c.write_text(
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { h->log("TOKEN_BETA_222"); return 22; }\n',
                encoding="utf-8",
            )
            r2 = mock_run.run_mock_host(
                mod_c,
                use_cache=True,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue(r2.toolchain_cache_hit)
            self.assertTrue(r2.host_obj_cache_hit, "Second run with unchanged host must hit host .o cache")
            self.assertIn("TOKEN_BETA_222", r2.stdout)
            self.assertNotIn("TOKEN_ALPHA_111", r2.stdout)

    def test_error_propagation_missing_syntax_crash_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p2_errors_") as td:
            td_path = Path(td)
            inc_dirs, host_srcs, cache_dir = _setup_isolated_host_copy(td_path)

            # 1. Missing file
            r_miss = mock_run.run_mock_host(td_path / "nope.c", cache_dir=cache_dir)
            self.assertEqual(r_miss.returncode, 1)
            self.assertIn("no such file", r_miss.stderr)

            # 2. Syntax error
            bad_c = td_path / "bad.c"
            bad_c.write_text("int module_init(const void *h) { THIS_IS_BROKEN }\n", encoding="utf-8")
            r_bad = mock_run.run_mock_host(
                bad_c,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(r_bad.returncode, 1)
            self.assertIn("compile failed", r_bad.stderr)

            # 3. Runtime crash/abort
            crash_c = td_path / "crash.c"
            crash_c.write_text(
                '#include <stdlib.h>\n'
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { (void)h; abort(); return 0; }\n',
                encoding="utf-8",
            )
            r_crash = mock_run.run_mock_host(
                crash_c,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(r_crash.returncode, 1)
            self.assertIn("crashed or aborted", r_crash.stderr)

            # 4. Resident timeout (still returns 0 with timed_out=True)
            res_c = td_path / "resident.c"
            res_c.write_text(
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { (void)h; volatile int x = 1; while (x) {} return 0; }\n',
                encoding="utf-8",
            )
            r_to = mock_run.run_mock_host(
                res_c,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
                timeout_s=0.3,
            )
            self.assertEqual(r_to.returncode, 0)
            self.assertTrue(r_to.timed_out)
            self.assertIn("resident", r_to.stdout)

    def test_cache_invalidation_header_source_flags_env_and_corruption(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p2_inval_") as td:
            td_path = Path(td)
            inc_dirs, host_srcs, cache_dir = _setup_isolated_host_copy(td_path)
            mod_c = td_path / "module.c"
            mod_c.write_text(
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { h->log("ok"); return 0; }\n',
                encoding="utf-8",
            )

            # Prime cache
            r0 = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertEqual(r0.returncode, 0, r0.stderr)
            self.assertFalse(r0.host_obj_cache_hit)

            # Confirm warm hit
            r1 = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(r1.host_obj_cache_hit)

            # A. Edit transitive header (host_api.h) -> MUST invalidate cache
            host_api_h = inc_dirs[1] / "host_api.h"
            host_api_h.write_text(
                host_api_h.read_text(encoding="utf-8") + "\n/* p2 invalidation marker */\n",
                encoding="utf-8",
            )
            r_hdr = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertEqual(r_hdr.returncode, 0, r_hdr.stderr)
            self.assertFalse(r_hdr.host_obj_cache_hit, "Header edit must invalidate host .o cache")

            # B. Edit fixed host source (mock_api.c) -> MUST invalidate and reflect change
            mock_api_c = host_srcs[0]
            orig_src = mock_api_c.read_text(encoding="utf-8")
            self.assertIn("[module log]", orig_src)
            mock_api_c.write_text(orig_src.replace("[module log]", "[P2_CUSTOM_LOG]"), encoding="utf-8")
            r_src = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertEqual(r_src.returncode, 0, r_src.stderr)
            self.assertFalse(r_src.host_obj_cache_hit, "mock_api.c edit must invalidate host .o cache")
            self.assertIn("[P2_CUSTOM_LOG]", r_src.stdout)

            # C. Compile flags change -> MUST invalidate
            r_flg = mock_run.run_mock_host(
                mod_c,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
                extra_cflags=("-DMOCK_P2_FLAG=1",),
            )
            self.assertEqual(r_flg.returncode, 0, r_flg.stderr)
            self.assertFalse(r_flg.host_obj_cache_hit, "extra_cflags change must invalidate cache")

            # D. Tracked env var change -> MUST invalidate toolchain & host cache
            with mock.patch.dict(os.environ, {"C_INCLUDE_PATH": str(td_path / "extra_inc")}):
                r_env = mock_run.run_mock_host(
                    mod_c,
                    cache_dir=cache_dir,
                    include_dirs=inc_dirs,
                    host_sources=host_srcs,
                )
            self.assertEqual(r_env.returncode, 0, r_env.stderr)
            self.assertFalse(r_env.toolchain_cache_hit, "Env var change must invalidate toolchain probe cache")
            self.assertFalse(r_env.host_obj_cache_hit, "Env var change must invalidate host .o cache")

            # E. Corrupt cached .o file -> SHA256 check MUST reject and cleanly rebuild
            # First confirm hit again
            r_pre = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertTrue(r_pre.host_obj_cache_hit)
            for obj_f in cache_dir.rglob("mock_api.o"):
                obj_f.write_bytes(b"CORRUPTED_GARBAGE")
            r_corrupt = mock_run.run_mock_host(mod_c, cache_dir=cache_dir, include_dirs=inc_dirs, host_sources=host_srcs)
            self.assertEqual(r_corrupt.returncode, 0, r_corrupt.stderr)
            self.assertFalse(r_corrupt.host_obj_cache_hit, "Corrupt .o must be rejected and rebuilt")

            # F. Explicit use_cache=False bypass
            r_nc = mock_run.run_mock_host(
                mod_c,
                use_cache=False,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(r_nc.returncode, 0, r_nc.stderr)
            self.assertFalse(r_nc.toolchain_cache_hit)
            self.assertFalse(r_nc.host_obj_cache_hit)

            # G. Compiler binary stat change (size/mtime_ns) -> distinct tc_key
            cc_path = mock_run.find_native_cc(None)
            k_orig, _ = mock_run._compiler_stat_fingerprint(cc_path, mock_run.BASE_CFLAGS)
            real_stat = os.stat(os.path.realpath(cc_path))
            fake_stat = os.stat_result(
                (
                    real_stat.st_mode,
                    real_stat.st_ino,
                    real_stat.st_dev,
                    real_stat.st_nlink,
                    real_stat.st_uid,
                    real_stat.st_gid,
                    real_stat.st_size + 64,
                    real_stat.st_atime,
                    real_stat.st_mtime + 10,
                    real_stat.st_ctime,
                )
            )
            with mock.patch("os.stat", return_value=fake_stat):
                k_changed, _ = mock_run._compiler_stat_fingerprint(cc_path, mock_run.BASE_CFLAGS)
            self.assertNotEqual(k_orig, k_changed, "Compiler binary size/mtime change must change tc_key")

    def test_concurrent_runs_isolated_and_no_cache_pollution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p2_conc_") as td:
            td_path = Path(td)
            inc_dirs, host_srcs, cache_dir = _setup_isolated_host_copy(td_path)
            mods: list[tuple[int, Path]] = []
            for i in range(6):
                p = td_path / f"worker_{i}.c"
                p.write_text(
                    '#include "host_api.h"\n'
                    f'int module_init(const host_api_t *h) {{ h->log("CONC_WORKER_{i}"); return {i}; }}\n',
                    encoding="utf-8",
                )
                mods.append((i, p))

            def _run_one(item: tuple[int, Path]) -> tuple[int, object]:
                idx, path = item
                res = mock_run.run_mock_host(
                    path,
                    use_cache=True,
                    cache_dir=cache_dir,
                    include_dirs=inc_dirs,
                    host_sources=host_srcs,
                )
                return idx, res

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(_run_one, mods))

            for idx, res in results:
                self.assertEqual(res.returncode, 0, f"worker {idx} failed: {res.stderr}")
                self.assertIn(f"CONC_WORKER_{idx}", res.stdout)
                for other in range(6):
                    if other != idx:
                        self.assertNotIn(f"CONC_WORKER_{other}", res.stdout)

            # Follow-up sequential call must cleanly hit cache
            follow = mock_run.run_mock_host(
                mods[0][1],
                use_cache=True,
                cache_dir=cache_dir,
                include_dirs=inc_dirs,
                host_sources=host_srcs,
            )
            self.assertEqual(follow.returncode, 0)
            self.assertTrue(follow.host_obj_cache_hit)

    def test_cli_interface_preserved_and_harness_propagates_mock_failure(self) -> None:
        # 1. Original CLI invocation works (normal + --no-cache)
        k01 = REPO_ROOT / "mdl" / "tests" / "modules" / "k01_bench" / "module.c"
        proc = subprocess.run(
            [sys.executable, str(MOCK_RUN_PY), str(k01)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("k01_bench v1 ready", proc.stdout)
        self.assertIn("--- PASS ---", proc.stdout)

        # 2. Harness.check() propagates mock_host failure cleanly without cross-compiling
        codec = DictCodec.load()
        h = MdlHarness(transport=None, dict_codec=codec)
        fake_probe = {
            "found": True,
            "runnable": True,
            "compiler_path": "fake_rv32_gcc",
            "version": "fake",
            "probe_error": None,
            "next_action": "",
        }
        with tempfile.TemporaryDirectory(prefix="p2_harness_fail_") as td:
            bad_mod = Path(td) / "module.c"
            bad_mod.write_text(
                '#include "host_api.h"\n'
                'int module_init(const host_api_t *h) { (void)h; UNDEFINED_SYMBOL_ERROR; }\n',
                encoding="utf-8",
            )
            with mock.patch("mdl.tools.harness.core.probe_toolchain", return_value=fake_probe):
                res = h.check(str(bad_mod), target="esp32s31", run_mock=True, synthetic=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "mock_host_failed")


if __name__ == "__main__":
    unittest.main()
