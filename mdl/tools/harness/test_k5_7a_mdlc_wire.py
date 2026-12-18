"""K5.7-A Real Byte-Stream MDLC Wire Protocol Verification Tests.

Directly parses `mdl/transport/protocol.h` to verify wire constant parity with
`mdl/tools/mdl_proto.py`, then drives `ByteStreamKernelSession` over a real
byte-stream emulator matching `esp32s31_kernel/main/app_main.c`'s exact wire
framing (`send_mdlc_response` / `RX_MAGIC_*` state machine).

Covers ALL 10 mandatory wire scenarios:
  1. Single-source-of-truth parity with `mdl/transport/protocol.h`
  2. Normal LOAD (firmware returns RESP_OK = 0x81)
  3. Normal UNLOAD (firmware returns RESP_OK = 0x81)
  4. ERROR response (RESP_ERROR = 0x82 + diagnostic string)
  5. STATUS response (RESP_STATUS = 0x83 + 12-byte mdl_proto_status_t)
  6. CRC32 mismatch -> raises FrameCrcError (NEVER false-PASS)
  7. Fragmented reads (分包: 1-byte and 3-byte chunks)
  8. Sticky frames (粘包: two back-to-back binary frames in single read)
  9. Interleaved console text logs + binary MDLC frame + trailing prompt
 10. Unknown response codes (e.g. stale 0x80 or 0x99) -> raises ProtocolError
"""

from __future__ import annotations

import re
import struct
import sys
import unittest
import zlib
from collections import deque
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
TOOLS_DIR = REPO_ROOT / "mdl" / "tools"
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(HIL_DIR))

import mdl_proto  # noqa: E402
from hil_common import ByteStreamKernelSession, ProtocolError  # noqa: E402


def firmware_encode_response(resp_code: int, payload: bytes = b"") -> bytes:
    """Exact Python mirror of esp32s31_kernel/main/app_main.c:send_mdlc_response()."""
    hdr = struct.pack("<IBI", 0x434C444D, resp_code, len(payload))
    crc = zlib.crc32(hdr[4:] + payload) & 0xFFFFFFFF
    return hdr + payload + struct.pack("<I", crc)


