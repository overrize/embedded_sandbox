"""
Core Agent-Ready Harness Engine (`MdlHarness`) for cross-architecture MDL workflows.

Every public method returns a deterministic, JSON-serializable envelope:
  {
    "ok": bool,
    "action": str,
    "timing_ms": {"total": float, ...},
    "data": {...},            # present on ok=True (optional context on failure)
    "error": {                # present on ok=False
      "code": str,
      "exit_code": int,       # 2=arg, 3=build, 4=device, 5=conflict
      "message": str,
      "next_action": str,
      "details": {...}
    }
  }
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .dict_codec import DEFAULT_DICT_PATH, DictCodec, DictError, format_u32_hex
from .targets import MDL_ARCH_ARMV7M, TargetProfile, get_target, list_targets, probe_toolchain
from .transport import (
    DeviceTransport,
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MockDeviceTransport,
    RES_KIND_IDS,
    TransportError,
    build_synthetic_mdl_image,
    classify_transport,
    is_synthetic_allowed_transport,
    parse_mdl_image,
    transport_open_telemetry,
)

HERE = Path(__file__).resolve().parent
TOOLS_DIR = HERE.parent
MDL_ROOT = TOOLS_DIR.parent

# Reuse mdl/tools/packer.py directly (zero duplicate ELF/manifest logic)
_packer_spec = importlib.util.spec_from_file_location("mdl_packer", TOOLS_DIR / "packer.py")
assert _packer_spec is not None and _packer_spec.loader is not None
mdl_packer = importlib.util.module_from_spec(_packer_spec)
_packer_spec.loader.exec_module(mdl_packer)

# Reuse mdl/tools/mock_host/run.py in-process (avoids repeated Python subprocess startup)
_mock_host_path = TOOLS_DIR / "mock_host" / "run.py"
mdl_mock_host: Any = None
if _mock_host_path.is_file():
    _mock_spec = importlib.util.spec_from_file_location("mdl_mock_host_runner", _mock_host_path)
    if _mock_spec is not None and _mock_spec.loader is not None:
        _mock_mod = importlib.util.module_from_spec(_mock_spec)
        sys.modules[_mock_spec.name] = _mock_mod
        _mock_spec.loader.exec_module(_mock_mod)
        mdl_mock_host = _mock_mod


def _ms(elapsed_s: float) -> float:
    return round(elapsed_s * 1000.0, 3)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 3)
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)
    return round(val, 3)


def _ok_resp(action: str, data: dict[str, Any], timing_ms: dict[str, float]) -> dict[str, Any]:
    return {
        "ok": True,
        "action": action,
        "timing_ms": timing_ms,
        "data": data,
    }


def _err_resp(
    action: str,
    *,
    code: str,
    message: str,
    next_action: str,
    exit_code: int,
    timing_ms: dict[str, float],
    details: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "action": action,
        "timing_ms": timing_ms,
        "error": {
            "code": code,
            "exit_code": exit_code,
            "message": message,
            "next_action": next_action,
            "details": details or {},
        },
    }
    if data is not None:
        out["data"] = data
    return out


def _extract_source_annotations(source_text: str) -> dict[str, Any]:
    """Extract optional /* @mdl_meta {...} */ JSON and MDL_MODULE_* declarations from C source."""
    info: dict[str, Any] = {"meta": None, "name": None, "cmd_name": "", "resources": [], "events": None}

    # /* @mdl_meta { ... } */
    m_meta = re.search(r"@mdl_meta\s*(\{.*?\})\s*\*/", source_text, re.S)
    if m_meta:
        try:
            info["meta"] = json.loads(m_meta.group(1))
        except json.JSONDecodeError:
            info["meta_parse_error"] = "Invalid JSON inside /* @mdl_meta ... */ comment"

    m_name = re.search(r'MDL_MODULE_NAME\s*\(\s*"([^"]+)"\s*\)', source_text)
    if m_name:
        info["name"] = m_name.group(1)

    m_cmd = re.search(r'MDL_MODULE_COMMAND\s*\(\s*"([^"]+)"\s*\)', source_text)
    if m_cmd:
        info["cmd_name"] = m_cmd.group(1)

    m_evt = re.search(r"MDL_MODULE_EVENTS\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", source_text)
    if m_evt:
        info["events"] = {"queue_depth": int(m_evt.group(1)), "declared_rate_hz": int(m_evt.group(2))}

    m_res = re.search(r"MDL_MODULE_RESOURCES\s*\((.*?)\)\s*;", source_text, re.S)
    if m_res:
        body = m_res.group(1)
        for kind_tok, id_tok in re.findall(
            r"MDL_RES_(GPIO_IRQ|GPIO|I2C|UART|TIMER|ADC|SPI)\s*\(\s*(\d+)", body
        ):
            kind = "GPIO" if kind_tok == "GPIO_IRQ" else kind_tok
            edge = 1 if kind_tok == "GPIO_IRQ" else 0
            info["resources"].append(
                {
                    "kind_id": RES_KIND_IDS[kind],
                    "kind": kind,
                    "id": int(id_tok),
                    "edge": edge,
                }
            )
    return info


class MdlHarness:
    """High-level cross-architecture MDL Harness engine shared by CLI, Python API, and MCP."""

    def __init__(
        self,
        transport: DeviceTransport | None = None,
        *,
        dict_path: Path | str | None = None,
        dict_codec: DictCodec | None = None,
    ) -> None:
        self.transport = transport
        self.dict_codec = dict_codec or DictCodec.load(dict_path or DEFAULT_DICT_PATH)

    def _require_transport(self, action: str, t0: float) -> DeviceTransport | dict[str, Any]:
        if self.transport is None:
            return _err_resp(
                action,
                code="no_transport",
                message="No device transport configured for this harness operation.",
                next_action="Pass --port <COMx> for hardware or --mock for offline simulation.",
                exit_code=EXIT_ARG_ERROR,
                timing_ms={"total": _ms(time.perf_counter() - t0)},
            )
        return self.transport

    # ---- Targets & Dictionary info ----

    def targets_info(self, *, probe: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        items = list_targets(probe=probe)
        return _ok_resp(
            "targets",
            {"targets": items, "dict": self.dict_codec.info()},
            {"total": _ms(time.perf_counter() - t0)},
        )

    # ---- Inspect (zero-local-cache full device panorama) ----

    def inspect(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("inspect", t0)
        if isinstance(dev, dict):
            return dev

        t_q0 = time.perf_counter()
        try:
            raw = dev.inspect()
        except TransportError as exc:
            return _err_resp(
                "inspect",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms={"query_device": _ms(time.perf_counter() - t_q0), "total": _ms(time.perf_counter() - t0)},
                details=exc.details,
            )
        t_q = time.perf_counter() - t_q0

        t_d0 = time.perf_counter()
        arch_info = self.dict_codec.expand_arch(int(raw.get("arch_id", 0)))
        board_info = self.dict_codec.expand_board(int(raw.get("board_id", 0)))

        all_warnings: list[dict[str, Any]] = []
        if not arch_info["known"]:
            all_warnings.append(
                {
                    "code": "unknown_arch_id",
                    "severity": "warning",
                    "message": f"Unknown arch_id={arch_info['id']} reported by device; raw ID preserved.",
                    "next_action": "Update mdl/spec/dict_v1.json with this architecture.",
                }
            )
        if not board_info["known"]:
            all_warnings.append(
                {
                    "code": "unknown_board_id",
                    "severity": "warning",
                    "message": f"Unknown board_id={board_info['id']} reported by device; raw ID preserved.",
                    "next_action": "Update mdl/spec/dict_v1.json with this board profile.",
                }
            )

        modules: list[dict[str, Any]] = []
        slots_summary: list[dict[str, Any]] = []
        for s in raw.get("slots", []):
            state = s.get("state", "empty")
            if state == "empty":
                slots_summary.append({"slot": s.get("slot"), "state": "empty"})
                continue

            live_params = s.get("live_params") or {}
            meta_src = s.get("dict_meta_hex") or s.get("dict_meta")
            expanded_meta: dict[str, Any] | None = None
            if meta_src:
                try:
                    expanded_meta = self.dict_codec.expand_meta(meta_src, live_params=live_params)
                    for w in expanded_meta.get("dict_warnings", []):
                        w_copy = dict(w)
                        w_copy["module"] = s.get("name")
                        all_warnings.append(w_copy)
                except DictError as exc:
                    all_warnings.append(
                        {
                            "code": "dict_decode_error",
                            "severity": "warning",
                            "module": s.get("name"),
                            "message": f"Could not decode compact metadata for '{s.get('name')}': {exc}",
                            "next_action": "Inspect raw dict_meta bytes on the device.",
                        }
                    )

            mod_entry: dict[str, Any] = {
                "slot": s.get("slot"),
                "state": state,
                "name": s.get("name", ""),
                "version": expanded_meta["module_version"] if expanded_meta else None,
                "crc32": s.get("crc32"),
                "text_addr": s.get("text_addr"),
                "persisted": bool(s.get("persisted", False)),
                "cmd_name": s.get("cmd_name"),
                "category": expanded_meta["category"] if expanded_meta else None,
                "role": expanded_meta["role"] if expanded_meta else None,
                "summary": expanded_meta["summary"] if expanded_meta else f"Module '{s.get('name', '')}' (no dict metadata)",
                "capabilities": expanded_meta["capabilities"] if expanded_meta else [],
                "capability_keys": expanded_meta["capability_keys"] if expanded_meta else [],
                "params": expanded_meta["params"] if expanded_meta else [],
                "resources": s.get("resources", []),
                "memory_usage": s.get("memory_usage", {}),
                "sizes": s.get("sizes", {}),
                "events": s.get("events", {}),
                "dict_status": expanded_meta["dict_status"] if expanded_meta else "none",
                "dict_warnings": expanded_meta["dict_warnings"] if expanded_meta else [],
                "unknown_ids": expanded_meta["unknown_ids"] if expanded_meta else None,
                "raw_compact_meta": expanded_meta["raw_compact"] if expanded_meta else None,
            }
            modules.append(mod_entry)
            slots_summary.append(
                {
                    "slot": s.get("slot"),
                    "state": state,
                    "name": mod_entry["name"],
                    "summary": mod_entry["summary"],
                    "persisted": mod_entry["persisted"],
                }
            )

        mem_regions = raw.get("memory_regions", {})
        ram_total = sum(
            int(r["total_bytes"]) for r in mem_regions.values() if not r.get("persistent", False)
        )
        ram_used = sum(
            int(r["used_bytes"]) for r in mem_regions.values() if not r.get("persistent", False)
        )
        ram_free = sum(
            int(r["free_bytes"]) for r in mem_regions.values() if not r.get("persistent", False)
        )

        raw_persisted = raw.get("persisted_modules")
        persisted_reported = raw_persisted is not None
        persisted_list = list(raw_persisted) if persisted_reported else []
        ram_by_name = {m["name"]: m for m in modules}
        for pm in persisted_list:
            pname = str(pm.get("name", ""))
            if not pname:
                continue
            if pname not in ram_by_name:
                all_warnings.append(
                    {
                        "code": "flash_unloaded_shadow",
                        "severity": "warning",
                        "module": pname,
                        "message": (
                            f"Module '{pname}' ({pm.get('stored_bytes', 0)}B) is persisted in Flash "
                            f"but not loaded in RAM; it will auto-restore on reboot."
                        ),
                        "next_action": f"Run `unload {pname} --forget` to remove it from Flash, or reboot to restore.",
                    }
                )
            elif not ram_by_name[pname].get("persisted", False):
                all_warnings.append(
                    {
                        "code": "ram_flash_diverged",
                        "severity": "warning",
                        "module": pname,
                        "message": (
                            f"Module '{pname}' in RAM is ephemeral (persist=False) while an older copy "
                            f"(crc={pm.get('crc32')}) remains in Flash; reboot will revert to Flash."
                        ),
                        "next_action": f"Re-push '{pname}' with `--persist` to commit to Flash, or run `unload {pname} --forget`.",
                    }
                )

        t_d = time.perf_counter() - t_d0
        timing = {
            "query_device": _ms(t_q),
            "dict_expand": _ms(t_d),
            "total": _ms(time.perf_counter() - t0),
        }

        data = {
            "device": {
                "transport": raw.get("transport"),
                "target": raw.get("target_name"),
                "chip": raw.get("chip"),
                "board": board_info,
                "arch": arch_info,
                "abi_ver": raw.get("abi_ver"),
                "firmware_build": raw.get("firmware_build"),
                "app_elf_sha256": raw.get("app_elf_sha256"),
                "safe_boot": raw.get("safe_boot"),
                "auto_restore": raw.get("auto_restore"),
                "persist_write": raw.get("persist_write"),
                "named_unload_supported": raw.get("named_unload_supported"),
                "uptime_ms": raw.get("uptime_ms"),
                "max_slots": raw.get("max_slots"),
                "active_slots": len(modules),
                "free_slots": max(0, int(raw.get("max_slots", 0)) - len(modules)),
                "local_dict_ver": self.dict_codec.dict_ver,
                "local_dict_crc32": format_u32_hex(self.dict_codec.dict_crc32),
            },
            "memory": {
                "regions": mem_regions,
                "ram_totals": {
                    "total_bytes": ram_total,
                    "used_bytes": ram_used,
                    "free_bytes": ram_free,
                },
            },
            "slots": slots_summary,
            "modules": modules,
            "persisted_modules": persisted_list,
            "persisted_modules_reported": persisted_reported,
            "persist_bank": raw.get("persist_bank"),
            "warnings": all_warnings,
            "fault": raw.get("fault"),
        }
        return _ok_resp("inspect", data, timing)

    # ---- Check (offline compile + pack + dict encode & validation) ----

    def _resolve_input(
        self,
        source_or_dir: str | Path,
        *,
        is_inline_source: bool = False,
        name: str | None = None,
        meta: dict[str, Any] | None = None,
        meta_file: str | Path | None = None,
    ) -> dict[str, Any]:
        """Normalize file/dir/inline input into source or prebuilt .mdl + metadata."""
        explicit_meta = dict(meta) if meta is not None else None
        if meta_file is not None:
            mp = Path(meta_file)
            if not mp.is_file():
                raise ValueError(f"Metadata file not found: {mp}")
            explicit_meta = json.loads(mp.read_text(encoding="utf-8"))

        if is_inline_source:
            src_text = str(source_or_dir)
            ann = _extract_source_annotations(src_text)
            if "meta_parse_error" in ann:
                raise ValueError(ann["meta_parse_error"])
            final_meta = explicit_meta or ann["meta"] or {}
            mod_name = name or ann["name"] or "inline_mdl"
            return {
                "kind": "c_source",
                "source_text": src_text,
                "source_path": None,
                "name": mod_name,
                "meta": final_meta,
                "annotations": ann,
            }

        p = Path(source_or_dir)
        if not p.exists():
            raise FileNotFoundError(f"Input path does not exist: {p}")

        if p.is_dir():
            # Look for module.c or single *.c file, plus optional mdl_meta.json
            c_file = p / "module.c"
            if not c_file.is_file():
                cands = sorted(p.glob("*.c"))
                if len(cands) == 1:
                    c_file = cands[0]
                else:
                    raise FileNotFoundError(
                        f"Directory {p} has no module.c (found {len(cands)} .c files)."
                    )
            if explicit_meta is None:
                for mf in (p / "mdl_meta.json", p / "meta.json"):
                    if mf.is_file():
                        explicit_meta = json.loads(mf.read_text(encoding="utf-8"))
                        break
            src_text = c_file.read_text(encoding="utf-8")
            ann = _extract_source_annotations(src_text)
            if "meta_parse_error" in ann:
                raise ValueError(ann["meta_parse_error"])
            final_meta = explicit_meta or ann["meta"] or {}
            mod_name = name or ann["name"] or p.name
            return {
                "kind": "c_source",
                "source_text": src_text,
                "source_path": c_file,
                "name": mod_name,
                "meta": final_meta,
                "annotations": ann,
            }

        if p.suffix.lower() == ".mdl":
            if explicit_meta is None:
                sidecar = p.with_suffix(".meta.json")
                if sidecar.is_file():
                    explicit_meta = json.loads(sidecar.read_text(encoding="utf-8"))
            return {
                "kind": "prebuilt_mdl",
                "mdl_bytes": p.read_bytes(),
                "source_path": p,
                "name": name or p.stem,
                "meta": explicit_meta or {},
                "annotations": {},
            }

        if p.suffix.lower() == ".c":
            src_text = p.read_text(encoding="utf-8")
            ann = _extract_source_annotations(src_text)
            if "meta_parse_error" in ann:
                raise ValueError(ann["meta_parse_error"])
            if explicit_meta is None:
                for mf in (p.parent / "mdl_meta.json", p.with_suffix(".meta.json")):
                    if mf.is_file():
                        explicit_meta = json.loads(mf.read_text(encoding="utf-8"))
                        break
            final_meta = explicit_meta or ann["meta"] or {}
            default_name = p.parent.name if p.stem == "module" else p.stem
            mod_name = name or ann["name"] or default_name
            return {
                "kind": "c_source",
                "source_text": src_text,
                "source_path": p,
                "name": mod_name,
                "meta": final_meta,
                "annotations": ann,
            }

        raise ValueError(f"Unsupported input file type '{p.suffix}' for {p}. Expected .c, directory, or .mdl.")

    def check(
        self,
        source_or_dir: str | Path,
        target: str = "at32f435",
        *,
        name: str | None = None,
        meta: dict[str, Any] | None = None,
        meta_file: str | Path | None = None,
        is_inline_source: bool = False,
        run_mock: bool = False,
        synthetic: bool = False,
        extra_mem: dict[str, int] | None = None,
        against_device: bool = False,
        keep_dir: Path | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        timing: dict[str, float] = {}

        # 1. Resolve target profile
        try:
            profile: TargetProfile = get_target(target)
        except KeyError as exc:
            return _err_resp(
                "check",
                code="unknown_target",
                message=str(exc),
                next_action="Pass --target at32f435 or --target esp32s31 (run `targets` to list profiles).",
                exit_code=EXIT_ARG_ERROR,
                timing_ms={"total": _ms(time.perf_counter() - t0)},
            )

        # 2. Prepare input & metadata
        t_prep0 = time.perf_counter()
        try:
            inp = self._resolve_input(
                source_or_dir,
                is_inline_source=is_inline_source,
                name=name,
                meta=meta,
                meta_file=meta_file,
            )
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            return _err_resp(
                "check",
                code="invalid_input",
                message=str(exc),
                next_action="Provide a valid module.c path, module directory, .mdl file, or inline C source.",
                exit_code=EXIT_ARG_ERROR,
                timing_ms={"prepare": _ms(time.perf_counter() - t_prep0), "total": _ms(time.perf_counter() - t0)},
            )
        timing["prepare"] = _ms(time.perf_counter() - t_prep0)

        # 3. Encode & verify compact dictionary metadata
        t_dict0 = time.perf_counter()
        raw_meta = inp["meta"]
        try:
            dict_meta_bytes = self.dict_codec.encode_binary(raw_meta, allow_unknown=False)
            dict_meta_expanded = self.dict_codec.expand_meta(dict_meta_bytes)
        except DictError as exc:
            return _err_resp(
                "check",
                code="dict_meta_error",
                message=f"Dictionary metadata validation failed: {exc}",
                next_action="Check category/role/capabilities/param_defs against mdl/spec/dict_v1.json.",
                exit_code=EXIT_BUILD_ERROR,
                timing_ms={
                    **timing,
                    "dict_encode": _ms(time.perf_counter() - t_dict0),
                    "total": _ms(time.perf_counter() - t0),
                },
            )
        timing["dict_encode"] = _ms(time.perf_counter() - t_dict0)

        diagnostics: list[str] = []
        image_bytes: bytes
        build_mode: str
        mdl_path: Path | None = None

        # 4. Build / validate .mdl artifact
        if inp["kind"] == "prebuilt_mdl":
            t_p0 = time.perf_counter()
            image_bytes = inp["mdl_bytes"]
            try:
                manifest = parse_mdl_image(image_bytes)
            except TransportError as exc:
                return _err_resp(
                    "check",
                    code=exc.code,
                    message=exc.message,
                    next_action=exc.next_action,
                    exit_code=exc.exit_code,
                    timing_ms={**timing, "pack": _ms(time.perf_counter() - t_p0), "total": _ms(time.perf_counter() - t0)},
                )
            if manifest["arch"] != profile.arch_id:
                return _err_resp(
                    "check",
                    code="arch_mismatch",
                    message=(
                        f"Prebuilt .mdl targets arch={manifest['arch']}, but check target "
                        f"'{profile.name}' requires arch={profile.arch_id} ({profile.arch_name})."
                    ),
                    next_action=f"Pass --target matching arch={manifest['arch']} or rebuild for '{profile.name}'.",
                    exit_code=EXIT_BUILD_ERROR,
                    timing_ms={**timing, "pack": _ms(time.perf_counter() - t_p0), "total": _ms(time.perf_counter() - t0)},
                )
            build_mode = "prebuilt_mdl"
            mdl_path = inp["source_path"]
            timing["pack"] = _ms(time.perf_counter() - t_p0)
        elif synthetic:
            # Offline synthetic cross-arch .mdl builder (exact 96B header + CRC32 + annotations)
            t_s0 = time.perf_counter()
            ann = inp["annotations"]
            ev = ann.get("events") or {}
            src_len = len(inp["source_text"].encode("utf-8"))
            image_bytes = build_synthetic_mdl_image(
                name=inp["name"],
                arch=profile.arch_id,
                abi_ver=profile.abi_ver,
                text_size=max(512, min(profile.text_region_size, ((src_len + 255) // 256) * 256)),
                data_size=128,
                bss_size=64,
                cmd_name=ann.get("cmd_name", ""),
                resources=ann.get("resources", []),
                evt_queue_depth=int(ev.get("queue_depth", 0)),
                evt_rate_hz=int(ev.get("declared_rate_hz", 0)),
            )
            manifest = parse_mdl_image(image_bytes)
            build_mode = "synthetic_mock"
            if keep_dir is not None:
                keep_dir.mkdir(parents=True, exist_ok=True)
                mdl_path = keep_dir / f"{inp['name']}.mdl"
                mdl_path.write_bytes(image_bytes)
            timing["compile"] = 0.0
            timing["pack"] = _ms(time.perf_counter() - t_s0)
        else:
            # Real cross-compilation path
            t_probe0 = time.perf_counter()
            probe = probe_toolchain(profile, query_version=True)
            timing["toolchain_probe"] = _ms(time.perf_counter() - t_probe0)
            if not probe["found"] or not probe["runnable"]:
                return _err_resp(
                    "check",
                    code="toolchain_unavailable",
                    message=(
                        f"Toolchain '{profile.toolchain.gcc_name}' for target '{profile.name}' "
                        f"is not runnable ({probe.get('probe_error') or 'not found'})."
                    ),
                    next_action=probe["next_action"]
                    or f"Install {profile.toolchain.gcc_name} or pass --synthetic for offline verification.",
                    exit_code=EXIT_BUILD_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                    details={"toolchain_probe": probe},
                )

            work = Path(keep_dir) if keep_dir else Path(tempfile.mkdtemp(prefix="mdl_harness_"))
            work.mkdir(parents=True, exist_ok=True)
            src_file = work / "module.c"
            src_file.write_text(inp["source_text"], encoding="utf-8")
            inc_flags = [
                "-I", str(MDL_ROOT / "host"),
                "-I", str(MDL_ROOT / "core"),
                "-I", str(MDL_ROOT / "spec"),
            ]

            if run_mock:
                t_m0 = time.perf_counter()
                if mdl_mock_host is not None:
                    try:
                        mres = mdl_mock_host.run_mock_host(src_file)
                    except SystemExit as exc:
                        return _err_resp(
                            "check",
                            code="mock_host_failed",
                            message=str(exc) or "mock_host failed",
                            next_action="Fix the native logic/ASan error reported by mock_host before cross-compiling.",
                            exit_code=EXIT_BUILD_ERROR,
                            timing_ms={**timing, "mock_host": _ms(time.perf_counter() - t_m0), "total": _ms(time.perf_counter() - t0)},
                        )
                    if mres.returncode != 0:
                        return _err_resp(
                            "check",
                            code="mock_host_failed",
                            message=(mres.stdout + mres.stderr).strip() or "mock_host failed",
                            next_action="Fix the native logic/ASan error reported by mock_host before cross-compiling.",
                            exit_code=EXIT_BUILD_ERROR,
                            timing_ms={**timing, "mock_host": _ms(time.perf_counter() - t_m0), "total": _ms(time.perf_counter() - t0)},
                        )
                    if mres.timed_out:
                        diagnostics.append("mock_host timed out (resident module; skipped)")
                timing["mock_host"] = _ms(time.perf_counter() - t_m0)

            gcc = probe["compiler_path"]
            obj_file = work / "module.o"
            t_c0 = time.perf_counter()
            cproc = subprocess.run(
                [gcc, *profile.toolchain.cflags, *inc_flags, "-c", str(src_file), "-o", str(obj_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            timing["compile"] = _ms(time.perf_counter() - t_c0)
            if cproc.returncode != 0:
                return _err_resp(
                    "check",
                    code="compile_error",
                    message=cproc.stderr.strip() or f"{gcc} failed with code {cproc.returncode}",
                    next_action="Fix the C compiler error(s) in module source and re-run check().",
                    exit_code=EXIT_BUILD_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                )
            if cproc.stderr.strip():
                diagnostics.append(cproc.stderr.strip())

            so_file = work / "module.so"
            t_l0 = time.perf_counter()
            lproc = subprocess.run(
                [gcc, *profile.toolchain.ldflags, str(obj_file), "-o", str(so_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            timing["link"] = _ms(time.perf_counter() - t_l0)
            if lproc.returncode != 0:
                return _err_resp(
                    "check",
                    code="link_error",
                    message=lproc.stderr.strip() or "Link failed",
                    next_action="Ensure module calls only host_api_t functions (no libc symbols like printf).",
                    exit_code=EXIT_BUILD_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                )

            if not profile.native_packer_supported:
                return _err_resp(
                    "check",
                    code="packer_arch_pending",
                    message=(
                        f"Cross-compile & link succeeded for '{profile.name}' ({so_file}), "
                        f"but mdl/tools/packer.py currently packs ARM R_ARM_RELATIVE only "
                        f"(R_RISCV_RELATIVE packing is tracked under maintain.md X1)."
                    ),
                    next_action="Use --synthetic to verify RV32 metadata/transport flows or provide a prebuilt RV32 .mdl.",
                    exit_code=EXIT_BUILD_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                    details={"elf_so": str(so_file)},
                )

            t_p0 = time.perf_counter()
            mdl_path = work / "module.mdl"
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    mdl_packer.pack(
                        so_file,
                        mdl_path,
                        abi_ver=profile.abi_ver,
                        arch=profile.arch_id,
                        name_hint=inp["name"],
                        text_region_size=profile.text_region_size,
                        data_region_size=profile.data_region_size,
                    )
                if buf.getvalue().strip():
                    diagnostics.append(buf.getvalue().strip())
                image_bytes = mdl_path.read_bytes()
                manifest = parse_mdl_image(image_bytes)
            except mdl_packer.PackError as exc:
                msg = str(exc)
                is_conflict = any(w in msg.lower() for w in ("held by", "cannot claim", "conflict"))
                return _err_resp(
                    "check",
                    code="resource_conflict" if is_conflict else "pack_error",
                    message=msg,
                    next_action=(
                        "Resolve the pin/resource conflict in MDL_MODULE_RESOURCES()."
                        if is_conflict
                        else "Fix ABI/size/event declaration issue reported by packer.py."
                    ),
                    exit_code=EXIT_CONFLICT_ERROR if is_conflict else EXIT_BUILD_ERROR,
                    timing_ms={**timing, "pack": _ms(time.perf_counter() - t_p0), "total": _ms(time.perf_counter() - t0)},
                )
            timing["pack"] = _ms(time.perf_counter() - t_p0)
            build_mode = "real_toolchain"

        # 5. Optional live-device compatibility precheck
        device_check: dict[str, Any] | None = None
        if against_device:
            t_dc0 = time.perf_counter()
            insp = self.inspect()
            timing["device_check"] = _ms(time.perf_counter() - t_dc0)
            if not insp["ok"]:
                return _err_resp(
                    "check",
                    code=insp["error"]["code"],
                    message=f"against_device failed: {insp['error']['message']}",
                    next_action=insp["error"]["next_action"],
                    exit_code=insp["error"]["exit_code"],
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                )
            dev_info = insp["data"]["device"]
            if int(dev_info["abi_ver"]) != int(manifest["abi_ver"]):
                return _err_resp(
                    "check",
                    code="abi_mismatch",
                    message=(
                        f"Device runs ABI v{dev_info['abi_ver']}, module targets ABI v{manifest['abi_ver']}."
                    ),
                    next_action="Rebuild module against matching HOST_API_ABI_VERSION.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                )
            if int(dev_info["arch"]["id"]) != int(manifest["arch"]):
                return _err_resp(
                    "check",
                    code="arch_mismatch",
                    message=(
                        f"Device arch is {dev_info['arch']['key']} ({dev_info['arch']['id']}), "
                        f"module targets arch={manifest['arch']}."
                    ),
                    next_action=f"Re-run check/push with --target {dev_info['target']}.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms={**timing, "total": _ms(time.perf_counter() - t0)},
                )
            will_replace = any(m["name"] == inp["name"] for m in insp["data"]["modules"])
            device_check = {
                "ok": True,
                "device_target": dev_info["target"],
                "device_abi_ver": dev_info["abi_ver"],
                "will_replace": will_replace,
            }

        timing["total"] = _ms(time.perf_counter() - t0)
        data: dict[str, Any] = {
            "name": inp["name"],
            "target": profile.name,
            "arch_id": profile.arch_id,
            "arch_name": profile.arch_name,
            "build_mode": build_mode,
            "mdl_path": str(mdl_path) if mdl_path else None,
            "manifest": manifest,
            "dict_meta_size_bytes": len(dict_meta_bytes),
            "dict_meta_hex": dict_meta_bytes.hex(),
            "dict_meta_expanded": dict_meta_expanded,
            "extra_mem": extra_mem or {},
            "diagnostics": diagnostics,
            "device_check": device_check,
            "_image_bytes_len": len(image_bytes),
        }
        # Attach raw bytes in an internal helper field only via check_with_artifact when called by push
        self._last_checked_image = image_bytes
        self._last_checked_meta = dict_meta_bytes
        return _ok_resp("check", data, timing)

    # ---- Push (check -> transfer -> verify) ----

    @staticmethod
    def _neighbor_map(insp_data: dict[str, Any], exclude_name: str | None) -> dict[str, tuple[Any, Any, Any]]:
        return {
            m["name"]: (m.get("state"), m.get("crc32"), m.get("text_addr"))
            for m in insp_data.get("modules", [])
            if m.get("name") and m["name"] != exclude_name
        }

    def push(
        self,
        source_or_dir: str | Path,
        target: str | None = None,
        *,
        name: str | None = None,
        persist: bool = False,
        meta: dict[str, Any] | None = None,
        meta_file: str | Path | None = None,
        is_inline_source: bool = False,
        run_mock: bool = False,
        synthetic: bool = False,
        extra_mem: dict[str, int] | None = None,
        one_shot: bool = False,
        completion_marker: str | None = None,
        pre_transfer_hook: Any | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("push", t0)
        if isinstance(dev, dict):
            return dev

        # Strict boundary: synthetic images are NEVER permitted on physical serial or unknown transports.
        if synthetic and not is_synthetic_allowed_transport(dev):
            tele = transport_open_telemetry(dev)
            return _err_resp(
                "push",
                code="synthetic_forbidden_on_serial",
                message=(
                    f"Refusing to push synthetic .mdl image over transport class "
                    f"'{tele['transport_class']}'; synthetic images are restricted to offline "
                    f"mock or in-memory simulated transports."
                ),
                next_action="Remove --synthetic to build with the real target toolchain, or use --mock.",
                exit_code=EXIT_ARG_ERROR,
                timing_ms={"total": _ms(time.perf_counter() - t0)},
                details={
                    "device_send_attempted": False,
                    **tele,
                },
            )

        # Determine target & pre-push baseline.
        # When `target` is explicitly supplied, run local pre-flight check() (including
        # mock_host & compile/pack) FIRST so mock/build failures NEVER touch the device.
        pre_insp: dict[str, Any] | None = None
        pre_inspect_ms: float | None = None
        has_mock_fault = isinstance(dev, MockDeviceTransport) and bool(getattr(dev, "_injected_faults", None))

        resolved_target = target
        if resolved_target is None:
            if not has_mock_fault:
                t_pre0 = time.perf_counter()
                pre_insp = self.inspect()
                pre_inspect_ms = _ms(time.perf_counter() - t_pre0)
                if not pre_insp["ok"] and not isinstance(dev, MockDeviceTransport):
                    return _err_resp(
                        "push",
                        code=pre_insp["error"]["code"],
                        message=f"Pre-push device inspect failed (device untouched): {pre_insp['error']['message']}",
                        next_action=pre_insp["error"]["next_action"],
                        exit_code=pre_insp["error"]["exit_code"],
                        timing_ms={"pre_inspect": pre_inspect_ms, "total": _ms(time.perf_counter() - t0)},
                        details={**(pre_insp["error"].get("details") or {}), "device_send_attempted": False},
                    )
            if isinstance(dev, MockDeviceTransport):
                resolved_target = dev.profile.name
            elif pre_insp and pre_insp["ok"] and pre_insp["data"]["device"].get("target"):
                resolved_target = pre_insp["data"]["device"]["target"]
            else:
                resolved_target = "at32f435"

        # 1. Pre-flight check (mock_host + compile + link + pack; NEVER sends if check fails)
        chk = self.check(
            source_or_dir,
            resolved_target,
            name=name,
            meta=meta,
            meta_file=meta_file,
            is_inline_source=is_inline_source,
            run_mock=run_mock,
            synthetic=synthetic,
            extra_mem=extra_mem,
            against_device=False,
        )
        chk_t = chk.get("timing_ms") or {}
        if not chk["ok"]:
            fail_timing: dict[str, float] = {
                "check": chk_t.get("total", 0.0),
                "total": _ms(time.perf_counter() - t0),
            }
            if pre_inspect_ms is not None:
                fail_timing["pre_inspect"] = pre_inspect_ms
            for k in ("prepare", "dict_encode", "toolchain_probe", "mock_host", "compile", "link", "pack"):
                if k in chk_t:
                    fail_timing[k] = chk_t[k]
            return _err_resp(
                "push",
                code=chk["error"]["code"],
                message=f"Pre-push check failed (device untouched): {chk['error']['message']}",
                next_action=chk["error"]["next_action"],
                exit_code=chk["error"]["exit_code"],
                timing_ms=fail_timing,
                details={**(chk["error"].get("details") or {}), "device_send_attempted": False},
            )

        # Capture pre-push neighbor baseline after local check succeeded (when not already captured)
        if pre_insp is None and not has_mock_fault:
            t_pre0 = time.perf_counter()
            pre_insp = self.inspect()
            pre_inspect_ms = _ms(time.perf_counter() - t_pre0)
            if not pre_insp["ok"] and not isinstance(dev, MockDeviceTransport):
                fail_timing = {
                    "check": chk_t.get("total", 0.0),
                    "pre_inspect": pre_inspect_ms,
                    "total": _ms(time.perf_counter() - t0),
                }
                for k in ("prepare", "dict_encode", "toolchain_probe", "mock_host", "compile", "link", "pack"):
                    if k in chk_t:
                        fail_timing[k] = chk_t[k]
                return _err_resp(
                    "push",
                    code=pre_insp["error"]["code"],
                    message=f"Pre-push device inspect failed (device untouched): {pre_insp['error']['message']}",
                    next_action=pre_insp["error"]["next_action"],
                    exit_code=pre_insp["error"]["exit_code"],
                    timing_ms=fail_timing,
                    details={**(pre_insp["error"].get("details") or {}), "device_send_attempted": False},
                )

        image_bytes = self._last_checked_image
        dict_meta_bytes = self._last_checked_meta
        mod_name = chk["data"]["name"]
        expected_crc = str(chk["data"]["manifest"].get("crc32") or "").upper()
        before_neighbors = (
            self._neighbor_map(pre_insp["data"], mod_name)
            if pre_insp and pre_insp["ok"]
            else None
        )

        # Optional caller pre-transfer safety gate (e.g., continuous watch identity/ownership check).
        # Runs strictly BEFORE dev.push() sends any bytes to the device.
        if pre_transfer_hook is not None and pre_insp is not None and pre_insp.get("ok"):
            hook_verdict = pre_transfer_hook(pre_insp["data"], mod_name)
            if hook_verdict is not None:
                h_ok, h_code, h_msg = hook_verdict
                if not h_ok:
                    fail_timing = {
                        "check": chk_t.get("total", 0.0),
                        "total": _ms(time.perf_counter() - t0),
                    }
                    if pre_inspect_ms is not None:
                        fail_timing["pre_inspect"] = pre_inspect_ms
                    for k in ("prepare", "dict_encode", "toolchain_probe", "mock_host", "compile", "link", "pack"):
                        if k in chk_t:
                            fail_timing[k] = chk_t[k]
                    return _err_resp(
                        "push",
                        code=str(h_code),
                        message=str(h_msg),
                        next_action="Inspect target device identity, ownership, and persisted store before retrying.",
                        exit_code=EXIT_CONFLICT_ERROR if "ownership" in str(h_code) else EXIT_DEVICE_ERROR,
                        timing_ms=fail_timing,
                        details={"device_send_attempted": False, "safety_gate_blocked": True},
                    )

        def _base_stage_timing() -> dict[str, float]:
            t_out: dict[str, float] = {
                "prepare": chk_t.get("prepare", 0.0),
                "dict_encode": chk_t.get("dict_encode", 0.0),
                "compile": chk_t.get("compile", 0.0),
                "pack": chk_t.get("pack", 0.0),
            }
            if pre_inspect_ms is not None:
                t_out["pre_inspect"] = pre_inspect_ms
            if "toolchain_probe" in chk_t:
                t_out["toolchain_probe"] = chk_t["toolchain_probe"]
            if "mock_host" in chk_t:
                t_out["mock_host"] = chk_t["mock_host"]
            if "link" in chk_t:
                t_out["link"] = chk_t["link"]
            if "compile" in chk_t and "pack" in chk_t:
                t_out["compile_pack"] = round(
                    float(chk_t.get("compile", 0.0))
                    + float(chk_t.get("link", 0.0))
                    + float(chk_t.get("pack", 0.0)),
                    3,
                )
            return t_out

        # 2. Transfer to device (never automatically retried on failure/unknown outcome)
        t_tx0 = time.perf_counter()
        try:
            tx_res = dev.push(
                image_bytes,
                name=mod_name,
                persist=persist,
                dict_meta_bytes=dict_meta_bytes,
                extra_mem=extra_mem,
            )
        except TransportError as exc:
            tx_err_timing = _base_stage_timing()
            tx_err_timing["check"] = chk_t.get("total", 0.0)
            tx_err_timing["transfer"] = _ms(time.perf_counter() - t_tx0)
            err_tx_meta = (exc.details or {}).get("tx_timing_ms") if isinstance(exc.details, dict) else None
            if isinstance(err_tx_meta, dict):
                if err_tx_meta.get("send_ms") is not None:
                    tx_err_timing["send"] = float(err_tx_meta["send_ms"])
                if err_tx_meta.get("device_ack_ms") is not None:
                    tx_err_timing["device_ack"] = float(err_tx_meta["device_ack_ms"])
            tx_err_timing["total"] = _ms(time.perf_counter() - t0)
            return _err_resp(
                "push",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms=tx_err_timing,
                details={
                    **(exc.details or {}),
                    "device_send_attempted": True,
                    "ack_received": False,
                    "expected_crc32": expected_crc,
                    "build_mode": chk["data"]["build_mode"],
                },
            )
        t_tx = time.perf_counter() - t_tx0

        # 3. Strict post-push readback verification via zero-cache inspect()
        t_v0 = time.perf_counter()
        insp = self.inspect()
        t_v = time.perf_counter() - t_v0

        timing = _base_stage_timing()
        tx_timing = tx_res.get("tx_timing_ms") if isinstance(tx_res, dict) else None
        if isinstance(tx_timing, dict):
            if tx_timing.get("send_ms") is not None:
                timing["send"] = float(tx_timing["send_ms"])
            if tx_timing.get("device_ack_ms") is not None:
                timing["device_ack"] = float(tx_timing["device_ack_ms"])
        timing["transfer"] = _ms(t_tx)
        timing["verify"] = _ms(t_v)
        timing["total"] = _ms(time.perf_counter() - t0)

        if not insp["ok"]:
            return _err_resp(
                "push",
                code="outcome_unknown",
                message=(
                    f"Device accepted LOAD for '{mod_name}', but post-push inspect() failed: "
                    f"{insp['error']['message']}. Execution state is UNKNOWN."
                ),
                next_action="Do NOT blindly retry push. Run inspect() to verify whether the module is running.",
                exit_code=EXIT_DEVICE_ERROR,
                timing_ms=timing,
                details={"inspect_error": insp["error"], "outcome_unknown": True},
            )

        # Verify no pre-existing neighbor unexpectedly disappeared or mutated
        if before_neighbors is not None:
            after_neighbors = self._neighbor_map(insp["data"], mod_name)
            missing_nb = {k: v for k, v in before_neighbors.items() if k not in after_neighbors}
            changed_nb = {
                k: {"before": before_neighbors[k], "after": after_neighbors[k]}
                for k in before_neighbors
                if k in after_neighbors and after_neighbors[k] != before_neighbors[k]
            }
            if missing_nb or changed_nb:
                return _err_resp(
                    "push",
                    code="neighbor_changed",
                    message=(
                        f"Post-push verification detected unexpected neighbor changes while loading '{mod_name}': "
                        f"missing={sorted(missing_nb.keys())}, changed={sorted(changed_nb.keys())}."
                    ),
                    next_action="Inspect device slots and logs immediately; check for unexpected reset or slot clobber.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"missing_neighbors": missing_nb, "changed_neighbors": changed_nb},
                )

        verified_mod = next(
            (m for m in insp["data"]["modules"] if m["name"] == mod_name), None
        )

        if one_shot:
            recent_logs = dev.logs(50)
            marker_ok = (
                bool(completion_marker)
                and any(completion_marker in ln for ln in recent_logs)
            )
            if not marker_ok:
                return _err_resp(
                    "push",
                    code="missing_completion_proof",
                    message=(
                        f"One-shot module '{mod_name}' did not produce required completion marker "
                        f"{completion_marker!r} in device logs."
                    ),
                    next_action="Check device logs and supply a deterministic completion_marker.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"completion_marker": completion_marker, "recent_logs": recent_logs[-10:]},
                )
        else:
            if verified_mod is None:
                return _err_resp(
                    "push",
                    code="post_push_missing",
                    message=(
                        f"Device returned OK for '{mod_name}', but post-push inspect() shows "
                        f"'{mod_name}' is NOT present in active slots."
                    ),
                    next_action="Check device logs/fault record; do not treat push as succeeded.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"active_modules": [m["name"] for m in insp["data"]["modules"]]},
                )
            if str(verified_mod.get("state", "")).lower() != "running":
                return _err_resp(
                    "push",
                    code="post_push_not_running",
                    message=(
                        f"Module '{mod_name}' is present after push, but state is "
                        f"'{verified_mod.get('state')}' (expected 'running')."
                    ),
                    next_action="Inspect device fault telemetry and module_init() return value.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"module": verified_mod},
                )
            reported_crc = str(verified_mod.get("crc32") or "").strip().upper()
            if not expected_crc or not reported_crc or not reported_crc.startswith("0X") or len(reported_crc) != 10:
                return _err_resp(
                    "push",
                    code="outcome_unknown",
                    message=(
                        f"Module '{mod_name}' reports state='running', but device inspect() did not "
                        f"provide an unambiguous CRC32 identity (reported={reported_crc!r}, expected={expected_crc!r}). "
                        f"Cannot verify whether the newly pushed image is running."
                    ),
                    next_action="Upgrade device firmware to report per-slot crc32 or verify image identity manually.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={
                        "verified": False,
                        "outcome_unknown": True,
                        "reason": "missing_or_ambiguous_crc32",
                        "expected_crc32": expected_crc,
                        "reported_crc32": reported_crc or None,
                        "module": verified_mod,
                    },
                )
            if reported_crc != expected_crc:
                return _err_resp(
                    "push",
                    code="crc_mismatch_after_push",
                    message=(
                        f"Post-push CRC32 mismatch for '{mod_name}': device still reports "
                        f"{reported_crc}, expected {expected_crc} (stale image?)."
                    ),
                    next_action="Inspect device state and logs; replacement did not take effect.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"verified": False, "expected_crc32": expected_crc, "reported_crc32": reported_crc},
                )
            if persist:
                if not insp["data"].get("persisted_modules_reported"):
                    return _err_resp(
                        "push",
                        code="outcome_unknown",
                        message=(
                            f"Module '{mod_name}' was pushed with persist=True, but device inspect() "
                            f"omitted the persisted_modules manifest; Flash persistence cannot be verified."
                        ),
                        next_action="Upgrade firmware to report persisted_modules or inspect Flash bank manually.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={
                            "verified": False,
                            "outcome_unknown": True,
                            "reason": "missing_persisted_modules",
                            "expected_crc32": expected_crc,
                        },
                    )
                p_match = next(
                    (pm for pm in insp["data"]["persisted_modules"] if pm.get("name") == mod_name),
                    None,
                )
                if p_match is None:
                    return _err_resp(
                        "push",
                        code="persist_not_recorded",
                        message=(
                            f"Module '{mod_name}' pushed with persist=True, but is absent from "
                            f"device persisted_modules after readback."
                        ),
                        next_action="Inspect Flash persist store and retry after checking available bytes.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={"verified": False, "persisted_modules": insp["data"]["persisted_modules"]},
                    )
                p_crc = str(p_match.get("crc32") or "").strip().upper()
                if not p_crc or not p_crc.startswith("0X") or len(p_crc) != 10:
                    return _err_resp(
                        "push",
                        code="outcome_unknown",
                        message=(
                            f"Persisted Flash record for '{mod_name}' has missing/ambiguous CRC32 "
                            f"({p_crc!r}); persistence identity cannot be confirmed."
                        ),
                        next_action="Inspect Flash bank record and re-persist if needed.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={
                            "verified": False,
                            "outcome_unknown": True,
                            "reason": "missing_persisted_crc32",
                            "expected_crc32": expected_crc,
                            "persisted_record": p_match,
                        },
                    )
                if p_crc != expected_crc:
                    return _err_resp(
                        "push",
                        code="persist_crc_mismatch",
                        message=(
                            f"Persisted Flash copy of '{mod_name}' has CRC {p_crc}, expected {expected_crc}."
                        ),
                        next_action="Inspect Flash bank status and re-persist if needed.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={"verified": False, "expected_crc32": expected_crc, "persisted_crc32": p_crc},
                    )

        readback_verified = (
            {
                "name": mod_name,
                "crc32": str(verified_mod.get("crc32") or "").strip().upper(),
                "state": str(verified_mod.get("state") or "").lower(),
            }
            if (not one_shot and verified_mod is not None)
            else None
        )
        tele = transport_open_telemetry(dev)
        tclass = tele["transport_class"]
        transport_simulated: bool | None = (
            True
            if tclass in ("mock", "simulated_serial")
            else (False if tclass == "physical_serial" else None)
        )
        return _ok_resp(
            "push",
            {
                "name": mod_name,
                "target": resolved_target,
                "build_mode": chk["data"]["build_mode"],
                "persisted": bool(persist),
                "replaced": bool(tx_res.get("replaced", False)),
                "device_response": tx_res.get("device_response"),
                "ack_received": bool(tx_res.get("ack_received", True)),
                "ack_code": tx_res.get("ack_code"),
                "frame_bytes": int(tx_res.get("frame_bytes", len(image_bytes) + 13)),
                "transport_class": tclass,
                "transport_simulated": transport_simulated,
                "serial_open_telemetry": tele,
                "image_bytes": len(image_bytes),
                "dict_meta_size_bytes": len(dict_meta_bytes),
                "manifest": chk["data"]["manifest"],
                "device": insp["data"]["device"],
                "module": verified_mod,
                "readback_verified": readback_verified,
                "persisted_modules": insp["data"].get("persisted_modules"),
                "persisted_modules_reported": insp["data"].get("persisted_modules_reported"),
                "memory": insp["data"]["memory"],
                "verified": True,
            },
            timing,
        )

    # ---- Unload ----

    def unload(self, name: str | None = None, *, forget_persist: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("unload", t0)
        if isinstance(dev, dict):
            return dev

        # Capture pre-unload snapshot (for capability guard & neighbor integrity check)
        pre_insp = self.inspect()
        if not pre_insp["ok"]:
            return _err_resp(
                "unload",
                code=pre_insp["error"]["code"],
                message=f"Pre-unload inspect failed (device untouched): {pre_insp['error']['message']}",
                next_action=pre_insp["error"]["next_action"],
                exit_code=pre_insp["error"]["exit_code"],
                timing_ms={"total": _ms(time.perf_counter() - t0)},
                details=pre_insp["error"].get("details"),
            )
        before_neighbors = self._neighbor_map(pre_insp["data"], name) if name else None

        t_u0 = time.perf_counter()
        try:
            res = dev.unload(name, forget_persist=forget_persist)
        except TransportError as exc:
            return _err_resp(
                "unload",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms={"unload": _ms(time.perf_counter() - t_u0), "total": _ms(time.perf_counter() - t0)},
                details=exc.details,
            )
        t_u = time.perf_counter() - t_u0

        # Post-unload readback verification: confirm target disappeared AND neighbors survived!
        t_v0 = time.perf_counter()
        post_insp = self.inspect()
        t_v = time.perf_counter() - t_v0
        timing = {"unload": _ms(t_u), "verify": _ms(t_v), "total": _ms(time.perf_counter() - t0)}

        if not post_insp["ok"]:
            return _err_resp(
                "unload",
                code="outcome_unknown",
                message=(
                    f"Unload sent, but post-unload inspect() failed: {post_insp['error']['message']}. "
                    f"State is UNKNOWN."
                ),
                next_action="Do NOT blindly retry. Run inspect() to verify device state.",
                exit_code=EXIT_DEVICE_ERROR,
                timing_ms=timing,
                details={"inspect_error": post_insp["error"], "outcome_unknown": True},
            )

        if name:
            still_in_ram = any(m["name"] == name for m in post_insp["data"]["modules"])
            if still_in_ram:
                return _err_resp(
                    "unload",
                    code="target_still_present",
                    message=f"Post-unload inspect() shows '{name}' is STILL loaded in RAM.",
                    next_action="Inspect device logs and slot state.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"active_modules": [m["name"] for m in post_insp["data"]["modules"]]},
                )
            if forget_persist:
                if not post_insp["data"].get("persisted_modules_reported"):
                    return _err_resp(
                        "unload",
                        code="outcome_unknown",
                        message=(
                            f"Unloaded '{name}' with forget_persist=True, but post-unload inspect() "
                            f"omitted persisted_modules manifest; Flash removal cannot be verified."
                        ),
                        next_action="Inspect Flash persist bank manually.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={"verified": False, "outcome_unknown": True, "reason": "missing_persisted_modules"},
                    )
                still_in_flash = any(
                    pm.get("name") == name for pm in post_insp["data"]["persisted_modules"]
                )
                if still_in_flash:
                    return _err_resp(
                        "unload",
                        code="persist_still_present",
                        message=f"Post-unload inspect() shows '{name}' is STILL in Flash persisted_modules.",
                        next_action="Inspect Flash persist store and retry forget explicitly.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={"verified": False, "persisted_modules": post_insp["data"]["persisted_modules"]},
                    )
            if before_neighbors is not None:
                after_neighbors = self._neighbor_map(post_insp["data"], name)
                missing_nb = {k: v for k, v in before_neighbors.items() if k not in after_neighbors}
                changed_nb = {
                    k: {"before": before_neighbors[k], "after": after_neighbors[k]}
                    for k in before_neighbors
                    if k in after_neighbors and after_neighbors[k] != before_neighbors[k]
                }
                if missing_nb or changed_nb:
                    return _err_resp(
                        "unload",
                        code="neighbor_changed",
                        message=(
                            f"Post-unload verification detected unexpected neighbor loss/mutation while "
                            f"unloading '{name}': missing={sorted(missing_nb.keys())}, "
                            f"changed={sorted(changed_nb.keys())}."
                        ),
                        next_action="Device may have downgraded named unload to full unload or reset; inspect immediately.",
                        exit_code=EXIT_DEVICE_ERROR,
                        timing_ms=timing,
                        details={"missing_neighbors": missing_nb, "changed_neighbors": changed_nb},
                    )
        else:
            if not isinstance(dev, MockDeviceTransport) and post_insp["data"]["modules"]:
                return _err_resp(
                    "unload",
                    code="target_still_present",
                    message="Full unload reported OK, but active modules remain in RAM on readback.",
                    next_action="Run inspect() to inspect remaining slots.",
                    exit_code=EXIT_DEVICE_ERROR,
                    timing_ms=timing,
                    details={"active_modules": [m["name"] for m in post_insp["data"]["modules"]]},
                )

        res = dict(res)
        res["verified"] = True
        return _ok_resp("unload", res, timing)

    # ---- Online Parameter Hot-Read / Hot-Update ----

    def param_get(self, module: str, key: str | int | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("param_get", t0)
        if isinstance(dev, dict):
            return dev

        t_g0 = time.perf_counter()
        try:
            raw = dev.param_get(module, key)
        except TransportError as exc:
            return _err_resp(
                "param_get",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms={"query_device": _ms(time.perf_counter() - t_g0), "total": _ms(time.perf_counter() - t0)},
                details=exc.details,
            )
        t_g = time.perf_counter() - t_g0

        def _enrich(item: dict[str, Any]) -> dict[str, Any]:
            kid = int(item["key_id"])
            meta = self.dict_codec.expand_param_key(kid)
            return {
                **item,
                "key": meta["key"],
                "label": meta["label"],
                "unit": meta["unit"]["symbol"],
                "unit_key": meta["unit"]["key"],
                "known": meta["known"],
            }

        if "params" in raw:
            enriched: dict[str, Any] = {
                "module": raw["module"],
                "params": [_enrich(p) for p in raw["params"]],
            }
        elif "param" in raw:
            enriched = {"module": raw["module"], "param": _enrich(raw["param"])}
        else:
            enriched = raw

        return _ok_resp(
            "param_get",
            enriched,
            {"query_device": _ms(t_g), "total": _ms(time.perf_counter() - t0)},
        )

    def param_set(self, module: str, key: str | int, value: Any) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("param_set", t0)
        if isinstance(dev, dict):
            return dev

        try:
            if isinstance(value, bool):
                ival = 1 if value else 0
            elif isinstance(value, str) and value.lower() in ("true", "false"):
                ival = 1 if value.lower() == "true" else 0
            else:
                ival = int(str(value), 0)
        except ValueError:
            return _err_resp(
                "param_set",
                code="invalid_param_value",
                message=f"Parameter value '{value}' is not a valid integer or boolean.",
                next_action="Pass an integer (decimal or 0x hex) or boolean (true/false).",
                exit_code=EXIT_ARG_ERROR,
                timing_ms={"total": _ms(time.perf_counter() - t0)},
            )

        t_s0 = time.perf_counter()
        try:
            raw = dev.param_set(module, key, ival)
        except TransportError as exc:
            return _err_resp(
                "param_set",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms={"device_set": _ms(time.perf_counter() - t_s0), "total": _ms(time.perf_counter() - t0)},
                details=exc.details,
            )
        t_s = time.perf_counter() - t_s0

        kid = raw.get("key_id")
        if kid is not None:
            meta = self.dict_codec.expand_param_key(int(kid))
            raw = {
                **raw,
                "key": meta["key"],
                "label": meta["label"],
                "unit": meta["unit"]["symbol"],
            }

        return _ok_resp(
            "param_set",
            raw,
            {"device_set": _ms(t_s), "total": _ms(time.perf_counter() - t0)},
        )

    # ---- Logs ----

    def logs(self, max_lines: int = 50) -> dict[str, Any]:
        t0 = time.perf_counter()
        dev = self._require_transport("logs", t0)
        if isinstance(dev, dict):
            return dev
        try:
            lines = dev.logs(max_lines=max_lines)
        except TransportError as exc:
            return _err_resp(
                "logs",
                code=exc.code,
                message=exc.message,
                next_action=exc.next_action,
                exit_code=exc.exit_code,
                timing_ms={"total": _ms(time.perf_counter() - t0)},
                details=exc.details,
            )
        return _ok_resp(
            "logs",
            {"count": len(lines), "lines": lines},
            {"total": _ms(time.perf_counter() - t0)},
        )

    # ---- Benchmark Summary ----

    def bench_summary(
        self,
        samples: list[dict[str, float]] | list[float] | None = None,
        *,
        iterations: int = 5,
    ) -> dict[str, Any]:
        """Compute deterministic latency statistics from provided samples or live inspect cycles."""
        t0 = time.perf_counter()
        collected: list[dict[str, float]] = []

        if samples is not None:
            for item in samples:
                if isinstance(item, (int, float)):
                    collected.append({"total": float(item)})
                elif isinstance(item, dict):
                    collected.append({k: float(v) for k, v in item.items()})
        else:
            dev = self._require_transport("bench_summary", t0)
            if isinstance(dev, dict):
                return dev
            n = max(1, int(iterations))
            for _ in range(n):
                r = self.inspect()
                if not r["ok"]:
                    return _err_resp(
                        "bench_summary",
                        code=r["error"]["code"],
                        message=f"Benchmark inspect iteration failed: {r['error']['message']}",
                        next_action=r["error"]["next_action"],
                        exit_code=r["error"]["exit_code"],
                        timing_ms={"total": _ms(time.perf_counter() - t0)},
                    )
                collected.append(r["timing_ms"])

        totals = sorted(c.get("total", 0.0) for c in collected)
        stage_keys = sorted({k for c in collected for k in c.keys()})
        stage_avg: dict[str, float] = {}
        for sk in stage_keys:
            vals = [c[sk] for c in collected if sk in c]
            stage_avg[sk] = round(sum(vals) / len(vals), 3) if vals else 0.0

        summary = {
            "count": len(totals),
            "min_ms": round(min(totals), 3) if totals else 0.0,
            "avg_ms": round(sum(totals) / len(totals), 3) if totals else 0.0,
            "p50_ms": _percentile(totals, 50),
            "p95_ms": _percentile(totals, 95),
            "max_ms": round(max(totals), 3) if totals else 0.0,
            "stage_avg_ms": stage_avg,
        }
        return _ok_resp(
            "bench_summary",
            summary,
            {"total": _ms(time.perf_counter() - t0)},
        )
