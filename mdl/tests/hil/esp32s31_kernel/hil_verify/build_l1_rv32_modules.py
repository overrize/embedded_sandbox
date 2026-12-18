#!/usr/bin/env python3
"""K5.9-H Reproducible Offline Builder & Header Verifier for HIL L1 RV32 Modules.

Strictly offline (zero serial/COM7 access, never modifies firmware or mdl_store):
  Compiles and packs all 6 RV32 `.mdl` modules required by `run_hil_l1.py` via
  `MdlHarness.check(..., target="esp32s31", run_mock=False)` into `--out-dir`
  using the exact `<file_stem>.mdl` names expected by `find_built_mdl()`, while
  verifying each packed `.mdl` header (magic, ABI=10, arch=2/RV32, payload CRC32,
  embedded `MDL_MODULE_NAME`, and `MDL_MODULE_COMMAND`).

Usage:
  python mdl/tests/hil/esp32s31_kernel/hil_verify/build_l1_rv32_modules.py \
      --out-dir mdl/build_rv32
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mdl.tools.harness.core import MdlHarness  # noqa: E402

MDL_MAGIC = 0x304C444D  # "MDL0"
EXPECTED_ABI_VER = 10
EXPECTED_ARCH_RV32 = 2
MDL_HEADER_SIZE = 96


@dataclass(frozen=True)
class L1ModuleSpec:
    file_stem: str
    source_rel: str
    expected_module_name: str
    expected_cmd_name: str


L1_MODULE_SPECS: tuple[L1ModuleSpec, ...] = (
    L1ModuleSpec("k01_bench", "mdl/tests/modules/k01_bench/module.c", "k01_bench", "k01"),
    L1ModuleSpec("ws2812_drv", "mdl/tests/modules/ws2812_drv/module.c", "ws2812_drv", "ws_rgb"),
    L1ModuleSpec("gt1151_touch", "mdl/tests/modules/gt1151_touch/module.c", "gt1151_touch", "gt_stat"),
    L1ModuleSpec("app_touch_led_demo", "mdl/tests/modules/app_touch_led_demo/module.c", "app_touch_led", "touch_led"),
    L1ModuleSpec("ws2812_rgb_order_drv", "mdl/tests/modules/ws2812_rgb_order_drv/module.c", "ws2812_drv", "ws_rgb"),
    L1ModuleSpec("ws2812_fail_v3", "mdl/tests/modules/ws2812_fail_v3/module.c", "ws2812_drv", "ws_rgb"),
)


def inspect_mdl_binary(mdl_path: Path) -> dict[str, Any]:
    raw = mdl_path.read_bytes()
    if len(raw) < MDL_HEADER_SIZE:
        raise ValueError(f"{mdl_path} truncated ({len(raw)}B < {MDL_HEADER_SIZE}B)")
    magic, abi_ver, arch, hdr_crc32 = struct.unpack_from("<IHHI", raw, 0)
    payload_crc32 = zlib.crc32(raw[MDL_HEADER_SIZE:]) & 0xFFFFFFFF
    cmd_name = raw[56:72].split(b"\x00", 1)[0].decode("ascii", errors="replace")
    mod_name = raw[72:88].split(b"\x00", 1)[0].decode("ascii", errors="replace")
    return {
        "file": mdl_path.name,
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "magic": f"0x{magic:08X}",
        "magic_ok": magic == MDL_MAGIC,
        "abi_ver": abi_ver,
        "arch": arch,
        "header_crc32": f"0x{hdr_crc32:08X}",
        "payload_crc32": f"0x{payload_crc32:08X}",
        "crc32_match": hdr_crc32 == payload_crc32,
        "module_name": mod_name,
        "cmd_name": cmd_name,
    }


def verify_mdl_against_spec(mdl_path: Path, spec: L1ModuleSpec) -> dict[str, Any]:
    info = inspect_mdl_binary(mdl_path)
    if not info["magic_ok"]:
        raise ValueError(f"{mdl_path}: invalid magic {info['magic']}")
    if info["abi_ver"] != EXPECTED_ABI_VER:
        raise ValueError(f"{mdl_path}: abi_ver={info['abi_ver']} != {EXPECTED_ABI_VER}")
    if info["arch"] != EXPECTED_ARCH_RV32:
        raise ValueError(f"{mdl_path}: arch={info['arch']} != {EXPECTED_ARCH_RV32} (RV32)")
    if not info["crc32_match"]:
        raise ValueError(
            f"{mdl_path}: header crc32 ({info['header_crc32']}) != payload crc32 ({info['payload_crc32']})"
        )
    if info["module_name"] != spec.expected_module_name:
        raise ValueError(
            f"{mdl_path}: module_name={info['module_name']!r} != expected {spec.expected_module_name!r}"
        )
    if info["cmd_name"] != spec.expected_cmd_name:
        raise ValueError(
            f"{mdl_path}: cmd_name={info['cmd_name']!r} != expected {spec.expected_cmd_name!r}"
        )
    return info


def build_l1_modules(
    out_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
    harness: MdlHarness | None = None,
) -> dict[str, Any]:
    h = harness or MdlHarness()
    out_dir.mkdir(parents=True, exist_ok=True)
    built: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="mdl_l1_rv32_build_") as td:
        work_root = Path(td)
        for spec in L1_MODULE_SPECS:
            src_path = repo_root / spec.source_rel
            if not src_path.exists():
                raise FileNotFoundError(f"Missing L1 module source: {src_path}")
            kdir = work_root / spec.file_stem
            res = h.check(
                src_path,
                target="esp32s31",
                run_mock=False,
                keep_dir=kdir,
            )
            if not res.get("ok"):
                raise RuntimeError(f"Failed to build RV32 L1 module '{spec.file_stem}': {res.get('error')}")
            data = res.get("data") or {}
            if data.get("build_mode") != "real_toolchain":
                raise RuntimeError(
                    f"Refusing non-real build_mode={data.get('build_mode')!r} for '{spec.file_stem}'"
                )
            packed_path = Path(data["mdl_path"])
            dst_path = out_dir / f"{spec.file_stem}.mdl"
            shutil.copy2(packed_path, dst_path)
            info = verify_mdl_against_spec(dst_path, spec)
            info["file_stem"] = spec.file_stem
            info["source_rel"] = spec.source_rel
            built.append(info)

    manifest = {
        "schema_version": "k5.9-h-l1-rv32-modules-v1",
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": "esp32s31",
        "arch": "rv32",
        "offline_only": True,
        "serial_port_opened": False,
        "count": len(built),
        "modules": built,
    }
    manifest_path = out_dir / "l1_modules_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.9-H Offline RV32 Builder for HIL L1 Modules")
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=REPO_ROOT / "mdl" / "build_rv32",
        help="Output directory for built L1 RV32 .mdl files and manifest",
    )
    args = ap.parse_args(argv)
    manifest = build_l1_modules(args.out_dir)
    for m in manifest["modules"]:
        print(
            f"[OK] {m['file']:<26s} name={m['module_name']:<14s} cmd={m['cmd_name']:<10s} "
            f"size={m['size_bytes']:>5d}B crc32={m['header_crc32']} sha256={m['sha256'][:12]}"
        )
    print(f"[DONE] Built & verified {manifest['count']}/6 L1 RV32 modules in {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
