"""
Cross-architecture device transport layer for the MDL Harness SDK.

Provides:
- `DeviceTransport`: unified interface (`inspect`, `push`, `unload`, `param_get`,
  `param_set`, `logs`, `close`).
- `MockDeviceTransport`: in-memory multi-slot simulator for ARMv7-M (AT32F435)
  and RISC-V RV32 (ESP32-S31) with segmented memory panorama (IRAM/DRAM/DMA/
  PSRAM/SRAM Arena/Flash), compact dictionary metadata storage, RAM vs Flash
  persistence + simulated reboot, atomic same-name replacement/rollback, live
  parameter hot-updates, and fault injection (OOM / ABI / arch / conflict /
  timeout).
- `SerialDeviceTransport`: real-hardware transport reusing `mdl/tools/mdl_proto.py`
  binary frames + AT32F435 M4 text/JSON console, with reserved protocol
  extensions for `DESCRIBE` and `PARAM` commands.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import struct
import threading
import time
import zlib
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from .dict_codec import DictCodec, DictError, PARAM_FLAG_WRITABLE, format_u32_hex
from .targets import MDL_ARCH_ARMV7M, MDL_ARCH_RV32, TargetProfile, get_target

HERE = Path(__file__).resolve().parent
TOOLS_DIR = HERE.parent

# Reuse mdl/tools/mdl_proto.py directly (single wire framing source of truth)
_proto_spec = importlib.util.spec_from_file_location("mdl_proto", TOOLS_DIR / "mdl_proto.py")
assert _proto_spec is not None and _proto_spec.loader is not None
mdl_proto = importlib.util.module_from_spec(_proto_spec)
_proto_spec.loader.exec_module(mdl_proto)

# Reserved v2+ wire protocol extensions (append-only on top of mdl_proto.py)
CMD_DESCRIBE = 5
CMD_PARAM_GET = 6
CMD_PARAM_SET = 7

RESP_DESCRIBE = 0x84
RESP_PARAM = 0x85

# Exact .mdl binary header contract (mirrors mdl/core/mdl_format.h & packer.py)
MDL_MAGIC = 0x304C444D
MDL_CMD_NAME_MAX = 16
MDL_NAME_MAX = 16
MDL_HEADER_FMT = f"<IHHIIIIIIIIIIII{MDL_CMD_NAME_MAX}s{MDL_NAME_MAX}sIHH"
MDL_HEADER_SIZE = struct.calcsize(MDL_HEADER_FMT)
assert MDL_HEADER_SIZE == 96, MDL_HEADER_SIZE

RES_KIND_NAMES = {
    0: "NONE",
    1: "GPIO",
    2: "I2C",
    3: "UART",
    4: "TIMER",
    5: "ADC",
    6: "SPI",
}
RES_KIND_IDS = {v: k for k, v in RES_KIND_NAMES.items()}

EXIT_OK = 0
EXIT_ARG_ERROR = 2
EXIT_BUILD_ERROR = 3
EXIT_DEVICE_ERROR = 4
EXIT_CONFLICT_ERROR = 5


class TransportError(Exception):
    """Structured transport/device error with machine-readable code & LLM next_action."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "device_error",
        next_action: str = "Inspect device state and verify transport connectivity.",
        exit_code: int = EXIT_DEVICE_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.next_action = next_action
        self.exit_code = exit_code
        self.details = details or {}


def parse_mdl_image(image: bytes) -> dict[str, Any]:
    """Parse and CRC-verify a flat .mdl image against mdl_format.h's 96-byte header."""
    if len(image) < MDL_HEADER_SIZE:
        raise TransportError(
            f"MDL image too short ({len(image)}B < {MDL_HEADER_SIZE}B header).",
            code="invalid_image",
            exit_code=EXIT_BUILD_ERROR,
            next_action="Rebuild or repack the module to produce a valid .mdl file.",
        )

    (
        magic,
        abi_ver,
        arch,
        crc32_hdr,
        text_size,
        data_size,
        bss_size,
        got_off,
        got_count,
        init_off,
        reloc_off,
        reloc_count,
        cmd_off,
        res_off,
        res_count,
        cmd_name_raw,
        name_raw,
        evt_off,
        evt_queue_depth,
        evt_rate_hz,
    ) = struct.unpack(MDL_HEADER_FMT, image[:MDL_HEADER_SIZE])

    if magic != MDL_MAGIC:
        raise TransportError(
            f"Bad .mdl magic 0x{magic:08X} (expected 0x{MDL_MAGIC:08X} 'MDL0').",
            code="invalid_image",
            exit_code=EXIT_BUILD_ERROR,
            next_action="Ensure the input file is a packed .mdl binary, not an ELF or source file.",
        )

    payload = image[MDL_HEADER_SIZE:]
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != crc32_hdr:
        raise TransportError(
            f"MDL payload CRC32 mismatch: header=0x{crc32_hdr:08X}, actual=0x{actual_crc:08X}.",
            code="crc_mismatch",
            exit_code=EXIT_DEVICE_ERROR,
            next_action="Re-pack the .mdl image or check for transport corruption.",
        )

    resources: list[dict[str, Any]] = []
    if res_count > 0:
        end_res = res_off + res_count * 4
        if end_res > len(payload):
            raise TransportError(
                f"MDL resource table out of payload bounds (res_off={res_off}, count={res_count}).",
                code="invalid_image",
                exit_code=EXIT_BUILD_ERROR,
                next_action="Re-pack the module with a matching packer version.",
            )
        for i in range(res_count):
            kind, ident, edge, _ = struct.unpack_from("<BBBB", payload, res_off + i * 4)
            resources.append(
                {
                    "kind_id": kind,
                    "kind": RES_KIND_NAMES.get(kind, f"UNKNOWN_{kind}"),
                    "id": ident,
                    "edge": edge,
                }
            )

    return {
        "image_size": len(image),
        "abi_ver": abi_ver,
        "arch": arch,
        "crc32": format_u32_hex(crc32_hdr),
        "text_size": text_size,
        "data_size": data_size,
        "bss_size": bss_size,
        "got_count": got_count,
        "reloc_count": reloc_count,
        "cmd_name": cmd_name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
        "name": name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
        "has_events": evt_off != 0,
        "evt_queue_depth": evt_queue_depth,
        "evt_rate_hz": evt_rate_hz,
        "resources": resources,
    }


