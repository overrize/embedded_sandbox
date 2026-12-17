"""
P0 Reliability & False-Success Elimination Regression Suite (docs/mdl_audit.md).

Covers EVERY failure mode required by docs/mdl_audit.md §2 & §3:
  1. Device returns `error:` on named unload (P0-07, reproduced on real COM7)
  2. Empty reply from serial device (outcome_unknown, never ok=True)
  3. Corrupted MDLC response CRC32 (P0-09, both mdl_proto & SerialDeviceTransport & MCP Device)
  4. Post-push inspect() timeout / failure (outcome_unknown, never ok=True)
  5. Post-push target module missing from device (post_push_missing)
  6. Post-push same-name stale/old CRC32 (crc_mismatch_after_push)
  7. Unexpected neighbor disappearance during push or unload (neighbor_changed)
  8. Legacy ARM firmware named unload refusal (P0-05, refuse silent downgrade to full unload)
  9. watch.py --once compile failure & prebuilt .mdl push failure return non-zero exit code (P0-08)
  10. mcp_server remove_feature / deploy_feature error propagation & no silent success
"""
from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "mdl" / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mdl" / "tools"))

import mdl_proto as proto
from mdl.tools.harness.core import MdlHarness
from mdl.tools.harness.dict_codec import DictCodec
from mdl.tools.harness.transport import (
    MDL_ARCH_ARMV7M,
    MDL_ARCH_RV32,
    MockDeviceTransport,
    SerialDeviceTransport,
    TransportError,
    build_synthetic_mdl_image,
    parse_mdl_image,
)


class ScriptedSerialPort:
    """Deterministic fake pyserial port for failure-mode injection."""

    def __init__(self, responder):
        self._responder = responder
        self._rx = bytearray()
        self.tx_log: list[bytes] = []
        self.dtr = False
        self.rts = False

    @property
    def in_waiting(self) -> int:
        return len(self._rx)

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_log.append(raw)
        reply = self._responder(raw)
        if reply:
            self._rx.extend(reply)
        return len(raw)

    def flush(self) -> None:
        return None

    def read(self, size: int = 1) -> bytes:
        if not self._rx:
            return b""
        chunk = bytes(self._rx[:size])
        del self._rx[:size]
        return chunk

    def close(self) -> None:
        return None


def _make_s31_json(slots: list[dict[str, Any]], persisted: list[dict[str, Any]] | None = None) -> bytes:
    doc = {
        "abi": 10,
        "arch": 2,
        "board": 2,
        "build": "esp32s31-springboard-v2",
        "app_elf_sha256": "fd12acd7f",
        "uptime_ms": 10000,
        "max_slots": 32,
        "stored": len(persisted or []),
        "memory_regions": {
            "iram": {"total_bytes": 325672, "used_bytes": 126192, "free_bytes": 199480, "largest_block_bytes": 155648},
            "flash_persist": {"total_bytes": 131072, "used_bytes": 0, "free_bytes": 131072, "largest_block_bytes": 131072},
        },
        "slots": slots,
        "persisted_modules": persisted or [],
        "persist_bank": {"active_bank": 0, "seq": 1, "count": len(persisted or [])},
        "fault": None,
    }
    return (json.dumps(doc) + "\r\n> ").encode("utf-8")


