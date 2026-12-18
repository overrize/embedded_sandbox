"""K5.7-E End-to-End Real Byte-Stream HIL Simulation (L0 -> L1 -> L2 -> L3).

Wraps the behavioral firmware model behind a real byte-stream adapter speaking
authentic `mdl_proto` binary frames (`MAGIC=b"MDLC"`, CRC32, `RESP_OK=0x81`,
`RESP_ERROR=0x82`, `RESP_STATUS=0x83`), mixed async console logs, and 19-byte
chunked fragmentation, then drives the ENTIRE staged HIL suite (`run_staged_suite`
L0 -> L1 -> L2 -> L3) through `hil_common.ByteStreamKernelSession`!

Zero COM7 access: verifies full real-wire framing + strict JSON/console validation
+ evidence-chain propagation end-to-end.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
TOOLS_DIR = REPO_ROOT / "mdl" / "tools"
HARNESS_DIR = REPO_ROOT / "mdl" / "tools" / "harness"
for p in (HIL_DIR, TOOLS_DIR, HARNESS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import hil_common  # noqa: E402
import mdl_proto  # noqa: E402
from run_hil_suite import run_staged_suite  # noqa: E402
from test_k5_6e_hil_scripts import (  # noqa: E402
    AUTH_ELF_SHA,
    MockKernelSession,
    populate_stub_modules,
    write_mock_backup_manifest,
)


class WireAdapterByteStream:
    """Serializes all MockKernelSession calls into real UART0 bytes & MDLC frames."""

    def __init__(self, twin: MockKernelSession, chunk_size: int = 19) -> None:
        self.twin = twin
        self.chunk_size = chunk_size
        self._tx_buf = bytearray()
        self._rx_buf = bytearray()
        self.mdlc_frames_handled = 0
        self.console_cmds_handled = 0

    def reset_input_buffer(self) -> None:
        self._rx_buf.clear()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.twin.close()

    def read(self, size: int = 4096) -> bytes:
        n = min(size, self.chunk_size, len(self._rx_buf))
        if n <= 0:
            return b""
        chunk = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return chunk

    def write(self, data: bytes) -> int:
        self._tx_buf.extend(data)
        self._drain_tx()
        return len(data)

    def _drain_tx(self) -> None:
        while self._tx_buf:
            if len(self._tx_buf) >= 4 and self._tx_buf[:4] == mdl_proto.MAGIC:
                parsed = mdl_proto.parse_frame(bytes(self._tx_buf))
                if parsed is None:
                    return
                cmd, payload, consumed, _ = parsed
                del self._tx_buf[:consumed]
                self.mdlc_frames_handled += 1
                # Interleave realistic async kernel log before the binary MDLC frame!
                self._rx_buf.extend(b"[kernel] rx mdlc\r\n")
                if cmd in (mdl_proto.CMD_LOAD, mdl_proto.CMD_LOAD_PERSIST):
                    ok, msg = self.twin.mdlc_load(
                        payload, persist=(cmd == mdl_proto.CMD_LOAD_PERSIST)
                    )
                    rc = mdl_proto.RESP_OK if ok else mdl_proto.RESP_ERROR
                    self._rx_buf.extend(mdl_proto.build_frame(rc, msg.encode("utf-8")))
                elif cmd == mdl_proto.CMD_UNLOAD:
                    name = payload.decode("utf-8", errors="replace").rstrip("\x00")
                    ok, msg = self.twin.mdlc_unload(name)
                    rc = mdl_proto.RESP_OK if ok else mdl_proto.RESP_ERROR
                    self._rx_buf.extend(mdl_proto.build_frame(rc, msg.encode("utf-8")))
                elif cmd == mdl_proto.CMD_STATUS:
                    st_payload = struct.pack("<BIII", 0, 0, 0xFFFFFFFF, 180000)
                    self._rx_buf.extend(mdl_proto.build_frame(mdl_proto.RESP_STATUS, st_payload))
                else:
                    self._rx_buf.extend(
                        mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"unknown mdlc cmd")
                    )
                continue

            nl = self._tx_buf.find(b"\n")
            if nl < 0:
                return
            line = bytes(self._tx_buf[: nl + 1]).decode("utf-8", errors="replace").strip()
            del self._tx_buf[: nl + 1]
            if not line:
                continue
            self.console_cmds_handled += 1
            if line == "json":
                js = self.twin.query_json()
                self._rx_buf.extend((json.dumps(js) + "\r\n> ").encode("utf-8"))
            else:
                out = self.twin.console_cmd(line)
                self._rx_buf.extend(out.encode("utf-8"))


class K57EByteStreamHilSimTests(unittest.TestCase):
    def test_full_l0_to_l3_over_real_mdlc_byte_stream(self) -> None:
        twin = MockKernelSession(safe_boot=True, elf_sha=AUTH_ELF_SHA)
        wire = WireAdapterByteStream(twin, chunk_size=19)
        sess = hil_common.ByteStreamKernelSession(wire)

        # Verify MDLC STATUS binary decoding over fragmented wire stream
        st = sess.mdlc_status()
        self.assertEqual(st["slot_state"], 0)

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            ev_dir = tdir / "ev"
            mod_dir = tdir / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"

            res = run_staged_suite(
                sess,
                ev_dir,
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
                max_stage="L3",
                authorize_l3=True,
                modules_dir=mod_dir,
                mode="MOCK",
                hb_interval_s=0.0,
                irq_wait_s=0.0,
                rpc_rounds=10,
            )
            self.assertEqual(res, {"L0": True, "L1": True, "L2": True, "L3": True})
            # Confirm real binary MDLC frames and console lines traversed the byte stream!
            self.assertGreaterEqual(wire.mdlc_frames_handled, 18)
            self.assertGreaterEqual(wire.console_cmds_handled, 20)
            sess.close()


if __name__ == "__main__":
    unittest.main()