def build_synthetic_mdl_image(
    *,
    name: str,
    arch: int,
    abi_ver: int,
    text_size: int = 1024,
    data_size: int = 128,
    bss_size: int = 64,
    got_count: int = 2,
    cmd_name: str = "",
    resources: list[dict[str, Any]] | None = None,
    evt_queue_depth: int = 0,
    evt_rate_hz: int = 0,
) -> bytes:
    """Construct a format-valid .mdl binary (real 96B header + CRC32) for cross-arch/mock tests."""
    text_blob = b"\x00\xbf" * max(4, text_size // 2)
    text_blob = text_blob[:text_size] if text_size > 0 else b""
    data_blob = b"\x00" * max(0, data_size)
    got_blob = b"\x00" * (got_count * 4)
    reloc_blob = b""

    res_bytes = bytearray()
    for r in resources or []:
        kind = r.get("kind_id")
        if kind is None:
            kind = RES_KIND_IDS.get(str(r.get("kind", "NONE")).upper(), 0)
        ident = int(r.get("id", 0))
        edge = int(r.get("edge", 0))
        res_bytes += struct.pack("<BBBB", kind & 0xFF, ident & 0xFF, edge & 0xFF, 0)

    payload = bytearray()
    payload += text_blob
    payload += data_blob
    got_off = len(payload)
    payload += got_blob
    reloc_off = len(payload)
    payload += reloc_blob
    res_off = len(payload)
    payload += res_bytes

    crc = zlib.crc32(bytes(payload)) & 0xFFFFFFFF
    cmd_bytes = cmd_name.encode("utf-8")[: MDL_CMD_NAME_MAX - 1].ljust(MDL_CMD_NAME_MAX, b"\x00")
    name_bytes = name.encode("utf-8")[: MDL_NAME_MAX - 1].ljust(MDL_NAME_MAX, b"\x00")

    init_off = 1 if arch == MDL_ARCH_ARMV7M else 0
    cmd_off = (5 if arch == MDL_ARCH_ARMV7M else 4) if cmd_name else 0
    evt_off = (9 if arch == MDL_ARCH_ARMV7M else 8) if evt_queue_depth > 0 else 0

    header = struct.pack(
        MDL_HEADER_FMT,
        MDL_MAGIC,
        abi_ver & 0xFFFF,
        arch & 0xFFFF,
        crc,
        len(text_blob),
        len(data_blob),
        bss_size,
        got_off,
        got_count,
        init_off,
        reloc_off,
        0,
        cmd_off,
        res_off,
        len(resources or []),
        cmd_bytes,
        name_bytes,
        evt_off,
        evt_queue_depth & 0xFFFF,
        evt_rate_hz & 0xFFFF,
    )
    return header + bytes(payload)


def _next_pow2(n: int, minimum: int = 256) -> int:
    if n <= 0:
        return 0
    v = max(n, minimum)
    return 1 << (v - 1).bit_length()


class DeviceTransport(ABC):
    """Unified device transport contract across mock, ARM USB-CDC, and RV32 backends."""

    transport_kind: str = "abstract"

    @abstractmethod
    def inspect(self) -> dict[str, Any]:
        """Return raw on-device state snapshot (zero local host cache required)."""

    @abstractmethod
    def push(
        self,
        image: bytes,
        *,
        name: str,
        persist: bool = False,
        dict_meta_bytes: bytes | None = None,
        extra_mem: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Push a packed .mdl image to the device."""

    @abstractmethod
    def unload(self, name: str | None = None, *, forget_persist: bool = False) -> dict[str, Any]:
        """Unload a module by name (or the active module when name is None)."""

    @abstractmethod
    def param_get(self, module: str, key: str | int | None = None) -> dict[str, Any]:
        """Read one or all live parameters from a loaded module."""

    @abstractmethod
    def param_set(self, module: str, key: str | int, value: int) -> dict[str, Any]:
        """Hot-update a single live parameter on a loaded module."""

    @abstractmethod
    def logs(self, max_lines: int = 50) -> list[str]:
        """Return recent device log lines."""

    def close(self) -> None:
        return None


class MockDeviceTransport(DeviceTransport):
    """In-memory multi-slot cross-architecture MDL device simulator.

    Faithfully enforces:
    - Architecture match (`MDL_ARCH_ARMV7M` vs `MDL_ARCH_RV32`)
    - Exact ABI version match
    - Segmented memory budgets (IRAM/DRAM/DMA/PSRAM/SRAM Arena/Flash)
    - Resource conflict arbitration (host HARD-owned pins + cross-slot claims)
    - Console command name uniqueness across slots
    - Atomic same-name replacement with rollback on failure
    - RAM-only vs Flash-persisted modules (verifiable via `simulate_reboot()`)
    - Compact on-device dictionary metadata storage (raw hex bytes only)
    - Live parameter hot-updates with bounds & writability enforcement
    - Deterministic fault injection for offline & CI verification
    """

    transport_kind = "mock"

    def __init__(
        self,
        target: str | TargetProfile = "at32f435",
        *,
        abi_ver: int | None = None,
        firmware_build: str | None = None,
        dict_codec: DictCodec | None = None,
    ) -> None:
        self.profile = target if isinstance(target, TargetProfile) else get_target(target)
        self.abi_ver = int(abi_ver if abi_ver is not None else self.profile.abi_ver)
        self.firmware_build = firmware_build or f"mock-{self.profile.name}-v2.0"
        self._dict_codec = dict_codec or DictCodec.load()
        self._boot_monotonic = time.monotonic()
        self._slots: list[dict[str, Any] | None] = [None] * self.profile.max_slots
        self._persist_store: dict[str, dict[str, Any]] = {}
        self._logs: list[str] = [
            f"[boot] {self.profile.chip} ({self.profile.arch_name}) ABI v{self.abi_ver} ready "
            f"({self.profile.max_slots} slots)"
        ]
        self._fault_record: dict[str, Any] | None = None
        self._injected_faults: list[dict[str, Any]] = []
        self._hard_pins: set[str] = set(self.profile.resources.get("hard_owned_pins", []))
        self._gpio_pin_map: dict[int, str] = {
            int(g["id"]): str(g["pin"]) for g in self.profile.resources.get("gpio_whitelist", [])
        }
        self._gpio_owner_map: dict[int, str] = {
            int(g["id"]): str(g.get("owner", "FREE"))
            for g in self.profile.resources.get("gpio_whitelist", [])
        }

    # ---- Fault injection & lifecycle helpers (for offline/CI tests) ----

    def inject_fault(self, kind: str, *, once: bool = True, **params: Any) -> None:
        """Schedule a fault: 'oom', 'abi_mismatch', 'arch_mismatch', 'resource_conflict', 'timeout', 'disconnect'."""
        self._injected_faults.append({"kind": kind, "once": once, "params": params})

    def clear_faults(self) -> None:
        self._injected_faults.clear()

    def _consume_fault(self, op: str) -> dict[str, Any] | None:
        for idx, f in enumerate(self._injected_faults):
            target_op = f["params"].get("op")
            if target_op is not None and target_op != op:
                continue
            if f["once"]:
                return self._injected_faults.pop(idx)
            return f
        return None

    def _append_log(self, msg: str) -> None:
        self._logs.append(msg)
        if len(self._logs) > 500:
            del self._logs[:-500]

    def simulate_reboot(self) -> dict[str, Any]:
        """Simulate power loss + reboot: RAM-only modules vanish, Flash-persisted modules restore."""
        dropped = [s["name"] for s in self._slots if s is not None and s["name"] not in self._persist_store]
        self._slots = [None] * self.profile.max_slots
        self._boot_monotonic = time.monotonic()
        self._append_log(f"[boot] simulated reboot on {self.profile.chip}; restoring {len(self._persist_store)} persisted image(s)")

        restored: list[str] = []
        for pname, prec in list(self._persist_store.items()):
            raw_img = bytes.fromhex(prec["image_hex"])
            raw_meta = bytes.fromhex(prec["dict_meta_hex"]) if prec.get("dict_meta_hex") else None
            self.push(
                raw_img,
                name=pname,
                persist=False,  # already stored in flash
                dict_meta_bytes=raw_meta,
                extra_mem=prec.get("extra_mem"),
                _mark_persisted=True,
            )
            restored.append(pname)
        return {"dropped_ram_modules": dropped, "restored_persisted_modules": restored}

    # ---- Cross-host zero-cache state export/import ----

    def export_device_state(self) -> dict[str, Any]:
        """Serialize ONLY raw on-device state (compact dict_meta hex bytes, numeric params)."""
        return {
            "schema": "mdl_mock_device_state_v1",
            "target": self.profile.name,
            "abi_ver": self.abi_ver,
            "firmware_build": self.firmware_build,
            "slots": copy.deepcopy(self._slots),
            "persist_store": copy.deepcopy(self._persist_store),
            "logs": list(self._logs),
            "fault_record": copy.deepcopy(self._fault_record),
        }

    @classmethod
    def from_device_state(
        cls, state: dict[str, Any], *, dict_codec: DictCodec | None = None
    ) -> "MockDeviceTransport":
        dev = cls(
            target=state["target"],
            abi_ver=state.get("abi_ver"),
            firmware_build=state.get("firmware_build"),
            dict_codec=dict_codec,
        )
        dev._slots = copy.deepcopy(state.get("slots", [None] * dev.profile.max_slots))
        for slot in dev._slots:
            if slot is not None and isinstance(slot.get("live_params"), dict):
                slot["live_params"] = {int(k): int(v) for k, v in slot["live_params"].items()}
        dev._persist_store = copy.deepcopy(state.get("persist_store", {}))
        dev._logs = list(state.get("logs", []))
        dev._fault_record = copy.deepcopy(state.get("fault_record"))
        return dev

    # ---- Memory & resource accounting ----

    def _compute_mem_usage(
        self, parsed: dict[str, Any], extra_mem: dict[str, int] | None = None
    ) -> dict[str, int]:
        """Map a module's text/data/bss/stack/extra allocations onto this target's memory regions."""
        text_alloc = _next_pow2(parsed["text_size"], minimum=1024)
        data_and_runtime = parsed["data_size"] + parsed["bss_size"] + parsed["got_count"] * 4 + 4096
        data_alloc = _next_pow2(data_and_runtime, minimum=2048)

        usage: dict[str, int] = {}
        region_keys = {r.key for r in self.profile.memory_regions}
        if "iram" in region_keys and "dram" in region_keys:
            usage["iram"] = text_alloc
            usage["dram"] = data_alloc
        elif "sram_arena" in region_keys:
            usage["sram_arena"] = text_alloc + data_alloc
        else:
            usage["dram"] = text_alloc + data_alloc

        for k, v in (extra_mem or {}).items():
            iv = int(v)
            if iv < 0:
                raise TransportError(
                    f"Negative memory request for region '{k}': {iv}",
                    code="invalid_memory_request",
                    exit_code=EXIT_ARG_ERROR,
                    next_action="Ensure all memory usage hints are non-negative integers.",
                )
            if k not in region_keys:
                raise TransportError(
                    f"Target '{self.profile.name}' has no memory region '{k}'. "
                    f"Available regions: {sorted(region_keys)}",
                    code="unsupported_memory_region",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action=f"Target a board with '{k}' (e.g. esp32s31) or remove '{k}' allocation.",
                )
            usage[k] = usage.get(k, 0) + iv
        return usage

    def _memory_snapshot(self, *, excluding_slot: int | None = None) -> dict[str, dict[str, Any]]:
        used_by_region: dict[str, int] = {r.key: 0 for r in self.profile.memory_regions}
        for idx, slot in enumerate(self._slots):
            if slot is None or idx == excluding_slot:
                continue
            for rk, amount in slot.get("mem_usage", {}).items():
                if rk in used_by_region:
                    used_by_region[rk] += int(amount)

        # Flash persist usage is tracked independently from RAM slots
        if "flash_persist" in used_by_region:
            used_by_region["flash_persist"] = sum(
                int(p.get("stored_bytes", 0)) for p in self._persist_store.values()
            )

        out: dict[str, dict[str, Any]] = {}
        for r in self.profile.memory_regions:
            used = used_by_region.get(r.key, 0)
            free = max(0, r.total_bytes - used)
            largest = 1 << (free.bit_length() - 1) if free > 0 and "power-of-2" in r.alignment_rule else free
            out[r.key] = {
                "key": r.key,
                "label": r.label,
                "total_bytes": r.total_bytes,
                "used_bytes": used,
                "free_bytes": free,
                "largest_block_bytes": largest,
                "executable": r.executable,
                "dma_capable": r.dma_capable,
                "persistent": r.persistent,
                "alignment_rule": r.alignment_rule,
            }
        return out

    def _resource_tokens(self, resources: list[dict[str, Any]]) -> list[tuple[str, str]]:
        """Expand resource claims to comparable conflict keys (physical pin or peripheral)."""
        tokens: list[tuple[str, str]] = []
        for r in resources:
            kind = str(r.get("kind", "NONE")).upper()
            ident = int(r.get("id", 0))
            if kind == "GPIO":
                pin = self._gpio_pin_map.get(ident)
                if pin:
                    tokens.append((f"PIN:{pin}", f"GPIO({ident})/{pin}"))
                else:
                    tokens.append((f"GPIO:{ident}", f"GPIO({ident})"))
            elif kind != "NONE":
                tokens.append((f"{kind}:{ident}", f"{kind}({ident})"))
        return tokens

    # ---- DeviceTransport methods ----

    @property
    def serial_opened(self) -> bool:
        return False

    @property
    def physical_serial_opened(self) -> bool:
        return False

    @property
    def serial_open_count(self) -> int:
        return 0

    def inspect(self) -> dict[str, Any]:
        fault = self._consume_fault("inspect")
        if fault and fault["kind"] in ("timeout", "disconnect"):
            raise TransportError(
                f"Mock transport fault injected ({fault['kind']}) during inspect().",
                code=fault["kind"],
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Check USB/serial link power and retry inspect().",
            )

        mem = self._memory_snapshot()
        slots_out: list[dict[str, Any]] = []
        for idx, slot in enumerate(self._slots):
            if slot is None:
                slots_out.append({"slot": idx, "state": "empty"})
            else:
                slots_out.append(
                    {
                        "slot": idx,
                        "state": slot["state"],
                        "name": slot["name"],
                        "cmd_name": slot["cmd_name"] or None,
                        "abi_ver": slot["abi_ver"],
                        "arch": slot["arch"],
                        "crc32": slot["crc32"],
                        "persisted": slot["name"] in self._persist_store or slot.get("persisted", False),
                        "dict_meta_hex": slot.get("dict_meta_hex"),
                        "live_params": dict(slot.get("live_params", {})),
                        "resources": list(slot.get("resources", [])),
                        "memory_usage": dict(slot.get("mem_usage", {})),
                        "sizes": dict(slot.get("sizes", {})),
                        "events": dict(slot.get("events", {})),
                    }
                )

        uptime_ms = int((time.monotonic() - self._boot_monotonic) * 1000)
        return {
            "transport": f"mock://{self.profile.name}",
            "arch_id": self.profile.arch_id,
            "board_id": self.profile.board_id,
            "target_name": self.profile.name,
            "chip": self.profile.chip,
            "board": self.profile.board,
            "abi_ver": self.abi_ver,
            "firmware_build": self.firmware_build,
            "uptime_ms": uptime_ms,
            "max_slots": self.profile.max_slots,
            "memory_regions": mem,
            "slots": slots_out,
            "persisted_modules": [
                {"name": k, "stored_bytes": v["stored_bytes"], "crc32": v["crc32"]}
                for k, v in self._persist_store.items()
            ],
            "fault": self._fault_record,
        }

    def push(
        self,
        image: bytes,
        *,
        name: str,
        persist: bool = False,
        dict_meta_bytes: bytes | None = None,
        extra_mem: dict[str, int] | None = None,
        _mark_persisted: bool = False,
    ) -> dict[str, Any]:
        # 1. Check injected transport/load faults FIRST (before mutating any state -> atomic rollback!)
        t_send0 = time.perf_counter()
        cmd = mdl_proto.CMD_LOAD_PERSIST if persist else mdl_proto.CMD_LOAD
        frame_bytes = mdl_proto.build_frame(cmd, image)
        send_ms = round((time.perf_counter() - t_send0) * 1000.0, 3)
        t_ack0 = time.perf_counter()
        fault = self._consume_fault("push")
        if fault:
            fk = fault["kind"]
            if fk in ("timeout", "disconnect"):
                ack_ms = round((time.perf_counter() - t_ack0) * 1000.0, 3)
                raise TransportError(
                    f"Device transport {fk} while transferring '{name}'.",
                    code=fk,
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Reconnect device and run inspect() before retrying push().",
                    details={
                        "tx_timing_ms": {
                            "frame_bytes": len(frame_bytes),
                            "send_ms": send_ms,
                            "device_ack_ms": ack_ms,
                            "ack_received": False,
                        }
                    },
                )
            if fk == "oom":
                region = fault["params"].get("region", "sram_arena")
                raise TransportError(
                    f"Device out of memory in region '{region}' while loading '{name}' (injected OOM).",
                    code="oom",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Unload unused modules or shrink text/data/PSRAM footprint, then retry.",
                    details={"region": region},
                )
            if fk == "abi_mismatch":
                expected = fault["params"].get("device_abi", self.abi_ver + 1)
                raise TransportError(
                    f"ABI version mismatch: device expects v{expected}, image carries v{self.abi_ver}.",
                    code="abi_mismatch",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Rebuild module against the device's host_api.h ABI version.",
                )
            if fk == "resource_conflict":
                holder = fault["params"].get("holder", "host_system")
                pin = fault["params"].get("pin", "PA9")
                raise TransportError(
                    f"Resource conflict: '{name}' requires {pin}, already held by {holder}.",
                    code="resource_conflict",
                    exit_code=EXIT_CONFLICT_ERROR,
                    next_action=f"Change pin assignment or unload '{holder}' before pushing '{name}'.",
                    details={"pin": pin, "holder": holder},
                )

        # 2. Parse & validate .mdl header + CRC32
        parsed = parse_mdl_image(image)
        mod_name = (name or parsed["name"] or "unnamed")[: MDL_NAME_MAX - 1]

        # 3. Validate architecture & ABI
        if parsed["arch"] != self.profile.arch_id:
            raise TransportError(
                f"Architecture mismatch: image arch={parsed['arch']}, "
                f"device '{self.profile.name}' requires arch={self.profile.arch_id} ({self.profile.arch_name}).",
                code="arch_mismatch",
                exit_code=EXIT_DEVICE_ERROR,
                next_action=f"Recompile/repack for target '{self.profile.name}' (arch={self.profile.arch_id}).",
                details={"image_arch": parsed["arch"], "device_arch": self.profile.arch_id},
            )
        if parsed["abi_ver"] != self.abi_ver:
            raise TransportError(
                f"ABI version mismatch: module built for ABI v{parsed['abi_ver']}, "
                f"device runs ABI v{self.abi_ver}.",
                code="abi_mismatch",
                exit_code=EXIT_DEVICE_ERROR,
                next_action=f"Rebuild module against HOST_API_ABI_VERSION={self.abi_ver}.",
                details={"image_abi": parsed["abi_ver"], "device_abi": self.abi_ver},
            )

        # 4. Validate per-slot text/data limits
        if parsed["text_size"] > self.profile.text_region_size:
            raise TransportError(
                f"Module '{mod_name}' text ({parsed['text_size']}B) exceeds slot limit "
                f"({self.profile.text_region_size}B).",
                code="oom",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Reduce code size (-Os) or split functionality across modules.",
            )
        data_total = parsed["data_size"] + parsed["bss_size"] + parsed["got_count"] * 4
        if data_total > self.profile.data_region_size:
            raise TransportError(
                f"Module '{mod_name}' got+data+bss ({data_total}B) exceeds slot limit "
                f"({self.profile.data_region_size}B).",
                code="oom",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Shrink static globals or move large read-only tables to PSRAM/rodata.",
            )

        # 5. Locate existing same-name slot (atomic replace) or a free slot
        existing_idx = next(
            (i for i, s in enumerate(self._slots) if s is not None and s["name"] == mod_name),
            None,
        )
        if existing_idx is not None:
            target_idx = existing_idx
        else:
            free_idx = next((i for i, s in enumerate(self._slots) if s is None), None)
            if free_idx is None:
                active_names = [s["name"] for s in self._slots if s is not None]
                raise TransportError(
                    f"All {self.profile.max_slots} slots on '{self.profile.name}' are occupied: {active_names}.",
                    code="slot_full",
                    exit_code=EXIT_CONFLICT_ERROR,
                    next_action="Unload one of the resident modules or replace an existing module by name.",
                    details={"active_modules": active_names},
                )
            target_idx = free_idx

        # 6. Validate console command uniqueness against OTHER slots
        cmd_name = parsed["cmd_name"]
        if cmd_name:
            for i, s in enumerate(self._slots):
                if s is not None and i != existing_idx and s.get("cmd_name") == cmd_name:
                    raise TransportError(
                        f"Console command '{cmd_name}' already exported by module '{s['name']}' (slot {i}).",
                        code="cmd_conflict",
                        exit_code=EXIT_CONFLICT_ERROR,
                        next_action=f"Rename MDL_MODULE_COMMAND() or unload '{s['name']}' first.",
                    )

        # 7. Validate resource conflicts (host HARD owners + self-clash + OTHER slots)
        new_tokens = self._resource_tokens(parsed["resources"])
        seen_self: dict[str, str] = {}
        for tok, label in new_tokens:
            if tok in seen_self:
                raise TransportError(
                    f"Self resource conflict in '{mod_name}': {label} duplicates {seen_self[tok]}.",
                    code="resource_conflict",
                    exit_code=EXIT_CONFLICT_ERROR,
                    next_action="Remove duplicate resource claim in MDL_MODULE_RESOURCES().",
                )
            seen_self[tok] = label
            if tok.startswith("PIN:"):
                pin = tok.split(":", 1)[1]
                if pin in self._hard_pins:
                    raise TransportError(
                        f"Resource conflict: '{mod_name}' claims {label}, permanently held by host firmware.",
                        code="resource_conflict",
                        exit_code=EXIT_CONFLICT_ERROR,
                        next_action=f"Choose a free GPIO/peripheral that does not use {pin}.",
                        details={"pin": pin, "holder": "host_hard"},
                    )

        for i, s in enumerate(self._slots):
            if s is None or i == existing_idx:
                continue
            other_tokens = {t: lbl for t, lbl in self._resource_tokens(s.get("resources", []))}
            for tok, label in new_tokens:
                if tok in other_tokens:
                    raise TransportError(
                        f"Resource conflict: '{mod_name}' needs {label}, already held by '{s['name']}' (slot {i}).",
                        code="resource_conflict",
                        exit_code=EXIT_CONFLICT_ERROR,
                        next_action=f"Unload '{s['name']}' or assign a different pin/bus to '{mod_name}'.",
                        details={"resource": label, "holder": s["name"], "holder_slot": i},
                    )

        # 8. Validate segmented memory budgets (accounting for space freed by replaced slot)
        mem_usage = self._compute_mem_usage(parsed, extra_mem)
        avail = self._memory_snapshot(excluding_slot=existing_idx)
        for rk, needed in mem_usage.items():
            if needed > avail[rk]["free_bytes"]:
                raise TransportError(
                    f"Out of memory in '{rk}': '{mod_name}' needs {needed}B, "
                    f"only {avail[rk]['free_bytes']}B free (total {avail[rk]['total_bytes']}B).",
                    code="oom",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action=f"Unload another module or reduce '{rk}' usage.",
                    details={"region": rk, "needed_bytes": needed, "free_bytes": avail[rk]["free_bytes"]},
                )

        # Check flash budget if persisting
        stored_bytes = len(image) + (len(dict_meta_bytes) if dict_meta_bytes else 0)
        if persist and "flash_persist" in avail:
            old_flash = (
                self._persist_store[mod_name]["stored_bytes"]
                if mod_name in self._persist_store
                else 0
            )
            flash_free = avail["flash_persist"]["free_bytes"] + old_flash
            if stored_bytes > flash_free:
                raise TransportError(
                    f"Out of flash persist space: '{mod_name}' needs {stored_bytes}B, "
                    f"only {flash_free}B free.",
                    code="oom",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Unload/forget persisted modules or deploy with persist=False (RAM only).",
                    details={"region": "flash_persist", "needed_bytes": stored_bytes, "free_bytes": flash_free},
                )

        # 9. Decode compact dict metadata if provided (to initialize device-side param table)
        param_defs: list[dict[str, int]] = []
        live_params: dict[int, int] = {}
        dict_meta_hex: str | None = None
        if dict_meta_bytes:
            try:
                decoded_meta = self._dict_codec.decode_binary(dict_meta_bytes)
            except DictError as exc:
                raise TransportError(
                    f"Malformed compact dict metadata for '{mod_name}': {exc}",
                    code="invalid_dict_meta",
                    exit_code=EXIT_BUILD_ERROR,
                    next_action="Re-encode metadata using dict_codec.encode_binary().",
                ) from exc
            dict_meta_hex = dict_meta_bytes.hex()
            param_defs = decoded_meta["param_defs"]
            for pdef in param_defs:
                live_params[int(pdef["key_id"])] = int(pdef["default_val"])

        # 10. Commit atomically (all validations passed!)
        replaced = existing_idx is not None
        slot_record = {
            "state": "running",
            "name": mod_name,
            "cmd_name": cmd_name,
            "abi_ver": parsed["abi_ver"],
            "arch": parsed["arch"],
            "crc32": parsed["crc32"],
            "persisted": bool(persist or _mark_persisted or mod_name in self._persist_store),
            "dict_meta_hex": dict_meta_hex,
            "param_defs": param_defs,
            "live_params": live_params,
            "resources": parsed["resources"],
            "mem_usage": mem_usage,
            "sizes": {
                "image": parsed["image_size"],
                "text": parsed["text_size"],
                "data": parsed["data_size"],
                "bss": parsed["bss_size"],
                "got_entries": parsed["got_count"],
                "relocs": parsed["reloc_count"],
            },
            "events": {
                "delivered": 0,
                "merged": 0,
                "lost": 0,
                "declared_hz": parsed["evt_rate_hz"],
                "peak_hz": 0,
            },
        }
        self._slots[target_idx] = slot_record

        if persist:
            self._persist_store[mod_name] = {
                "image_hex": image.hex(),
                "dict_meta_hex": dict_meta_hex,
                "extra_mem": dict(extra_mem or {}),
                "stored_bytes": stored_bytes,
                "crc32": parsed["crc32"],
            }

        ack_ms = round((time.perf_counter() - t_ack0) * 1000.0, 3)
        self._append_log(
            f"[load] slot {target_idx}: '{mod_name}' {'replaced' if replaced else 'loaded'} "
            f"(image={len(image)}B, persist={persist}, arch={self.profile.arch_name})"
        )
        return {
            "slot": target_idx,
            "name": mod_name,
            "replaced": replaced,
            "persisted": bool(persist),
            "image_bytes": len(image),
            "frame_bytes": len(frame_bytes),
            "dict_meta_bytes": len(dict_meta_bytes) if dict_meta_bytes else 0,
            "memory_usage": mem_usage,
            "ack_code": mdl_proto.RESP_OK,
            "ack_received": True,
            "simulated": True,
            "tx_timing_ms": {
                "send_ms": send_ms,
                "device_ack_ms": ack_ms,
            },
            "device_response": f"OK: slot {target_idx} {'replaced' if replaced else 'loaded'} '{mod_name}'",
        }

    def unload(self, name: str | None = None, *, forget_persist: bool = False) -> dict[str, Any]:
        if name is None:
            idx = next((i for i, s in enumerate(self._slots) if s is not None), None)
            if idx is None:
                return {"unloaded": None, "was_empty": True, "device_response": "OK: already empty"}
            target_name = self._slots[idx]["name"]
        else:
            idx = next((i for i, s in enumerate(self._slots) if s is not None and s["name"] == name), None)
            if idx is None:
                active = [s["name"] for s in self._slots if s is not None]
                raise TransportError(
                    f"Module '{name}' is not currently loaded (active: {active}).",
                    code="not_found",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Run inspect() to list currently loaded module names.",
                    details={"active_modules": active},
                )
            target_name = name

        old_slot = self._slots[idx]
        self._slots[idx] = None
        if forget_persist and target_name in self._persist_store:
            del self._persist_store[target_name]
        self._append_log(f"[unload] slot {idx}: '{target_name}' reclaimed")
        return {
            "unloaded": target_name,
            "slot": idx,
            "was_empty": False,
            "reclaimed_memory": old_slot.get("mem_usage", {}),
            "device_response": f"OK: unloaded '{target_name}' from slot {idx}",
        }

    def _find_slot_and_param(
        self, module: str, key: str | int
    ) -> tuple[dict[str, Any], dict[str, int]]:
        slot = next((s for s in self._slots if s is not None and s["name"] == module), None)
        if slot is None:
            active = [s["name"] for s in self._slots if s is not None]
            raise TransportError(
                f"Module '{module}' is not loaded on device (active: {active}).",
                code="not_found",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Run inspect() to see loaded modules before reading/setting parameters.",
            )
        # Resolve key name or numeric key_id
        if isinstance(key, int):
            key_id = key
        elif isinstance(key, str) and key.isdigit():
            key_id = int(key)
        else:
            try:
                key_id = self._dict_codec.resolve_param_key_id(key)
            except DictError as exc:
                raise TransportError(
                    str(exc),
                    code="param_error",
                    exit_code=EXIT_ARG_ERROR,
                    next_action="Pass a valid dictionary param key name or numeric key_id from inspect().",
                ) from exc

        pdef = next((p for p in slot.get("param_defs", []) if int(p["key_id"]) == key_id), None)
        if pdef is None:
            available = [int(p["key_id"]) for p in slot.get("param_defs", [])]
            raise TransportError(
                f"Module '{module}' does not expose parameter key_id={key_id} ('{key}'). "
                f"Available key_ids: {available}.",
                code="param_not_found",
                exit_code=EXIT_ARG_ERROR,
                next_action=f"Run `param get {module}` or inspect() to see parameters exposed by '{module}'.",
                details={"available_key_ids": available},
            )
        return slot, pdef

    def param_get(self, module: str, key: str | int | None = None) -> dict[str, Any]:
        slot = next((s for s in self._slots if s is not None and s["name"] == module), None)
        if slot is None:
            active = [s["name"] for s in self._slots if s is not None]
            raise TransportError(
                f"Module '{module}' is not loaded on device (active: {active}).",
                code="not_found",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Run inspect() to see loaded modules.",
            )
        if key is None:
            items = []
            for pdef in slot.get("param_defs", []):
                kid = int(pdef["key_id"])
                items.append(
                    {
                        "key_id": kid,
                        "value": slot["live_params"].get(kid, pdef["default_val"]),
                        "default": pdef["default_val"],
                        "min": pdef["min_val"],
                        "max": pdef["max_val"],
                        "writable": bool(pdef["flags"] & PARAM_FLAG_WRITABLE),
                    }
                )
            return {"module": module, "params": items}

        _, pdef = self._find_slot_and_param(module, key)
        kid = int(pdef["key_id"])
        return {
            "module": module,
            "param": {
                "key_id": kid,
                "value": slot["live_params"].get(kid, pdef["default_val"]),
                "default": pdef["default_val"],
                "min": pdef["min_val"],
                "max": pdef["max_val"],
                "writable": bool(pdef["flags"] & PARAM_FLAG_WRITABLE),
            },
        }

    def param_set(self, module: str, key: str | int, value: int) -> dict[str, Any]:
        slot, pdef = self._find_slot_and_param(module, key)
        kid = int(pdef["key_id"])
        if not (pdef["flags"] & PARAM_FLAG_WRITABLE):
            raise TransportError(
                f"Parameter key_id={kid} on module '{module}' is read-only.",
                code="param_readonly",
                exit_code=EXIT_ARG_ERROR,
                next_action="Only parameters with writable=True can be hot-updated.",
            )
        ival = int(value)
        if not (pdef["min_val"] <= ival <= pdef["max_val"]):
            raise TransportError(
                f"Parameter key_id={kid} value {ival} out of range [{pdef['min_val']}, {pdef['max_val']}].",
                code="param_out_of_range",
                exit_code=EXIT_ARG_ERROR,
                next_action=f"Supply an integer between {pdef['min_val']} and {pdef['max_val']}.",
                details={"min": pdef["min_val"], "max": pdef["max_val"], "given": ival},
            )
        old_val = slot["live_params"].get(kid, pdef["default_val"])
        slot["live_params"][kid] = ival
        self._append_log(f"[param] {module}: key_id={kid} {old_val} -> {ival}")
        return {
            "module": module,
            "key_id": kid,
            "old_value": old_val,
            "new_value": ival,
            "min": pdef["min_val"],
            "max": pdef["max_val"],
        }

    def logs(self, max_lines: int = 50) -> list[str]:
        return list(self._logs[-max(1, int(max_lines)) :])


class SerialDeviceTransport(DeviceTransport):
    """Real USB CDC / UART transport reusing mdl_proto.py + AT32F435 M4 JSON console.

    - Lazy optional `pyserial` import: never blocks offline/mock usage.
    - Interleaves binary MDLC frames (`CMD_LOAD`, `CMD_LOAD_PERSIST`, `CMD_UNLOAD`,
      `CMD_STATUS`) with text console commands (`json`, `ver`, `pins`, `arena`).
    - Pre-wired for v2+ firmware extensions (`CMD_DESCRIBE=5`, `CMD_PARAM_GET=6`,
      `CMD_PARAM_SET=7`) with graceful degradation on existing AT32F435 M4 firmware.
    """

    transport_kind = "serial"

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        *,
        target: str | TargetProfile = "at32f435",
        timeout: float = 6.0,
        log_lines: int = 500,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.port = port
        self.baud = baud
        self.profile = target if isinstance(target, TargetProfile) else get_target(target)
        self.timeout = timeout
        self._serial_factory = serial_factory
        self._codec = DictCodec.load()
        self._lock = threading.Lock()
        self._ser: Any = None
        self._buf = bytearray()
        self._log: list[str] = []
        self._log_max = log_lines
        self._last_inspect_raw: dict[str, Any] | None = None
        self._last_frame_timing: dict[str, Any] = {}
        self._serial_opened: bool = False
        self._physical_serial_opened: bool = False
        self._serial_open_count: int = 0

    @property
    def serial_opened(self) -> bool:
        return self._serial_opened

    @property
    def physical_serial_opened(self) -> bool:
        return self._physical_serial_opened

    @property
    def serial_open_count(self) -> int:
        return self._serial_open_count

    def _open(self) -> None:
        if self._ser is not None:
            return
        if self._serial_factory is not None:
            self._ser = self._serial_factory(self.port, self.baud, timeout=0.002)
            self._serial_opened = True
            self._serial_open_count += 1
            return
        try:
            import serial  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TransportError(
                "pyserial is not installed; cannot open hardware serial port.",
                code="missing_dependency",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Install pyserial (`pip install pyserial`) or pass `--mock` for offline simulation.",
            ) from exc
        try:
            ser = serial.Serial()
            ser.port = self.port
            ser.baudrate = self.baud
            ser.timeout = 0.002
            ser.dtr = False
            ser.rts = False
            ser.open()
            self._ser = ser
            self._serial_opened = True
            self._physical_serial_opened = True
            self._serial_open_count += 1
        except Exception as exc:  # noqa: BLE001
            raise TransportError(
                f"Could not open serial port {self.port}: {exc}",
                code="port_open_failed",
                exit_code=EXIT_DEVICE_ERROR,
                next_action=(
                    f"Verify {self.port} is connected and close any competing tool "
                    f"(watch.py / console.py / mcp_server)."
                ),
            ) from exc

    def close(self) -> None:
        with self._lock:
            if self._ser is not None:
                try:
                    self._ser.close()
                finally:
                    self._ser = None

    def _keep_text(self, raw: bytes, capture: list[str] | None = None) -> None:
        if not raw:
            return
        text = raw.decode("utf-8", errors="replace")
        for line in text.replace("\r", "").split("\n"):
            if line.strip():
                self._log.append(line)
                if capture is not None:
                    capture.append(line)
        if len(self._log) > self._log_max:
            del self._log[: -self._log_max]

    def _pump(
        self,
        seconds: float,
        *,
        stop_on_frame: bool = False,
        stop_on_prompt: bool = False,
        capture: list[str] | None = None,
    ) -> list[tuple[int, bytes]]:
        frames: list[tuple[int, bytes]] = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                n = getattr(self._ser, "in_waiting", 0)
                if n:
                    self._buf += self._ser.read(n)
                else:
                    chunk = self._ser.read(1)
                    if chunk:
                        self._buf += chunk
                    else:
                        time.sleep(0.0005)
            except Exception as exc:  # noqa: BLE001
                raise TransportError(
                    f"Serial link {self.port} disconnected mid-transfer: {exc}",
                    code="disconnect",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Check USB cable/power and retry inspect().",
                ) from exc

            while True:
                try:
                    got = mdl_proto.parse_frame(self._buf)
                except mdl_proto.FrameCrcError as exc:
                    self._keep_text(exc.leading_text, capture=capture)
                    del self._buf[: exc.consumed_upto]
                    raise TransportError(
                        f"Corrupted MDLC response CRC32 from {self.port}: "
                        f"expected 0x{exc.expected:08X}, got 0x{exc.actual:08X}. "
                        f"Device execution outcome is UNKNOWN.",
                        code="corrupt_response",
                        exit_code=EXIT_DEVICE_ERROR,
                        next_action="Do NOT blindly retry. Run inspect() first to verify device state.",
                        details={
                            "expected_crc32": f"0x{exc.expected:08X}",
                            "actual_crc32": f"0x{exc.actual:08X}",
                            "outcome_unknown": True,
                        },
                    ) from exc
                if got is None:
                    break
                resp, payload, upto, leading_text = got
                self._keep_text(leading_text, capture=capture)
                del self._buf[:upto]
                frames.append((resp, payload))
            if frames and stop_on_frame:
                break
            if stop_on_prompt and (self._buf.endswith(b"> ") or self._buf.endswith(b"\n>")):
                break

        keep = 0
        for k in (3, 2, 1):
            if self._buf.endswith(mdl_proto.MAGIC[:k]):
                keep = k
                break
        if len(self._buf) > keep and mdl_proto.MAGIC not in self._buf:
            self._keep_text(bytes(self._buf[: len(self._buf) - keep]), capture=capture)
            del self._buf[: len(self._buf) - keep]
        return frames

    def request_frame(
        self, cmd: int, payload: bytes = b"", *, timeout: float | None = None
    ) -> tuple[int, bytes]:
        """Send one MDLC binary frame and await the single reply frame (no blind retry)."""
        wait_s = timeout if timeout is not None else self.timeout
        with self._lock:
            self._open()
            if hasattr(self._ser, "reset_input_buffer"):
                self._ser.reset_input_buffer()
            self._buf.clear()
            frame_bytes = mdl_proto.build_frame(cmd, payload)
            t_send0 = time.perf_counter()
            self._ser.write(frame_bytes)
            if hasattr(self._ser, "flush"):
                self._ser.flush()
            send_ms = round((time.perf_counter() - t_send0) * 1000.0, 3)
            t_ack0 = time.perf_counter()
            try:
                frames = self._pump(wait_s, stop_on_frame=True)
            except TransportError:
                ack_ms = round((time.perf_counter() - t_ack0) * 1000.0, 3)
                self._last_frame_timing = {
                    "frame_bytes": len(frame_bytes),
                    "send_ms": send_ms,
                    "device_ack_ms": ack_ms,
                    "ack_received": False,
                }
                raise
            ack_ms = round((time.perf_counter() - t_ack0) * 1000.0, 3)
            self._last_frame_timing = {
                "frame_bytes": len(frame_bytes),
                "send_ms": send_ms,
                "device_ack_ms": ack_ms,
                "ack_received": bool(frames),
            }
        if not frames:
            raise TransportError(
                f"No response from {self.port} within {wait_s:.1f}s for MDLC cmd={cmd}.",
                code="timeout",
                exit_code=EXIT_DEVICE_ERROR,
                next_action=(
                    "Verify board power and firmware status (`ver` on console). "
                    "Do not blindly retry LOAD without running inspect() first."
                ),
                details={"tx_timing_ms": dict(self._last_frame_timing)},
            )
        return frames[0]

    def console_command(self, line: str, *, settle: float = 0.6) -> str:
        with self._lock:
            self._open()
            if hasattr(self._ser, "reset_input_buffer"):
                self._ser.reset_input_buffer()
            self._buf.clear()
            captured: list[str] = []
            self._ser.write(line.encode("ascii") + b"\r\n")
            if hasattr(self._ser, "flush"):
                self._ser.flush()
            self._pump(settle, stop_on_frame=False, stop_on_prompt=True, capture=captured)
            return "\n".join(captured)

    @staticmethod
    def _extract_json_line(text: str) -> dict[str, Any] | None:
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    return json.loads(s)
                except json.JSONDecodeError:
                    continue
        return None

    def inspect(self) -> dict[str, Any]:
        """Query live device state via AT32F435 M4 `json` console (compatible with v2.0 firmware)."""
        raw_out = self.console_command("json", settle=0.8)
        doc = self._extract_json_line(raw_out)
        if doc is None:
            raise TransportError(
                f"Device on {self.port} did not return a valid JSON line for `json` command.",
                code="protocol_error",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Verify M4 v2.0+ firmware is running on the board and check `ver` / `json`.",
                details={"raw_output": raw_out[:300]},
            )

        # Auto-detect target profile from live device arch/board IDs for zero-cache cross-host portability
        reported_arch = doc.get("arch")
        arch_reported = reported_arch is not None
        if arch_reported:
            try:
                detected = get_target(int(reported_arch))
                if detected.arch_id != self.profile.arch_id:
                    self.profile = detected
            except (KeyError, ValueError, TypeError):
                pass

        arena_info = doc.get("arena", {})
        arena_spec = self.profile.memory_map().get("sram_arena")
        arena_total = arena_spec.total_bytes if arena_spec else 128 * 1024
        arena_free = int(arena_info.get("free", 0))
        arena_largest = int(arena_info.get("largest", 0))

        mem_regions: dict[str, dict[str, Any]] = {}
        if "memory_regions" in doc and isinstance(doc["memory_regions"], dict):
            mem_regions = doc["memory_regions"]
        else:
            mem_regions["sram_arena"] = {
                "key": "sram_arena",
                "label": "SRAM Buddy Arena",
                "total_bytes": arena_total,
                "used_bytes": max(0, arena_total - arena_free),
                "free_bytes": arena_free,
                "largest_block_bytes": arena_largest,
                "executable": True,
                "dma_capable": False,
                "persistent": False,
                "alignment_rule": "power-of-2 natural (MPU)",
            }

        slots_out: list[dict[str, Any]] = []
        for s in doc.get("slots", []):
            state = str(s.get("state", "empty")).lower()
            entry: dict[str, Any] = {"slot": int(s.get("i", len(slots_out))), "state": state}
            if state != "empty":
                entry.update(
                    {
                        "name": s.get("name", ""),
                        "cmd_name": s.get("cmd") or None,
                        "text_addr": s.get("text"),
                        "crc32": s.get("crc32"),
                        "claims_count": s.get("claims", 0),
                        "events": s.get("events", {}),
                        # Optional v2+ firmware fields (if present, DictCodec expands them!)
                        "dict_meta_hex": s.get("dict_meta_hex"),
                        "dict_meta": s.get("dict_meta"),
                        "live_params": s.get("params", {}),
                        "persisted": bool(s.get("persisted", False)),
                    }
                )
            slots_out.append(entry)

        has_persisted_list = "persisted_modules" in doc and isinstance(doc.get("persisted_modules"), list)
        if "named_unload" in doc:
            named_unload_supported = bool(doc.get("named_unload"))
        else:
            named_unload_supported = bool(arch_reported and int(reported_arch) == MDL_ARCH_RV32)
        snap = {
            "transport": f"serial://{self.port}@{self.baud}",
            "arch_id": int(doc.get("arch", self.profile.arch_id)),
            "arch_reported": arch_reported,
            "board_id": int(doc.get("board", self.profile.board_id)),
            "board_reported": "board" in doc,
            "target_name": self.profile.name,
            "chip": self.profile.chip,
            "board": self.profile.board,
            "abi_ver": int(doc.get("abi", self.profile.abi_ver)),
            "firmware_build": str(doc.get("build", "unknown")),
            "uptime_ms": doc.get("uptime_ms"),
            "max_slots": int(doc.get("max_slots", self.profile.max_slots)),
            "memory_regions": mem_regions,
            "slots": slots_out,
            "persisted_count": int(doc.get("stored", 0)),
            "persisted_modules": doc.get("persisted_modules", []) if has_persisted_list else None,
            "persisted_modules_reported": has_persisted_list,
            "persist_bank": doc.get("persist_bank"),
            "named_unload_supported": named_unload_supported,
            "app_elf_sha256": doc.get("app_elf_sha256"),
            "safe_boot": doc.get("safe_boot"),
            "auto_restore": doc.get("auto_restore"),
            "persist_write": doc.get("persist_write"),
            "ws2812": doc.get("ws2812"),
            "heartbeat_1khz": doc.get("heartbeat_1khz"),
            "ui": doc.get("ui"),
            "fault": doc.get("fault"),
        }
        self._last_inspect_raw = snap
        return snap

    def push(
        self,
        image: bytes,
        *,
        name: str,
        persist: bool = False,
        dict_meta_bytes: bytes | None = None,
        extra_mem: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        del dict_meta_bytes, extra_mem  # Reserved for v2+ firmware header/DESCRIBE extension
        cmd = mdl_proto.CMD_LOAD_PERSIST if persist else mdl_proto.CMD_LOAD
        resp, payload = self.request_frame(cmd, image, timeout=max(self.timeout, 10.0))
        text = payload.decode("utf-8", errors="replace").strip("\x00 ")
        if resp != mdl_proto.RESP_OK:
            code = "resource_conflict" if "held by" in text.lower() or "conflict" in text.lower() else "device_error"
            exit_c = EXIT_CONFLICT_ERROR if code == "resource_conflict" else EXIT_DEVICE_ERROR
            raise TransportError(
                f"Device refused LOAD for '{name}': {mdl_proto.resp_name(resp)} {text}",
                code=code,
                exit_code=exit_c,
                next_action="Read the device diagnostic message, adjust resources/size/ABI, and retry.",
                details={"device_response": text},
            )
        return {
            "name": name,
            "persisted": bool(persist),
            "image_bytes": len(image),
            "frame_bytes": self._last_frame_timing.get("frame_bytes", len(image) + 13),
            "ack_code": resp,
            "ack_received": True,
            "simulated": self._serial_factory is not None,
            "tx_timing_ms": {
                "send_ms": self._last_frame_timing.get("send_ms"),
                "device_ack_ms": self._last_frame_timing.get("device_ack_ms"),
            },
            "device_response": f"{mdl_proto.resp_name(resp)}" + (f": {text}" if text else ""),
        }

    def unload(self, name: str | None = None, *, forget_persist: bool = False) -> dict[str, Any]:
        if name:
            # P0-05 guard: NEVER send `unload <name>` to legacy firmware that ignores
            # the name argument and silently unloads ALL slots!
            cap_snap = self._last_inspect_raw
            if cap_snap is None:
                cap_snap = self.inspect()
            if not cap_snap.get("named_unload_supported", False):
                raise TransportError(
                    f"Device firmware '{cap_snap.get('firmware_build', 'unknown')}' "
                    f"(arch={cap_snap.get('arch_id')}, arch_reported={cap_snap.get('arch_reported')}) "
                    f"does not advertise safe per-module named unload; refusing to send `unload {name}` "
                    f"to prevent silent full-slot unload.",
                    code="unsupported_named_unload",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Use full unload only when explicitly intended, or upgrade device firmware.",
                    details={"firmware_build": cap_snap.get("firmware_build"), "requested_name": name},
                )

            cmd_line = f"unload {name} --forget" if forget_persist else f"unload {name}"
            out = self.console_command(cmd_line, settle=0.8 if forget_persist else 0.5)
            lines = [ln.strip() for ln in out.splitlines() if ln.strip() and ln.strip() not in (">", "mdl>")]
            clean_out = "\n".join(lines)
            if not lines:
                raise TransportError(
                    f"Empty response from {self.port} for `{cmd_line}`; unload outcome is UNKNOWN.",
                    code="outcome_unknown",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Do NOT blindly retry. Run inspect() to check device slot states.",
                    details={"command": cmd_line, "raw_output": out, "outcome_unknown": True},
                )
            lower_lines = [ln.lower() for ln in lines]
            if any(
                ln.startswith("error:") or "error:" in ln or "failed" in ln or "unknown command" in ln
                for ln in lower_lines
            ):
                raise TransportError(
                    f"Device refused `{cmd_line}`: {clean_out}",
                    code="device_refused",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Inspect loaded module names and persisted_modules via inspect().",
                    details={"command": cmd_line, "device_response": clean_out},
                )
            expected_ok = ("unload+forget ok",) if forget_persist else ("unload ok", "unload+forget ok")
            if not any(ln in expected_ok for ln in lower_lines):
                raise TransportError(
                    f"Ambiguous response from {self.port} for `{cmd_line}`: {clean_out!r}. Outcome is UNKNOWN.",
                    code="outcome_unknown",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Run inspect() to verify whether the target module was unloaded.",
                    details={"command": cmd_line, "device_response": clean_out, "outcome_unknown": True},
                )
            return {
                "unloaded": name,
                "forgot_persist": bool(forget_persist),
                "device_response": clean_out,
            }

        resp, payload = self.request_frame(mdl_proto.CMD_UNLOAD)
        text = payload.decode("utf-8", errors="replace").strip("\x00 ")
        if resp != mdl_proto.RESP_OK:
            raise TransportError(
                f"Device refused UNLOAD: {mdl_proto.resp_name(resp)} {text}",
                code="device_refused",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Run inspect() to check current slot states.",
                details={"device_response": text},
            )
        if forget_persist:
            fout = self.console_command("forget", settle=0.8)
            flines = [ln.strip() for ln in fout.splitlines() if ln.strip() and ln.strip() not in (">", "mdl>")]
            if not flines or any("fail" in ln.lower() or "error" in ln.lower() for ln in flines):
                raise TransportError(
                    f"RAM unloaded, but `forget` did not confirm erase: {' | '.join(flines) or '(empty)'}",
                    code="outcome_unknown",
                    exit_code=EXIT_DEVICE_ERROR,
                    next_action="Run inspect() to verify flash_persist state.",
                    details={"forget_output": "\n".join(flines), "outcome_unknown": True},
                )
        return {
            "unloaded": None,
            "forgot_persist": bool(forget_persist),
            "device_response": f"{mdl_proto.resp_name(resp)}" + (f": {text}" if text else ""),
        }

    def param_get(self, module: str, key: str | int | None = None) -> dict[str, Any]:
        if key is None:
            raise TransportError(
                "param_get over serial requires a parameter key name or numeric key_id.",
                code="invalid_args",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Pass a parameter key such as 'batch_size' or 'confidence_pct'.",
            )
        key_id = self._codec.resolve_param_key_id(key, allow_unknown=True)
        name16 = module.encode("utf-8")[:16].ljust(16, b"\x00")
        req = name16 + struct.pack("<H", key_id)
        try:
            resp, payload = self.request_frame(CMD_PARAM_GET, req, timeout=2.0)
        except TransportError as exc:
            raise TransportError(
                f"Online param_get is not yet answered by firmware on {self.port} ({exc.message}).",
                code="unsupported_by_firmware",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Upgrade device firmware to support CMD_PARAM_GET (cmd=6) or use --mock.",
            ) from exc
        if resp != RESP_PARAM:
            text = payload.decode("utf-8", errors="replace").strip("\x00 ")
            raise TransportError(
                f"Device refused PARAM_GET: {mdl_proto.resp_name(resp)} {text}",
                code="param_error",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Check module name and parameter key.",
            )
        if len(payload) == 4:
            val = struct.unpack("<i", payload)[0]
            return {"module": module, "key_id": key_id, "key": key, "value": val}
        return json.loads(payload.decode("utf-8"))

    def param_set(self, module: str, key: str | int, value: int) -> dict[str, Any]:
        key_id = self._codec.resolve_param_key_id(key, allow_unknown=True)
        name16 = module.encode("utf-8")[:16].ljust(16, b"\x00")
        req = name16 + struct.pack("<Hi", key_id, int(value))
        try:
            resp, payload = self.request_frame(CMD_PARAM_SET, req, timeout=2.0)
        except TransportError as exc:
            raise TransportError(
                f"Online param_set is not yet answered by firmware on {self.port} ({exc.message}).",
                code="unsupported_by_firmware",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Upgrade device firmware to support CMD_PARAM_SET (cmd=7) or use --mock.",
            ) from exc
        if resp not in (RESP_PARAM, mdl_proto.RESP_OK):
            text = payload.decode("utf-8", errors="replace").strip("\x00 ")
            raise TransportError(
                f"Device refused PARAM_SET: {mdl_proto.resp_name(resp)} {text}",
                code="param_error",
                exit_code=EXIT_DEVICE_ERROR,
                next_action="Verify parameter range and writability with inspect().",
            )
        if len(payload) == 4:
            val = struct.unpack("<i", payload)[0]
            return {"module": module, "key_id": key_id, "key": key, "new_value": val}
        try:
            return json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            return {"module": module, "key": key, "new_value": int(value), "device_response": payload.decode("utf-8", "replace")}

    def logs(self, max_lines: int = 50) -> list[str]:
        with self._lock:
            if self._ser is not None:
                self._pump(0.1, stop_on_frame=False)
            return list(self._log[-max(1, int(max_lines)) :])


def classify_transport(dev: Any) -> str:
    """Strictly classify transport into 'mock', 'simulated_serial', 'physical_serial', or 'unknown'.

    Unknown transports are NEVER treated as hardware HIL or offline mock.
    """
    if isinstance(dev, MockDeviceTransport):
        return "mock"
    if isinstance(dev, SerialDeviceTransport):
        if getattr(dev, "_serial_factory", None) is not None:
            return "simulated_serial"
        return "physical_serial"
    return "unknown"


def is_synthetic_allowed_transport(dev: Any) -> bool:
    """Allow synthetic .mdl images ONLY on offline mock or in-memory simulated serial."""
    return classify_transport(dev) in ("mock", "simulated_serial")


def transport_open_telemetry(dev: Any) -> dict[str, Any]:
    """Read actual serial-open telemetry from runtime events (never guessed for unknown transports)."""
    tclass = classify_transport(dev)
    if tclass == "mock":
        return {
            "transport_class": "mock",
            "offline_only": True,
            "serial_port_opened": False,
            "transport_opened": False,
            "serial_open_count": 0,
        }
    if tclass == "simulated_serial":
        return {
            "transport_class": "simulated_serial",
            "offline_only": True,
            "serial_port_opened": False,
            "transport_opened": bool(dev.serial_opened),
            "serial_open_count": int(dev.serial_open_count),
        }
    if tclass == "physical_serial":
        return {
            "transport_class": "physical_serial",
            "offline_only": False,
            "serial_port_opened": bool(dev.physical_serial_opened),
            "transport_opened": bool(dev.serial_opened),
            "serial_open_count": int(dev.serial_open_count),
        }
    return {
        "transport_class": "unknown",
        "offline_only": None,
        "serial_port_opened": None,
        "transport_opened": None,
        "serial_open_count": None,
    }
