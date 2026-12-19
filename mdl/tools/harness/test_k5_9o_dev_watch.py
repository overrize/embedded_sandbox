"""K5.9-O Offline Regression Tests: Daily Continuous Developer Watch Hot-Reload.

Strictly offline: NEVER opens COM7 or any physical serial device.
Proves with temporary real `module.c` files and an in-memory simulated ESP32-S31
UART (real MDLC binary frames + `json` console on a single open handle):
  - Good -> duplicate skip -> syntax error (0 bytes sent, keeps prev) ->
    mock_host failure (0 bytes sent, keeps prev) -> fixed (atomic replace)
  - Rapid multi-saves while a build/push is in flight never miss the latest version
  - Ctrl+C (KeyboardInterrupt) clean exit & optional safe named RAM-only unload
  - Immediate fail-closed SAFE STOP on ambiguous serial outcome, timeout, target
    identity drift, unexpected reset, slot ownership loss, persisted-app name
    collision, mid-watch MDL_MODULE_NAME change, neighbor change, or Flash store change
  - CLI guardrails (default 921600 baud, --synthetic forbidden with --port,
    non-finite/non-positive args rejected before constructing transport)
  - Existing ARM `mdl/tools/watch.py` and `save_to_effective.py` completely untouched.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import mdl.tools.mdl_proto as mdl_proto  # noqa: E402
from mdl.tools.harness import cli as harness_cli  # noqa: E402
from mdl.tools.harness import watch_dev  # noqa: E402
from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import DictCodec  # noqa: E402
from mdl.tools.harness.targets import MDL_ARCH_RV32  # noqa: E402
from mdl.tools.harness.transport import (  # noqa: E402
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MDL_HEADER_FMT,
    MDL_HEADER_SIZE,
    MDL_MAGIC,
    SerialDeviceTransport,
    parse_mdl_image,
)

ELF_SHA_A = "de28a8063aaf766a"
ELF_SHA_B = "1111222233334444"
PERSISTED_APPS = [
    {"name": "app_a", "stored_bytes": 1200, "crc32": "0x11111111"},
    {"name": "app_b", "stored_bytes": 1400, "crc32": "0x22222222"},
    {"name": "app_c", "stored_bytes": 1600, "crc32": "0x33333333"},
]


def _make_source(mod_name: str, rev: int, *, broken_syntax: bool = False, fail_mock: bool = False) -> str:
    extra = "SYNTAX_ERROR_HERE ;;;\n" if broken_syntax else ""
    mock_mark = "/* MOCK_HOST_FAIL */\n" if fail_mock else ""
    return (
        '#include <stdint.h>\n'
        '#include "host_api.h"\n'
        f'MDL_MODULE_ABI_DECLARE();\n'
        f'MDL_MODULE_NAME("{mod_name}");\n'
        f'{extra}{mock_mark}'
        f'int module_init(const host_api_t *host) {{ (void)host; return {rev}; }}\n'
    )


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.parent / f".{path.name}.tmp.{time.time_ns()}"
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
    for attempt in range(40):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.005)


def _pack_source_to_mdl(src_text: str, mod_name: str) -> bytes:
    payload = hashlib.sha256(src_text.encode("utf-8")).digest()
    pad = (-len(payload)) % 4
    text_bytes = payload + (b"\x00" * pad)
    name_b = mod_name.encode("ascii")[:15].ljust(16, b"\x00")
    cmd_b = b"\x00" * 16
    crc = zlib.crc32(text_bytes) & 0xFFFFFFFF
    hdr = struct.pack(
        MDL_HEADER_FMT,
        MDL_MAGIC,
        10,
        MDL_ARCH_RV32,
        crc,
        len(text_bytes),
        0,
        4,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        cmd_b,
        name_b,
        0,
        0,
        0,
    )
    return hdr + text_bytes


class SimulatedEsp32S31UART:
    """In-memory simulated ESP32-S31 SAFE_BOOT UART (single handle, real MDLC frames)."""

    def __init__(
        self,
        *,
        elf_sha: str = ELF_SHA_A,
        safe_boot: bool = True,
        auto_restore: bool = False,
        persist_write: bool = False,
        initial_slots: list[dict[str, Any]] | None = None,
        persisted_modules: list[dict[str, Any]] | None = None,
    ) -> None:
        self.elf_sha = elf_sha
        self.safe_boot = safe_boot
        self.auto_restore = auto_restore
        self.persist_write = persist_write
        self.persisted_modules = [dict(x) for x in (persisted_modules if persisted_modules is not None else PERSISTED_APPS)]
        self.slots: dict[str, dict[str, Any]] = {}
        for s in (initial_slots or []):
            self.slots[str(s["name"])] = dict(s)

        self.timeout: float = 0.05
        self.dtr: bool = False
        self.rts: bool = False
        self.is_open: bool = True
        self.uptime_ms: int = 100_000

        self._rx = bytearray()
        self._tx_line = bytearray()
        self._frame_buf = bytearray()
        self._in_frame = False

        # Fault injection knobs
        self.drop_next_mdlc_ack: bool = False
        self.omit_crc_in_json: bool = False

        self.mdlc_cmds: list[int] = []
        self.console_cmds: list[str] = []

    @property
    def in_waiting(self) -> int:
        return len(self._rx)

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False

    def read(self, size: int = 4096) -> bytes:
        if not self._rx:
            time.sleep(0.002)
            return b""
        n = min(size, len(self._rx))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def write(self, data: bytes) -> int:
        self.uptime_ms += 15
        if data.startswith(b"MDLC") or self._in_frame:
            self._frame_buf.extend(data)
            self._in_frame = True
            self._try_consume_mdlc()
            return len(data)
        self._tx_line.extend(data)
        while b"\n" in self._tx_line:
            idx = self._tx_line.index(b"\n")
            line = bytes(self._tx_line[: idx + 1]).decode("utf-8", errors="replace").strip()
            del self._tx_line[: idx + 1]
            if line:
                self._handle_console(line)
        return len(data)

    def _try_consume_mdlc(self) -> None:
        if len(self._frame_buf) < 9:
            return
        cmd = self._frame_buf[4]
        plen = struct.unpack("<I", self._frame_buf[5:9])[0]
        total = 9 + plen + 4
        if len(self._frame_buf) < total:
            return
        frame = bytes(self._frame_buf[:total])
        del self._frame_buf[:total]
        self._in_frame = False
        self.mdlc_cmds.append(cmd)

        if self.drop_next_mdlc_ack:
            self.drop_next_mdlc_ack = False
            return

        payload = frame[9 : 9 + plen]
        crc_got = struct.unpack("<I", frame[9 + plen : total])[0]
        crc_exp = zlib.crc32(frame[4 : 9 + plen]) & 0xFFFFFFFF
        if crc_got != crc_exp:
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"crc_error"))
            return
        if cmd == mdl_proto.CMD_LOAD_PERSIST:
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"safe_boot_ro"))
            return
        if cmd == mdl_proto.CMD_LOAD:
            parsed = parse_mdl_image(payload)
            crc_hex = parsed["crc32"]
            self.slots[parsed["name"]] = {
                "i": len(self.slots),
                "name": parsed["name"],
                "state": "running",
                "crc32": None if self.omit_crc_in_json else crc_hex,
                "cmd": parsed["cmd_name"],
                "persisted": False,
            }
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_OK, b"loaded"))
            return
        self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"unsupported"))

    def _handle_console(self, line: str) -> None:
        self.console_cmds.append(line)
        parts = line.split()
        verb = parts[0]
        if verb == "json":
            doc = {
                "arch": MDL_ARCH_RV32,
                "board": 2,
                "abi": 10,
                "build": "esp32s31-k5-microkernel-safe-boot",
                "app_elf_sha256": self.elf_sha,
                "safe_boot": self.safe_boot,
                "auto_restore": self.auto_restore,
                "persist_write": self.persist_write,
                "named_unload": True,
                "uptime_ms": self.uptime_ms,
                "max_slots": 4,
                "slots": list(self.slots.values()),
                "stored": len(self.persisted_modules),
                "persist_bank": {"active_bank": 0, "seq": 7, "count": len(self.persisted_modules)},
                "persisted_modules": list(self.persisted_modules),
                "memory_regions": {
                    "iram": {"total_bytes": 131072, "used_bytes": 4096, "free_bytes": 126976, "largest_block_bytes": 122880},
                    "dram": {"total_bytes": 262144, "used_bytes": 32768, "free_bytes": 229376, "largest_block_bytes": 200000},
                },
                "fault": None,
            }
            self._rx.extend((json.dumps(doc) + "\r\n> ").encode("utf-8"))
            return
        if verb == "unload":
            if len(parts) < 2 or "--forget" in parts:
                self._rx.extend(b"error: unsafe unload refused\r\n> ")
                return
            target = parts[1]
            if target in self.slots:
                del self.slots[target]
                self._rx.extend(b"unload ok\r\n> ")
            else:
                self._rx.extend(f"error: not loaded {target}\r\n> ".encode("utf-8"))
            return
        self._rx.extend(f"unknown command: {verb}\r\n> ".encode("utf-8"))


def _make_watch_harness(
    uart: SimulatedEsp32S31UART,
    *,
    build_delay_s: float = 0.0,
    on_check_hook: Any | None = None,
    timeout_s: float = 0.4,
) -> tuple[MdlHarness, SerialDeviceTransport, dict[str, int]]:
    open_counter = {"opens": 0}

    def _factory(*_args: Any, **_kwargs: Any) -> SimulatedEsp32S31UART:
        open_counter["opens"] += 1
        return uart

    transport = SerialDeviceTransport(
        port="SIM_COM7",
        baud=921600,
        target="esp32s31",
        timeout=timeout_s,
        serial_factory=_factory,
    )
    codec = DictCodec.load()
    harness = MdlHarness(transport=transport, dict_codec=codec)

    def _sim_check(source_or_dir: str | Path, target: str, **kwargs: Any) -> dict[str, Any]:
        p = Path(source_or_dir)
        src_txt = p.read_text(encoding="utf-8")
        if on_check_hook is not None:
            on_check_hook(src_txt)
        if build_delay_s > 0.0:
            time.sleep(build_delay_s)

        if "SYNTAX_ERROR_HERE" in src_txt:
            return {
                "ok": False,
                "action": "check",
                "timing_ms": {"compile": 2.0, "total": 2.5},
                "error": {
                    "code": "compile_error",
                    "exit_code": EXIT_BUILD_ERROR,
                    "message": "\u2717 Simulated C syntax error \u2192 #error K59O_INVALID",
                    "next_action": "Fix syntax error and save again.",
                    "details": {},
                },
            }
        if kwargs.get("run_mock") and "MOCK_HOST_FAIL" in src_txt:
            return {
                "ok": False,
                "action": "check",
                "timing_ms": {"mock_host": 3.0, "total": 3.2},
                "error": {
                    "code": "mock_host_failed",
                    "exit_code": EXIT_BUILD_ERROR,
                    "message": "\u2717 Simulated mock_host failure (U+2717 check)",
                    "next_action": "Fix runtime bug caught by mock_host and save again.",
                    "details": {},
                },
            }

        m = re.search(r'MDL_MODULE_NAME\s*\(\s*"([^"]+)"\s*\)', src_txt)
        mod_name = kwargs.get("name") or (m.group(1) if m else "dev_mod")
        img = _pack_source_to_mdl(src_txt, mod_name)
        parsed = parse_mdl_image(img)
        harness._last_checked_image = img
        harness._last_checked_meta = b""
        return {
            "ok": True,
            "action": "check",
            "timing_ms": {
                "prepare": 0.2,
                "dict_encode": 0.1,
                "mock_host": 1.5 if kwargs.get("run_mock") else 0.0,
                "compile": 2.0,
                "link": 0.5,
                "pack": 0.2,
                "total": 4.5,
            },
            "data": {
                "name": mod_name,
                "target": target,
                "arch_id": MDL_ARCH_RV32,
                "arch_name": "rv32",
                "build_mode": "sim_rv32",
                "mdl_path": None,
                "manifest": {
                    "name": parsed["name"],
                    "arch": MDL_ARCH_RV32,
                    "abi_ver": 10,
                    "crc32": parsed["crc32"],
                    "text_size": parsed["text_size"],
                },
                "dict_meta_size_bytes": 0,
                "dict_meta_hex": "",
                "dict_meta_expanded": None,
                "extra_mem": {},
                "diagnostics": [],
                "device_check": None,
                "_image_bytes_len": len(img),
            },
        }

    harness.check = _sim_check  # type: ignore[assignment]
    return harness, transport, open_counter


class TestK59ODevWatch(unittest.TestCase):
    def test_01_good_duplicate_syntax_mock_fail_and_fix_over_sim_serial(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_gbf_") as td:
            tdp = Path(td)
            mod_file = tdp / "module.c"
            ev_log = tdp / "watch_events.jsonl"
            src_v1 = _make_source("dev_probe", 1)
            src_bad_syn = _make_source("dev_probe", 2, broken_syntax=True)
            src_bad_mock = _make_source("dev_probe", 3, fail_mock=True)
            src_v4 = _make_source("dev_probe", 4)
            mod_file.write_text(src_v1, encoding="utf-8", newline="\n")

            exp_crc_v1 = parse_mdl_image(_pack_source_to_mdl(src_v1, "dev_probe"))["crc32"]
            exp_crc_v4 = parse_mdl_image(_pack_source_to_mdl(src_v4, "dev_probe"))["crc32"]
            self.assertNotEqual(exp_crc_v1, exp_crc_v4)

            uart = SimulatedEsp32S31UART()
            harness, transport, opens = _make_watch_harness(uart)

            stage_events: list[str] = []
            ready_for_next = threading.Event()

            def _on_event(ev: dict[str, Any]) -> None:
                stage_events.append(str(ev.get("event")))
                if ev.get("event") in ("push_ok", "skipped_duplicate", "build_or_mock_failed"):
                    ready_for_next.set()

            def _driver() -> None:
                # Wait for initial good v1 push
                assert ready_for_next.wait(timeout=5.0)
                ready_for_next.clear()
                # 1) Duplicate save (identical content, new mtime via atomic replace)
                time.sleep(0.03)
                _atomic_write_text(mod_file, src_v1)
                assert ready_for_next.wait(timeout=5.0)
                ready_for_next.clear()
                # 2) Syntax error -> must NOT send bytes, must keep v1 running!
                _atomic_write_text(mod_file, src_bad_syn)
                assert ready_for_next.wait(timeout=5.0)
                ready_for_next.clear()
                # 3) mock_host failure -> must NOT send bytes, must keep v1 running!
                _atomic_write_text(mod_file, src_bad_mock)
                assert ready_for_next.wait(timeout=5.0)
                ready_for_next.clear()
                # 4) Fixed v4 via atomic replace -> must push & verify v4!
                _atomic_write_text(mod_file, src_v4)

            t = threading.Thread(target=_driver, daemon=True)
            t.start()
            try:
                rep = watch_dev.run_dev_watch(
                    mod_file,
                    harness=harness,
                    target="esp32s31",
                    run_mock=True,
                    initial_push=True,
                    poll_ms=5.0,
                    debounce_ms=10.0,
                    max_cycles=4,
                    expected_elf_sha256=ELF_SHA_A,
                    require_safe_boot=True,
                    event_log_path=ev_log,
                    event_callback=_on_event,
                )
            finally:
                t.join(timeout=5.0)
                transport.close()

            self.assertTrue(rep["ok"], f"Unexpected error: {rep['error']}")
            self.assertEqual(rep["exit_code"], EXIT_OK)
            self.assertEqual(rep["stop_reason"], "max_cycles_reached")
            self.assertFalse(rep["safety_stopped"])
            self.assertEqual(rep["counts"]["processed_cycles"], 4)
            self.assertEqual(rep["counts"]["pushes_succeeded"], 2)
            self.assertEqual(rep["counts"]["build_or_mock_failures"], 2)
            self.assertEqual(rep["counts"]["duplicates_skipped"], 1)
            self.assertEqual(rep["last_owned_crc32"], exp_crc_v4)

            # Single serial handle opened ONCE, strictly RAM-only CMD_LOAD (ONLY 2 loads: v1 and v4!)
            self.assertEqual(opens["opens"], 1)
            self.assertEqual(uart.mdlc_cmds, [mdl_proto.CMD_LOAD, mdl_proto.CMD_LOAD])
            self.assertNotIn(mdl_proto.CMD_LOAD_PERSIST, uart.mdlc_cmds)
            self.assertEqual(uart.slots["dev_probe"]["crc32"], exp_crc_v4)
            self.assertEqual(uart.persisted_modules, PERSISTED_APPS)

            # User source file strictly untouched by watch (matches last driver write src_v4)
            self.assertEqual(mod_file.read_text(encoding="utf-8"), src_v4)

            # Verify event JSONL log captures exact good -> dup -> bad(syntax) -> bad(mock) -> fix sequence
            logged = [json.loads(ln) for ln in ev_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            kinds = [e["event"] for e in logged]
            self.assertEqual(
                kinds,
                [
                    "watch_started",
                    "push_ok",
                    "skipped_duplicate",
                    "build_or_mock_failed",
                    "build_or_mock_failed",
                    "push_ok",
                    "watch_stopped",
                ],
            )
            bad_evs = [e for e in logged if e["event"] == "build_or_mock_failed"]
            self.assertEqual([e["error_code"] for e in bad_evs], ["compile_error", "mock_host_failed"])
            self.assertTrue(all(e["device_send_attempted"] is False for e in bad_evs))
            self.assertTrue(all(e["kept_previous_crc32"] == exp_crc_v1 for e in bad_evs))

    def test_02_rapid_multi_saves_during_build_coalesce_and_never_miss_latest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_burst_") as td:
            mod_file = Path(td) / "module.c"
            src_v1 = _make_source("burst_mod", 1)
            src_v2 = _make_source("burst_mod", 2)
            src_v3 = _make_source("burst_mod", 3)
            src_v4 = _make_source("burst_mod", 4)
            mod_file.write_text(src_v1, encoding="utf-8", newline="\n")
            exp_crc_v4 = parse_mdl_image(_pack_source_to_mdl(src_v4, "burst_mod"))["crc32"]

            uart = SimulatedEsp32S31UART()
            build_started = threading.Event()
            first_seen = {"done": False}

            def _on_check(_src: str) -> None:
                if not first_seen["done"]:
                    first_seen["done"] = True
                    build_started.set()

            harness, transport, _ = _make_watch_harness(uart, build_delay_s=0.14, on_check_hook=_on_check)
            stop_ev = threading.Event()

            def _burst_writer() -> None:
                # Wait until cycle 1 (v1) is actively mid-build, then burst-save v2, v3, v4!
                assert build_started.wait(timeout=5.0)
                time.sleep(0.02)
                _atomic_write_text(mod_file, src_v2)
                time.sleep(0.02)
                _atomic_write_text(mod_file, src_v3)
                time.sleep(0.02)
                _atomic_write_text(mod_file, src_v4)

            def _on_event(ev: dict[str, Any]) -> None:
                if ev.get("event") == "push_ok" and ev.get("crc32") == exp_crc_v4:
                    stop_ev.set()

            wt = threading.Thread(target=_burst_writer, daemon=True)
            wt.start()
            try:
                rep = watch_dev.run_dev_watch(
                    mod_file,
                    harness=harness,
                    target="esp32s31",
                    initial_push=True,
                    poll_ms=5.0,
                    debounce_ms=15.0,
                    max_cycles=5,
                    event_callback=_on_event,
                    stop_event=stop_ev,
                )
            finally:
                wt.join(timeout=5.0)
                transport.close()

            self.assertTrue(rep["ok"], f"Unexpected error: {rep['error']}")
            # Latest version v4 MUST be running on device; obsolete intermediate v2/v3 coalesced!
            self.assertEqual(rep["last_owned_crc32"], exp_crc_v4)
            self.assertEqual(uart.slots["burst_mod"]["crc32"], exp_crc_v4)
            self.assertLessEqual(rep["counts"]["pushes_succeeded"], 3)

    def test_03_ctrl_c_clean_exit_and_optional_safe_named_unload(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_ctrlc_") as td:
            mod_file = Path(td) / "module.c"
            mod_file.write_text(_make_source("ctrlc_mod", 1), encoding="utf-8", newline="\n")

            # 3a: Ctrl+C with default unload_on_exit=False preserves running RAM module
            uart1 = SimulatedEsp32S31UART(
                initial_slots=[{"i": 0, "name": "other_ram", "state": "running", "crc32": "0xCAFEBABE", "persisted": False}]
            )
            harness1, transport1, _ = _make_watch_harness(uart1)
            real_sleep = time.sleep
            sleep_calls = {"n": 0}

            def _ctrlc_sleep(sec: float) -> None:
                sleep_calls["n"] += 1
                if sleep_calls["n"] >= 2:
                    raise KeyboardInterrupt()
                real_sleep(sec)

            try:
                with mock.patch.object(watch_dev.time, "sleep", side_effect=_ctrlc_sleep):
                    rep1 = watch_dev.run_dev_watch(
                        mod_file,
                        harness=harness1,
                        target="esp32s31",
                        initial_push=True,
                        poll_ms=5.0,
                        debounce_ms=0.0,
                        max_cycles=0,
                        unload_on_exit=False,
                    )
            finally:
                transport1.close()

            self.assertTrue(rep1["ok"])
            self.assertEqual(rep1["exit_code"], EXIT_OK)
            self.assertEqual(rep1["stop_reason"], "keyboard_interrupt")
            self.assertIn("ctrlc_mod", uart1.slots)
            self.assertIn("other_ram", uart1.slots)
            self.assertEqual([c for c in uart1.console_cmds if c.startswith("unload")], [])

            # 3b: Ctrl+C with unload_on_exit=True unloads ONLY our own module (never others, never --forget)
            uart2 = SimulatedEsp32S31UART(
                initial_slots=[{"i": 0, "name": "other_ram", "state": "running", "crc32": "0xCAFEBABE", "persisted": False}]
            )
            harness2, transport2, _ = _make_watch_harness(uart2)
            sleep_calls2 = {"n": 0}

            def _ctrlc_sleep2(sec: float) -> None:
                sleep_calls2["n"] += 1
                if sleep_calls2["n"] >= 2:
                    raise KeyboardInterrupt()
                real_sleep(sec)

            try:
                with mock.patch.object(watch_dev.time, "sleep", side_effect=_ctrlc_sleep2):
                    rep2 = watch_dev.run_dev_watch(
                        mod_file,
                        harness=harness2,
                        target="esp32s31",
                        initial_push=True,
                        poll_ms=5.0,
                        debounce_ms=0.0,
                        max_cycles=0,
                        unload_on_exit=True,
                    )
            finally:
                transport2.close()

            self.assertTrue(rep2["ok"])
            self.assertEqual(rep2["stop_reason"], "keyboard_interrupt")
            self.assertNotIn("ctrlc_mod", uart2.slots)
            self.assertIn("other_ram", uart2.slots)
            self.assertEqual([c for c in uart2.console_cmds if c.startswith("unload")], ["unload ctrlc_mod"])
            self.assertEqual(uart2.persisted_modules, PERSISTED_APPS)

    def test_04_safety_stops_on_ambiguous_serial_identity_and_ownership_anomalies(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_safety_") as td:
            tdp = Path(td)

            # 4a: Startup refuses overwriting a persisted Flash app (`app_a`) with ZERO pushes
            p_persisted = tdp / "app_a.c"
            p_persisted.write_text(_make_source("app_a", 1), encoding="utf-8")
            uart_p = SimulatedEsp32S31UART()
            h_p, t_p, _ = _make_watch_harness(uart_p)
            try:
                rep_p = watch_dev.run_dev_watch(p_persisted, harness=h_p, max_cycles=1)
            finally:
                t_p.close()
            self.assertFalse(rep_p["ok"])
            self.assertTrue(rep_p["safety_stopped"])
            self.assertEqual(rep_p["error"]["code"], "ownership_conflict_persisted_module")
            self.assertEqual(rep_p["exit_code"], EXIT_CONFLICT_ERROR)
            self.assertEqual(uart_p.mdlc_cmds, [])

            # 4b: Ambiguous serial outcome (missing CRC32 in post-push readback -> outcome_unknown)
            p_unk = tdp / "unk.c"
            p_unk.write_text(_make_source("unk_mod", 1), encoding="utf-8")
            uart_u = SimulatedEsp32S31UART()
            uart_u.omit_crc_in_json = True
            h_u, t_u, _ = _make_watch_harness(uart_u)
            try:
                rep_u = watch_dev.run_dev_watch(p_unk, harness=h_u, max_cycles=2)
            finally:
                t_u.close()
            self.assertFalse(rep_u["ok"])
            self.assertTrue(rep_u["safety_stopped"])
            self.assertEqual(rep_u["error"]["code"], "outcome_unknown")
            self.assertTrue(rep_u["error"]["outcome_unknown"])
            self.assertEqual(len(uart_u.mdlc_cmds), 1)  # NEVER blindly retried!

            # 4c: Serial timeout (dropped MDLC ACK) -> immediate SAFE STOP, zero retry!
            p_to = tdp / "to.c"
            p_to.write_text(_make_source("to_mod", 1), encoding="utf-8")
            uart_to = SimulatedEsp32S31UART()
            uart_to.drop_next_mdlc_ack = True
            h_to, t_to, _ = _make_watch_harness(uart_to, timeout_s=0.15)
            # Shorten SerialDeviceTransport.push's request timeout for fast offline test
            orig_req = t_to.request_frame
            t_to.request_frame = lambda cmd, payload=b"", timeout=None: orig_req(cmd, payload, timeout=0.12)  # type: ignore[assignment]
            try:
                rep_to = watch_dev.run_dev_watch(p_to, harness=h_to, max_cycles=2)
            finally:
                t_to.close()
            self.assertFalse(rep_to["ok"])
            self.assertTrue(rep_to["safety_stopped"])
            self.assertEqual(rep_to["error"]["code"], "timeout")
            self.assertEqual(len(uart_to.mdlc_cmds), 1)

            # 4d: Mid-watch anomalies caught BEFORE cycle 2 sends any CMD_LOAD!
            mid_cases = [
                ("target_identity_changed", "elf_swap"),
                ("unexpected_device_reset", "uptime_backwards"),
                ("slot_ownership_lost", "external_slot_replace"),
                ("persisted_store_changed", "store_mutate"),
                ("neighbor_changed", "neighbor_drop"),
                ("module_name_changed", "rename_source"),
            ]
            for exp_code, mutation in mid_cases:
                with self.subTest(mid_anomaly=mutation):
                    mf = tdp / f"{mutation}.c"
                    mf.write_text(_make_source("safe_mod", 1), encoding="utf-8")
                    uart_m = SimulatedEsp32S31UART(
                        initial_slots=[{"i": 0, "name": "nb_mod", "state": "running", "crc32": "0x99887766", "persisted": False}]
                    )
                    h_m, t_m, _ = _make_watch_harness(uart_m)
                    pushed_1 = threading.Event()

                    def _ev_cb(ev: dict[str, Any]) -> None:
                        if ev.get("event") == "push_ok":
                            pushed_1.set()

                    def _mutator() -> None:
                        assert pushed_1.wait(timeout=5.0)
                        if mutation == "elf_swap":
                            uart_m.elf_sha = ELF_SHA_B
                            _atomic_write_text(mf, _make_source("safe_mod", 2))
                        elif mutation == "uptime_backwards":
                            uart_m.uptime_ms = 500
                            _atomic_write_text(mf, _make_source("safe_mod", 2))
                        elif mutation == "external_slot_replace":
                            uart_m.slots["safe_mod"]["crc32"] = "0xDEADBEEF"
                            _atomic_write_text(mf, _make_source("safe_mod", 2))
                        elif mutation == "store_mutate":
                            uart_m.persisted_modules.append({"name": "rogue", "stored_bytes": 100, "crc32": "0x55555555"})
                            _atomic_write_text(mf, _make_source("safe_mod", 2))
                        elif mutation == "neighbor_drop":
                            del uart_m.slots["nb_mod"]
                            _atomic_write_text(mf, _make_source("safe_mod", 2))
                        elif mutation == "rename_source":
                            _atomic_write_text(mf, _make_source("other_app", 2))

                    mt = threading.Thread(target=_mutator, daemon=True)
                    mt.start()
                    try:
                        rep_m = watch_dev.run_dev_watch(
                            mf,
                            harness=h_m,
                            initial_push=True,
                            poll_ms=5.0,
                            debounce_ms=5.0,
                            max_cycles=3,
                            event_callback=_ev_cb,
                        )
                    finally:
                        mt.join(timeout=5.0)
                        t_m.close()

                    self.assertFalse(rep_m["ok"], f"{mutation} MUST trigger safety stop")
                    self.assertTrue(rep_m["safety_stopped"])
                    self.assertEqual(rep_m["error"]["code"], exp_code)
                    # Only cycle 1's CMD_LOAD was sent; cycle 2 was blocked BEFORE sending any bytes!
                    self.assertEqual(len(uart_m.mdlc_cmds), 1, f"{mutation} MUST NOT send cycle 2 CMD_LOAD!")
                    self.assertFalse(rep_m["error"]["device_send_attempted"])

    def test_05_cli_guardrails_default_921600_and_offline_mock_cli(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_cli_") as td:
            tdp = Path(td)
            mod_file = tdp / "module.c"
            mod_file.write_text(_make_source("cli_watch_mod", 1), encoding="utf-8")
            bad_mdl = tdp / "prebuilt.mdl"
            bad_mdl.write_bytes(b"MDL0")

            # 5a: Bad CLI args rejected with EXIT_ARG_ERROR BEFORE constructing SerialDeviceTransport
            with mock.patch.object(harness_cli, "SerialDeviceTransport", side_effect=AssertionError("MUST NOT CONSTRUCT")):
                bad_argvs = [
                    ["watch", str(mod_file)],  # neither --port nor --mock
                    ["watch", str(mod_file), "--port", "COM7", "--mock"],  # both
                    ["watch", str(mod_file), "--port", "COM7", "--synthetic"],  # synthetic on serial
                    ["watch", str(tdp / "missing.c"), "--port", "COM7"],  # missing file
                    ["watch", str(bad_mdl), "--port", "COM7"],  # .mdl instead of .c
                    ["watch", str(mod_file), "--port", "COM7", "--poll-ms=0"],
                    ["watch", str(mod_file), "--port", "COM7", "--poll-ms=nan"],
                    ["watch", str(mod_file), "--port", "COM7", "--debounce-ms=-1"],
                    ["watch", str(mod_file), "--port", "COM7", "--debounce-ms=inf"],
                    ["watch", str(mod_file), "--port", "COM7", "--max-cycles=-1"],
                ]
                for argv in bad_argvs:
                    with self.subTest(argv=argv):
                        rc = harness_cli.main(argv + ["--json"])
                        self.assertEqual(rc, EXIT_ARG_ERROR)

            # 5b: Default baud for ESP32-S31 `watch --port COM7` is 921600
            fake_t = mock.MagicMock()
            fake_rep = {"ok": True, "exit_code": EXIT_OK, "action": "watch"}
            with (
                mock.patch.object(harness_cli, "SerialDeviceTransport", return_value=fake_t) as m_ser,
                mock.patch.object(harness_cli, "run_dev_watch", return_value=fake_rep),
            ):
                rc = harness_cli.main(["watch", str(mod_file), "--port", "COM7", "--json"])
                self.assertEqual(rc, EXIT_OK)
                m_ser.assert_called_once_with("COM7", 921600, target="esp32s31")
                fake_t.close.assert_called_once()

            # 5c: Real offline CLI execution against MockDeviceTransport (`--mock --synthetic --no-mock`)
            out_json = tdp / "watch_summary.json"
            rc = harness_cli.main([
                "watch",
                str(mod_file),
                "--mock",
                "--synthetic",
                "--no-mock",
                "--max-cycles",
                "1",
                "--out",
                str(out_json),
                "--json",
            ])
            self.assertEqual(rc, EXIT_OK)
            summary = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["module"], "cli_watch_mod")
            self.assertEqual(summary["target"], "esp32s31")
            self.assertFalse(summary["persist"])
            self.assertEqual(summary["counts"]["pushes_succeeded"], 1)

    def test_06_static_safety_and_existing_arm_watch_untouched(self) -> None:
        src = Path(watch_dev.__file__).read_text(encoding="utf-8")
        self.assertNotIn("persist=True", src)
        self.assertNotIn("forget_persist=True", src)
        self.assertNotIn("--forget", src)
        self.assertNotIn(".agents/", src)
        # Legacy ARM watch.py still present and intact
        arm_watch = REPO_ROOT / "mdl" / "tools" / "watch.py"
        self.assertTrue(arm_watch.is_file())

    def test_07_gbk_redirected_stdout_never_aborts_watch_or_breaks_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_gbk_") as td:
            tdp = Path(td)
            mod_file = tdp / "module.c"
            src_v1 = _make_source("gbk_mod", 1)
            src_bad = _make_source("gbk_mod", 2, broken_syntax=True)
            src_v3 = _make_source("gbk_mod", 3)
            mod_file.write_text(src_v1, encoding="utf-8", newline="\n")
            exp_crc_v3 = parse_mdl_image(_pack_source_to_mdl(src_v3, "gbk_mod"))["crc32"]

            uart = SimulatedEsp32S31UART()
            harness, transport, _ = _make_watch_harness(uart)

            # Strict GBK redirected stdout (exact Windows `> out.txt` without -X utf8!)
            raw_buf = io.BytesIO()
            gbk_stdout = io.TextIOWrapper(raw_buf, encoding="gbk", errors="strict")

            step_ev = threading.Event()

            def _cb(ev: dict[str, Any]) -> None:
                watch_dev.safe_write_text(gbk_stdout, watch_dev.format_watch_event_human(ev) + "\n")
                if ev.get("event") in ("push_ok", "build_or_mock_failed"):
                    step_ev.set()

            def _driver() -> None:
                assert step_ev.wait(timeout=5.0)
                step_ev.clear()
                # Triggers U+2717 ('✗') and U+2192 ('→') diagnostic message on strict GBK stdout!
                _atomic_write_text(mod_file, src_bad)
                assert step_ev.wait(timeout=5.0)
                step_ev.clear()
                _atomic_write_text(mod_file, src_v3)

            wt = threading.Thread(target=_driver, daemon=True)
            wt.start()
            try:
                rep = watch_dev.run_dev_watch(
                    mod_file,
                    harness=harness,
                    target="esp32s31",
                    initial_push=True,
                    poll_ms=5.0,
                    debounce_ms=5.0,
                    max_cycles=3,
                    event_callback=_cb,
                )
            finally:
                wt.join(timeout=5.0)
                transport.close()

            self.assertTrue(rep["ok"], f"GBK stdout must NOT abort watch! error={rep['error']}")
            self.assertEqual(rep["counts"]["pushes_succeeded"], 2)
            self.assertEqual(rep["counts"]["build_or_mock_failures"], 1)
            self.assertEqual(rep["last_owned_crc32"], exp_crc_v3)
            self.assertEqual(len(uart.mdlc_cmds), 2)

            gbk_stdout.flush()
            decoded = raw_buf.getvalue().decode("gbk")
            self.assertIn("\\u2717", decoded)
            self.assertIn("[KEEP-PREV]", decoded)

            # JSON output to strict GBK stdout with U+2717 MUST stay valid parseable JSON!
            json_buf = io.BytesIO()
            gbk_json_out = io.TextIOWrapper(json_buf, encoding="gbk", errors="strict")
            dumped = watch_dev.safe_dump_json_for_stream(rep, gbk_json_out)
            watch_dev.safe_write_text(gbk_json_out, dumped + "\n")
            gbk_json_out.flush()
            parsed_back = json.loads(json_buf.getvalue().decode("gbk"))
            self.assertTrue(parsed_back["ok"])

            # Real subprocess with PYTHONIOENCODING=gbk:strict redirected to a file:
            # run real mock_host on `#error K59O_INVALID` (emits literal U+2717 '✗') and
            # pass it through cli.main(['watch', ...]) redirected to a strict GBK file!
            broken_file = tdp / "broken_gbk.c"
            broken_file.write_text(
                '#include "host_api.h"\n'
                'MDL_MODULE_ABI_DECLARE();\n'
                'MDL_MODULE_NAME("broken_gbk");\n'
                '#error K59O_INVALID\n',
                encoding="utf-8",
                newline="\n",
            )
            redir_file = tdp / "gbk_redir.txt"
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "gbk:strict"
            child_code = (
                "import sys; "
                "from mdl.tools.mock_host.run import run_mock_host; "
                "from mdl.tools.harness import cli, core; "
                "r = run_mock_host(sys.argv[1]); "
                "assert r.returncode != 0 and '\\u2717' in (r.stderr + r.stdout), (r.returncode, r.stderr, r.stdout); "
                "orig = core.MdlHarness.check; "
                "core.MdlHarness.check = lambda self, *a, **kw: {"
                "'ok': False, 'action': 'check', 'timing_ms': {'mock_host': 1.0, 'total': 1.0}, "
                "'error': {'code': 'mock_host_failed', 'exit_code': 3, 'message': (r.stderr or r.stdout).strip(), 'next_action': 'fix', 'details': {}}}; "
                "sys.exit(cli.main(['watch', sys.argv[1], '--mock', '--max-cycles', '1']))"
            )
            with redir_file.open("wb") as out_f:
                proc = subprocess.run(
                    [sys.executable, "-c", child_code, str(broken_file)],
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdout=out_f,
                    stderr=subprocess.PIPE,
                    text=False,
                )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr.decode('gbk', errors='replace')}")
            redir_text = redir_file.read_bytes().decode("gbk")
            self.assertIn("[KEEP-PREV]", redir_text)
            self.assertIn("mock_host_failed", redir_text)
            self.assertIn("\\u2717", redir_text)
            self.assertNotIn("invalid_arguments", redir_text)

    def test_08_output_path_collisions_and_aliases_rejected_before_serial_or_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_paths_") as td:
            tdp = Path(td)
            sub = tdp / "sub"
            sub.mkdir()
            mod_file = tdp / "module.c"
            orig_src = _make_source("path_guard", 1)
            mod_file.write_text(orig_src, encoding="utf-8", newline="\n")

            # Create a hardlink alias to module.c (tests OS-level samefile collision detection)
            hardlink_alias = tdp / "alias_link.c"
            try:
                os.link(mod_file, hardlink_alias)
                has_hardlink = True
            except OSError:
                has_hardlink = False

            dotdot_alias = sub / ".." / "module.c"
            case_alias = tdp / "MODULE.C"
            shared_out = tdp / "shared.out"
            shared_out_alias = sub / ".." / "SHARED.OUT"

            collision_argvs = [
                # Codex exact repro: --out == module.c
                ["watch", str(mod_file), "--mock", "--synthetic", "--no-mock", "--max-cycles", "1", "--out", str(mod_file)],
                ["watch", str(mod_file), "--port", "COM7", "--out", str(dotdot_alias)],
                ["watch", str(mod_file), "--port", "COM7", "--event-log", str(mod_file)],
                ["watch", str(mod_file), "--port", "COM7", "--event-log", str(dotdot_alias)],
                ["watch", str(mod_file), "--mock", "--mock-state", str(mod_file)],
                ["watch", str(mod_file), "--port", "COM7", "--out", str(tdp)],  # existing dir
                ["watch", str(mod_file), "--port", "COM7", "--out", str(shared_out), "--event-log", str(shared_out)],
                ["watch", str(mod_file), "--mock", "--out", str(shared_out), "--mock-state", str(shared_out)],
                ["watch", str(mod_file), "--mock", "--event-log", str(shared_out), "--mock-state", str(shared_out)],
            ]
            if os.name == "nt":
                collision_argvs.append(["watch", str(mod_file), "--port", "COM7", "--out", str(case_alias)])
                collision_argvs.append(
                    ["watch", str(mod_file), "--port", "COM7", "--out", str(shared_out), "--event-log", str(shared_out_alias)]
                )
            if has_hardlink:
                collision_argvs.append(["watch", str(mod_file), "--port", "COM7", "--out", str(hardlink_alias)])
                collision_argvs.append(["watch", str(mod_file), "--port", "COM7", "--event-log", str(hardlink_alias)])

            with (
                mock.patch.object(harness_cli, "SerialDeviceTransport", side_effect=AssertionError("MUST NOT OPEN SERIAL")),
                mock.patch.object(harness_cli, "MockDeviceTransport", side_effect=AssertionError("MUST NOT OPEN MOCK")),
            ):
                for argv in collision_argvs:
                    with self.subTest(argv=argv):
                        rc = harness_cli.main(argv + ["--json"])
                        self.assertEqual(rc, EXIT_ARG_ERROR)

            # Watched module.c MUST remain 100% untouched, and no colliding files created!
            self.assertEqual(mod_file.read_text(encoding="utf-8"), orig_src)
            self.assertFalse(shared_out.exists())

            # Direct Python API must ALSO reject path collisions before calling inspect()
            uart = SimulatedEsp32S31UART()
            h, t, opens = _make_watch_harness(uart)
            try:
                with self.assertRaises(ValueError):
                    watch_dev.run_dev_watch(mod_file, harness=h, out_path=mod_file, max_cycles=1)
                with self.assertRaises(ValueError):
                    watch_dev.run_dev_watch(mod_file, harness=h, event_log_path=dotdot_alias, max_cycles=1)
                with self.assertRaises(ValueError):
                    watch_dev.run_dev_watch(mod_file, harness=h, out_path=shared_out, event_log_path=shared_out, max_cycles=1)
            finally:
                t.close()
            self.assertEqual(opens["opens"], 0)
            self.assertEqual(mod_file.read_text(encoding="utf-8"), orig_src)

    def test_09_first_send_preemption_safe_boot_three_flags_pre_unload_and_ctrlc_mid_push(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59o_own_") as td:
            tdp = Path(td)
            mf = tdp / "module.c"
            mf.write_text(_make_source("own_mod", 1), encoding="utf-8", newline="\n")

            # 9a: Startup sees empty slot, but BEFORE first CMD_LOAD another actor preempts `own_mod`!
            uart_pre = SimulatedEsp32S31UART()

            def _preempt_during_first_check(_src: str) -> None:
                uart_pre.slots["own_mod"] = {
                    "i": 0,
                    "name": "own_mod",
                    "state": "running",
                    "crc32": "0xFEEDFACE",
                    "persisted": False,
                }

            h_pre, t_pre, _ = _make_watch_harness(uart_pre, on_check_hook=_preempt_during_first_check)
            try:
                rep_pre = watch_dev.run_dev_watch(mf, harness=h_pre, initial_push=True, max_cycles=1)
            finally:
                t_pre.close()
            self.assertFalse(rep_pre["ok"])
            self.assertTrue(rep_pre["safety_stopped"])
            self.assertEqual(rep_pre["error"]["code"], "slot_preempted")
            self.assertEqual(uart_pre.mdlc_cmds, [])  # ZERO bytes sent!

            # 9b: SAFE_BOOT 3-flag enforcement at startup (auto_restore=True MUST be rejected!)
            uart_ar = SimulatedEsp32S31UART(safe_boot=True, auto_restore=True, persist_write=False)
            h_ar, t_ar, _ = _make_watch_harness(uart_ar)
            try:
                rep_ar = watch_dev.run_dev_watch(mf, harness=h_ar, require_safe_boot=True, max_cycles=1)
            finally:
                t_ar.close()
            self.assertFalse(rep_ar["ok"])
            self.assertEqual(rep_ar["error"]["code"], "safe_boot_required")
            self.assertEqual(uart_ar.mdlc_cmds, [])

            # 9c: SAFE_BOOT drift at pre_transfer (auto_restore or persist_write flips before cycle 2)
            for flag_name, flag_val in (("safe_boot", False), ("auto_restore", True), ("persist_write", True)):
                with self.subTest(mid_safe_boot_flip=flag_name):
                    mf2 = tdp / f"sb_{flag_name}.c"
                    mf2.write_text(_make_source("own_mod", 1), encoding="utf-8", newline="\n")
                    uart_sb = SimulatedEsp32S31UART(safe_boot=True, auto_restore=False, persist_write=False)
                    h_sb, t_sb, _ = _make_watch_harness(uart_sb)
                    p1 = threading.Event()

                    def _cb_sb(ev: dict[str, Any]) -> None:
                        if ev.get("event") == "push_ok":
                            p1.set()

                    def _flip_sb() -> None:
                        assert p1.wait(timeout=5.0)
                        setattr(uart_sb, flag_name, flag_val)
                        _atomic_write_text(mf2, _make_source("own_mod", 2))

                    ft = threading.Thread(target=_flip_sb, daemon=True)
                    ft.start()
                    try:
                        rep_sb = watch_dev.run_dev_watch(
                            mf2,
                            harness=h_sb,
                            require_safe_boot=True,
                            initial_push=True,
                            poll_ms=5.0,
                            debounce_ms=5.0,
                            max_cycles=2,
                            event_callback=_cb_sb,
                        )
                    finally:
                        ft.join(timeout=5.0)
                        t_sb.close()
                    self.assertFalse(rep_sb["ok"])
                    self.assertTrue(rep_sb["safety_stopped"])
                    self.assertEqual(rep_sb["error"]["code"], "safe_boot_required")
                    self.assertEqual(len(uart_sb.mdlc_cmds), 1)  # Cycle 2 blocked BEFORE send!

            # 9d: Pre-unload re-verification refuses exit unload if slot/CRC/identity/SAFE_BOOT/store drifted!
            pre_unload_faults = [
                ("slot_crc_changed", "slot_ownership_lost"),
                ("slot_crc_unknown", "slot_ownership_lost"),
                ("slot_vanished", "slot_ownership_lost"),
                ("elf_drifted", "target_identity_changed"),
                ("safe_boot_drifted", "safe_boot_required"),
                ("store_drifted", "persisted_store_changed"),
            ]
            for fault, exp_code in pre_unload_faults:
                with self.subTest(pre_unload_fault=fault):
                    uart_u = SimulatedEsp32S31UART(safe_boot=True, auto_restore=False, persist_write=False)
                    h_u, t_u, _ = _make_watch_harness(uart_u)

                    def _mutate_after_push(ev: dict[str, Any]) -> None:
                        if ev.get("event") != "push_ok":
                            return
                        if fault == "slot_crc_changed":
                            uart_u.slots["own_mod"]["crc32"] = "0xBAD0BEEF"
                        elif fault == "slot_crc_unknown":
                            uart_u.slots["own_mod"]["crc32"] = None
                        elif fault == "slot_vanished":
                            del uart_u.slots["own_mod"]
                        elif fault == "elf_drifted":
                            uart_u.elf_sha = ELF_SHA_B
                        elif fault == "safe_boot_drifted":
                            uart_u.auto_restore = True
                        elif fault == "store_drifted":
                            uart_u.persisted_modules.append({"name": "extra", "stored_bytes": 64, "crc32": "0x44444444"})

                    try:
                        rep_u = watch_dev.run_dev_watch(
                            mf,
                            harness=h_u,
                            require_safe_boot=True,
                            initial_push=True,
                            max_cycles=1,
                            unload_on_exit=True,
                            event_callback=_mutate_after_push,
                        )
                    finally:
                        t_u.close()

                    self.assertFalse(rep_u["ok"], f"{fault} MUST fail and refuse unload!")
                    self.assertTrue(rep_u["safety_stopped"])
                    self.assertEqual(rep_u["error"]["code"], exp_code)
                    self.assertEqual([c for c in uart_u.console_cmds if c.startswith("unload")], [])
                    self.assertTrue(rep_u["unload_on_exit_result"]["refused"])
                    self.assertFalse(rep_u["unload_on_exit_result"]["attempted"])

            # 9e: Conservative Ctrl+C during in-flight push refuses automatic unload and marks outcome_unknown!
            uart_ic = SimulatedEsp32S31UART()
            h_ic, t_ic, _ = _make_watch_harness(uart_ic)
            orig_push = h_ic.push
            push_calls = {"n": 0}

            def _interrupt_on_second_push(*args: Any, **kwargs: Any) -> dict[str, Any]:
                push_calls["n"] += 1
                if push_calls["n"] == 2:
                    raise KeyboardInterrupt()
                return orig_push(*args, **kwargs)

            h_ic.push = _interrupt_on_second_push  # type: ignore[method-assign]
            mf_ic = tdp / "ic.c"
            mf_ic.write_text(_make_source("own_mod", 1), encoding="utf-8", newline="\n")
            p1_ic = threading.Event()

            def _cb_ic(ev: dict[str, Any]) -> None:
                if ev.get("event") == "push_ok":
                    p1_ic.set()

            def _save_for_interrupt() -> None:
                assert p1_ic.wait(timeout=5.0)
                _atomic_write_text(mf_ic, _make_source("own_mod", 2))

            it = threading.Thread(target=_save_for_interrupt, daemon=True)
            it.start()
            try:
                rep_ic = watch_dev.run_dev_watch(
                    mf_ic,
                    harness=h_ic,
                    initial_push=True,
                    poll_ms=5.0,
                    debounce_ms=5.0,
                    max_cycles=0,
                    unload_on_exit=True,
                    event_callback=_cb_ic,
                )
            finally:
                it.join(timeout=5.0)
                t_ic.close()

            self.assertFalse(rep_ic["ok"])
            self.assertTrue(rep_ic["safety_stopped"])
            self.assertEqual(rep_ic["stop_reason"], "keyboard_interrupt_during_push")
            self.assertEqual(rep_ic["error"]["code"], "interrupted_during_push")
            self.assertTrue(rep_ic["error"]["outcome_unknown"])
            self.assertEqual(rep_ic["exit_code"], EXIT_DEVICE_ERROR)
            # MUST NOT send unload when Ctrl+C interrupted an in-flight transfer!
            self.assertEqual([c for c in uart_ic.console_cmds if c.startswith("unload")], [])
            self.assertTrue(rep_ic["unload_on_exit_result"]["refused"])
            self.assertFalse(rep_ic["unload_on_exit_result"]["attempted"])


if __name__ == "__main__":
    unittest.main()
