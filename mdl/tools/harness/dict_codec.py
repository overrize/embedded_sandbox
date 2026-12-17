"""
Versioned dictionary codec & C header generator for cross-architecture MDL self-description.

Single source of truth: mdl/spec/dict_v1.json
Generated firmware header: mdl/spec/mdl_dict_v1.h (shared by ARMv7-M and RV32)

Design principles:
- Zero third-party dependencies (Python standard library only).
- On-device metadata stays compact (typically 20..80 bytes) using numeric IDs
  and short integer template slots (e.g., role=ai_mlp_int8 + [28, 28, 10] ->
  "28x28->10 INT8 MLP").
- Append-only dictionary evolution: older device metadata expands cleanly with
  newer host dictionaries; newer device metadata or unknown IDs ALWAYS emit
  explicit `dict_warnings` and preserve raw numeric IDs without silent drops
  or guessing.
"""
from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MDL_ROOT = HERE.parent.parent
DEFAULT_DICT_PATH = MDL_ROOT / "spec" / "dict_v1.json"
DEFAULT_C_HEADER_PATH = MDL_ROOT / "spec" / "mdl_dict_v1.h"

# Binary wire format for compact on-device self-description metadata.
# Naturally aligned for both ARMv7-M and RV32 (little-endian, zero padding).
DICT_META_MAGIC = 0x4D44  # 'DM' little-endian
DICT_META_HEADER_FMT = "<HHIBBHIBBH"
DICT_META_HEADER_SIZE = struct.calcsize(DICT_META_HEADER_FMT)
assert DICT_META_HEADER_SIZE == 20, DICT_META_HEADER_SIZE

DICT_PARAM_DEF_FMT = "<HBBiii"
DICT_PARAM_DEF_SIZE = struct.calcsize(DICT_PARAM_DEF_FMT)
assert DICT_PARAM_DEF_SIZE == 16, DICT_PARAM_DEF_SIZE

DICT_MAX_TPL_ARGS = 4
DICT_MAX_PARAMS = 8
DICT_MAX_TAG_LEN = 16

PARAM_FLAG_WRITABLE = 1 << 0
PARAM_FLAG_PERSISTENT = 1 << 1


class DictError(Exception):
    """Raised on malformed dictionary files or invalid metadata encoding."""


def parse_u32_hex_or_int(val: Any) -> int:
    if isinstance(val, int):
        return val & 0xFFFFFFFF
    if isinstance(val, str):
        s = val.strip()
        return int(s, 16 if s.lower().startswith("0x") else 10) & 0xFFFFFFFF
    raise DictError(f"Expected uint32 int or hex string, got {val!r}")


def format_u32_hex(val: int) -> str:
    return f"0x{val & 0xFFFFFFFF:08X}"


def parse_module_ver(val: Any) -> int:
    """Convert '1.2' or int (0x0102) to packed uint16 (major<<8 | minor)."""
    if isinstance(val, int):
        if not (0 <= val <= 0xFFFF):
            raise DictError(f"module_ver integer out of uint16 range: {val}")
        return val
    if isinstance(val, str):
        s = val.strip().lstrip("vV")
        if "." in s:
            parts = s.split(".")
            if len(parts) != 2:
                raise DictError(f"Invalid module_ver string '{val}', expected 'major.minor'")
            major, minor = int(parts[0]), int(parts[1])
            if not (0 <= major <= 255 and 0 <= minor <= 255):
                raise DictError(f"module_ver major/minor out of 0..255 range: '{val}'")
            return (major << 8) | minor
        return parse_module_ver(int(s, 0))
    raise DictError(f"Unsupported module_ver value: {val!r}")


def format_module_ver(packed: int) -> str:
    major = (packed >> 8) & 0xFF
    minor = packed & 0xFF
    return f"{major}.{minor}"


