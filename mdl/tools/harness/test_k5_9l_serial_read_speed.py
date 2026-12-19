#!/usr/bin/env python3
"""K5.9-L Offline Positive & Negative Tests for Adaptive Serial Read & K01 Load A/B.

Strictly offline (zero serial/COM7 access, zero firmware changes):
  T01: Simulated pyserial blocking-timeout flat burst (`legacy` ~200ms stall vs
       `adaptive` fast return with zero busy-wait).
  T02: Byte-by-byte delayed stream (2ms/byte) for both MDLC frames & console
       output containing mid-line `->` and multi-byte UTF-8.
  T03: Absolute timeout honored (no 200ms overshoot) + anti-busy-wait guard on
       both blocking and non-blocking silent streams.
  T04: Mixed logs, sticky/trailing back-to-back frames, short reads, and CRC32
       corruption (`FrameCrcError`).
  T05: False prompt matching negatives (`->`, `-> `, `a > `, split `\\r\\n>` + ` `,
       mid-body `\\n> fake\\r\\n`).
  T06: `SerialKernelSession` enforces `DTR=False, RTS=False` before `open()` in
       both `adaptive` (`timeout=0.01`) and `legacy` (`timeout=0.2`) modes.
  T07: `run_k01_load_ab` isolated evidence directories, 3-way latency separation
       (host transport vs board `load_us` vs `save_to_effective=NOT_MEASURED`),
       and real legacy-vs-adaptive speedup on simulated blocking serial twin.
  T08: `run_hil_k01_load_ab.py` CLI pre-serial fail-closed gates (zero serial open).
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import time
import types
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
MDL_TOOLS_DIR = REPO_ROOT / "mdl" / "tools"
for _p in (str(HIL_DIR), str(MDL_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hil_common  # noqa: E402
import mdl_proto  # noqa: E402
import run_hil_k01_load_ab as k01_ab  # noqa: E402

VALID_ELF_SHA = "de28a8063aaf766a"
VALID_MAC = "aa:bb:cc:dd:ee:01"
VALID_RUN_ID = "hil-20261219T031213Z-ae4fa6d0"

PERSISTED_SNAPSHOT = {
    "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
    "persisted_modules": [
        {"name": "app_handwrite", "stored_bytes": 4096, "crc32": "0x11111111"},
        {"name": "app_rgb_lab", "stored_bytes": 4096, "crc32": "0x22222222"},
        {"name": "smart_pad", "stored_bytes": 4096, "crc32": "0x33333333"},
    ],
}


def make_valid_k01_mdl(mod_name: str = "k01_bench", cmd_name: str = "k01") -> bytes:
    payload = b"\x13\x00\x00\x00" * 64
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, 0x304C444D, 10, 2, crc)
    hdr[56 : 56 + len(cmd_name)] = cmd_name.encode("ascii")
    hdr[72 : 72 + len(mod_name)] = mod_name.encode("ascii")
    return bytes(hdr) + payload


def write_l1_report(
    evidence_dir: Path,
    *,
    mode: str = "HIL",
    passed: bool = True,
    run_id: str = VALID_RUN_ID,
    device_mac: str = VALID_MAC,
    elf_sha: str = VALID_ELF_SHA,
) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    rep = {
        "stage": "L1",
        "port": "COM7",
        "mode": mode,
        "run_id": run_id,
        "device_mac": device_mac,
        "firmware": {"app_elf_sha256": elf_sha},
        "passed": passed,
        "checks": [
            {"name": "l1_k01_bench_passed", "passed": passed, "detail": {}},
            {
                "name": "mdl_store_unchanged_after_l1",
                "passed": passed,
                "detail": {"before": PERSISTED_SNAPSHOT, "after": PERSISTED_SNAPSHOT},
            },
        ],
        "raw_logs": [{"label": "json_end", "content": dict(PERSISTED_SNAPSHOT)}],
    }
    p = evidence_dir / "hil_l1_report.json"
    p.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return p


class BlockingTimeoutSerialTwin:
    """Realistic pyserial.Serial behavioral twin with wall-clock scheduled arrivals.

    Crucially reproduces real pyserial semantics:
      - `read(size)` blocks until `size` bytes have arrived OR `self.timeout` expires!
      - `in_waiting` returns ONLY bytes whose scheduled arrival time <= now.
      - Optional `max_short_read` caps bytes returned per `read()` to exercise short reads.
    """

    def __init__(
        self,
        *,
        timeout: float = 0.2,
        on_tx=None,
        max_short_read: int | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self._on_tx = on_tx
        self._max_short_read = max_short_read
        self._scheduled: list[tuple[float, bytes]] = []
        self._arrived = bytearray()
        self.read_calls = 0
        self.closed = False

    def schedule_rx(self, data: bytes, delay_s: float = 0.0) -> None:
        self._scheduled.append((time.monotonic() + delay_s, bytes(data)))

    def schedule_byte_by_byte(self, data: bytes, start_delay_s: float = 0.002, per_byte_s: float = 0.002) -> None:
        base = time.monotonic() + start_delay_s
        for idx, b in enumerate(data):
            self._scheduled.append((base + idx * per_byte_s, bytes([b])))

    def _pump_arrivals(self) -> None:
        now = time.monotonic()
        still: list[tuple[float, bytes]] = []
        due: list[tuple[float, bytes]] = []
        for ts, chunk in self._scheduled:
            if ts <= now:
                due.append((ts, chunk))
            else:
                still.append((ts, chunk))
        due.sort(key=lambda x: x[0])
        for _, chunk in due:
            self._arrived.extend(chunk)
        self._scheduled = still

    @property
    def in_waiting(self) -> int:
        self._pump_arrivals()
        return len(self._arrived)

    def read(self, size: int = 4096) -> bytes:
        self.read_calls += 1
        deadline = time.monotonic() + max(0.0, self.timeout)
        while True:
            self._pump_arrivals()
            if len(self._arrived) >= size:
                break
            now = time.monotonic()
            if now >= deadline:
                break
            # Sleep until next scheduled arrival or read timeout (realistic OS wait)
            next_wake = deadline
            for ts, _ in self._scheduled:
                if ts < next_wake:
                    next_wake = ts
            sleep_s = max(0.0005, min(next_wake - now, 0.005))
            time.sleep(sleep_s)

        self._pump_arrivals()
        take = min(size, len(self._arrived))
        if self._max_short_read is not None and take > self._max_short_read:
            take = self._max_short_read
        out = bytes(self._arrived[:take])
        del self._arrived[:take]
        return out

    def write(self, data: bytes) -> int:
        if self._on_tx is not None:
            self._on_tx(bytes(data), self)
        return len(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self._arrived.clear()
        self._scheduled.clear()

    def close(self) -> None:
        self.closed = True


class NonBlockingSilentStream:
    """Pathological stream with in_waiting=0 whose read() returns b'' immediately without blocking."""

    def __init__(self) -> None:
        self.read_calls = 0

    @property
    def in_waiting(self) -> int:
        return 0

    def read(self, size: int = 4096) -> bytes:
        self.read_calls += 1
        return b""

    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        pass


class TestK59LSerialReadSpeed(unittest.TestCase):
    def test_01_simulated_pyserial_flat_burst_legacy_vs_adaptive_speedup(self) -> None:
        def responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            if tx.startswith(mdl_proto.MAGIC):
                twin.schedule_rx(mdl_proto.build_frame(mdl_proto.RESP_OK, b"ok"), delay_s=0.012)
            else:
                twin.schedule_rx(
                    b"K01_DYN: trials=100 fail=0 cyc(min=184000 p50=185000 p95=185100 max=185200) runs=1\r\n"
                    b"cmd_ret=185000\r\n> ",
                    delay_s=0.012,
                )

        # Arm A: legacy (read(4096) + timeout=0.2 -> stalls ~200ms per short reply!)
        leg_twin = BlockingTimeoutSerialTwin(timeout=0.2, on_tx=responder)
        leg_sess = hil_common.ByteStreamKernelSession(leg_twin, read_mode="legacy")
        t0 = time.perf_counter()
        ok_l, _ = leg_sess.mdlc_load(b"FAKE_K01", persist=False)
        leg_load_ms = (time.perf_counter() - t0) * 1000.0
        t1 = time.perf_counter()
        out_l = leg_sess.console_cmd("k01")
        leg_cmd_ms = (time.perf_counter() - t1) * 1000.0
        self.assertTrue(ok_l)
        self.assertTrue(hil_common.validate_k01_command_output(out_l)[0])
        self.assertGreaterEqual(leg_load_ms, 180.0, "legacy path should reproduce ~200ms fixed stall")
        self.assertGreaterEqual(leg_cmd_ms, 180.0, "legacy console_cmd should reproduce ~200ms fixed stall")

        # Arm B: adaptive (in_waiting + bounded read(1) timeout=0.01 -> ~12-30ms!)
        adp_twin = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=responder)
        adp_sess = hil_common.ByteStreamKernelSession(adp_twin, read_mode="adaptive")
        t2 = time.perf_counter()
        ok_a, _ = adp_sess.mdlc_load(b"FAKE_K01", persist=False)
        adp_load_ms = (time.perf_counter() - t2) * 1000.0
        t3 = time.perf_counter()
        out_a = adp_sess.console_cmd("k01")
        adp_cmd_ms = (time.perf_counter() - t3) * 1000.0
        self.assertTrue(ok_a)
        self.assertTrue(hil_common.validate_k01_command_output(out_a)[0])
        self.assertLess(adp_load_ms, 90.0, f"adaptive load too slow: {adp_load_ms:.1f}ms")
        self.assertLess(adp_cmd_ms, 90.0, f"adaptive cmd too slow: {adp_cmd_ms:.1f}ms")
        self.assertLess(adp_sess.last_mdlc_timing["read_calls"], 10, "adaptive read must not busy-wait")

    def test_02_byte_by_byte_delayed_stream_mdlc_and_console(self) -> None:
        utf8_reply = "[app_touch_led] synced touch -> led.rgb ok 中文\r\ncmd_ret=0\r\n> ".encode("utf-8")

        def responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            if tx.startswith(mdl_proto.MAGIC):
                frame = b"[log] boot\r\n" + mdl_proto.build_frame(mdl_proto.RESP_OK, b"loaded_ok")
                twin.schedule_byte_by_byte(frame, start_delay_s=0.002, per_byte_s=0.002)
            else:
                twin.schedule_byte_by_byte(utf8_reply, start_delay_s=0.002, per_byte_s=0.0015)

        twin = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=responder)
        sess = hil_common.ByteStreamKernelSession(twin, read_mode="adaptive")

        ok, msg = sess.mdlc_load(b"IMG", persist=False, timeout_s=2.0)
        self.assertTrue(ok)
        self.assertEqual(msg, "loaded_ok")
        self.assertEqual(sess.last_leading_text, b"[log] boot\r\n")

        out = sess.console_cmd("touch_led", timeout_s=2.0)
        self.assertIn("synced touch -> led.rgb ok 中文", out)
        self.assertIn("cmd_ret=0", out)
        self.assertTrue(out.endswith("\r\n> "))
        self.assertNotIn("\ufffd", out, "multi-byte UTF-8 split across 1B reads must not corrupt")

    def test_03_absolute_timeout_honored_and_zero_busy_wait(self) -> None:
        # A. Blocking silent serial stream: absolute timeout 60ms must NOT overshoot to 200ms
        silent_blocking = BlockingTimeoutSerialTwin(timeout=0.01)
        sess_b = hil_common.ByteStreamKernelSession(silent_blocking, read_mode="adaptive")
        t0 = time.perf_counter()
        with self.assertRaises(TimeoutError):
            sess_b.mdlc_load(b"SILENT", timeout_s=0.06)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreaterEqual(elapsed_ms, 50.0)
        self.assertLess(elapsed_ms, 150.0, f"absolute timeout overshot: {elapsed_ms:.1f}ms")
        self.assertLessEqual(silent_blocking.read_calls, 15, "blocking silent read must not busy-wait")

        # B. Non-blocking silent stream returning b"" immediately: anti-busy-wait sleep guard active
        silent_nb = NonBlockingSilentStream()
        sess_nb = hil_common.ByteStreamKernelSession(silent_nb, read_mode="adaptive")
        t1 = time.perf_counter()
        with self.assertRaises(TimeoutError):
            sess_nb.mdlc_load(b"SILENT", timeout_s=0.05)
        elapsed_nb_ms = (time.perf_counter() - t1) * 1000.0
        self.assertGreaterEqual(elapsed_nb_ms, 40.0)
        self.assertLess(elapsed_nb_ms, 150.0)
        self.assertLessEqual(silent_nb.read_calls, 60, f"non-blocking stream busy-waited: {silent_nb.read_calls} calls")

        # C. Console command timeout stops cleanly without busy-wait
        silent_con = BlockingTimeoutSerialTwin(timeout=0.01)
        sess_c = hil_common.ByteStreamKernelSession(silent_con, read_mode="adaptive")
        t2 = time.perf_counter()
        out = sess_c.console_cmd("k01", timeout_s=0.05)
        self.assertEqual(out, "")
        self.assertLess((time.perf_counter() - t2) * 1000.0, 140.0)
        self.assertLessEqual(silent_con.read_calls, 15)

    def test_04_mixed_logs_sticky_trailing_frames_short_reads_and_crc_error(self) -> None:
        # Mixed async log + Frame 1 + sticky trailing Frame 2, delivered via forced 5-byte short reads!
        f1 = mdl_proto.build_frame(mdl_proto.RESP_OK, b"first_frame_ok")
        f2 = mdl_proto.build_frame(mdl_proto.RESP_OK, b"second_trailing_frame")
        wire_payload = b"[kernel] async log before frame\r\n" + f1 + b"[log2]\r\n" + f2

        twin = BlockingTimeoutSerialTwin(timeout=0.01, max_short_read=5)
        twin.schedule_rx(wire_payload, delay_s=0.005)
        sess = hil_common.ByteStreamKernelSession(twin, read_mode="adaptive")

        ok1, msg1 = sess.mdlc_load(b"M1", timeout_s=1.0)
        self.assertTrue(ok1)
        self.assertEqual(msg1, "first_frame_ok")
        self.assertEqual(sess.last_leading_text, b"[kernel] async log before frame\r\n")

        # Trailing frame already preserved in _rx_buf -> immediate read!
        ok2, msg2 = sess.mdlc_unload("k01_bench", timeout_s=1.0)
        self.assertTrue(ok2)
        self.assertEqual(msg2, "second_trailing_frame")
        self.assertEqual(sess.last_leading_text, b"[log2]\r\n")

        # Corrupt CRC32 byte -> MUST raise FrameCrcError (never silently ignored)
        bad = bytearray(mdl_proto.build_frame(mdl_proto.RESP_OK, b"bad_crc"))
        bad[-1] ^= 0xFF
        twin_bad = BlockingTimeoutSerialTwin(timeout=0.01, max_short_read=3)
        twin_bad.schedule_rx(bytes(bad), delay_s=0.002)
        sess_bad = hil_common.ByteStreamKernelSession(twin_bad, read_mode="adaptive")
        with self.assertRaises(mdl_proto.FrameCrcError):
            sess_bad.mdlc_load(b"M_BAD", timeout_s=1.0)

    def test_05_false_prompt_matching_negatives(self) -> None:
        self.assertFalse(hil_common._ends_with_console_prompt(b"[app_touch_led] synced touch ->"))
        self.assertFalse(hil_common._ends_with_console_prompt(b"[app_touch_led] synced touch -> "))
        self.assertFalse(hil_common._ends_with_console_prompt(b"x > "))
        self.assertFalse(hil_common._ends_with_console_prompt(b"cmd_ret=0\r\n>"))
        self.assertFalse(hil_common._ends_with_console_prompt(b"line1\r\n> fake prompt line\r\n"))
        self.assertTrue(hil_common._ends_with_console_prompt(b"> "))
        self.assertTrue(hil_common._ends_with_console_prompt(b"cmd_ret=0\r\n> "))

        # Split output right after `->`, mid-body `\r\n> fake\r\n`, and right after `\r\n>` before ` `
        def responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"[app_touch_led] synced touch ->", delay_s=0.002)
            twin.schedule_rx(b" led.rgb ok\r\n> fake prompt in log\r\n", delay_s=0.010)
            twin.schedule_rx(b"cmd_ret=0\r\n>", delay_s=0.018)
            twin.schedule_rx(b" ", delay_s=0.026)

        twin = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=responder)
        sess = hil_common.ByteStreamKernelSession(twin, read_mode="adaptive")
        out = sess.console_cmd("touch_led", timeout_s=1.0)
        self.assertTrue(out.endswith("cmd_ret=0\r\n> "), f"prematurely stopped: {out!r}")
        self.assertIn("[app_touch_led] synced touch -> led.rgb ok", out)

    def test_06_dtr_rts_false_before_open_in_both_read_modes(self) -> None:
        for mode, expected_timeout in (("adaptive", 0.01), ("legacy", 0.2)):
            with self.subTest(read_mode=mode):
                events: list[tuple[str, Any]] = []

                class FakeSerial:
                    def __init__(self) -> None:
                        self._dtr = None
                        self._rts = None
                        self.port = None
                        self.baudrate = None
                        self.timeout = None

                    @property
                    def dtr(self):
                        return self._dtr

                    @dtr.setter
                    def dtr(self, v: bool) -> None:
                        events.append(("dtr", v))
                        self._dtr = v

                    @property
                    def rts(self):
                        return self._rts

                    @rts.setter
                    def rts(self, v: bool) -> None:
                        events.append(("rts", v))
                        self._rts = v

                    def open(self) -> None:
                        events.append(("open", (self._dtr, self._rts, self.timeout)))

                    def reset_input_buffer(self) -> None:
                        pass

                    def close(self) -> None:
                        pass

                fake_mod = types.ModuleType("serial")
                fake_mod.Serial = FakeSerial  # type: ignore[attr-defined]
                orig = sys.modules.get("serial")
                sys.modules["serial"] = fake_mod
                try:
                    sess = hil_common.SerialKernelSession(port="COM99", baud=921600, read_mode=mode)
                    self.assertEqual(sess.read_mode, mode)
                    sess.close()
                finally:
                    if orig is not None:
                        sys.modules["serial"] = orig
                    else:
                        sys.modules.pop("serial", None)

                self.assertEqual(
                    events,
                    [("dtr", False), ("rts", False), ("open", (False, False, expected_timeout))],
                )

        with self.assertRaises(ValueError):
            hil_common.SerialKernelSession(port="COM99", read_mode="invalid_mode")

    def test_07_k01_load_ab_isolated_evidence_and_metric_separation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev_dir = root / "l1_readonly"
            mods_dir = root / "mods"
            out_dir = root / "ab_outputs"
            l1_path = write_l1_report(ev_dir, mode="MOCK")
            l1_before_bytes = l1_path.read_bytes()
            mods_dir.mkdir(parents=True)
            (mods_dir / "k01_bench.mdl").write_bytes(make_valid_k01_mdl())

            def make_arm_session(arm_mode: str) -> hil_common.ByteStreamKernelSession:
                state = {"loaded": False, "uptime_ms": 100000, "hb_ticks": 100000}

                def on_tx(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
                    state["uptime_ms"] += 20
                    state["hb_ticks"] += 20
                    if tx.startswith(mdl_proto.MAGIC):
                        parsed = mdl_proto.parse_frame(tx)
                        assert parsed is not None
                        cmd, _pay, _, _ = parsed
                        if cmd == mdl_proto.CMD_LOAD:
                            state["loaded"] = True
                            twin.schedule_rx(mdl_proto.build_frame(mdl_proto.RESP_OK, b"ok"), delay_s=0.010)
                        elif cmd == mdl_proto.CMD_UNLOAD:
                            state["loaded"] = False
                            twin.schedule_rx(mdl_proto.build_frame(mdl_proto.RESP_OK, b"ok"), delay_s=0.004)
                        return

                    line = tx.decode("utf-8", errors="replace").strip()
                    if line == "json":
                        slots = (
                            [
                                {
                                    "i": 0,
                                    "state": "RUNNING",
                                    "name": "k01_bench",
                                    "cmd": "k01",
                                    "text": 0x40800000,
                                    "alloc_bytes": 4096,
                                    "crc32": "0x12345678",
                                    "persisted": False,
                                    "load_us": 4200,
                                    "claims": 0,
                                    "task_active": True,
                                    "retire_pending": False,
                                    "events": {"delivered": 0, "lost": 0},
                                }
                            ]
                            if state["loaded"]
                            else []
                        )
                        js = {
                            "abi": 10,
                            "arch": 2,
                            "build": "esp32s31_kernel-safe-boot",
                            "kernel_profile": "minimal-safe-boot",
                            "safe_boot": True,
                            "auto_restore": False,
                            "persist_write": False,
                            "app_elf_sha256": VALID_ELF_SHA,
                            "uptime_ms": state["uptime_ms"],
                            "heartbeat_1khz": {"ticks": state["hb_ticks"], "min_us": 995, "max_us": 1010, "over_1100us": 0},
                            "boot_memory": {
                                "iram_exec_free": 180000,
                                "iram_exec_largest": 160000,
                                "dram_free": 200000,
                                "psram_free": 8000000,
                            },
                            "memory_regions": {
                                "iram": {"total_bytes": 262144, "free_bytes": 180000, "largest_block_bytes": 160000},
                                "dram": {"total_bytes": 262144, "free_bytes": 200000, "largest_block_bytes": 180000},
                                "dma": {"total_bytes": 131072, "free_bytes": 120000, "largest_block_bytes": 100000},
                                "psram": {"total_bytes": 8388608, "free_bytes": 8000000, "largest_block_bytes": 7900000},
                                "flash_persist": {"total_bytes": 262144, "free_bytes": 249856, "largest_block_bytes": 249856},
                            },
                            "slots": slots,
                            "services": [],
                            "persisted_modules": list(PERSISTED_SNAPSHOT["persisted_modules"]),
                            "persist_bank": dict(PERSISTED_SNAPSHOT["persist_bank"]),
                            "rpc_pool": {"cap": 16, "in_use": 0, "hwm": 0, "total": 0, "late": 0, "exhausted": 0},
                            "deferred_reclaim": {
                                "cap": 8,
                                "pending": 0,
                                "reserved": 0,
                                "in_slot_retiring": 0,
                                "total": 0,
                                "recovered": 0,
                                "overflows": 0,
                                "items": [],
                            },
                            "fault": None,
                        }
                        twin.schedule_rx((json.dumps(js) + "\r\n> ").encode("utf-8"), delay_s=0.004)
                    elif line == "irqs":
                        twin.schedule_rx(b"0 active IRQ routes\r\n> ", delay_s=0.003)
                    elif line.startswith("k01"):
                        twin.schedule_rx(
                            b"K01_DYN: trials=100 fail=0 cyc(min=184000 p50=185000 p95=185100 max=185200) runs=1\r\n"
                            b"cmd_ret=185000\r\n> ",
                            delay_s=0.006,
                        )

                timeout_s = 0.2 if arm_mode == "legacy" else 0.01
                twin = BlockingTimeoutSerialTwin(timeout=timeout_s, on_tx=on_tx)
                return hil_common.ByteStreamKernelSession(twin, read_mode=arm_mode)

            rep1 = k01_ab.run_k01_load_ab(
                make_arm_session,
                ev_dir,
                out_dir,
                rounds=2,
                run_id=VALID_RUN_ID,
                device_mac=VALID_MAC,
                expected_elf_sha256=VALID_ELF_SHA,
                modules_dir=mods_dir,
                mode="MOCK",
            )
            self.assertTrue(rep1["passed"], rep1["error"])
            self.assertFalse(rep1["hil_k01_load_ab_accepted"])
            self.assertEqual(rep1["acceptance_verdict"], "MOCK_K01_LOAD_AB_NOT_HIL")

            # Read-only L1 evidence directory MUST remain untouched
            self.assertEqual(l1_path.read_bytes(), l1_before_bytes)
            self.assertEqual(list(ev_dir.iterdir()), [l1_path])

            # Explicit 3-way latency separation
            self.assertEqual(rep1["metric_scope_separation"]["save_to_effective_status"], "NOT_MEASURED_IN_RAM_LOAD_AB")
            self.assertEqual(rep1["arms"]["legacy"]["board_load_ms"]["p50"], 4.2)
            self.assertEqual(rep1["arms"]["adaptive"]["board_load_ms"]["p50"], 4.2)
            self.assertLess(
                rep1["comparison"]["host_load_p50_delta_ms"],
                -100.0,
                f"expected adaptive host_load speedup > 100ms, got {rep1['comparison']}",
            )

            # Second run MUST create a distinct isolated directory (no overwrite!)
            rep2 = k01_ab.run_k01_load_ab(
                make_arm_session,
                ev_dir,
                out_dir,
                rounds=1,
                run_id=VALID_RUN_ID,
                device_mac=VALID_MAC,
                expected_elf_sha256=VALID_ELF_SHA,
                modules_dir=mods_dir,
                mode="MOCK",
            )
            self.assertTrue(rep2["passed"], rep2["error"])
            self.assertNotEqual(rep1["isolated_output_dir"], rep2["isolated_output_dir"])
            self.assertTrue(Path(rep1["isolated_output_dir"]).exists())
            self.assertTrue(Path(rep2["isolated_output_dir"]).exists())

    def test_08_ab_cli_pre_serial_gates_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods, out = root / "ev", root / "mods", root / "out"
            mods.mkdir(parents=True)
            (mods / "k01_bench.mdl").write_bytes(make_valid_k01_mdl())

            with patch.object(k01_ab, "SerialKernelSession") as mock_ser:
                self.assertEqual(
                    k01_ab.main(["--rounds", "0", "--evidence-dir", str(ev), "--out-dir", str(out)]), 2
                )
                self.assertEqual(
                    k01_ab.main(["--rounds", "201", "--evidence-dir", str(ev), "--out-dir", str(out)]), 2
                )
                # Missing L1
                self.assertEqual(
                    k01_ab.main(["--modules-dir", str(mods), "--evidence-dir", str(ev), "--out-dir", str(out)]), 1
                )
                # MOCK L1 rejected in HIL mode
                write_l1_report(ev, mode="MOCK")
                self.assertEqual(
                    k01_ab.main(
                        [
                            "--run-id", VALID_RUN_ID,
                            "--device-mac", VALID_MAC,
                            "--expected-elf-sha256", VALID_ELF_SHA,
                            "--modules-dir", str(mods),
                            "--evidence-dir", str(ev),
                            "--out-dir", str(out),
                        ]
                    ),
                    1,
                )
                mock_ser.assert_not_called()

    def test_09_k59l1_codex_repro_fake_prompt_byte_by_byte_and_space_pause(self) -> None:
        # 1. Exact Codex REVIEW.md repro: Twin.in_waiting=1 while bytes remain, read() pops 1 byte
        payload = b"line\r\n> fake log\r\ncmd_ret=0\r\n> "

        class OneByteInWaitingTwin:
            def __init__(self, data: bytes) -> None:
                self._buf = bytearray(data)
                self.timeout = 0.01

            @property
            def in_waiting(self) -> int:
                return 1 if self._buf else 0

            def read(self, size: int = 4096) -> bytes:
                if not self._buf:
                    time.sleep(min(0.005, max(0.001, self.timeout)))
                    return b""
                b = bytes(self._buf[:1])
                del self._buf[:1]
                return b

            def write(self, data: bytes) -> int:
                return len(data)

            def flush(self) -> None:
                pass

            def reset_input_buffer(self) -> None:
                pass

            def close(self) -> None:
                pass

        twin1 = OneByteInWaitingTwin(payload)
        sess1 = hil_common.ByteStreamKernelSession(twin1, read_mode="adaptive")
        t0 = time.perf_counter()
        out1 = sess1.console_cmd("touch_led", timeout_s=0.1)
        dt1_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(out1, payload.decode("utf-8"))
        self.assertEqual(bytes(twin1._buf), b"", "zero residual bytes allowed in stream")
        self.assertLess(dt1_ms, 90.0, f"must not re-introduce 200ms stall (took {dt1_ms:.1f}ms)")

        # 2. Same byte-by-byte stream WITHOUT in_waiting attribute
        class OneByteNoInWaitingStream:
            def __init__(self, data: bytes) -> None:
                self._buf = bytearray(data)

            def read(self, size: int = 4096) -> bytes:
                if not self._buf:
                    return b""
                b = bytes(self._buf[:1])
                del self._buf[:1]
                return b

            def write(self, data: bytes) -> int:
                return len(data)

            def flush(self) -> None:
                pass

            def reset_input_buffer(self) -> None:
                pass

            def close(self) -> None:
                pass

        twin2 = OneByteNoInWaitingStream(payload)
        sess2 = hil_common.ByteStreamKernelSession(twin2, read_mode="adaptive")
        out2 = sess2.console_cmd("touch_led", timeout_s=0.15)
        self.assertEqual(out2, payload.decode("utf-8"))
        self.assertEqual(bytes(twin2._buf), b"", "zero residual bytes allowed in non-in_waiting stream")

        # 3. Fragment pauses RIGHT AFTER the space in `line\r\n> ` (10ms silence < 20ms quiet window)
        def space_pause_responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"line\r\n> ", delay_s=0.002)
            twin.schedule_rx(
                b"fake log\r\n[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\n> ",
                delay_s=0.012,
            )

        twin3 = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=space_pause_responder)
        sess3 = hil_common.ByteStreamKernelSession(twin3, read_mode="adaptive")
        t3 = time.perf_counter()
        out3 = sess3.console_cmd("touch_led", timeout_s=0.2)
        dt3_ms = (time.perf_counter() - t3) * 1000.0
        self.assertIn("line\r\n> fake log\r\n", out3)
        self.assertTrue(hil_common.validate_touch_led_command_output(out3)[0], f"bad output: {out3!r}")
        self.assertEqual(twin3.in_waiting, 0)
        self.assertEqual(twin3._scheduled, [], "zero residual bytes after space-pause completion")
        self.assertLess(dt3_ms, 90.0)

    def test_10_k59l1_bare_prompt_legit_logs_timeout_and_protocol_limit(self) -> None:
        # A. Fake `> ` embedded inside legitimate logs for json, k01, and irqs with pause after space
        def json_log_responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"[kernel]\r\n> ", delay_s=0.002)
            twin.schedule_rx(b'still logging\r\n{"abi":10,"ok":true}\r\n> ', delay_s=0.012)

        twin_j = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=json_log_responder)
        sess_j = hil_common.ByteStreamKernelSession(twin_j, read_mode="adaptive")
        js = sess_j.query_json(timeout_s=0.2)
        self.assertEqual(js, {"abi": 10, "ok": True})
        self.assertEqual(twin_j.in_waiting, 0)
        self.assertEqual(twin_j._scheduled, [])

        def k01_log_responder(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"[k01]\r\n> ", delay_s=0.002)
            twin.schedule_rx(
                b"note\r\nK01_DYN: trials=100 fail=0 cyc(min=184000 p50=185000 p95=185100 max=185200) runs=1\r\n"
                b"cmd_ret=185000\r\n> ",
                delay_s=0.012,
            )

        twin_k = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=k01_log_responder)
        sess_k = hil_common.ByteStreamKernelSession(twin_k, read_mode="adaptive")
        out_k = sess_k.console_cmd("k01", timeout_s=0.2)
        self.assertTrue(hil_common.validate_k01_command_output(out_k)[0], f"bad k01: {out_k!r}")
        self.assertEqual(twin_k.in_waiting, 0)
        self.assertEqual(twin_k._scheduled, [])

        # B. Bare prompt (`""` -> `> `) and bare prompt with late trailing line before quiet window
        twin_bare = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=lambda tx, tw: tw.schedule_rx(b"> ", delay_s=0.002))
        sess_bare = hil_common.ByteStreamKernelSession(twin_bare, read_mode="adaptive", prompt_quiet_s=0.02)
        t_b = time.perf_counter()
        out_bare = sess_bare.console_cmd("", timeout_s=0.2)
        dt_bare_ms = (time.perf_counter() - t_b) * 1000.0
        self.assertEqual(out_bare, "> ")
        self.assertGreaterEqual(dt_bare_ms, 15.0)
        self.assertLess(dt_bare_ms, 100.0)

        def bare_then_more(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"> ", delay_s=0.002)
            twin.schedule_rx(b"async_tail\r\n> ", delay_s=0.010)

        twin_b2 = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=bare_then_more)
        sess_b2 = hil_common.ByteStreamKernelSession(twin_b2, read_mode="adaptive", prompt_quiet_s=0.02)
        out_b2 = sess_b2.console_cmd("", timeout_s=0.2)
        self.assertEqual(out_b2, "> async_tail\r\n> ")
        self.assertEqual(twin_b2.in_waiting, 0)
        self.assertEqual(twin_b2._scheduled, [])

        # C. Non-standard error reply (`not supported\r\n> `) returns via quiet window (not full timeout!)
        twin_err = BlockingTimeoutSerialTwin(
            timeout=0.01, on_tx=lambda tx, tw: tw.schedule_rx(b"not supported\r\n> ", delay_s=0.002)
        )
        sess_err = hil_common.ByteStreamKernelSession(twin_err, read_mode="adaptive", prompt_quiet_s=0.02)
        t_e = time.perf_counter()
        out_err = sess_err.console_cmd("mem", timeout_s=1.0)
        dt_err_ms = (time.perf_counter() - t_e) * 1000.0
        self.assertEqual(out_err, "not supported\r\n> ")
        self.assertLess(dt_err_ms, 100.0, "non-standard error reply must not hang until full timeout_s")

        # D. Partial output with NO final prompt stops cleanly at absolute timeout_s
        twin_part = BlockingTimeoutSerialTwin(
            timeout=0.01, on_tx=lambda tx, tw: tw.schedule_rx(b"line\r\n> fake without end\r\n", delay_s=0.002)
        )
        sess_part = hil_common.ByteStreamKernelSession(twin_part, read_mode="adaptive", prompt_quiet_s=0.02)
        t_p = time.perf_counter()
        out_part = sess_part.console_cmd("touch_led", timeout_s=0.06)
        dt_part_ms = (time.perf_counter() - t_p) * 1000.0
        self.assertEqual(out_part, "line\r\n> fake without end\r\n")
        self.assertGreaterEqual(dt_part_ms, 50.0)
        self.assertLess(dt_part_ms, 150.0)

        # E. Documented protocol limit: un-disambiguated `> ` followed by silence > prompt_quiet_s
        #    returns at ~prompt_quiet_s instead of stalling for timeout_s=1.0.
        def long_stall_after_fake(tx: bytes, twin: BlockingTimeoutSerialTwin) -> None:
            twin.schedule_rx(b"line\r\n> ", delay_s=0.002)
            twin.schedule_rx(b"very_late_tail\r\n> ", delay_s=0.060)

        twin_lim = BlockingTimeoutSerialTwin(timeout=0.01, on_tx=long_stall_after_fake)
        sess_lim = hil_common.ByteStreamKernelSession(twin_lim, read_mode="adaptive", prompt_quiet_s=0.015)
        t_lim = time.perf_counter()
        out_lim = sess_lim.console_cmd("touch_led", timeout_s=1.0)
        dt_lim_ms = (time.perf_counter() - t_lim) * 1000.0
        self.assertEqual(out_lim, "line\r\n> ")
        self.assertLess(dt_lim_ms, 55.0, "bounded quiet window enforces protocol limit without 200ms/1s stall")


if __name__ == "__main__":
    unittest.main(verbosity=2)
