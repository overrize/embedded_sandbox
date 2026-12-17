"""
K0 Minimal Kernel vs Monolithic Reference Firmware Size & Static ELF Audit.

Compares:
  - Old monolithic host: mdl/tests/hil/esp32s31_mdl/build/esp32s31_mdl.{elf,map,bin}
  - New minimal kernel:  mdl/tests/hil/esp32s31_kernel/build/esp32s31_kernel.{elf,map,bin}

Generates:
  - Archive size reports (`idf_size.py --archives`)
  - Per-object size reports (`idf_size.py --files`)
  - Flash / IRAM / DRAM / BSS / BIN byte breakdown JSON
  - Strict forbidden-symbol & forbidden-string scan on esp32s31_kernel.elf
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
OLD_BUILD = ROOT / "mdl" / "tests" / "hil" / "esp32s31_mdl" / "build"
NEW_BUILD = ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "build"
OUT_DIR = ROOT / "docs" / "evidence"

FORBIDDEN_PATTERNS = [
    "lv_obj_",
    "lv_display_",
    "lv_indev_",
    "lv_font_montserrat",
    "lvgl",
    "springboard",
    "gt1151",
    "ws2812",
    "st7262",
    "es8389",
    "app_handwrite",
    "app_rgb_lab",
    "smart_pad",
    "esp_lcd_new_rgb_panel",
]

FLASH_TARGET_BYTES = 350 * 1024  # 358,400 bytes


def _run(cmd: list[str], env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=True,
    )
    return proc.stdout


def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def artifact_info(build_dir: pathlib.Path, stem: str) -> dict:
    info: dict = {}
    for ext in ("elf", "map", "bin"):
        p = build_dir / f"{stem}.{ext}"
        if p.is_file():
            info[ext] = {
                "path": str(p.relative_to(ROOT)).replace("\\", "/"),
                "bytes": p.stat().st_size,
                "kib": round(p.stat().st_size / 1024.0, 2),
                "sha256": sha256_file(p),
            }
        else:
            info[ext] = None
    return info


def scan_forbidden(elf_path: pathlib.Path, nm_exe: str) -> dict:
    nm_out = _run([nm_exe, "-C", str(elf_path)])
    raw_bytes = elf_path.read_bytes()
    ascii_chunks = re.findall(rb"[ -~]{4,}", raw_bytes)
    ascii_text = "\n".join(c.decode("ascii", errors="ignore") for c in ascii_chunks)

    sym_hits: dict[str, list[str]] = {}
    str_hits: dict[str, list[str]] = {}
    for pat in FORBIDDEN_PATTERNS:
        rx = re.compile(re.escape(pat), re.IGNORECASE)
        s_matches = [ln.strip() for ln in nm_out.splitlines() if rx.search(ln)]
        if s_matches:
            sym_hits[pat] = s_matches[:10]
        t_matches = [ln.strip() for ln in ascii_text.splitlines() if rx.search(ln)]
        if t_matches:
            str_hits[pat] = t_matches[:10]
    return {
        "forbidden_patterns_checked": len(FORBIDDEN_PATTERNS),
        "symbol_hits": sym_hits,
        "string_hits": str_hits,
        "clean": (not sym_hits and not str_hits),
    }


def main() -> None:
    idf_py = pathlib.Path(os.environ.get("IDF_PATH", r"C:\self_staff\esp_demo\.tools\esp-idf"))
    idf_size = idf_py / "tools" / "idf_size.py"
    python_exe = sys.argv[1] if len(sys.argv) >= 2 else sys.executable
    nm_exe = sys.argv[2] if len(sys.argv) >= 3 else r"C:\esp-tools\tools\riscv32-esp-elf\esp-15.2.0_20251204\riscv32-esp-elf\bin\riscv32-esp-elf-nm.exe"

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"

    report: dict = {"flash_target_kib": 350, "flash_target_bytes": FLASH_TARGET_BYTES}
    for label, bdir, stem in (
        ("esp32s31_mdl", OLD_BUILD, "esp32s31_mdl"),
        ("esp32s31_kernel", NEW_BUILD, "esp32s31_kernel"),
    ):
        arts = artifact_info(bdir, stem)
        map_path = bdir / f"{stem}.map"
        summary_txt = _run([python_exe, str(idf_size), str(map_path)], env=env)
        summary_json = json.loads(_run([python_exe, str(idf_size), "--format", "json2", str(map_path)], env=env))
        archives_txt = _run([python_exe, str(idf_size), "--archives", str(map_path)], env=env)
        files_txt = _run([python_exe, str(idf_size), "--files", str(map_path)], env=env)

        (OUT_DIR / f"k0_{label}_summary.txt").write_text(summary_txt, encoding="utf-8")
        (OUT_DIR / f"k0_{label}_archives.txt").write_text(archives_txt, encoding="utf-8")
        (OUT_DIR / f"k0_{label}_files.txt").write_text(files_txt, encoding="utf-8")

        report[label] = {
            "artifacts": arts,
            "idf_size_json": summary_json,
        }

    new_bin = report["esp32s31_kernel"]["artifacts"]["bin"]["bytes"]
    old_bin = report["esp32s31_mdl"]["artifacts"]["bin"]["bytes"]
    report["comparison"] = {
        "old_bin_bytes": old_bin,
        "old_bin_kib": round(old_bin / 1024.0, 2),
        "new_bin_bytes": new_bin,
        "new_bin_kib": round(new_bin / 1024.0, 2),
        "bin_reduction_bytes": old_bin - new_bin,
        "bin_reduction_pct": round((old_bin - new_bin) * 100.0 / old_bin, 2),
        "meets_350kib_target": new_bin <= FLASH_TARGET_BYTES,
    }
    report["forbidden_audit_kernel_elf"] = scan_forbidden(NEW_BUILD / "esp32s31_kernel.elf", nm_exe)

    out_json = OUT_DIR / "k0_size_comparison.json"
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "comparison": report["comparison"],
        "forbidden_audit_kernel_elf": report["forbidden_audit_kernel_elf"],
        "report_path": str(out_json.relative_to(ROOT)).replace("\\", "/"),
    }, indent=2, ensure_ascii=False))
    if not report["forbidden_audit_kernel_elf"]["clean"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
