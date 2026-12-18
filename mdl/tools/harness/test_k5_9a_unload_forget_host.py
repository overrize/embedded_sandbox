"""
K5.9-A Host-Side Response Compatibility Tests for Unload + Forget Semantics.

Verifies that SerialDeviceTransport.unload() + MdlHarness.unload() cleanly interpret
every K5.9-A firmware console/MDLC response line (SAFE_BOOT read-only, deferred
reclaim preserving Flash, not-found in RAM+Flash, Flash erase failure, persist-only
forget success, and unload-all deferred never sending `forget`).
"""
from __future__ import annotations

import json
import unittest

from mdl.tools import mdl_proto as proto
from mdl.tools.harness.core import MdlHarness
from mdl.tools.harness.dict_codec import DictCodec
from mdl.tools.harness.transport import MDL_ARCH_RV32, SerialDeviceTransport


class _InMemSerial:
    def __init__(self, responder):
        self._responder = responder
        self._rx = bytearray()
        self.tx_log: list[bytes] = []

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
        pass

    def read(self, n: int = 1) -> bytes:
        if not self._rx:
            return b""
        take = min(n, len(self._rx))
        out = bytes(self._rx[:take])
        del self._rx[:take]
        return out

    def close(self) -> None:
        pass


def _json_reply(slots: list[dict], persisted: list[dict]) -> bytes:
    doc = {
        "build": "esp32s31-kernel-k59a",
        "arch": MDL_ARCH_RV32,
        "board": 2,
        "abi": 10,
        "max_slots": 32,
        "stored": len(persisted),
        "uptime_ms": 5000,
        "named_unload": True,
        "persisted_modules": persisted,
        "memory_regions": {
            "iram": {"key": "iram", "total_bytes": 131072, "used_bytes": 0, "free_bytes": 131072, "largest_block_bytes": 131072},
            "dram": {"key": "dram", "total_bytes": 262144, "used_bytes": 0, "free_bytes": 262144, "largest_block_bytes": 262144},
        },
        "slots": slots,
    }
    return (json.dumps(doc) + "\r\n> ").encode("utf-8")


class TestK59AUnloadForgetHost(unittest.TestCase):
    def setUp(self) -> None:
        self.codec = DictCodec.load()

    def _make_harness(self, responder):
        port = _InMemSerial(responder)
        dev = SerialDeviceTransport(
            "COM_K59A_SIM",
            921600,
            target="esp32s31",
            timeout=0.5,
            serial_factory=lambda *a, **kw: port,
        )
        return MdlHarness(dev, dict_codec=self.codec), port

    def test_01_named_forget_errors_refused_by_host(self) -> None:
        error_lines = [
            "error: persist write disabled (SAFE_BOOT read-only); unload+forget refused",
            "error: unload deferred (DEFERRED_RECLAIM): `foo` worker still active; flash persisted copy preserved",
            "error: unload deferred in-slot (DEFERRED_RECLAIM table full): `foo` worker still active; flash persisted copy preserved",
            "error: unload still pending (DEFERRED_RECLAIM): `foo` worker still active; flash persisted copy preserved",
            "error: no loaded or persisted module named `foo`",
            "error: flash forget failed for `foo` (RAM: unloaded)",
        ]
        slot_foo = {"i": 0, "state": "RUNNING", "name": "foo", "crc32": "0x11223344", "text": 0x40000000, "persisted": True}
        pers_foo = [{"name": "foo", "stored_bytes": 1024, "crc32": "0x11223344"}]

        for fw_err in error_lines:
            with self.subTest(fw_err=fw_err):
                def responder(raw: bytes, msg: str = fw_err) -> bytes:
                    if raw.startswith(b"json"):
                        return _json_reply([slot_foo], pers_foo)
                    if raw.startswith(b"unload foo --forget"):
                        return (msg + "\r\n> ").encode("utf-8")
                    return b"> "

                h, _ = self._make_harness(responder)
                res = h.unload("foo", forget_persist=True)
                self.assertFalse(res["ok"], f"Host must fail on firmware response: {fw_err}")
                self.assertEqual(res["error"]["code"], "device_refused")

    def test_02_persist_only_named_forget_ok_verified_absent(self) -> None:
        state = {"erased": False}
        pers_bar = {"name": "bar", "stored_bytes": 512, "crc32": "0xAABBCCDD"}
        pers_foo = {"name": "foo", "stored_bytes": 1024, "crc32": "0x11223344"}

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                pers = [pers_bar] if state["erased"] else [pers_foo, pers_bar]
                return _json_reply([], pers)
            if raw.startswith(b"unload foo --forget"):
                state["erased"] = True
                return b"unload+forget ok\r\n> "
            return b"> "

        h, _ = self._make_harness(responder)
        res = h.unload("foo", forget_persist=True)
        self.assertTrue(res["ok"], res)

    def test_03_unload_all_deferred_mdlc_error_never_sends_forget(self) -> None:
        slot_foo = {"i": 0, "state": "RUNNING", "name": "foo", "crc32": "0x11223344", "text": 0x40000000, "persisted": True}
        pers_foo = [{"name": "foo", "stored_bytes": 1024, "crc32": "0x11223344"}]

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _json_reply([slot_foo], pers_foo)
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(
                    proto.RESP_ERROR,
                    b"unload incomplete: 1 pending in DEFERRED_RECLAIM, 0 retained in slot (table_full)",
                )
            return b"> "

        h, port = self._make_harness(responder)
        res = h.unload(None, forget_persist=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "device_refused")
        # Host MUST NOT send console `forget` after MDL_CMD_UNLOAD returned RESP_ERROR!
        self.assertFalse(
            any(tx.startswith(b"forget") for tx in port.tx_log),
            f"Host sent `forget` after incomplete unload-all! tx={port.tx_log}",
        )


if __name__ == "__main__":
    unittest.main()
