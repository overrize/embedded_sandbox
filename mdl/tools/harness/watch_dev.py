#!/usr/bin/env python3
"""
K5.9-O Developer Continuous Watch Hot-Reload for ESP32-S31 (RAM-only).

Watches a real developer `module.c` file continuously until Ctrl+C (or bounded
`--max-cycles` for automated tests) on a single open transport handle:
  - Default pipeline: native `mock_host` -> RV32 cross-compile/link/pack ->
    RAM-only (`persist=False`) MDLC push -> same-name CRC32 + RUNNING readback.
  - NEVER modifies the watched user source file.
  - Tolerates atomic editor replacements (`tmp -> os.replace`) and transient
    read errors during saves.
  - Deduplicates repeated saves with identical content SHA256 (skips redundant
    builds and device traffic).
  - Coalesces rapid bursts and saves occurring while a build/push is in flight
    so the newest version on disk is NEVER missed.
  - Syntax / compile / link / pack / `mock_host` failures send ZERO bytes to
    the device, preserve the previously running module, and keep watching for
    the developer's fix.
  - Ambiguous serial outcomes (`outcome_unknown`, timeout, disconnect, corrupt
    CRC, readback mismatch) or target identity / ownership / reset / Flash
    store anomalies trigger an immediate fail-closed SAFE STOP without blind
    retries, Flash erase, reset, or unloading unrelated modules.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from mdl.tools.harness.core import MdlHarness, _extract_source_annotations
from mdl.tools.harness.targets import get_target
from mdl.tools.harness.transport import (
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    classify_transport,
    is_synthetic_allowed_transport,
    transport_open_telemetry,
)

DEFAULT_WATCH_TARGET = "esp32s31"
DEFAULT_WATCH_BAUD = 921600
DEFAULT_POLL_MS = 20.0
DEFAULT_DEBOUNCE_MS = 30.0

# Strictly local pre-transfer build/mock failures: safe to report and keep watching.
RECOVERABLE_BUILD_CODES: frozenset[str] = frozenset(
    {
        "mock_host_failed",
        "compile_error",
        "link_error",
        "pack_error",
        "dict_meta_error",
        "invalid_input",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _require_finite_float(name: str, value: Any, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if allow_zero:
        if fval < 0.0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    else:
        if fval <= 0.0:
            raise ValueError(f"{name} must be > 0, got {value!r}")
    return fval


def resolve_watch_source(source: str | Path, *, name_override: str | None = None) -> tuple[Path, str]:
    """Resolve user-provided module.c or module dir to (c_file_path, module_name)."""
    p = Path(source)
    if not p.exists():
        raise FileNotFoundError(f"Watch source path does not exist: {p}")
    if p.is_dir():
        c_file = p / "module.c"
        if not c_file.is_file():
            c_files = sorted(p.glob("*.c"))
            if len(c_files) == 1:
                c_file = c_files[0]
            else:
                raise ValueError(
                    f"Directory '{p}' must contain module.c or a single .c file (found {len(c_files)})."
                )
    else:
        if p.suffix.lower() != ".c":
            raise ValueError(f"Watch requires a .c source file or module directory, got: {p}")
        c_file = p

    src_text = c_file.read_text(encoding="utf-8", errors="replace")
    ann = _extract_source_annotations(src_text)
    inferred_name = ann.get("name") or (
        c_file.parent.name if c_file.stem == "module" and c_file.parent.name else c_file.stem
    )
    mod_name = (name_override or inferred_name or "").strip()
    if not mod_name or not re.match(r"^[A-Za-z0-9_.-]{1,15}$", mod_name):
        raise ValueError(
            f"Resolved module name {mod_name!r} is invalid; expected 1..15 chars of [A-Za-z0-9_.-]."
        )
    return c_file.resolve(), mod_name


def encode_safe_for_stream(text: str, stream: Any) -> str:
    """Make text guaranteed-encodable for `stream` (e.g. Windows GBK redirected stdout)."""
    enc = getattr(stream, "encoding", None)
    if not enc:
        return text
    try:
        text.encode(enc, errors="strict")
        return text
    except (UnicodeEncodeError, LookupError):
        try:
            return text.encode(enc, errors="backslashreplace").decode(enc, errors="replace")
        except LookupError:
            return text.encode("ascii", errors="backslashreplace").decode("ascii")


def safe_write_text(stream: Any, text: str) -> None:
    """Write text to stream without ever raising UnicodeEncodeError on GBK/legacy encodings."""
    safe = encode_safe_for_stream(text, stream)
    stream.write(safe)
    flush = getattr(stream, "flush", None)
    if callable(flush):
        flush()


def safe_dump_json_for_stream(obj: Any, stream: Any) -> str:
    """Serialize JSON that is strictly encodable by `stream` AND always valid JSON."""
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    enc = getattr(stream, "encoding", None)
    if not enc:
        return text
    try:
        text.encode(enc, errors="strict")
        return text
    except (UnicodeEncodeError, LookupError):
        return json.dumps(obj, ensure_ascii=True, indent=2)


def _canonical_path_key(p: Path) -> str:
    """Canonical case-normalized path key resolving parent symlinks/junctions even if leaf missing."""
    try:
        expanded = Path(os.path.abspath(str(p)))
        if expanded.exists():
            resolved = os.path.realpath(str(expanded))
        else:
            parent_real = os.path.realpath(str(expanded.parent))
            resolved = os.path.join(parent_real, expanded.name)
    except OSError:
        resolved = os.path.abspath(str(p))
    return os.path.normcase(os.path.normpath(resolved))


def _paths_collide(a: Path, b: Path) -> bool:
    if _canonical_path_key(a) == _canonical_path_key(b):
        return True
    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return False


def validate_watch_output_paths(
    source_file: Path,
    *,
    source_input: str | Path | None = None,
    out_path: str | Path | None = None,
    event_log_path: str | Path | None = None,
    mock_state_path: str | Path | None = None,
) -> None:
    """Fail-closed BEFORE opening serial or writing files if any output collides with source or another output."""
    outputs: list[tuple[str, Path]] = []
    for label, raw in (
        ("--out", out_path),
        ("--event-log", event_log_path),
        ("--mock-state", mock_state_path),
    ):
        if raw is None or str(raw).strip() == "":
            continue
        p = Path(raw)
        if p.exists() and p.is_dir():
            raise ValueError(f"{label} path '{p}' is an existing directory; refusing to overwrite directory.")
        outputs.append((label, p))

    protected: list[tuple[str, Path]] = [("source", source_file)]
    if source_input is not None:
        sp = Path(source_input)
        if not _paths_collide(sp, source_file):
            protected.append(("source_input", sp))

    for o_label, o_path in outputs:
        for s_label, s_path in protected:
            if _paths_collide(o_path, s_path):
                raise ValueError(
                    f"Refusing path collision: {o_label} ('{o_path}') aliases watched {s_label} ('{s_path}')."
                )

    for i in range(len(outputs)):
        for j in range(i + 1, len(outputs)):
            l1, p1 = outputs[i]
            l2, p2 = outputs[j]
            if _paths_collide(p1, p2):
                raise ValueError(
                    f"Refusing path collision: {l1} ('{p1}') and {l2} ('{p2}') refer to the same file."
                )


def _safe_read_snapshot(path: Path) -> tuple[int, int, str] | None:
    """Read (mtime_ns, size_bytes, sha256) tolerating transient atomic-save states."""
    try:
        st = path.stat()
        if st.st_size <= 0:
            return None
        raw = path.read_bytes()
        if not raw:
            return None
        return (int(st.st_mtime_ns), len(raw), hashlib.sha256(raw).hexdigest())
    except (FileNotFoundError, PermissionError, OSError):
        return None


def _settle_snapshot(
    path: Path,
    initial_snap: tuple[int, int, str],
    *,
    debounce_s: float,
    stop_event: threading.Event | None = None,
) -> tuple[int, int, str]:
    """Wait briefly after a detected change so atomic replaces / multi-writes settle."""
    if debounce_s <= 0.0:
        return initial_snap
    cur = initial_snap
    max_wait_s = max(debounce_s * 4.0, 0.2)
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            break
        time.sleep(debounce_s)
        nxt = _safe_read_snapshot(path)
        if nxt is None:
            continue
        if nxt == cur:
            return cur
        cur = nxt
    return cur


def _persisted_signature(insp_data: dict[str, Any]) -> tuple[bool, tuple[tuple[str, str, int], ...]]:
    reported = bool(insp_data.get("persisted_modules_reported", False))
    items: list[tuple[str, str, int]] = []
    for pm in insp_data.get("persisted_modules") or []:
        if not isinstance(pm, dict):
            continue
        items.append(
            (
                str(pm.get("name") or ""),
                str(pm.get("crc32") or "").strip().upper(),
                int(pm.get("stored_bytes") or 0),
            )
        )
    items.sort()
    return reported, tuple(items)


def _neighbor_signature(insp_data: dict[str, Any], *, exclude_name: str) -> dict[str, tuple[str, str, bool]]:
    out: dict[str, tuple[str, str, bool]] = {}
    for m in insp_data.get("modules") or []:
        if not isinstance(m, dict):
            continue
        mname = str(m.get("name") or "")
        if not mname or mname == exclude_name:
            continue
        out[mname] = (
            str(m.get("state") or "").lower(),
            str(m.get("crc32") or "").strip().upper(),
            bool(m.get("persisted", False)),
        )
    return out


def _find_module_entry(insp_data: dict[str, Any], mod_name: str) -> dict[str, Any] | None:
    for m in insp_data.get("modules") or []:
        if isinstance(m, dict) and str(m.get("name") or "") == mod_name:
            return m
    return None


def _norm_hex_crc(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if s.startswith("0X") and len(s) == 10:
        return "0x" + s[2:]
    return None


def format_watch_event_human(ev: dict[str, Any]) -> str:
    """Format one concise single-line human diagnostic for live terminal output."""
    kind = ev.get("event", "event")
    ts = str(ev.get("timestamp_utc") or "")[-16:-1]
    if kind == "watch_started":
        return (
            f"[{ts}] [WATCH] started module={ev.get('module')} target={ev.get('target')} "
            f"file={ev.get('source_path')} mock={ev.get('run_mock')} persist=False "
            f"fw={ev.get('firmware_build')} elf={ev.get('app_elf_sha256') or 'n/a'} (Ctrl+C to stop)"
        )
    if kind == "push_ok":
        t = ev.get("timing_ms") or {}
        return (
            f"[{ts}] [OK] cycle={ev.get('cycle')} {ev.get('module')} crc={ev.get('crc32')} "
            f"RUNNING (RAM) total={t.get('total')}ms mock={t.get('mock_host')}ms "
            f"build={t.get('compile_pack')}ms tx={t.get('transfer')}ms verify={t.get('verify')}ms"
        )
    if kind == "skipped_duplicate":
        return (
            f"[{ts}] [SKIP] duplicate save sha256={str(ev.get('source_sha256') or '')[:12]} "
            f"(unchanged content; device untouched)"
        )
    if kind == "build_or_mock_failed":
        return (
            f"[{ts}] [KEEP-PREV] cycle={ev.get('cycle')} {ev.get('error_code')}: {ev.get('message')} "
            f"(0 bytes sent; previous crc={ev.get('kept_previous_crc32') or 'none'} preserved; waiting for fix)"
        )
    if kind == "safety_stop":
        return (
            f"[{ts}] [SAFETY-STOP] {ev.get('error_code')}: {ev.get('message')} "
            f"| next_action={ev.get('next_action')}"
        )
    if kind == "watch_stopped":
        return (
            f"[{ts}] [WATCH] stopped reason={ev.get('stop_reason')} "
            f"pushes_ok={ev.get('pushes_succeeded')} build_fails={ev.get('build_or_mock_failures')} "
            f"dups_skipped={ev.get('duplicates_skipped')} last_crc={ev.get('last_owned_crc32') or 'none'}"
        )
    return f"[{ts}] [{kind}] {json.dumps(ev, ensure_ascii=False)}"


def run_dev_watch(
    source: str | Path,
    *,
    harness: MdlHarness,
    target: str = DEFAULT_WATCH_TARGET,
    name: str | None = None,
    run_mock: bool = True,
    synthetic: bool = False,
    initial_push: bool = True,
    poll_ms: float = DEFAULT_POLL_MS,
    debounce_ms: float = DEFAULT_DEBOUNCE_MS,
    max_cycles: int = 0,
    expected_elf_sha256: str = "",
    require_safe_boot: bool = False,
    require_empty_target_slot: bool = False,
    unload_on_exit: bool = False,
    event_log_path: str | Path | None = None,
    out_path: str | Path | None = None,
    mock_state_path: str | Path | None = None,
    event_callback: Callable[[dict[str, Any]], None] | None = None,
    stop_event: threading.Event | None = None,
    cli_command: str = "",
) -> dict[str, Any]:
    """Run continuous developer watch hot-reload on a real `module.c` file.

    Always RAM-only (`persist=False`). Never modifies the watched source file.
    Never erases Flash, resets the device, or unloads unrelated modules.
    """
    t_session0 = time.perf_counter()
    poll_ms = _require_finite_float("poll_ms", poll_ms, allow_zero=False)
    debounce_ms = _require_finite_float("debounce_ms", debounce_ms, allow_zero=True)
    if isinstance(max_cycles, bool) or not isinstance(max_cycles, int) or max_cycles < 0:
        raise ValueError(f"max_cycles must be an int >= 0, got {max_cycles!r}")

    profile = get_target(target)
    source_file, mod_name = resolve_watch_source(source, name_override=name)
    validate_watch_output_paths(
        source_file,
        source_input=source,
        out_path=out_path,
        event_log_path=event_log_path,
        mock_state_path=mock_state_path,
    )

    dev = harness.transport
    if dev is None:
        raise ValueError("No device transport configured for watch.")
    if synthetic and not is_synthetic_allowed_transport(dev):
        tele = transport_open_telemetry(dev)
        raise ValueError(
            f"Refusing synthetic .mdl on transport class '{tele['transport_class']}'; "
            f"synthetic builds are restricted to offline mock or simulated transports."
        )

    ev_log_p = Path(event_log_path) if event_log_path is not None else None
    if ev_log_p is not None:
        ev_log_p.parent.mkdir(parents=True, exist_ok=True)

    events: list[dict[str, Any]] = []

    def _emit_event(ev: dict[str, Any]) -> None:
        ev_full = {"timestamp_utc": _utc_now_iso(), **ev}
        events.append(ev_full)
        if ev_log_p is not None:
            with ev_log_p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev_full, ensure_ascii=False) + "\n")
                fh.flush()
        if event_callback is not None:
            try:
                event_callback(ev_full)
            except UnicodeEncodeError:
                # Never abort continuous watch due to downstream terminal/file encoding limits.
                pass

    # Mutable session state
    pushes_succeeded = 0
    build_or_mock_failures = 0
    duplicates_skipped = 0
    coalesced_rechecks = 0
    processed_cycles = 0
    last_attempted_sha: str | None = None
    last_owned_crc32: str | None = None
    expected_own_present = False
    expected_own_crc32: str | None = None
    module_owned_by_session = False
    push_in_flight = False
    interrupted_during_push = False
    safety_stopped = False
    stop_reason = "completed"
    stop_error: dict[str, Any] | None = None
    exit_code = EXIT_OK
    unload_result: dict[str, Any] | None = None

    baseline_arch_id: int | None = None
    baseline_abi_ver: int | None = None
    baseline_fw_build: str | None = None
    baseline_elf_sha: str | None = None
    baseline_safe_boot: Any = None
    baseline_auto_restore: Any = None
    baseline_persist_write: Any = None
    last_uptime_ms: int | None = None
    baseline_persisted: tuple[bool, tuple[tuple[str, str, int], ...]] | None = None
    baseline_neighbors: dict[str, tuple[str, str, bool]] | None = None

    def _trigger_safety_stop(
        code: str,
        message: str,
        *,
        next_action: str,
        err_exit_code: int = EXIT_DEVICE_ERROR,
        device_send_attempted: bool = False,
        outcome_unknown: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        nonlocal safety_stopped, stop_reason, stop_error, exit_code
        safety_stopped = True
        stop_reason = f"safety_stop:{code}"
        exit_code = err_exit_code
        stop_error = {
            "code": code,
            "exit_code": err_exit_code,
            "message": message,
            "next_action": next_action,
            "device_send_attempted": device_send_attempted,
            "outcome_unknown": outcome_unknown,
            "details": details or {},
        }
        _emit_event(
            {
                "event": "safety_stop",
                "module": mod_name,
                "error_code": code,
                "message": message,
                "next_action": next_action,
                "device_send_attempted": device_send_attempted,
                "outcome_unknown": outcome_unknown,
                "kept_previous_crc32": last_owned_crc32,
                "details": details or {},
            }
        )

    def _check_safe_boot_flags(dev_info: dict[str, Any], *, stage: str) -> tuple[bool, str, str]:
        sb = dev_info.get("safe_boot")
        ar = dev_info.get("auto_restore")
        pw = dev_info.get("persist_write")
        if require_safe_boot:
            if not (sb is True and ar is False and pw is False):
                return (
                    False,
                    "safe_boot_required",
                    f"Device failed read-only SAFE_BOOT 3-flag gate at {stage} "
                    f"(safe_boot={sb!r}, auto_restore={ar!r}, persist_write={pw!r}; expected True/False/False).",
                )
        if stage != "startup":
            if baseline_safe_boot is not None and sb is not baseline_safe_boot:
                return (
                    False,
                    "safe_boot_changed",
                    f"Device safe_boot drifted at {stage} ({baseline_safe_boot!r} -> {sb!r}).",
                )
            if baseline_auto_restore is not None and ar is not baseline_auto_restore:
                return (
                    False,
                    "safe_boot_changed",
                    f"Device auto_restore drifted at {stage} ({baseline_auto_restore!r} -> {ar!r}).",
                )
            if baseline_persist_write is not None and pw is not baseline_persist_write:
                return (
                    False,
                    "safe_boot_changed",
                    f"Device persist_write drifted at {stage} ({baseline_persist_write!r} -> {pw!r}).",
                )
        return True, "ok", ""

    def _verify_device_invariants(insp_data: dict[str, Any], *, stage: str) -> tuple[bool, str, str]:
        """Verify target identity, SAFE_BOOT 3 flags, monotonic uptime, Flash store, neighbors, and slot ownership."""
        dev_info = insp_data.get("device") or {}
        arch_id = int((dev_info.get("arch") or {}).get("id", -1))
        abi_ver = dev_info.get("abi_ver")
        fw_build = str(dev_info.get("firmware_build") or "")
        elf_sha = str(dev_info.get("app_elf_sha256") or "").strip().lower() or None
        uptime_ms = dev_info.get("uptime_ms")

        if arch_id != baseline_arch_id:
            return (
                False,
                "target_identity_changed",
                f"Target architecture changed mid-watch ({baseline_arch_id} -> {arch_id}) at {stage}.",
            )
        if abi_ver != baseline_abi_ver:
            return (
                False,
                "target_identity_changed",
                f"Target ABI changed mid-watch ({baseline_abi_ver} -> {abi_ver}) at {stage}.",
            )
        if fw_build != baseline_fw_build:
            return (
                False,
                "target_identity_changed",
                f"Target firmware_build changed mid-watch ({baseline_fw_build!r} -> {fw_build!r}) at {stage}.",
            )
        if baseline_elf_sha is not None and elf_sha != baseline_elf_sha:
            return (
                False,
                "target_identity_changed",
                f"Target app_elf_sha256 changed mid-watch ({baseline_elf_sha} -> {elf_sha}) at {stage}.",
            )

        sb_ok, sb_code, sb_msg = _check_safe_boot_flags(dev_info, stage=stage)
        if not sb_ok:
            return False, sb_code, sb_msg

        if last_uptime_ms is not None:
            if not isinstance(uptime_ms, int) or isinstance(uptime_ms, bool):
                return (
                    False,
                    "target_identity_changed",
                    f"Device uptime_ms became unknown ({uptime_ms!r}) at {stage}.",
                )
            if uptime_ms < last_uptime_ms:
                return (
                    False,
                    "unexpected_device_reset",
                    f"Device uptime_ms went backwards ({last_uptime_ms} -> {uptime_ms}) at {stage}; unexpected reset detected.",
                )

        cur_persisted = _persisted_signature(insp_data)
        if baseline_persisted is not None:
            if baseline_persisted[0] and not cur_persisted[0]:
                return (
                    False,
                    "persisted_store_unknown",
                    f"Device omitted persisted_modules at {stage}; store state is unknown.",
                )
            if cur_persisted != baseline_persisted:
                return (
                    False,
                    "persisted_store_changed",
                    f"Device persisted_modules changed unexpectedly at {stage} (before={baseline_persisted}, after={cur_persisted}).",
                )
        for pname, _, _ in cur_persisted[1]:
            if pname == mod_name:
                return (
                    False,
                    "ownership_conflict_persisted_module",
                    f"Module '{mod_name}' is present in Flash persisted_modules; refusing to overwrite persisted app.",
                )

        if stage != "post_push":
            cur_neighbors = _neighbor_signature(insp_data, exclude_name=mod_name)
            if baseline_neighbors is not None and cur_neighbors != baseline_neighbors:
                return (
                    False,
                    "neighbor_changed",
                    f"Unrelated neighbor module(s) changed unexpectedly at {stage} (before={baseline_neighbors}, after={cur_neighbors}).",
                )

            own_slot = _find_module_entry(insp_data, mod_name)
            if own_slot is not None and bool(own_slot.get("persisted", False)):
                return (
                    False,
                    "ownership_conflict_persisted_module",
                    f"Active slot '{mod_name}' is marked persisted=True; refusing to overwrite persisted module.",
                )
            if stage in ("pre_transfer", "pre_unload"):
                if not expected_own_present:
                    if own_slot is not None:
                        return (
                            False,
                            "slot_preempted",
                            f"Expected slot '{mod_name}' to be empty at {stage}, but it was preempted "
                            f"(state={own_slot.get('state')!r}, crc={own_slot.get('crc32')!r}).",
                        )
                else:
                    if own_slot is None:
                        return (
                            False,
                            "slot_ownership_lost",
                            f"Expected module '{mod_name}' (crc={expected_own_crc32}) vanished from RAM at {stage}.",
                        )
                    slot_crc = _norm_hex_crc(own_slot.get("crc32"))
                    if slot_crc is None or slot_crc != expected_own_crc32:
                        return (
                            False,
                            "slot_ownership_lost",
                            f"Active slot '{mod_name}' CRC changed or became unknown at {stage} "
                            f"(expected={expected_own_crc32}, observed={slot_crc!r}).",
                        )
        return True, "ok", ""

    # 1. Startup pre-watch device inspection & safety gates (single open serial handle)
    try:
        startup_insp = harness.inspect()
    except KeyboardInterrupt:
        startup_insp = None
        stop_reason = "keyboard_interrupt"
        exit_code = EXIT_OK
        safety_stopped = False
        _emit_event(
            {
                "event": "watch_stopped",
                "module": mod_name,
                "stop_reason": stop_reason,
                "pushes_succeeded": 0,
                "build_or_mock_failures": 0,
                "duplicates_skipped": 0,
                "coalesced_rechecks": 0,
                "last_owned_crc32": None,
                "unload_on_exit_result": None,
            }
        )
        tele = transport_open_telemetry(dev)
        return {
            "schema_version": "k5.9-o-dev-watch-v1",
            "ok": True,
            "action": "watch",
            "exit_code": EXIT_OK,
            "stop_reason": stop_reason,
            "safety_stopped": False,
            "error": None,
            "cli_command": cli_command,
            "module": mod_name,
            "target": profile.name,
            "source_path": str(source_file),
            "persist": False,
            "run_mock": bool(run_mock),
            "transport_class": classify_transport(dev),
            "transport_telemetry": tele,
            "device_baseline": {},
            "counts": {
                "processed_cycles": 0,
                "pushes_succeeded": 0,
                "build_or_mock_failures": 0,
                "duplicates_skipped": 0,
                "coalesced_rechecks": 0,
            },
            "last_owned_crc32": None,
            "unload_on_exit_result": None,
            "timing_ms": {"total": round((time.perf_counter() - t_session0) * 1000.0, 3)},
            "events": events,
        }

    if not startup_insp.get("ok"):
        err = startup_insp.get("error") or {}
        _trigger_safety_stop(
            str(err.get("code") or "startup_inspect_failed"),
            f"Startup device inspect failed: {err.get('message', '')}",
            next_action=str(err.get("next_action") or "Verify port, baud, and device firmware before retrying."),
            err_exit_code=int(err.get("exit_code") or EXIT_DEVICE_ERROR),
            device_send_attempted=False,
        )
    else:
        sdata = startup_insp["data"]
        sdev = sdata.get("device") or {}
        baseline_arch_id = int((sdev.get("arch") or {}).get("id", -1))
        baseline_abi_ver = sdev.get("abi_ver")
        baseline_fw_build = str(sdev.get("firmware_build") or "")
        baseline_elf_sha = str(sdev.get("app_elf_sha256") or "").strip().lower() or None
        baseline_safe_boot = sdev.get("safe_boot")
        baseline_auto_restore = sdev.get("auto_restore")
        baseline_persist_write = sdev.get("persist_write")
        raw_up = sdev.get("uptime_ms")
        last_uptime_ms = int(raw_up) if isinstance(raw_up, int) and not isinstance(raw_up, bool) else None
        baseline_persisted = _persisted_signature(sdata)
        baseline_neighbors = _neighbor_signature(sdata, exclude_name=mod_name)

        exp_elf_norm = expected_elf_sha256.strip().lower()
        sb_ok, sb_code, sb_msg = _check_safe_boot_flags(sdev, stage="startup")
        if baseline_arch_id != profile.arch_id:
            _trigger_safety_stop(
                "target_arch_mismatch",
                f"Connected device arch={baseline_arch_id}, expected '{profile.name}' arch={profile.arch_id}.",
                next_action=f"Connect a {profile.chip} board or specify the matching --target.",
                err_exit_code=EXIT_DEVICE_ERROR,
            )
        elif exp_elf_norm and baseline_elf_sha != exp_elf_norm:
            _trigger_safety_stop(
                "target_identity_mismatch",
                f"Connected device app_elf_sha256={baseline_elf_sha!r} != expected {exp_elf_norm!r}.",
                next_action="Verify connected board and firmware build before starting watch.",
                err_exit_code=EXIT_DEVICE_ERROR,
            )
        elif not sb_ok:
            _trigger_safety_stop(
                sb_code,
                sb_msg,
                next_action="Boot ESP32-S31 SAFE_BOOT firmware (safe_boot=True, auto_restore=False, persist_write=False) or omit --require-safe-boot.",
                err_exit_code=EXIT_DEVICE_ERROR,
            )
        elif any(pname == mod_name for pname, _, _ in baseline_persisted[1]):
            _trigger_safety_stop(
                "ownership_conflict_persisted_module",
                f"Module '{mod_name}' already exists in Flash persisted_modules; watch refuses to clobber persisted apps.",
                next_action="Use a distinct ephemeral module name for RAM-only watch development.",
                err_exit_code=EXIT_CONFLICT_ERROR,
            )
        else:
            existing = _find_module_entry(sdata, mod_name)
            if existing is not None and bool(existing.get("persisted", False)):
                _trigger_safety_stop(
                    "ownership_conflict_persisted_module",
                    f"Module '{mod_name}' is active with persisted=True; watch refuses to overwrite persisted apps.",
                    next_action="Use a distinct ephemeral module name for RAM-only watch development.",
                    err_exit_code=EXIT_CONFLICT_ERROR,
                )
            elif existing is not None and require_empty_target_slot:
                _trigger_safety_stop(
                    "target_slot_occupied",
                    f"Module '{mod_name}' is already loaded in RAM (crc={existing.get('crc32')}) and --require-empty-target-slot was set.",
                    next_action=f"Unload '{mod_name}' manually or omit --require-empty-target-slot.",
                    err_exit_code=EXIT_CONFLICT_ERROR,
                )
            elif existing is not None:
                ex_crc = _norm_hex_crc(existing.get("crc32"))
                if ex_crc is None:
                    _trigger_safety_stop(
                        "slot_ownership_unknown",
                        f"Pre-existing RAM slot '{mod_name}' has missing/ambiguous CRC32 ({existing.get('crc32')!r}); refusing to overwrite.",
                        next_action=f"Inspect and manually unload '{mod_name}' before starting watch.",
                        err_exit_code=EXIT_CONFLICT_ERROR,
                    )
                else:
                    expected_own_present = True
                    expected_own_crc32 = ex_crc
            else:
                expected_own_present = False
                expected_own_crc32 = None

    def _pre_transfer_gate(pre_insp_data: dict[str, Any], _mod: str) -> tuple[bool, str, str]:
        return _verify_device_invariants(pre_insp_data, stage="pre_transfer")

    def _process_snapshot(snap: tuple[int, int, str], *, trigger: str, detect_ms: float) -> None:
        nonlocal pushes_succeeded, build_or_mock_failures, processed_cycles
        nonlocal last_attempted_sha, last_owned_crc32, expected_own_present, expected_own_crc32
        nonlocal module_owned_by_session, last_uptime_ms, push_in_flight

        target_sha = snap[2]
        last_attempted_sha = target_sha
        processed_cycles += 1
        cyc = processed_cycles

        # Guard against editing MDL_MODULE_NAME(...) mid-watch to target another module!
        try:
            cur_src_text = source_file.read_text(encoding="utf-8", errors="replace")
            cur_ann_name = _extract_source_annotations(cur_src_text).get("name")
        except OSError:
            cur_ann_name = None
        if cur_ann_name and cur_ann_name != mod_name:
            _trigger_safety_stop(
                "module_name_changed",
                f"MDL_MODULE_NAME changed mid-watch from {mod_name!r} to {cur_ann_name!r}; "
                f"refusing to push under a different module identity.",
                next_action="Restore MDL_MODULE_NAME or restart `watch` explicitly for the new module.",
                err_exit_code=EXIT_CONFLICT_ERROR,
                device_send_attempted=False,
                details={"expected_module": mod_name, "observed_module": cur_ann_name},
            )
            return

        push_in_flight = True
        try:
            push_res = harness.push(
                source_file,
                target=profile.name,
                name=mod_name,
                persist=False,
                run_mock=run_mock,
                synthetic=synthetic,
                pre_transfer_hook=_pre_transfer_gate,
            )
        finally:
            # Note: if KeyboardInterrupt fires inside push(), the outer except handler
            # inspects `push_in_flight` BEFORE we clear it — wait: clear only on normal return!
            pass
        push_in_flight = False

        t_raw = dict(push_res.get("timing_ms") or {})
        t_raw["detect"] = round(float(detect_ms), 3)

        if not push_res.get("ok"):
            err = push_res.get("error") or {}
            err_code = str(err.get("code") or "push_failed")
            err_msg = str(err.get("message") or "")
            err_next = str(err.get("next_action") or "Inspect diagnostic output.")
            err_exit = int(err.get("exit_code") or EXIT_DEVICE_ERROR)
            err_details = err.get("details") if isinstance(err.get("details"), dict) else {}
            send_attempted = bool(err_details.get("device_send_attempted", False))
            outcome_unknown = bool(err_details.get("outcome_unknown", False)) or err_code == "outcome_unknown"

            # Recoverable local build / mock_host failure: ZERO bytes sent, keep previous version, keep watching!
            if err_code in RECOVERABLE_BUILD_CODES and not send_attempted:
                build_or_mock_failures += 1
                _emit_event(
                    {
                        "event": "build_or_mock_failed",
                        "cycle": cyc,
                        "trigger": trigger,
                        "module": mod_name,
                        "source_sha256": target_sha,
                        "error_code": err_code,
                        "message": err_msg,
                        "next_action": err_next,
                        "device_send_attempted": False,
                        "kept_previous_crc32": last_owned_crc32,
                        "timing_ms": t_raw,
                    }
                )
                return

            # Any serial / transport / identity / ownership / readback failure -> immediate SAFE STOP!
            _trigger_safety_stop(
                err_code,
                err_msg,
                next_action=err_next,
                err_exit_code=err_exit,
                device_send_attempted=send_attempted,
                outcome_unknown=outcome_unknown,
                details={"cycle": cyc, "trigger": trigger, "source_sha256": target_sha, **err_details},
            )
            return

        pdata = push_res.get("data") or {}
        rb = pdata.get("readback_verified") or {}
        rb_crc = _norm_hex_crc(rb.get("crc32"))
        rb_state = str(rb.get("state") or "").lower()
        rb_name = str(rb.get("name") or "")
        if not pdata.get("verified") or rb_name != mod_name or rb_state != "running" or not rb_crc:
            _trigger_safety_stop(
                "outcome_unknown",
                f"Post-push readback incomplete for '{mod_name}': verified={pdata.get('verified')!r}, readback={rb!r}.",
                next_action="Run `inspect` before retrying.",
                err_exit_code=EXIT_DEVICE_ERROR,
                device_send_attempted=True,
                outcome_unknown=True,
            )
            return

        # Verify post-push device identity, SAFE_BOOT 3 flags, monotonic uptime, and unchanged persisted store
        post_dev = pdata.get("device") or {}
        post_insp_like = {
            "device": post_dev,
            "modules": [pdata["module"]] if isinstance(pdata.get("module"), dict) else [],
            "persisted_modules": pdata.get("persisted_modules"),
            "persisted_modules_reported": pdata.get("persisted_modules_reported"),
        }
        post_ok, post_code, post_msg = _verify_device_invariants(post_insp_like, stage="post_push")
        if not post_ok:
            _trigger_safety_stop(
                post_code,
                post_msg,
                next_action="Inspect target device identity, SAFE_BOOT flags, and persisted store immediately.",
                err_exit_code=EXIT_CONFLICT_ERROR if "ownership" in post_code else EXIT_DEVICE_ERROR,
                device_send_attempted=True,
            )
            return
        post_mod = pdata.get("module") if isinstance(pdata.get("module"), dict) else {}
        if bool(post_mod.get("persisted", False)) or bool(pdata.get("persisted", False)):
            _trigger_safety_stop(
                "unexpected_persist",
                f"RAM-only watch push unexpectedly reported persisted=True for '{mod_name}'.",
                next_action="Inspect Flash store and firmware SAFE_BOOT configuration.",
                err_exit_code=EXIT_DEVICE_ERROR,
                device_send_attempted=True,
            )
            return

        post_up = post_dev.get("uptime_ms")
        if isinstance(post_up, int) and not isinstance(post_up, bool):
            last_uptime_ms = post_up
        prev_crc = last_owned_crc32
        last_owned_crc32 = rb_crc
        expected_own_present = True
        expected_own_crc32 = rb_crc
        module_owned_by_session = True
        pushes_succeeded += 1

        _emit_event(
            {
                "event": "push_ok",
                "cycle": cyc,
                "trigger": trigger,
                "module": mod_name,
                "source_sha256": target_sha,
                "crc32_before": prev_crc,
                "crc32": rb_crc,
                "state": rb_state,
                "persisted": False,
                "image_bytes": pdata.get("image_bytes"),
                "device_send_attempted": True,
                "timing_ms": t_raw,
            }
        )

    # 2. Main continuous watch loop (Ctrl+C or bounded max_cycles or safety stop)
    poll_s = poll_ms / 1000.0
    debounce_s = debounce_ms / 1000.0

    if not safety_stopped:
        _emit_event(
            {
                "event": "watch_started",
                "module": mod_name,
                "target": profile.name,
                "source_path": str(source_file),
                "run_mock": bool(run_mock),
                "persist": False,
                "poll_ms": poll_ms,
                "debounce_ms": debounce_ms,
                "max_cycles": max_cycles,
                "firmware_build": baseline_fw_build,
                "app_elf_sha256": baseline_elf_sha,
            }
        )

        last_observed_snap = _safe_read_snapshot(source_file)
        while last_observed_snap is None and not safety_stopped:
            if stop_event is not None and stop_event.is_set():
                stop_reason = "stop_event"
                break
            time.sleep(poll_s)
            last_observed_snap = _safe_read_snapshot(source_file)

        try:
            if not safety_stopped and last_observed_snap is not None and initial_push:
                _process_snapshot(last_observed_snap, trigger="initial", detect_ms=0.0)

            while not safety_stopped:
                if max_cycles > 0 and processed_cycles >= max_cycles:
                    stop_reason = "max_cycles_reached"
                    break
                if stop_event is not None and stop_event.is_set():
                    stop_reason = "stop_event"
                    break

                # Immediate re-check after a build/push catches any saves that happened mid-build!
                cur_snap = _safe_read_snapshot(source_file)
                if cur_snap is None or cur_snap == last_observed_snap:
                    time.sleep(poll_s)
                    continue

                t_det0 = time.perf_counter()
                settled = _settle_snapshot(source_file, cur_snap, debounce_s=debounce_s, stop_event=stop_event)
                detect_ms = (time.perf_counter() - t_det0) * 1000.0

                # Duplicate save deduplication (e.g., Ctrl+S twice with identical bytes)
                if settled[2] == last_attempted_sha:
                    last_observed_snap = settled
                    duplicates_skipped += 1
                    _emit_event(
                        {
                            "event": "skipped_duplicate",
                            "module": mod_name,
                            "source_sha256": settled[2],
                            "device_send_attempted": False,
                            "reason": "identical_content_sha256",
                        }
                    )
                    continue

                last_observed_snap = settled
                _process_snapshot(settled, trigger="file_save", detect_ms=detect_ms)

                # If file changed AGAIN while push() was running, immediately coalesce & recheck next iteration!
                if not safety_stopped:
                    after_snap = _safe_read_snapshot(source_file)
                    if after_snap is not None and after_snap[2] != settled[2]:
                        coalesced_rechecks += 1
        except KeyboardInterrupt:
            if push_in_flight:
                push_in_flight = False
                interrupted_during_push = True
                _trigger_safety_stop(
                    "interrupted_during_push",
                    f"Ctrl+C interrupted an in-flight build/transfer for '{mod_name}'; "
                    f"device state is treated as UNKNOWN (conservative stop, automatic unload refused).",
                    next_action="Run `python -m mdl.tools.harness inspect --port <PORT>` before unloading or pushing again.",
                    err_exit_code=EXIT_DEVICE_ERROR,
                    device_send_attempted=True,
                    outcome_unknown=True,
                )
                stop_reason = "keyboard_interrupt_during_push"
            else:
                stop_reason = "keyboard_interrupt"
                exit_code = EXIT_OK

    # 3. Optional safe strictly-named RAM-only unload of ONLY our own module (never others, never erase Flash)
    #    MUST re-verify identity, SAFE_BOOT 3 flags, store, neighbors, and exact slot/CRC ownership BEFORE unload!
    if unload_on_exit:
        if interrupted_during_push:
            unload_result = {
                "attempted": False,
                "refused": True,
                "module": mod_name,
                "forget_persist": False,
                "ok": False,
                "reason_code": "interrupted_during_push",
                "message": "Refused automatic unload because Ctrl+C interrupted an in-flight push (outcome unknown).",
            }
        elif module_owned_by_session and not safety_stopped and expected_own_present and expected_own_crc32 is not None:
            try:
                pre_u_insp = harness.inspect()
            except KeyboardInterrupt:
                pre_u_insp = None
                _trigger_safety_stop(
                    "interrupted_during_pre_unload",
                    f"Ctrl+C interrupted pre-unload verification for '{mod_name}'; refusing to send unload.",
                    next_action="Run `inspect` before unloading manually.",
                    err_exit_code=EXIT_DEVICE_ERROR,
                    outcome_unknown=True,
                )
                unload_result = {
                    "attempted": False,
                    "refused": True,
                    "module": mod_name,
                    "forget_persist": False,
                    "ok": False,
                    "reason_code": "interrupted_during_pre_unload",
                    "message": "Interrupted before pre-unload ownership verification completed.",
                }
            if pre_u_insp is not None:
                if not pre_u_insp.get("ok"):
                    uerr = pre_u_insp.get("error") or {}
                    ucode = str(uerr.get("code") or "pre_unload_inspect_failed")
                    umsg = f"Pre-unload inspect failed (unload refused): {uerr.get('message', '')}"
                    _trigger_safety_stop(
                        ucode,
                        umsg,
                        next_action=str(uerr.get("next_action") or "Run `inspect` to verify device state before unloading."),
                        err_exit_code=int(uerr.get("exit_code") or EXIT_DEVICE_ERROR),
                        outcome_unknown=True,
                    )
                    unload_result = {
                        "attempted": False,
                        "refused": True,
                        "module": mod_name,
                        "forget_persist": False,
                        "ok": False,
                        "reason_code": ucode,
                        "message": umsg,
                    }
                else:
                    u_ok, u_code, u_msg = _verify_device_invariants(pre_u_insp["data"], stage="pre_unload")
                    if not u_ok:
                        _trigger_safety_stop(
                            u_code,
                            f"Refusing exit unload for '{mod_name}': {u_msg}",
                            next_action="Inspect target device identity, SAFE_BOOT flags, and slot ownership manually.",
                            err_exit_code=EXIT_CONFLICT_ERROR if ("ownership" in u_code or "preempted" in u_code) else EXIT_DEVICE_ERROR,
                        )
                        unload_result = {
                            "attempted": False,
                            "refused": True,
                            "module": mod_name,
                            "forget_persist": False,
                            "ok": False,
                            "reason_code": u_code,
                            "message": u_msg,
                        }
                    else:
                        try:
                            ures = harness.unload(mod_name, forget_persist=False)
                            unload_result = {
                                "attempted": True,
                                "refused": False,
                                "module": mod_name,
                                "forget_persist": False,
                                "ok": bool(ures.get("ok")),
                                "error": ures.get("error") if not ures.get("ok") else None,
                            }
                            if not ures.get("ok"):
                                err = ures.get("error") or {}
                                exit_code = int(err.get("exit_code") or EXIT_DEVICE_ERROR)
                        except (Exception, KeyboardInterrupt) as exc:
                            unload_result = {
                                "attempted": True,
                                "refused": False,
                                "module": mod_name,
                                "forget_persist": False,
                                "ok": False,
                                "error": {"code": "unload_exception", "message": str(exc)},
                            }
                            exit_code = EXIT_DEVICE_ERROR

    _emit_event(
        {
            "event": "watch_stopped",
            "module": mod_name,
            "stop_reason": stop_reason,
            "pushes_succeeded": pushes_succeeded,
            "build_or_mock_failures": build_or_mock_failures,
            "duplicates_skipped": duplicates_skipped,
            "coalesced_rechecks": coalesced_rechecks,
            "last_owned_crc32": last_owned_crc32,
            "unload_on_exit_result": unload_result,
        }
    )

    tele = transport_open_telemetry(dev)
    tclass = classify_transport(dev)
    return {
        "schema_version": "k5.9-o-dev-watch-v1",
        "ok": (not safety_stopped) and (exit_code == EXIT_OK),
        "action": "watch",
        "exit_code": exit_code,
        "stop_reason": stop_reason,
        "safety_stopped": safety_stopped,
        "error": stop_error,
        "cli_command": cli_command,
        "module": mod_name,
        "target": profile.name,
        "source_path": str(source_file),
        "persist": False,
        "run_mock": bool(run_mock),
        "transport_class": tclass,
        "transport_telemetry": tele,
        "device_baseline": {
            "arch_id": baseline_arch_id,
            "abi_ver": baseline_abi_ver,
            "firmware_build": baseline_fw_build,
            "app_elf_sha256": baseline_elf_sha,
        },
        "counts": {
            "processed_cycles": processed_cycles,
            "pushes_succeeded": pushes_succeeded,
            "build_or_mock_failures": build_or_mock_failures,
            "duplicates_skipped": duplicates_skipped,
            "coalesced_rechecks": coalesced_rechecks,
        },
        "last_owned_crc32": last_owned_crc32,
        "unload_on_exit_result": unload_result,
        "timing_ms": {"total": round((time.perf_counter() - t_session0) * 1000.0, 3)},
        "events": events,
    }