def compute_dict_crc32(raw_dict: dict[str, Any]) -> int:
    """Deterministic CRC32 over canonical JSON payload (excluding dict_crc32)."""
    body = {k: v for k, v in raw_dict.items() if k != "dict_crc32"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return zlib.crc32(canonical.encode("utf-8")) & 0xFFFFFFFF


def stamp_dict_file(dict_path: Path = DEFAULT_DICT_PATH) -> int:
    """Compute canonical dict_crc32 and write it back into dict_v1.json."""
    raw = json.loads(dict_path.read_text(encoding="utf-8"))
    crc = compute_dict_crc32(raw)
    raw["dict_crc32"] = format_u32_hex(crc)
    dict_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return crc


class DictCodec:
    """Loads versioned dictionary JSON, encodes/decodes compact metadata, generates C headers."""

    def __init__(
        self,
        raw: dict[str, Any],
        *,
        source_path: Path | None = None,
        verify_crc: bool = True,
    ) -> None:
        self.raw = raw
        self.source_path = source_path
        self.schema_version = int(raw.get("schema_version", 1))
        self.dict_ver = int(raw["dict_ver"])
        self.dict_policy = str(raw.get("dict_policy", "append-only"))
        self.computed_crc32 = compute_dict_crc32(raw)
        declared_raw = raw.get("dict_crc32")
        self.declared_crc32 = (
            parse_u32_hex_or_int(declared_raw) if declared_raw is not None else self.computed_crc32
        )
        if verify_crc and declared_raw is not None and self.declared_crc32 != self.computed_crc32:
            raise DictError(
                f"Dictionary CRC32 mismatch in {source_path or '<memory>'}: "
                f"declared {format_u32_hex(self.declared_crc32)}, "
                f"computed {format_u32_hex(self.computed_crc32)}. "
                f"Run `python -m mdl.tools.harness dict stamp` after append-only edits."
            )
        self.dict_crc32 = self.computed_crc32

        self.arch_by_id = {int(k): v for k, v in raw.get("arch_names", {}).items()}
        self.arch_by_key = {v["key"]: v for v in self.arch_by_id.values()}

        self.board_by_id = {int(k): v for k, v in raw.get("board_profiles", {}).items()}
        self.board_by_key = {v["key"]: v for v in self.board_by_id.values()}

        self.cat_by_id = {int(k): v for k, v in raw.get("categories", {}).items()}
        self.cat_by_key = {v["key"]: v for v in self.cat_by_id.values()}

        self.cap_by_bit = {int(k): v for k, v in raw.get("capabilities", {}).items()}
        self.cap_by_key = {v["key"]: v for v in self.cap_by_bit.values()}

        self.role_by_id = {int(k): v for k, v in raw.get("roles", {}).items()}
        self.role_by_key = {v["key"]: v for v in self.role_by_id.values()}

        self.unit_by_id = {int(k): v for k, v in raw.get("units", {}).items()}
        self.unit_by_key = {v["key"]: v for v in self.unit_by_id.values()}

        self.ptype_by_id = {int(k): v for k, v in raw.get("param_value_types", {}).items()}
        self.ptype_by_key = {v["key"]: v for v in self.ptype_by_id.values()}

        self.param_by_id = {int(k): v for k, v in raw.get("param_keys", {}).items()}
        self.param_by_key = {v["key"]: v for v in self.param_by_id.values()}

        self.mem_by_id = {int(k): v for k, v in raw.get("memory_kinds", {}).items()}
        self.mem_by_key = {v["key"]: v for v in self.mem_by_id.values()}

        self.res_by_id = {int(k): v for k, v in raw.get("resource_kinds", {}).items()}
        self.res_by_key = {v["key"]: v for v in self.res_by_id.values()}

    @classmethod
    def load(cls, path: Path | str | None = None, *, verify_crc: bool = True) -> "DictCodec":
        p = Path(path) if path is not None else DEFAULT_DICT_PATH
        if not p.is_file():
            raise DictError(f"Dictionary file not found: {p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise DictError(f"Invalid JSON in dictionary {p}: {exc}") from exc
        return cls(raw, source_path=p, verify_crc=verify_crc)

    def info(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path) if self.source_path else None,
            "schema_version": self.schema_version,
            "dict_ver": self.dict_ver,
            "dict_policy": self.dict_policy,
            "dict_crc32": format_u32_hex(self.dict_crc32),
            "dict_crc32_u32": self.dict_crc32,
            "counts": {
                "arch_names": len(self.arch_by_id),
                "board_profiles": len(self.board_by_id),
                "categories": len(self.cat_by_id),
                "capabilities": len(self.cap_by_bit),
                "roles": len(self.role_by_id),
                "param_keys": len(self.param_by_id),
                "units": len(self.unit_by_id),
                "memory_kinds": len(self.mem_by_id),
                "resource_kinds": len(self.res_by_id),
            },
        }

    # ---- ID resolution helpers ----

    def resolve_category_id(self, val: Any, *, allow_unknown: bool = False) -> int:
        if isinstance(val, int):
            if not allow_unknown and val not in self.cat_by_id:
                raise DictError(f"Unknown category_id {val} in dict v{self.dict_ver}")
            return val
        if isinstance(val, str):
            entry = self.cat_by_key.get(val)
            if entry is not None:
                return int(entry["id"])
            if val.isdigit():
                return self.resolve_category_id(int(val), allow_unknown=allow_unknown)
        raise DictError(
            f"Unknown category '{val}'. Known categories: {sorted(self.cat_by_key.keys())}"
        )

    def resolve_role_id(self, val: Any, *, allow_unknown: bool = False) -> int:
        if isinstance(val, int):
            if not allow_unknown and val not in self.role_by_id:
                raise DictError(f"Unknown role_id {val} in dict v{self.dict_ver}")
            return val
        if isinstance(val, str):
            entry = self.role_by_key.get(val)
            if entry is not None:
                return int(entry["id"])
            if val.isdigit():
                return self.resolve_role_id(int(val), allow_unknown=allow_unknown)
        raise DictError(
            f"Unknown role '{val}'. Known roles: {sorted(self.role_by_key.keys())}"
        )

    def resolve_cap_bits(self, val: Any, *, allow_unknown: bool = False) -> int:
        if isinstance(val, int):
            mask = val & 0xFFFFFFFF
            if not allow_unknown:
                unknown = [b for b in range(32) if (mask & (1 << b)) and b not in self.cap_by_bit]
                if unknown:
                    raise DictError(f"Unknown capability bit(s) {unknown} in mask 0x{mask:08X}")
            return mask
        if isinstance(val, str):
            if val.lower().startswith("0x") or val.isdigit():
                return self.resolve_cap_bits(int(val, 0), allow_unknown=allow_unknown)
            val = [val]
        if isinstance(val, (list, tuple, set)):
            mask = 0
            for item in val:
                if isinstance(item, int):
                    if not (0 <= item < 32):
                        raise DictError(f"Capability bit index out of 0..31 range: {item}")
                    if not allow_unknown and item not in self.cap_by_bit:
                        raise DictError(f"Unknown capability bit {item} in dict v{self.dict_ver}")
                    mask |= 1 << item
                elif isinstance(item, str):
                    entry = self.cap_by_key.get(item)
                    if entry is None:
                        raise DictError(
                            f"Unknown capability '{item}'. Known: {sorted(self.cap_by_key.keys())}"
                        )
                    mask |= 1 << int(entry["bit"])
                else:
                    raise DictError(f"Invalid capability entry: {item!r}")
            return mask
        raise DictError(f"Unsupported capabilities value: {val!r}")

    def resolve_param_key_id(self, val: Any, *, allow_unknown: bool = False) -> int:
        if isinstance(val, int):
            if not allow_unknown and val not in self.param_by_id:
                raise DictError(f"Unknown param key_id {val} in dict v{self.dict_ver}")
            return val
        if isinstance(val, str):
            entry = self.param_by_key.get(val)
            if entry is not None:
                return int(entry["id"])
            if val.isdigit():
                return self.resolve_param_key_id(int(val), allow_unknown=allow_unknown)
        raise DictError(
            f"Unknown param key '{val}'. Known keys: {sorted(self.param_by_key.keys())}"
        )

    def resolve_value_type_id(self, val: Any, *, allow_unknown: bool = False) -> int:
        if isinstance(val, int):
            if not allow_unknown and val not in self.ptype_by_id:
                raise DictError(f"Unknown value_type_id {val}")
            return val
        if isinstance(val, str):
            entry = self.ptype_by_key.get(val)
            if entry is not None:
                return int(entry["id"])
        raise DictError(f"Unknown param value type '{val}'")

    # ---- Compact encoding (Host -> Device binary) ----

    def normalize_compact_meta(
        self, meta: dict[str, Any], *, allow_unknown: bool = False
    ) -> dict[str, Any]:
        """Normalize human-friendly or numeric metadata dict to canonical compact fields."""
        dict_ver = int(meta.get("dict_ver", self.dict_ver))
        dict_hash = (
            parse_u32_hex_or_int(meta["dict_hash"])
            if "dict_hash" in meta and meta["dict_hash"] is not None
            else self.dict_crc32
        )

        role_raw = meta.get("role_id", meta.get("role", 0))
        role_id = self.resolve_role_id(role_raw, allow_unknown=allow_unknown)

        if "category_id" in meta or "category" in meta:
            cat_raw = meta.get("category_id", meta.get("category"))
            category_id = self.resolve_category_id(cat_raw, allow_unknown=allow_unknown)
        elif role_id in self.role_by_id:
            category_id = int(self.role_by_id[role_id]["category_id"])
        else:
            category_id = 0

        if "cap_bits" in meta:
            cap_bits = self.resolve_cap_bits(meta["cap_bits"], allow_unknown=allow_unknown)
        elif "capabilities" in meta:
            cap_bits = self.resolve_cap_bits(meta["capabilities"], allow_unknown=allow_unknown)
        else:
            cap_bits = 0

        tpl_args_raw = meta.get("tpl_args", [])
        if len(tpl_args_raw) > DICT_MAX_TPL_ARGS:
            raise DictError(
                f"tpl_args has {len(tpl_args_raw)} items, max supported is {DICT_MAX_TPL_ARGS}"
            )
        tpl_args = [int(x) for x in tpl_args_raw]
        for a in tpl_args:
            if not (-0x80000000 <= a <= 0x7FFFFFFF):
                raise DictError(f"tpl_arg value out of int32 range: {a}")

        param_defs_raw = meta.get("param_defs", meta.get("params", []))
        if len(param_defs_raw) > DICT_MAX_PARAMS:
            raise DictError(
                f"param_defs has {len(param_defs_raw)} items, max supported is {DICT_MAX_PARAMS}"
            )

        param_defs: list[dict[str, int]] = []
        seen_keys: set[int] = set()
        for p in param_defs_raw:
            key_raw = p.get("key_id", p.get("key"))
            if key_raw is None:
                raise DictError(f"param_def missing 'key' or 'key_id': {p!r}")
            key_id = self.resolve_param_key_id(key_raw, allow_unknown=allow_unknown)
            if key_id in seen_keys:
                raise DictError(f"Duplicate param key_id {key_id} in param_defs")
            seen_keys.add(key_id)

            dict_p = self.param_by_id.get(key_id)
            if "value_type" in p or "value_type_id" in p:
                vt_raw = p.get("value_type_id", p.get("value_type"))
                vtype_id = self.resolve_value_type_id(vt_raw, allow_unknown=allow_unknown)
            elif dict_p is not None:
                vtype_id = int(dict_p["value_type_id"])
            else:
                vtype_id = 0

            if "flags" in p:
                flags = int(p["flags"]) & 0xFF
            else:
                flags = 0
                if p.get("writable", True):
                    flags |= PARAM_FLAG_WRITABLE
                if p.get("persistent", False):
                    flags |= PARAM_FLAG_PERSISTENT

            default_val = int(p.get("default", p.get("default_val", 0)))
            min_val = int(p.get("min", p.get("min_val", 0)))
            max_val = int(p.get("max", p.get("max_val", 0x7FFFFFFF)))
            if min_val > max_val:
                raise DictError(
                    f"param key_id={key_id} has min_val ({min_val}) > max_val ({max_val})"
                )
            if not (min_val <= default_val <= max_val):
                raise DictError(
                    f"param key_id={key_id} default ({default_val}) outside [{min_val}, {max_val}]"
                )
            param_defs.append(
                {
                    "key_id": key_id,
                    "value_type": vtype_id,
                    "flags": flags,
                    "default_val": default_val,
                    "min_val": min_val,
                    "max_val": max_val,
                }
            )

        custom_tag = str(meta.get("custom_tag", "") or "")
        tag_bytes = custom_tag.encode("utf-8")
        if len(tag_bytes) > DICT_MAX_TAG_LEN:
            raise DictError(
                f"custom_tag '{custom_tag}' is {len(tag_bytes)} bytes, max is {DICT_MAX_TAG_LEN}"
            )

        module_ver = parse_module_ver(meta.get("module_ver", meta.get("version", "1.0")))

        return {
            "dict_ver": dict_ver,
            "dict_hash": dict_hash,
            "category_id": category_id,
            "role_id": role_id,
            "cap_bits": cap_bits,
            "tpl_args": tpl_args,
            "param_defs": param_defs,
            "custom_tag": custom_tag,
            "module_ver": module_ver,
        }

    def encode_binary(self, meta: dict[str, Any], *, allow_unknown: bool = False) -> bytes:
        """Encode compact metadata dict to tight little-endian wire bytes (tens of bytes)."""
        c = self.normalize_compact_meta(meta, allow_unknown=allow_unknown)
        tag_bytes = c["custom_tag"].encode("utf-8")

        out = bytearray()
        out += struct.pack(
            DICT_META_HEADER_FMT,
            DICT_META_MAGIC,
            c["dict_ver"] & 0xFFFF,
            c["dict_hash"] & 0xFFFFFFFF,
            c["category_id"] & 0xFF,
            len(c["tpl_args"]) & 0xFF,
            c["role_id"] & 0xFFFF,
            c["cap_bits"] & 0xFFFFFFFF,
            len(c["param_defs"]) & 0xFF,
            len(tag_bytes) & 0xFF,
            c["module_ver"] & 0xFFFF,
        )
        for arg in c["tpl_args"]:
            out += struct.pack("<i", arg)
        for p in c["param_defs"]:
            out += struct.pack(
                DICT_PARAM_DEF_FMT,
                p["key_id"] & 0xFFFF,
                p["value_type"] & 0xFF,
                p["flags"] & 0xFF,
                p["default_val"],
                p["min_val"],
                p["max_val"],
            )
        out += tag_bytes
        return bytes(out)

    def decode_binary(self, blob: bytes) -> dict[str, Any]:
        """Unpack binary compact metadata wire bytes into raw numeric fields."""
        if len(blob) < DICT_META_HEADER_SIZE:
            raise DictError(
                f"Compact metadata too short: {len(blob)} bytes (header needs {DICT_META_HEADER_SIZE})"
            )
        (
            magic,
            dict_ver,
            dict_hash,
            category_id,
            tpl_arg_count,
            role_id,
            cap_bits,
            param_count,
            custom_tag_len,
            module_ver,
        ) = struct.unpack_from(DICT_META_HEADER_FMT, blob, 0)

        if magic != DICT_META_MAGIC:
            raise DictError(
                f"Invalid dict metadata magic 0x{magic:04X}, expected 0x{DICT_META_MAGIC:04X}"
            )
        if tpl_arg_count > DICT_MAX_TPL_ARGS:
            raise DictError(f"tpl_arg_count {tpl_arg_count} exceeds max {DICT_MAX_TPL_ARGS}")
        if param_count > DICT_MAX_PARAMS:
            raise DictError(f"param_count {param_count} exceeds max {DICT_MAX_PARAMS}")
        if custom_tag_len > DICT_MAX_TAG_LEN:
            raise DictError(f"custom_tag_len {custom_tag_len} exceeds max {DICT_MAX_TAG_LEN}")

        expected_len = (
            DICT_META_HEADER_SIZE
            + tpl_arg_count * 4
            + param_count * DICT_PARAM_DEF_SIZE
            + custom_tag_len
        )
        if len(blob) < expected_len:
            raise DictError(
                f"Truncated dict metadata: got {len(blob)} bytes, expected at least {expected_len}"
            )

        off = DICT_META_HEADER_SIZE
        tpl_args: list[int] = []
        for _ in range(tpl_arg_count):
            (val,) = struct.unpack_from("<i", blob, off)
            tpl_args.append(val)
            off += 4

        param_defs: list[dict[str, int]] = []
        for _ in range(param_count):
            key_id, value_type, flags, default_val, min_val, max_val = struct.unpack_from(
                DICT_PARAM_DEF_FMT, blob, off
            )
            param_defs.append(
                {
                    "key_id": key_id,
                    "value_type": value_type,
                    "flags": flags,
                    "default_val": default_val,
                    "min_val": min_val,
                    "max_val": max_val,
                }
            )
            off += DICT_PARAM_DEF_SIZE

        custom_tag = blob[off : off + custom_tag_len].decode("utf-8", errors="replace").rstrip("\x00")
        return {
            "dict_ver": dict_ver,
            "dict_hash": dict_hash,
            "category_id": category_id,
            "role_id": role_id,
            "cap_bits": cap_bits,
            "tpl_args": tpl_args,
            "param_defs": param_defs,
            "custom_tag": custom_tag,
            "module_ver": module_ver,
            "encoded_size_bytes": expected_len,
        }

    # ---- Semantic expansion (Device compact -> Human & Agent readable) ----

    def expand_arch(self, arch_id: int) -> dict[str, Any]:
        entry = self.arch_by_id.get(int(arch_id))
        if entry is None:
            return {
                "id": int(arch_id),
                "key": f"unknown_arch_{arch_id}",
                "label": f"Unknown Architecture (id={arch_id})",
                "known": False,
            }
        return {
            "id": int(entry["id"]),
            "key": entry["key"],
            "label": entry["label"],
            "isa": entry.get("isa"),
            "pic_model": entry.get("pic_model"),
            "known": True,
        }

    def expand_board(self, board_id: int) -> dict[str, Any]:
        entry = self.board_by_id.get(int(board_id))
        if entry is None:
            return {
                "id": int(board_id),
                "key": f"unknown_board_{board_id}",
                "label": f"Unknown Board Profile (id={board_id})",
                "known": False,
            }
        return {
            "id": int(entry["id"]),
            "key": entry["key"],
            "label": entry["label"],
            "arch_id": entry.get("arch_id"),
            "chip": entry.get("chip"),
            "clock_mhz": entry.get("clock_mhz"),
            "max_slots": entry.get("max_slots"),
            "isolation": entry.get("isolation"),
            "known": True,
        }

    def expand_param_key(self, key_id: int) -> dict[str, Any]:
        entry = self.param_by_id.get(int(key_id))
        if entry is None:
            return {
                "id": int(key_id),
                "key": f"unknown_param_{key_id}",
                "label": f"Unknown Param #{key_id}",
                "unit": {"id": 0, "key": "none", "symbol": ""},
                "known": False,
            }
        unit = self.unit_by_id.get(int(entry["unit_id"]), {"id": entry["unit_id"], "key": "unknown", "symbol": ""})
        return {
            "id": int(entry["id"]),
            "key": entry["key"],
            "label": entry["label"],
            "unit": {
                "id": int(unit["id"]),
                "key": unit["key"],
                "symbol": unit.get("symbol", ""),
            },
            "description": entry.get("description", ""),
            "known": True,
        }

    def expand_meta(
        self,
        meta_or_bytes: bytes | bytearray | str | dict[str, Any],
        *,
        live_params: dict[str, Any] | dict[int, Any] | None = None,
    ) -> dict[str, Any]:
        """Expand compact on-device metadata into rich semantic structure for humans & agents.

        Strictly handles version mismatches and unknown IDs:
        - device dict_ver < local dict_ver: backward-compatible expansion (append-only).
        - device dict_ver > local dict_ver: emits explicit dict_warning + preserves raw IDs.
        - device dict_ver == local dict_ver but hash differs: emits dict_warning.
        - Any unknown category/role/capability bit/param key: emits dict_warning &
          records raw ID under `unknown_ids`; never silently drops or guesses.
        """
        if isinstance(meta_or_bytes, (bytes, bytearray)):
            compact = self.decode_binary(bytes(meta_or_bytes))
        elif isinstance(meta_or_bytes, str):
            s = meta_or_bytes.strip()
            if s.startswith("{"):
                compact = json.loads(s)
            else:
                compact = self.decode_binary(bytes.fromhex(s))
        elif isinstance(meta_or_bytes, dict):
            compact = dict(meta_or_bytes)
        else:
            raise DictError(f"Unsupported metadata input type: {type(meta_or_bytes).__name__}")

        dev_ver = int(compact.get("dict_ver", 0))
        dev_hash = parse_u32_hex_or_int(compact.get("dict_hash", 0))
        category_id = int(compact.get("category_id", 0))
        role_id = int(compact.get("role_id", 0))
        cap_bits = int(compact.get("cap_bits", 0)) & 0xFFFFFFFF
        tpl_args = [int(x) for x in compact.get("tpl_args", [])]
        raw_param_defs = list(compact.get("param_defs", []))
        custom_tag = str(compact.get("custom_tag", "") or "")
        module_ver_u16 = parse_module_ver(compact.get("module_ver", 0x0100))

        warnings: list[dict[str, Any]] = []
        unknown_ids: dict[str, Any] = {
            "category_id": None,
            "role_id": None,
            "cap_bits": [],
            "param_key_ids": [],
            "value_type_ids": [],
        }

        dict_status = "exact"
        if dev_ver > self.dict_ver:
            dict_status = "device_newer"
            warnings.append(
                {
                    "code": "device_dict_newer",
                    "severity": "warning",
                    "message": (
                        f"Device metadata uses dict v{dev_ver} (hash {format_u32_hex(dev_hash)}), "
                        f"which is newer than local dict v{self.dict_ver} "
                        f"(hash {format_u32_hex(self.dict_crc32)}). "
                        f"Known IDs are expanded and unknown IDs are preserved verbatim."
                    ),
                    "next_action": "Update local mdl/spec/dict_v*.json to match or exceed the device dictionary version.",
                }
            )
        elif dev_ver < self.dict_ver:
            dict_status = "backward_compatible"
        elif dev_hash != 0 and dev_hash != self.dict_crc32:
            dict_status = "hash_mismatch"
            warnings.append(
                {
                    "code": "dict_hash_mismatch",
                    "severity": "warning",
                    "message": (
                        f"Device dict v{dev_ver} hash {format_u32_hex(dev_hash)} differs from "
                        f"local dict v{self.dict_ver} hash {format_u32_hex(self.dict_crc32)}. "
                        f"Local dictionary may have append-only additions or drift."
                    ),
                    "next_action": "Verify mdl/spec/dict_v1.json against firmware mdl_dict_v1.h.",
                }
            )

        # Category
        cat_entry = self.cat_by_id.get(category_id)
        if cat_entry is not None:
            category = {
                "id": category_id,
                "key": cat_entry["key"],
                "label": cat_entry["label"],
                "known": True,
            }
        else:
            unknown_ids["category_id"] = category_id
            category = {
                "id": category_id,
                "key": f"unknown_category_{category_id}",
                "label": f"Unknown Category (id={category_id})",
                "known": False,
            }
            warnings.append(
                {
                    "code": "unknown_category_id",
                    "severity": "warning",
                    "message": f"Unknown category_id={category_id} not present in local dict v{self.dict_ver}; raw ID preserved.",
                    "next_action": "Update local dictionary file to decode this category.",
                }
            )

        # Role + template summary
        role_entry = self.role_by_id.get(role_id)
        tpl_args_named: dict[str, int] = {}
        if role_entry is not None:
            arg_names = list(role_entry.get("arg_names", []))
            for idx, val in enumerate(tpl_args):
                aname = arg_names[idx] if idx < len(arg_names) else f"arg_{idx}"
                tpl_args_named[aname] = val
            template = role_entry["summary_template"]
            try:
                summary = template.format(*tpl_args)
            except (IndexError, ValueError):
                summary = f"{role_entry['key']} (tpl_args={tpl_args})"
                warnings.append(
                    {
                        "code": "template_arg_mismatch",
                        "severity": "warning",
                        "message": (
                            f"Role '{role_entry['key']}' (id={role_id}) template '{template}' "
                            f"could not format with tpl_args={tpl_args}."
                        ),
                        "next_action": "Check tpl_args count/types emitted by the module.",
                    }
                )
            if custom_tag:
                summary = f"{summary} [{custom_tag}]"
            role = {
                "id": role_id,
                "key": role_entry["key"],
                "description": role_entry.get("description", ""),
                "template": template,
                "known": True,
            }
        else:
            unknown_ids["role_id"] = role_id
            for idx, val in enumerate(tpl_args):
                tpl_args_named[f"arg_{idx}"] = val
            summary = f"Unknown role #{role_id}" + (f" args={tpl_args}" if tpl_args else "")
            if custom_tag:
                summary = f"{summary} [{custom_tag}]"
            role = {
                "id": role_id,
                "key": f"unknown_role_{role_id}",
                "description": f"Unrecognized role_id={role_id} (raw ID preserved)",
                "template": None,
                "known": False,
            }
            warnings.append(
                {
                    "code": "unknown_role_id",
                    "severity": "warning",
                    "message": f"Unknown role_id={role_id} not present in local dict v{self.dict_ver}; raw ID preserved.",
                    "next_action": "Update local dictionary file to decode this role template.",
                }
            )

        # Capabilities bitmask
        capabilities: list[dict[str, Any]] = []
        for bit in range(32):
            if not (cap_bits & (1 << bit)):
                continue
            cap_entry = self.cap_by_bit.get(bit)
            if cap_entry is not None:
                capabilities.append(
                    {
                        "bit": bit,
                        "key": cap_entry["key"],
                        "label": cap_entry["label"],
                        "known": True,
                    }
                )
            else:
                unknown_ids["cap_bits"].append(bit)
                capabilities.append(
                    {
                        "bit": bit,
                        "key": f"unknown_cap_bit_{bit}",
                        "label": f"Unknown Capability (bit={bit})",
                        "known": False,
                    }
                )
        if unknown_ids["cap_bits"]:
            warnings.append(
                {
                    "code": "unknown_capability_bits",
                    "severity": "warning",
                    "message": (
                        f"Unknown capability bit(s) {unknown_ids['cap_bits']} in cap_bits "
                        f"0x{cap_bits:08X}; raw bit indices preserved."
                    ),
                    "next_action": "Update local dictionary file to decode these capability bits.",
                }
            )

        # Parameters
        live_map: dict[Any, Any] = live_params or {}
        params: list[dict[str, Any]] = []
        for pdef in raw_param_defs:
            kid = int(pdef["key_id"])
            vtid = int(pdef.get("value_type", 0))
            flags = int(pdef.get("flags", PARAM_FLAG_WRITABLE))
            default_val = int(pdef.get("default_val", pdef.get("default", 0)))
            min_val = int(pdef.get("min_val", pdef.get("min", 0)))
            max_val = int(pdef.get("max_val", pdef.get("max", 0x7FFFFFFF)))

            p_entry = self.param_by_id.get(kid)
            if p_entry is not None:
                pkey = p_entry["key"]
                plabel = p_entry["label"]
                unit_entry = self.unit_by_id.get(int(p_entry["unit_id"]), {"id": 0, "key": "none", "symbol": ""})
                p_known = True
            else:
                pkey = f"unknown_param_{kid}"
                plabel = f"Unknown Param #{kid}"
                unit_entry = {"id": 0, "key": "none", "symbol": ""}
                p_known = False
                unknown_ids["param_key_ids"].append(kid)

            vt_entry = self.ptype_by_id.get(vtid)
            if vt_entry is not None:
                vt_key = vt_entry["key"]
            else:
                vt_key = f"unknown_type_{vtid}"
                unknown_ids["value_type_ids"].append(vtid)

            # Resolve current live value if supplied by key name or numeric key_id
            if pkey in live_map:
                current_val = live_map[pkey]
            elif kid in live_map:
                current_val = live_map[kid]
            elif str(kid) in live_map:
                current_val = live_map[str(kid)]
            else:
                current_val = default_val

            params.append(
                {
                    "key_id": kid,
                    "key": pkey,
                    "label": plabel,
                    "value": current_val,
                    "default": default_val,
                    "min": min_val,
                    "max": max_val,
                    "value_type": vt_key,
                    "unit": unit_entry.get("symbol", ""),
                    "unit_key": unit_entry.get("key", "none"),
                    "writable": bool(flags & PARAM_FLAG_WRITABLE),
                    "persistent": bool(flags & PARAM_FLAG_PERSISTENT),
                    "known": p_known,
                }
            )

        if unknown_ids["param_key_ids"]:
            warnings.append(
                {
                    "code": "unknown_param_key_ids",
                    "severity": "warning",
                    "message": (
                        f"Unknown param key_id(s) {unknown_ids['param_key_ids']} not in local "
                        f"dict v{self.dict_ver}; raw key_ids preserved."
                    ),
                    "next_action": "Update local dictionary or address parameters by numeric key_id.",
                }
            )

        has_unknown = bool(
            unknown_ids["category_id"] is not None
            or unknown_ids["role_id"] is not None
            or unknown_ids["cap_bits"]
            or unknown_ids["param_key_ids"]
            or unknown_ids["value_type_ids"]
        )
        if has_unknown and dict_status == "exact":
            dict_status = "unknown_ids"

        return {
            "dict_status": dict_status,
            "dict_ver": dev_ver,
            "dict_hash": format_u32_hex(dev_hash),
            "local_dict_ver": self.dict_ver,
            "local_dict_hash": format_u32_hex(self.dict_crc32),
            "module_version": format_module_ver(module_ver_u16),
            "module_version_u16": module_ver_u16,
            "category": category,
            "role": role,
            "summary": summary,
            "tpl_args": tpl_args,
            "tpl_args_named": tpl_args_named,
            "capabilities": capabilities,
            "capability_keys": [c["key"] for c in capabilities],
            "params": params,
            "custom_tag": custom_tag or None,
            "dict_warnings": warnings,
            "unknown_ids": unknown_ids,
            "encoded_size_bytes": compact.get("encoded_size_bytes"),
            "raw_compact": {
                "dict_ver": dev_ver,
                "dict_hash": format_u32_hex(dev_hash),
                "category_id": category_id,
                "role_id": role_id,
                "cap_bits": format_u32_hex(cap_bits),
                "tpl_args": tpl_args,
                "param_count": len(raw_param_defs),
                "custom_tag": custom_tag,
                "module_ver": module_ver_u16,
            },
        }

    # ---- Architecture-independent C Header Generator ----

    def generate_c_header(self) -> str:
        """Render pure C99 header shared by ARMv7-M and RISC-V RV32 firmware/modules."""
        lines: list[str] = [
            "/*",
            " * AUTO-GENERATED FILE -- DO NOT EDIT BY HAND.",
            f" * Source of truth: mdl/spec/dict_v{self.dict_ver}.json",
            f" * Dict version   : {self.dict_ver} (policy: {self.dict_policy})",
            f" * Dict CRC32     : {format_u32_hex(self.dict_crc32)}",
            " *",
            " * Architecture-independent C99 dictionary constants and compact metadata",
            " * wire structs shared by ARMv7-M (AT32F435) and RISC-V RV32 (ESP32-S31).",
            " * Regenerate with: python -m mdl.tools.harness dict gen-header",
            " */",
            f"#ifndef MDL_DICT_V{self.dict_ver}_H",
            f"#define MDL_DICT_V{self.dict_ver}_H",
            "",
            "#include <stdint.h>",
            "",
            f"#define MDL_DICT_VERSION        {self.dict_ver}u",
            f"#define MDL_DICT_CRC32          {format_u32_hex(self.dict_crc32)}u",
            f"#define MDL_DICT_META_MAGIC     0x{DICT_META_MAGIC:04X}u /* 'DM' little-endian */",
            f"#define MDL_DICT_MAX_TPL_ARGS   {DICT_MAX_TPL_ARGS}u",
            f"#define MDL_DICT_MAX_PARAMS     {DICT_MAX_PARAMS}u",
            f"#define MDL_DICT_MAX_TAG_LEN    {DICT_MAX_TAG_LEN}u",
            "",
            "/* Module version helper: major.minor -> uint16_t */",
            "#define MDL_DICT_MOD_VER(maj, min) ((uint16_t)((((uint16_t)(maj) & 0xFFu) << 8) | ((uint16_t)(min) & 0xFFu)))",
            "",
            "/* Parameter flags */",
            f"#define MDL_DICT_PFLAG_WRITABLE   (1u << 0)",
            f"#define MDL_DICT_PFLAG_PERSISTENT (1u << 1)",
            "",
            "/* ---- Architectures ---- */",
        ]
        for aid in sorted(self.arch_by_id):
            e = self.arch_by_id[aid]
            lines.append(f"#define {e['c_macro']:<32} {aid}u /* {e['label']} */")

        lines += ["", "/* ---- Board Profiles ---- */"]
        for bid in sorted(self.board_by_id):
            e = self.board_by_id[bid]
            lines.append(f"#define {e['c_macro']:<32} {bid}u /* {e['label']} */")

        lines += ["", "/* ---- Module Categories (uint8_t) ---- */"]
        for cid in sorted(self.cat_by_id):
            e = self.cat_by_id[cid]
            lines.append(f"#define {e['c_macro']:<32} {cid}u /* {e['label']} */")

        lines += ["", "/* ---- Capability Bitmask (uint32_t) ---- */"]
        for bit in sorted(self.cap_by_bit):
            e = self.cap_by_bit[bit]
            lines.append(f"#define {e['c_macro'] + '_BIT':<32} {bit}u")
            lines.append(f"#define {e['c_macro']:<32} (1u << {bit}u) /* {e['label']} */")

        lines += ["", "/* ---- Roles & Summary Templates (uint16_t) ---- */"]
        for rid in sorted(self.role_by_id):
            e = self.role_by_id[rid]
            lines.append(
                f"#define {e['c_macro']:<32} {rid}u /* \"{e['summary_template']}\" */"
            )

        lines += ["", "/* ---- Units (uint8_t) ---- */"]
        for uid in sorted(self.unit_by_id):
            e = self.unit_by_id[uid]
            lines.append(f"#define {e['c_macro']:<32} {uid}u /* {e['description']} */")

        lines += ["", "/* ---- Parameter Value Types (uint8_t) ---- */"]
        for pid in sorted(self.ptype_by_id):
            e = self.ptype_by_id[pid]
            lines.append(f"#define {e['c_macro']:<32} {pid}u /* {e['c_type']} */")

        lines += ["", "/* ---- Parameter Keys (uint16_t) ---- */"]
        for kid in sorted(self.param_by_id):
            e = self.param_by_id[kid]
            lines.append(f"#define {e['c_macro']:<32} {kid}u /* {e['label']} */")

        lines += ["", "/* ---- Memory Region Kinds (uint8_t) ---- */"]
        for mid in sorted(self.mem_by_id):
            e = self.mem_by_id[mid]
            lines.append(f"#define {e['c_macro']:<32} {mid}u /* {e['label']} */")

        lines += ["", "/* ---- Resource Kinds (mirrors mdl_format.h mdl_res_kind_t) ---- */"]
        for rkid in sorted(self.res_by_id):
            e = self.res_by_id[rkid]
            lines.append(f"#define {e['c_macro']:<32} {rkid}u /* {e['label']} */")

        lines += [
            "",
            "/* ---- Compact On-Device Self-Description Wire Structs ---- */",
            "/*",
            " * Wire layout (little-endian, naturally aligned on ARMv7-M & RV32):",
            " *   [mdl_dict_meta_hdr_t (20B)]",
            " *   [int32_t tpl_args[tpl_arg_count]]",
            " *   [mdl_dict_param_def_t param_defs[param_count] (16B each)]",
            " *   [char custom_tag[custom_tag_len]]",
            " */",
            "typedef struct {",
            "    uint16_t key_id;",
            "    uint8_t  value_type;",
            "    uint8_t  flags;",
            "    int32_t  default_val;",
            "    int32_t  min_val;",
            "    int32_t  max_val;",
            "} mdl_dict_param_def_t;",
            "",
            "typedef struct {",
            "    uint16_t magic;          /* MDL_DICT_META_MAGIC (0x4D44) */",
            "    uint16_t dict_ver;       /* MDL_DICT_VERSION */",
            "    uint32_t dict_hash;      /* MDL_DICT_CRC32 */",
            "    uint8_t  category_id;    /* MDL_DICT_CAT_* */",
            "    uint8_t  tpl_arg_count;  /* 0..MDL_DICT_MAX_TPL_ARGS */",
            "    uint16_t role_id;        /* MDL_DICT_ROLE_* */",
            "    uint32_t cap_bits;       /* bitwise OR of MDL_DICT_CAP_* */",
            "    uint8_t  param_count;    /* 0..MDL_DICT_MAX_PARAMS */",
            "    uint8_t  custom_tag_len; /* 0..MDL_DICT_MAX_TAG_LEN */",
            "    uint16_t module_ver;     /* MDL_DICT_MOD_VER(maj, min) */",
            "} mdl_dict_meta_hdr_t;",
            "",
            "#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L",
            "_Static_assert(sizeof(mdl_dict_param_def_t) == 16u, \"mdl_dict_param_def_t must be 16 bytes\");",
            "_Static_assert(sizeof(mdl_dict_meta_hdr_t) == 20u, \"mdl_dict_meta_hdr_t must be 20 bytes\");",
            "#endif",
            "",
            "/* Optional static declaration macro for modules targeting v2+ loaders/harness.",
            " * Kept in its own read-only section (.mdl_dict_meta) so existing v1 loaders",
            " * remain unaffected while the harness/packer can extract it cleanly. */",
            "#define MDL_MODULE_DICT_HDR(cat_id, role, caps, n_args, n_params, tag_len, mod_ver) \\",
            "    __attribute__((used, section(\".mdl_dict_meta\")))                              \\",
            "    const mdl_dict_meta_hdr_t __mdl_dict_meta_hdr = {                              \\",
            "        MDL_DICT_META_MAGIC,                                                       \\",
            "        MDL_DICT_VERSION,                                                          \\",
            "        MDL_DICT_CRC32,                                                            \\",
            "        (uint8_t)(cat_id),                                                         \\",
            "        (uint8_t)(n_args),                                                         \\",
            "        (uint16_t)(role),                                                          \\",
            "        (uint32_t)(caps),                                                          \\",
            "        (uint8_t)(n_params),                                                       \\",
            "        (uint8_t)(tag_len),                                                        \\",
            "        (uint16_t)(mod_ver),                                                       \\",
            "    }",
            "",
            f"#endif /* MDL_DICT_V{self.dict_ver}_H */",
            "",
        ]
        return "\n".join(lines)

    def write_c_header(self, out_path: Path | str = DEFAULT_C_HEADER_PATH) -> Path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.generate_c_header(), encoding="utf-8")
        return p

    def verify_c_header_sync(self, header_path: Path | str = DEFAULT_C_HEADER_PATH) -> tuple[bool, str]:
        p = Path(header_path)
        if not p.is_file():
            return False, f"Header file missing: {p}"
        expected = self.generate_c_header()
        actual = p.read_text(encoding="utf-8")
        if actual != expected:
            return False, (
                f"{p} is out of sync with {self.source_path or 'dict_v1.json'}. "
                f"Run `python -m mdl.tools.harness dict gen-header`."
            )
        return True, f"{p} matches dict v{self.dict_ver} ({format_u32_hex(self.dict_crc32)})"