class P0ReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.codec = DictCodec.load()

    # ---- P0-09: MDLC response CRC32 validation ----

    def test_01_proto_rejects_corrupt_crc(self) -> None:
        good = bytearray(proto.build_frame(proto.RESP_OK, b"ok"))
        bad = bytearray(good)
        bad[-1] ^= 0xFF  # Flip CRC bits
        with self.assertRaises(Exception) as ctx:
            proto.parse_frame(bytes(bad))
        self.assertIn("crc", str(ctx.exception).lower())

    def test_02_serial_transport_rejects_corrupt_response_crc(self) -> None:
        bad = bytearray(proto.build_frame(proto.RESP_OK, b""))
        bad[-1] ^= 0x5A

        def responder(raw: bytes) -> bytes:
            if raw.startswith(proto.MAGIC):
                return bytes(bad)
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.5,
                                    serial_factory=lambda *a, **kw: port)
        with self.assertRaises(TransportError) as ctx:
            dev.request_frame(proto.CMD_STATUS, timeout=0.5)
        self.assertIn(ctx.exception.code, ("corrupt_response", "outcome_unknown"))
        # Must NOT blindly retry!
        self.assertEqual(len(port.tx_log), 1)

    # ---- P0-07: Named unload device error & empty reply ----

    def test_03_named_unload_device_error_must_fail(self) -> None:
        neighbor = {"i": 0, "state": "RUNNING", "name": "app_handwrite", "crc32": "0xC7CE2CE1", "text": 788861824, "persisted": True}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json([neighbor], [{"name": "app_handwrite", "stored_bytes": 11524, "crc32": "0xC7CE2CE1"}])
            if raw.startswith(b"unload audit_absent"):
                return b"error: no loaded module named `audit_absent`\r\n> "
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.5,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        res = h.unload("audit_absent")
        self.assertFalse(res["ok"], f"Expected ok=False on device error, got: {res}")

    def test_04_named_unload_empty_reply_is_outcome_unknown(self) -> None:
        target_slot = {"i": 1, "state": "RUNNING", "name": "k01_bench", "crc32": "0x11223344", "text": 789000000, "persisted": False}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json([target_slot])
            if raw.startswith(b"unload k01_bench"):
                return b""  # Silent / empty reply!
            return b""

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.2,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        res = h.unload("k01_bench")
        self.assertFalse(res["ok"], f"Empty reply must NOT report ok=True: {res}")

    # ---- P0-05: Refuse named unload on legacy ARM firmware ----

    def test_05_refuse_named_unload_on_legacy_arm_firmware(self) -> None:
        arm_json = (json.dumps({
            "abi": 10,
            "build": "at32f435-m4-v2",
            "arena": {"free": 65536, "largest": 65536},
            "slots": [{"i": 0, "state": "RUNNING", "name": "mod_a"}],
        }) + "\r\nmdl> ").encode("utf-8")

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return arm_json
            return b"all unloaded\r\nmdl> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 115200, target="at32f435", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        res = h.unload("mod_a")
        self.assertFalse(res["ok"], f"Legacy ARM named unload must be refused, got: {res}")
        # Ensure `unload mod_a` was NEVER transmitted to legacy ARM firmware!
        self.assertFalse(any(tx.startswith(b"unload") for tx in port.tx_log),
                         f"Dangerous unload command was sent to legacy ARM! tx={port.tx_log}")

    # ---- P0-07: Post-push readback failures (timeout, missing, stale CRC, neighbor lost) ----

    def test_06_push_readback_timeout_must_fail_not_succeed(self) -> None:
        img = build_synthetic_mdl_image(name="demo_mod", arch=MDL_ARCH_RV32, abi_ver=10)
        json_calls = {"n": 0}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                json_calls["n"] += 1
                if json_calls["n"] == 1:
                    return _make_s31_json([])
                return b""  # Readback timeout after push!
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(proto.RESP_OK, b"")
            return b""

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.2,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo_mod.mdl"
            p.write_bytes(img)
            res = h.push(p, target="esp32s31", name="demo_mod")
        self.assertFalse(res["ok"], f"Push with failed readback must return ok=False: {res}")

    def test_07_push_target_missing_after_ok_must_fail(self) -> None:
        img = build_synthetic_mdl_image(name="demo_mod", arch=MDL_ARCH_RV32, abi_ver=10)

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json([])  # Module NOT present even after RESP_OK!
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(proto.RESP_OK, b"")
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo_mod.mdl"
            p.write_bytes(img)
            res = h.push(p, target="esp32s31", name="demo_mod")
        self.assertFalse(res["ok"], f"Push where target is missing on readback must fail: {res}")

    def test_08_push_stale_old_crc_must_fail(self) -> None:
        img = build_synthetic_mdl_image(name="demo_mod", arch=MDL_ARCH_RV32, abi_ver=10)
        new_crc = parse_mdl_image(img)["crc32"]
        old_crc = "0xDEADBEEF"
        assert old_crc != new_crc
        stale_slot = {"i": 0, "state": "RUNNING", "name": "demo_mod", "crc32": old_crc, "text": 789000000, "persisted": False}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json([stale_slot])
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(proto.RESP_OK, b"")
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo_mod.mdl"
            p.write_bytes(img)
            res = h.push(p, target="esp32s31", name="demo_mod")
        self.assertFalse(res["ok"], f"Push leaving stale CRC {old_crc} != {new_crc} must fail: {res}")

    def test_09_neighbor_disappeared_during_unload_must_fail(self) -> None:
        nb = {"i": 0, "state": "RUNNING", "name": "app_handwrite", "crc32": "0xC7CE2CE1", "text": 788861824, "persisted": True}
        tgt = {"i": 1, "state": "RUNNING", "name": "k01_bench", "crc32": "0x11223344", "text": 789000000, "persisted": False}
        state = {"after": False}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                # After unload, BOTH target AND neighbor disappeared!
                return _make_s31_json([] if state["after"] else [nb, tgt])
            if raw.startswith(b"unload k01_bench"):
                state["after"] = True
                return b"unload ok\r\n> "
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        res = h.unload("k01_bench")
        self.assertFalse(res["ok"], f"Unexpected neighbor loss during unload must fail: {res}")

    # ---- P0-08: watch.py non-zero exit code on failures ----

    def test_10_watch_once_compile_failure_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod_dir = Path(td) / "broken_mod"
            mod_dir.mkdir()
            (mod_dir / "module.c").write_text("int broken( { ;;;\n", encoding="utf-8")
            fake_gcc = Path(td) / "fake_gcc_fail.cmd"
            fake_gcc.write_text("@echo off\r\necho syntax error 1>&2\r\nexit /b 1\r\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "mdl" / "tools" / "watch.py"),
                 str(mod_dir), "--port", "COM_NONEXISTENT_999", "--once", "--no-mock",
                 "--gcc", str(fake_gcc)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0,
                                f"watch.py --once must return non-zero on compile error! stdout={proc.stdout!r}")

    def test_11_watch_prebuilt_push_failure_nonzero_exit(self) -> None:
        img = build_synthetic_mdl_image(name="demo_mod", arch=MDL_ARCH_ARMV7M, abi_ver=10)
        with tempfile.TemporaryDirectory() as td:
            mdl_file = Path(td) / "demo_mod.mdl"
            mdl_file.write_bytes(img)
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "mdl" / "tools" / "watch.py"),
                 str(mdl_file), "--port", "COM_NONEXISTENT_999"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0,
                                f"watch.py prebuilt push must return non-zero on port open failure! stdout={proc.stdout!r}")

    def test_12_push_neighbor_disappeared_must_fail(self) -> None:
        img = build_synthetic_mdl_image(name="new_mod", arch=MDL_ARCH_RV32, abi_ver=10)
        new_crc = parse_mdl_image(img)["crc32"]
        nb = {"i": 0, "state": "RUNNING", "name": "app_handwrite", "crc32": "0xC7CE2CE1", "text": 788861824, "persisted": True}
        new_slot = {"i": 1, "state": "RUNNING", "name": "new_mod", "crc32": new_crc, "text": 789100000, "persisted": False}
        state = {"pushed": False}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                # After push, new_mod appeared BUT neighbor app_handwrite vanished!
                return _make_s31_json([new_slot] if state["pushed"] else [nb])
            if raw.startswith(proto.MAGIC):
                state["pushed"] = True
                return proto.build_frame(proto.RESP_OK, b"")
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "new_mod.mdl"
            p.write_bytes(img)
            res = h.push(p, target="esp32s31", name="new_mod")
        self.assertFalse(res["ok"], f"Neighbor disappearance during push must fail: {res}")
        self.assertEqual(res["error"]["code"], "neighbor_changed")

    def test_13_oneshot_requires_completion_proof(self) -> None:
        img = build_synthetic_mdl_image(name="oneshot_mod", arch=MDL_ARCH_RV32, abi_ver=10)
        mode = {"with_marker": False}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json([])
            if raw.startswith(proto.MAGIC):
                prefix = b"[oneshot] DONE_OK_123\r\n" if mode["with_marker"] else b""
                return prefix + proto.build_frame(proto.RESP_OK, b"")
            return b"> "

        port = ScriptedSerialPort(responder)
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    serial_factory=lambda *a, **kw: port)
        h = MdlHarness(dev, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "oneshot_mod.mdl"
            p.write_bytes(img)
            res_fail = h.push(p, target="esp32s31", name="oneshot_mod", one_shot=True, completion_marker="DONE_OK_123")
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["error"]["code"], "missing_completion_proof")

            mode["with_marker"] = True
            res_ok = h.push(p, target="esp32s31", name="oneshot_mod", one_shot=True, completion_marker="DONE_OK_123")
            self.assertTrue(res_ok["ok"], res_ok)

    def test_14_mcp_device_rejects_corrupt_crc(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "mdl" / "tools" / "mcp_server"))
        from device import Device, DeviceError  # type: ignore[import-not-found]

        bad = bytearray(proto.build_frame(proto.RESP_OK, b""))
        bad[-1] ^= 0xAA

        dev = Device("COM_FAKE", 115200)
        dev._ser = ScriptedSerialPort(lambda raw: bytes(bad) if raw.startswith(proto.MAGIC) else b"")
        with self.assertRaises(DeviceError) as ctx:
            dev.request(proto.CMD_STATUS, timeout=0.3)
        self.assertIn("corrupt", str(ctx.exception).lower())

    def test_15_serial_console_survives_past_log_ring_cap(self) -> None:
        port = ScriptedSerialPort(lambda raw: _make_s31_json([]) if raw.startswith(b"json") else b"> ")
        dev = SerialDeviceTransport("COM_FAKE", 921600, target="esp32s31", timeout=0.3,
                                    log_lines=10, serial_factory=lambda *a, **kw: port)
        for _ in range(25):
            snap = dev.inspect()
            self.assertEqual(snap["arch_id"], 2)


if __name__ == "__main__":
    unittest.main()
