#!/usr/bin/env python3
"""K5.6-D MDB1 Dual-Bank mdl_store Offline Parser & Integrity Verifier.

Parses a 256 KiB ESP32-S31 `mdl_store` binary backup (Bank 0 @ 0x00000,
Bank 1 @ 0x20000, 128 KiB per bank), validates header magic, data_len bounds,
bank CRC32, active bank selection via signed seq delta, per-entry MDL0 magic &
payload CRC32, and required persisted module inventory.

Exits 0 ONLY if at least one bank is valid AND all module expectations pass.
Exits non-zero on any integrity, parse, or inventory mismatch.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from pathlib import Path
from typing import Any

BANK_MAGIC = 0x3142444D  # 'MDB1'
MDL_MAGIC = 0x304C444D   # 'MDL0'
BANK_SIZE = 128 * 1024
STORE_SIZE = 2 * BANK_SIZE
BANK_HDR_FMT = "<5I"
BANK_HDR_SIZE = struct.calcsize(BANK_HDR_FMT)  # 20 bytes
ENTRY_HDR_FMT = "<I"
ENTRY_HDR_SIZE = 4
# mdl_header_t exact binary layout (mdl/core/mdl_format.h):
#   0..3   magic (uint32)
#   4..5   abi_ver (uint16)
#   6..7   arch (uint16)
#   8..11  crc32 (uint32, covers img[96:])
#   12..55 11 x uint32 (text/data/bss/got/init/reloc/cmd/res)
#   56..71 cmd_name[16]
#   72..87 name[16]
#   88..95 evt_off(4), evt_queue_depth(2), evt_rate_hz(2)
MDL_HDR_SIZE = 96


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def parse_bank(raw: bytes, bank_idx: int) -> dict[str, Any]:
    off = bank_idx * BANK_SIZE
    chunk = raw[off : off + BANK_SIZE]
    if len(chunk) < BANK_SIZE:
        return {"bank": bank_idx, "valid": False, "error": "bank truncated"}

    magic, seq, count, data_len, stored_crc = struct.unpack_from(BANK_HDR_FMT, chunk, 0)
    info: dict[str, Any] = {
        "bank": bank_idx,
        "offset": f"0x{off:06X}",
        "magic": f"0x{magic:08X}",
        "seq": seq,
        "count": count,
        "data_len": data_len,
        "stored_crc32": f"0x{stored_crc:08X}",
        "valid": False,
        "modules": [],
    }
    if magic != BANK_MAGIC:
        info["error"] = "bad magic (expected 0x3142444D 'MDB1')"
        return info
    if data_len > (BANK_SIZE - BANK_HDR_SIZE):
        info["error"] = f"data_len {data_len} exceeds bank payload cap {BANK_SIZE - BANK_HDR_SIZE}"
        return info

    payload = chunk[BANK_HDR_SIZE : BANK_HDR_SIZE + data_len]
    calc_crc = crc32_ieee(payload)
    info["calc_crc32"] = f"0x{calc_crc:08X}"
    if calc_crc != stored_crc:
        info["error"] = f"bank CRC32 mismatch (stored=0x{stored_crc:08X} calc=0x{calc_crc:08X})"
        return info
    if data_len == 0 and count != 0:
        info["error"] = "data_len==0 but count!=0"
        return info

    # Walk entries sequentially
    pos = 0
    modules: list[dict[str, Any]] = []
    for idx in range(count):
        if pos + ENTRY_HDR_SIZE > data_len:
            info["error"] = f"entry #{idx} header truncated at pos={pos}"
            return info
        (entry_len,) = struct.unpack_from(ENTRY_HDR_FMT, payload, pos)
        pos += ENTRY_HDR_SIZE
        aligned_len = (entry_len + 3) & ~3
        if entry_len < MDL_HDR_SIZE or pos + entry_len > data_len or pos + aligned_len > data_len:
            info["error"] = f"entry #{idx} length {entry_len} out of bounds at pos={pos}"
            return info
        img = payload[pos : pos + entry_len]
        pos += aligned_len

        img_magic, abi_ver, arch, img_crc = struct.unpack_from("<IHHI", img, 0)
        if img_magic != MDL_MAGIC:
            info["error"] = f"entry #{idx} bad MDL magic 0x{img_magic:08X}"
            return info
        calc_img_crc = crc32_ieee(img[MDL_HDR_SIZE:])
        if calc_img_crc != img_crc:
            info["error"] = (
                f"entry #{idx} inner MDL payload CRC mismatch "
                f"(hdr=0x{img_crc:08X} calc=0x{calc_img_crc:08X})"
            )
            return info
        raw_name = img[72:88]
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        modules.append(
            {
                "index": idx,
                "name": name,
                "abi_ver": abi_ver,
                "arch": arch,
                "stored_bytes": entry_len,
                "crc32": f"0x{img_crc:08X}",
                "image_sha256": __import__("hashlib").sha256(img).hexdigest(),
            }
        )

    if pos != data_len:
        info["error"] = f"trailing bytes in bank payload: walked={pos} data_len={data_len}"
        return info

    info["modules"] = modules
    info["valid"] = True
    return info


def verify_mdl_store(
    path: Path,
    expect_modules: list[str] | None = None,
    min_count: int = 3,
) -> dict[str, Any]:
    raw = path.read_bytes()
    result: dict[str, Any] = {
        "file": str(path),
        "size_bytes": len(raw),
        "ok": False,
        "errors": [],
    }
    if len(raw) != STORE_SIZE:
        result["errors"].append(f"size mismatch: expected {STORE_SIZE} bytes, got {len(raw)}")
        return result

    b0 = parse_bank(raw, 0)
    b1 = parse_bank(raw, 1)
    result["banks"] = [b0, b1]

    active: dict[str, Any] | None = None
    if b0["valid"] and b1["valid"]:
        diff = (b1["seq"] - b0["seq"]) & 0xFFFFFFFF
        if diff != 0 and diff < 0x80000000:
            active = b1
        else:
            active = b0
    elif b0["valid"]:
        active = b0
    elif b1["valid"]:
        active = b1

    if active is None:
        result["errors"].append("no valid MDB1 bank found in mdl_store")
        return result

    result["active_bank"] = active["bank"]
    result["active_seq"] = active["seq"]
    result["active_count"] = active["count"]
    result["active_data_len"] = active["data_len"]
    result["active_modules"] = active["modules"]
    names = [m["name"] for m in active["modules"]]
    result["active_module_names"] = names

    if active["count"] < min_count:
        result["errors"].append(f"expected at least {min_count} persisted modules, found {active['count']}")

    if expect_modules:
        missing = [m for m in expect_modules if m not in names]
        if missing:
            result["errors"].append(f"missing required persisted modules: {missing}")

    result["ok"] = len(result["errors"]) == 0
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify ESP32-S31 MDB1 dual-bank mdl_store backup.")
    ap.add_argument("store_bin", type=Path, help="Path to 256 KiB mdl_store binary")
    ap.add_argument(
        "--expect-modules",
        default="app_handwrite,app_rgb_lab,smart_pad",
        help="Comma-separated required module names (empty to skip name check)",
    )
    ap.add_argument("--min-count", type=int, default=3, help="Minimum required persisted module count")
    ap.add_argument("--out-json", type=Path, default=None, help="Optional path to write verification JSON")
    args = ap.parse_args(argv)

    expected = [x.strip() for x in args.expect_modules.split(",") if x.strip()]
    res = verify_mdl_store(args.store_bin, expect_modules=expected, min_count=args.min_count)
    text = json.dumps(res, indent=2, ensure_ascii=False)
    print(text)
    if args.out_json is not None:
        args.out_json.write_text(text + "\n", encoding="utf-8")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