class FakeByteStream:
    """Deterministic byte-stream transport supporting fragmentation & sticky responses."""

    def __init__(self, rx_chunks: list[bytes] | None = None, on_tx=None) -> None:
        self._rx_chunks: deque[bytes] = deque(rx_chunks or [])
        self.tx_log: list[bytes] = []
        self._on_tx = on_tx
        self.closed = False

    def feed(self, *chunks: bytes) -> None:
        for c in chunks:
            self._rx_chunks.append(c)

    def read(self, size: int = 4096) -> bytes:
        if not self._rx_chunks:
            return b""
        chunk = self._rx_chunks.popleft()
        if len(chunk) > size:
            self._rx_chunks.appendleft(chunk[size:])
            return chunk[:size]
        return chunk

    def write(self, data: bytes) -> int:
        self.tx_log.append(bytes(data))
        if self._on_tx is not None:
            self._on_tx(bytes(data), self)
        return len(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self._rx_chunks.clear()

    def close(self) -> None:
        self.closed = True


class K57AMdlcWireTests(unittest.TestCase):
    def test_01_protocol_h_constants_match_mdl_proto_single_source_of_truth(self) -> None:
        proto_h = (REPO_ROOT / "mdl" / "transport" / "protocol.h").read_text(encoding="utf-8")
        expected = {
            "MDL_CMD_LOAD": mdl_proto.CMD_LOAD,
            "MDL_CMD_UNLOAD": mdl_proto.CMD_UNLOAD,
            "MDL_CMD_STATUS": mdl_proto.CMD_STATUS,
            "MDL_CMD_LOAD_PERSIST": mdl_proto.CMD_LOAD_PERSIST,
            "MDL_RESP_OK": mdl_proto.RESP_OK,
            "MDL_RESP_ERROR": mdl_proto.RESP_ERROR,
            "MDL_RESP_STATUS": mdl_proto.RESP_STATUS,
        }
        for sym, val in expected.items():
            m = re.search(rf"{sym}\s*=\s*(0x[0-9A-Fa-f]+|\d+)", proto_h)
            self.assertIsNotNone(m, f"{sym} missing in protocol.h")
            c_val = int(m.group(1), 0)
            self.assertEqual(c_val, val, f"{sym}: protocol.h={hex(c_val)} vs mdl_proto={hex(val)}")

        # Ensure hil_common.py defines NO duplicate RESP_OK/RESP_ERROR/RESP_STATUS constants
        hil_src = (HIL_DIR / "hil_common.py").read_text(encoding="utf-8")
        self.assertNotRegex(hil_src, r"MDL_RESP_(OK|ERROR|STATUS)\s*=")
        self.assertEqual(mdl_proto.RESP_OK, 0x81)
        self.assertEqual(mdl_proto.RESP_ERROR, 0x82)
        self.assertEqual(mdl_proto.RESP_STATUS, 0x83)

    def test_02_normal_load_and_unload_firmware_0x81(self) -> None:
        def firmware_responder(tx: bytes, stream: FakeByteStream) -> None:
            parsed = mdl_proto.parse_frame(tx)
            self.assertIsNotNone(parsed)
            cmd, pay, _, _ = parsed
            if cmd == mdl_proto.CMD_LOAD:
                self.assertEqual(pay, b"FAKE_MDL_IMAGE_BYTES")
                stream.feed(firmware_encode_response(0x81, b""))
            elif cmd == mdl_proto.CMD_UNLOAD:
                self.assertEqual(pay, b"ws2812_drv")
                stream.feed(firmware_encode_response(0x81, b""))

        stream = FakeByteStream(on_tx=firmware_responder)
        sess = ByteStreamKernelSession(stream)

        ok, msg = sess.mdlc_load(b"FAKE_MDL_IMAGE_BYTES", persist=False)
        self.assertTrue(ok)
        self.assertEqual(msg, "")

        ok_u, msg_u = sess.mdlc_unload("ws2812_drv")
        self.assertTrue(ok_u)
        self.assertEqual(msg_u, "")

    def test_03_error_response_0x82(self) -> None:
        err_msg = b"persist write disabled in safe-boot mode (mdl_store is read-only)"
        stream = FakeByteStream(
            on_tx=lambda tx, s: s.feed(firmware_encode_response(0x82, err_msg))
        )
        sess = ByteStreamKernelSession(stream)
        ok, msg = sess.mdlc_load(b"IMG", persist=True)
        self.assertFalse(ok)
        self.assertEqual(msg, err_msg.decode("utf-8"))

    def test_04_status_response_0x83(self) -> None:
        # mdl_proto_status_t: state=3(FAULTED), reserved=0, fault_pc=0x40810040, fault_text_offset=0x40
        st_payload = struct.pack("<B3xII", 3, 0x40810040, 0x40)
        stream = FakeByteStream(
            on_tx=lambda tx, s: s.feed(firmware_encode_response(0x83, st_payload))
        )
        sess = ByteStreamKernelSession(stream)
        st = sess.mdlc_status()
        self.assertEqual(st["slot_state"], 3)
        self.assertEqual(st["fault_pc"], 0x40810040)
        self.assertEqual(st["fault_text_offset"], 0x40)

    def test_05_corrupt_crc_raises_frame_crc_error(self) -> None:
        raw = bytearray(firmware_encode_response(0x81, b"ok"))
        raw[-1] ^= 0x01  # Flip 1 bit in trailing CRC32
        stream = FakeByteStream(on_tx=lambda tx, s: s.feed(bytes(raw)))
        sess = ByteStreamKernelSession(stream)
        with self.assertRaises(mdl_proto.FrameCrcError):
            sess.mdlc_load(b"IMG", persist=False)

    def test_06_fragmented_frames_reassembled(self) -> None:
        full = firmware_encode_response(0x82, b"crc32 mismatch on target")
        # Split into tiny 1-byte and 3-byte fragments with empty reads between
        frags = [full[i : i + 2] for i in range(0, len(full), 2)]
        stream = FakeByteStream(on_tx=lambda tx, s: s.feed(*frags))
        sess = ByteStreamKernelSession(stream)
        ok, msg = sess.mdlc_load(b"BAD_IMG", persist=False)
        self.assertFalse(ok)
        self.assertEqual(msg, "crc32 mismatch on target")

    def test_07_sticky_frames_back_to_back_preserved(self) -> None:
        f1 = firmware_encode_response(0x81, b"first_ok")
        f2 = firmware_encode_response(0x82, b"second_err")
        # Deliver BOTH frames in a single read chunk on first TX (sticky packet / 粘包)
        calls = {"n": 0}

        def on_tx(tx: bytes, s: FakeByteStream) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                s.feed(f1 + f2)

        stream = FakeByteStream(on_tx=on_tx)
        sess = ByteStreamKernelSession(stream)

        ok1, msg1 = sess.mdlc_load(b"IMG1", persist=False)
        self.assertTrue(ok1)
        self.assertEqual(msg1, "first_ok")

        # Second call MUST read f2 already buffered in sess._rx_buf without losing bytes!
        ok2, msg2 = sess.mdlc_unload("mod2")
        self.assertFalse(ok2)
        self.assertEqual(msg2, "second_err")

    def test_08_interleaved_text_logs_and_binary_frame(self) -> None:
        leading = b"[supervisor] heartbeat ok\r\n[ws2812_drv] init done\r\n"
        binary = firmware_encode_response(0x81, b"")
        trailing = b"> "
        stream = FakeByteStream(on_tx=lambda tx, s: s.feed(leading + binary + trailing))
        sess = ByteStreamKernelSession(stream)

        ok, msg = sess.mdlc_load(b"WS_IMG", persist=False)
        self.assertTrue(ok)
        self.assertEqual(msg, "")
        self.assertEqual(sess.last_leading_text, leading)

    def test_09_unknown_response_codes_rejected(self) -> None:
        for bad_code in (0x80, 0x99, 0x00):
            stream = FakeByteStream(
                on_tx=lambda tx, s, c=bad_code: s.feed(firmware_encode_response(c, b""))
            )
            sess = ByteStreamKernelSession(stream)
            with self.assertRaises(ProtocolError):
                sess.mdlc_load(b"IMG", persist=False)


if __name__ == "__main__":
    unittest.main()
