"""
Regression tests for P3 ESP32-S31 Save-to-Effective (< 2s) Measurement Path.

Strictly offline: uses MockDeviceTransport or in-memory ScriptedSerialPort
(never opens any real COM port). Covers:
  - All 7 distinguishable milestones (save, detect, mock, compile_pack, send,
    device_ack, readback_verify) over both real MDLC wire framing (in-memory
    SerialDeviceTransport) and MockDeviceTransport.
  - Missing ANY milestone MUST NOT report end-to-end PASS (`incomplete_nodes`).
  - mock_host failure MUST NOT send any bytes to the device transport.
  - Explicit discrimination of: failed samples, ACK/save timeout, stale/old CRC,
    missing CRC (`outcome_unknown`), target missing (`readback_failed`), and
    simulated vs hardware HIL verdicts (never claims real <2s on mock).
  - Default persistence policy preserved (`persist=False`, sends CMD_LOAD not CMD_LOAD_PERSIST).
"""
from __future__ import annotations

import io
import json
import struct
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from mdl.tools import mdl_proto as proto
from mdl.tools.harness import cli as harness_cli
from mdl.tools.harness import save_to_effective as s2e
from mdl.tools.harness.core import MdlHarness
from mdl.tools.harness.dict_codec import DictCodec
from mdl.tools.harness.transport import (
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_DEVICE_ERROR,
    MDL_ARCH_RV32,
    MockDeviceTransport,
    SerialDeviceTransport,
    build_synthetic_mdl_image,
    parse_mdl_image,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
K01_SOURCE = REPO_ROOT / "mdl" / "tests" / "modules" / "k01_bench" / "module.c"


class _ScriptedSerialPort:
    """In-memory byte-stream port exercising SerialDeviceTransport MDLC framing."""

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


def _make_s31_json_reply(slots: list[dict]) -> bytes:
    doc = {
        "build": "esp32s31-kernel-sim",
        "arch": MDL_ARCH_RV32,
        "board": 2,
        "abi": 10,
        "max_slots": 32,
        "stored": 0,
        "uptime_ms": 12345,
        "named_unload": True,
        "persisted_modules": [],
        "memory_regions": {
            "iram": {"key": "iram", "total_bytes": 131072, "used_bytes": 0, "free_bytes": 131072, "largest_block_bytes": 131072},
            "dram": {"key": "dram", "total_bytes": 262144, "used_bytes": 0, "free_bytes": 262144, "largest_block_bytes": 262144},
        },
        "slots": slots,
    }
    return (json.dumps(doc) + "\r\n> ").encode("utf-8")


def _extract_loaded_mdl(raw: bytes) -> tuple[int, bytes]:
    assert raw[:4] == proto.MAGIC
    cmd, length = struct.unpack("<BI", raw[4:9])
    payload = raw[9 : 9 + length]
    return cmd, payload


class TestP3SaveToEffective(unittest.TestCase):
    def setUp(self) -> None:
        self.codec = DictCodec.load()

    def _make_fake_real_check(self, harness: MdlHarness, *, run_real_mock: bool = False):
        """Wrap harness.check so offline sandbox tests don't require external rv32 gcc,
        while still exercising real mock_host when requested and producing unique CRCs."""
        orig_check = harness.check

        def _check(source_or_dir, target="esp32s31", **kw):
            want_mock = bool(kw.get("run_mock", False))
            src_path = Path(source_or_dir)
            src_text = src_path.read_text(encoding="utf-8")
            t_mock = None
            if want_mock:
                from mdl.tools.harness import core as core_mod
                if run_real_mock and core_mod.mdl_mock_host is not None:
                    t0 = time.perf_counter()
                    mres = core_mod.mdl_mock_host.run_mock_host(src_path)
                    t_mock = round((time.perf_counter() - t0) * 1000.0, 3)
                    if mres.returncode != 0:
                        return {
                            "ok": False,
                            "action": "check",
                            "timing_ms": {"prepare": 0.2, "dict_encode": 0.1, "mock_host": t_mock, "total": t_mock + 0.3},
                            "error": {
                                "code": "mock_host_failed",
                                "exit_code": EXIT_BUILD_ERROR,
                                "message": (mres.stdout + mres.stderr).strip(),
                                "next_action": "Fix mock error.",
                                "details": {},
                            },
                        }
                else:
                    t_mock = 12.345

            # Build deterministic unique .mdl bytes from source text so every revision gets a new CRC32
            syn = orig_check(source_or_dir, target=target, name=kw.get("name"), run_mock=False, synthetic=True)
            assert syn["ok"], syn
            # Make CRC unique per source content revision
            img = build_synthetic_mdl_image(
                name=syn["data"]["name"],
                arch=MDL_ARCH_RV32,
                abi_ver=10,
                text_size=512 + (len(src_text.encode("utf-8")) % 1024),
            )
            # Embed a content hash byte into text payload & recompute image CRC32 via synthetic builder?
            # Even simpler: vary text_size or cmd_name uniquely per revision text length/hash
            import hashlib
            h_byte = hashlib.sha256(src_text.encode("utf-8")).hexdigest()[:8]
            img = build_synthetic_mdl_image(
                name=syn["data"]["name"],
                arch=MDL_ARCH_RV32,
                abi_ver=10,
                text_size=1024 + (int(h_byte[:4], 16) % 4096) * 4,
                data_size=64 + (int(h_byte[4:8], 16) % 256) * 4,
                cmd_name=f"c{h_byte[:4]}",
            )
            manifest = parse_mdl_image(img)
            harness._last_checked_image = img
            harness._last_checked_meta = bytes.fromhex(syn["data"]["dict_meta_hex"])
            timing = {
                "prepare": 0.3,
                "dict_encode": 0.1,
                "compile": 150.0,
                "link": 65.0,
                "pack": 5.5,
                "total": 220.9 + (t_mock or 0.0),
            }
            if want_mock and t_mock is not None:
                timing["mock_host"] = t_mock
            syn["timing_ms"] = timing
            syn["data"]["build_mode"] = "real_toolchain"
            syn["data"]["manifest"] = manifest
            syn["data"]["_image_bytes_len"] = len(img)
            return syn

        return _check

    def test_01_all_7_nodes_over_inmemory_serial_wire_and_default_no_persist(self) -> None:
        active_slots: list[dict] = []
        seen_cmds: list[int] = []

        def responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json_reply(active_slots)
            if raw.startswith(proto.MAGIC):
                cmd, payload = _extract_loaded_mdl(raw)
                seen_cmds.append(cmd)
                m = parse_mdl_image(payload)
                active_slots[:] = [
                    {
                        "i": 0,
                        "state": "RUNNING",
                        "name": m["name"],
                        "crc32": m["crc32"],
                        "text": 0x40000000,
                        "persisted": cmd == proto.CMD_LOAD_PERSIST,
                    }
                ]
                return proto.build_frame(proto.RESP_OK, b"loaded")
            return b"> "

        port = _ScriptedSerialPort(responder)
        dev = SerialDeviceTransport(
            "COM_INMEM_P3",
            921600,
            target="esp32s31",
            timeout=1.0,
            serial_factory=lambda *a, **kw: port,
        )
        h = MdlHarness(dev, dict_codec=self.codec)
        h.check = self._make_fake_real_check(h, run_real_mock=True)

        report = s2e.run_save_to_effective(
            K01_SOURCE,
            harness=h,
            target="esp32s31",
            cycles=2,
            poll_ms=10.0,
            run_mock=True,
            persist=False,
            simulate_saves=True,
        )

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["verdict"], "SIMULATED_E2E_ALL_NODES_OK_NOT_HIL")
        self.assertFalse(report["hardware_e2e_verified"])
        self.assertFalse(report["real_2s_claim_allowed"])
        self.assertEqual(report["measurement_mode"], "SIMULATED_MOCK_TRANSPORT")
        # Default persistence policy preserved: CMD_LOAD (1), NEVER CMD_LOAD_PERSIST (4)
        self.assertEqual(seen_cmds, [proto.CMD_LOAD, proto.CMD_LOAD])

        for s in report["samples"]:
            self.assertTrue(s["ok"])
            self.assertEqual(s["missing_nodes"], [])
            self.assertEqual(s["failed_nodes"], [])
            self.assertEqual(s["outcome_category"], "simulated_all_nodes_ok")
            for node_name in s2e.REQUIRED_E2E_NODES:
                self.assertTrue(s["nodes"][node_name]["present"], f"missing node {node_name}")
                self.assertTrue(s["nodes"][node_name]["passed"], f"failed node {node_name}")
            self.assertEqual(s["nodes"]["device_ack"]["ack_code"], "0x81")
            self.assertEqual(s["nodes"]["readback_verify"]["reported_state"], "running")

        # Cycle 2 must have a genuinely different CRC32 from Cycle 1
        c1_crc = report["samples"][0]["nodes"]["readback_verify"]["reported_crc32"]
        c2_crc = report["samples"][1]["nodes"]["readback_verify"]["reported_crc32"]
        self.assertNotEqual(c1_crc, c2_crc)
        self.assertTrue(report["samples"][1]["nodes"]["readback_verify"]["crc_changed_from_previous"])

    def test_02_missing_mock_node_cannot_report_e2e_pass(self) -> None:
        dev = MockDeviceTransport(target="esp32s31", dict_codec=self.codec)
        h = MdlHarness(dev, dict_codec=self.codec)
        h.check = self._make_fake_real_check(h, run_real_mock=False)

        report = s2e.run_save_to_effective(
            K01_SOURCE,
            harness=h,
            target="esp32s31",
            cycles=1,
            poll_ms=10.0,
            run_mock=False,  # Deliberately omit mock node!
            simulate_saves=True,
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["verdict"], "E2E_FAILED_OR_INCOMPLETE")
        self.assertEqual(report["samples"][0]["outcome_category"], "incomplete_nodes")
        self.assertIn("mock", report["samples"][0]["missing_nodes"])

    def test_03_missing_save_detect_send_ack_or_readback_cannot_pass(self) -> None:
        good_push = {
            "ok": True,
            "action": "push",
            "timing_ms": {
                "prepare": 0.2,
                "dict_encode": 0.1,
                "mock_host": 100.0,
                "compile": 140.0,
                "link": 60.0,
                "pack": 5.0,
                "compile_pack": 205.0,
                "send": 2.0,
                "device_ack": 15.0,
                "transfer": 17.0,
                "verify": 12.0,
                "total": 334.3,
            },
            "data": {
                "name": "k01_bench",
                "build_mode": "real_toolchain",
                "ack_received": True,
                "ack_code": proto.RESP_OK,
                "frame_bytes": 2347,
                "transport_simulated": False,
                "manifest": {"crc32": "0xD2B1EAB8"},
                "readback_verified": {"name": "k01_bench", "crc32": "0xD2B1EAB8", "state": "running"},
            },
        }
        now = time.perf_counter()
        save_ev = {"save_perf_s": now - 0.35, "detect_ms": 10.0, "file_mtime_ns": 1, "content_sha256": "aa", "save_ts_utc": "t", "clock_source": "perf_counter_save_ref"}

        # Control: all 7 nodes present on real hardware with verified physical serial open under 2s -> PASS
        ctrl = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01", save_event=save_ev,
            push_res=good_push, verify_done_perf_s=now, run_mock=True, synthetic=False,
            transport_class="physical_serial", physical_serial_opened=True,
        )
        self.assertTrue(ctrl["ok"])
        self.assertTrue(ctrl["hardware_e2e_pass"])
        self.assertEqual(ctrl["outcome_category"], "hil_pass_under_2s")

        # Over 2s budget on hardware -> NOT hardware_e2e_pass
        over = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01",
            save_event={**save_ev, "save_perf_s": now - 2.35},
            push_res=good_push, verify_done_perf_s=now, run_mock=True, synthetic=False,
            transport_class="physical_serial", physical_serial_opened=True,
        )
        self.assertTrue(over["ok"])
        self.assertFalse(over["hardware_e2e_pass"])
        self.assertEqual(over["outcome_category"], "hil_over_2s_budget")

        # Physical serial without observed serial open event -> CANNOT claim hardware HIL PASS
        unopened_hil = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01", save_event=save_ev,
            push_res=good_push, verify_done_perf_s=now, run_mock=True, synthetic=False,
            transport_class="physical_serial", physical_serial_opened=False,
        )
        self.assertFalse(unopened_hil["ok"])
        self.assertFalse(unopened_hil["hardware_e2e_pass"])
        self.assertEqual(unopened_hil["outcome_category"], "unverified_serial_open_state")

        # Missing save/detect
        no_save = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01", save_event=None,
            push_res=good_push, verify_done_perf_s=now, run_mock=True, synthetic=False, transport_is_simulated=False,
        )
        self.assertFalse(no_save["ok"])
        self.assertEqual(no_save["outcome_category"], "incomplete_nodes")
        self.assertIn("save", no_save["missing_nodes"])
        self.assertIn("detect", no_save["missing_nodes"])

        # Missing device_ack timing
        no_ack = json.loads(json.dumps(good_push))
        no_ack["timing_ms"].pop("device_ack")
        r_no_ack = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01", save_event=save_ev,
            push_res=no_ack, verify_done_perf_s=now, run_mock=True, synthetic=False, transport_is_simulated=False,
        )
        self.assertFalse(r_no_ack["ok"])
        self.assertEqual(r_no_ack["outcome_category"], "incomplete_nodes")
        self.assertIn("device_ack", r_no_ack["missing_nodes"])

        # Missing readback_verify
        no_rb = json.loads(json.dumps(good_push))
        no_rb["data"]["readback_verified"] = None
        r_no_rb = s2e.evaluate_e2e_sample(
            cycle=1, module_name="k01_bench", source_label="k01", save_event=save_ev,
            push_res=no_rb, verify_done_perf_s=now, run_mock=True, synthetic=False, transport_is_simulated=False,
        )
        self.assertFalse(r_no_rb["ok"])
        self.assertEqual(r_no_rb["outcome_category"], "incomplete_nodes")
        self.assertIn("readback_verify", r_no_rb["missing_nodes"])

    def test_04_mock_failure_must_not_send_any_bytes_to_device(self) -> None:
        port = _ScriptedSerialPort(lambda raw: b"")
        dev = SerialDeviceTransport(
            "COM_INMEM_P3",
            921600,
            target="esp32s31",
            timeout=0.5,
            serial_factory=lambda *a, **kw: port,
        )
        h = MdlHarness(dev, dict_codec=self.codec)
        h.check = self._make_fake_real_check(h, run_real_mock=True)

        def write_broken_module(path: Path, _cycle: int) -> float:
            path.write_text("int module_init(const void *h) { SYNTAX_ERR_P3 }\n", encoding="utf-8")
            return time.perf_counter()

        report = s2e.run_save_to_effective(
            K01_SOURCE,
            harness=h,
            target="esp32s31",
            cycles=1,
            poll_ms=10.0,
            run_mock=True,
            save_trigger=write_broken_module,
        )

        self.assertFalse(report["ok"])
        self.assertEqual(report["exit_code"], EXIT_BUILD_ERROR)
        self.assertEqual(report["samples"][0]["outcome_category"], "mock_failed")
        self.assertFalse(report["samples"][0]["nodes"]["send"]["attempted"])
        self.assertEqual(port.tx_log, [], f"mock failure MUST NOT send to device! tx={port.tx_log}")

    def test_05_timeout_stale_crc_and_missing_crc_explicitly_distinguished(self) -> None:
        # A. Device ACK timeout
        def timeout_responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json_reply([])
            return b""  # Drop RESP_OK -> timeout!

        port_to = _ScriptedSerialPort(timeout_responder)
        dev_to = SerialDeviceTransport(
            "COM_INMEM_TO", 921600, target="esp32s31", timeout=0.15,
            serial_factory=lambda *a, **kw: port_to,
        )
        # Override request_frame timeout clamp so test runs fast
        orig_rf = dev_to.request_frame
        dev_to.request_frame = lambda cmd, payload=b"", timeout=None: orig_rf(cmd, payload, timeout=0.15)
        h_to = MdlHarness(dev_to, dict_codec=self.codec)
        h_to.check = self._make_fake_real_check(h_to, run_real_mock=False)
        rep_to = s2e.run_save_to_effective(
            K01_SOURCE, harness=h_to, target="esp32s31", cycles=1, poll_ms=10.0, run_mock=True, simulate_saves=True,
        )
        self.assertFalse(rep_to["ok"])
        self.assertEqual(rep_to["samples"][0]["outcome_category"], "timeout")
        self.assertTrue(rep_to["samples"][0]["nodes"]["send"]["present"])
        self.assertFalse(rep_to["samples"][0]["nodes"]["device_ack"]["passed"])

        # B. Stale / old CRC on readback
        stale_slot = {"i": 0, "state": "RUNNING", "name": "k01_bench", "crc32": "0xDEADBEEF", "text": 0x40000000, "persisted": False}

        def stale_responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json_reply([stale_slot])
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(proto.RESP_OK, b"ok")
            return b"> "

        port_stale = _ScriptedSerialPort(stale_responder)
        dev_stale = SerialDeviceTransport(
            "COM_INMEM_STALE", 921600, target="esp32s31", timeout=0.5,
            serial_factory=lambda *a, **kw: port_stale,
        )
        h_stale = MdlHarness(dev_stale, dict_codec=self.codec)
        h_stale.check = self._make_fake_real_check(h_stale, run_real_mock=False)
        rep_stale = s2e.run_save_to_effective(
            K01_SOURCE, harness=h_stale, target="esp32s31", cycles=1, poll_ms=10.0, run_mock=True, simulate_saves=True,
        )
        self.assertFalse(rep_stale["ok"])
        self.assertEqual(rep_stale["samples"][0]["outcome_category"], "stale_crc")
        self.assertEqual(rep_stale["samples"][0]["nodes"]["readback_verify"]["reported_crc32"], "0xDEADBEEF")
        self.assertNotEqual(
            rep_stale["samples"][0]["nodes"]["readback_verify"]["expected_crc32"],
            "0xDEADBEEF",
        )

        # C. Missing CRC on readback (state=RUNNING but no crc32) -> outcome_unknown
        nocrc_slot = {"i": 0, "state": "RUNNING", "name": "k01_bench", "text": 0x40000000, "persisted": False}

        def nocrc_responder(raw: bytes) -> bytes:
            if raw.startswith(b"json"):
                return _make_s31_json_reply([nocrc_slot])
            if raw.startswith(proto.MAGIC):
                return proto.build_frame(proto.RESP_OK, b"ok")
            return b"> "

        port_nc = _ScriptedSerialPort(nocrc_responder)
        dev_nc = SerialDeviceTransport(
            "COM_INMEM_NC", 921600, target="esp32s31", timeout=0.5,
            serial_factory=lambda *a, **kw: port_nc,
        )
        h_nc = MdlHarness(dev_nc, dict_codec=self.codec)
        h_nc.check = self._make_fake_real_check(h_nc, run_real_mock=False)
        rep_nc = s2e.run_save_to_effective(
            K01_SOURCE, harness=h_nc, target="esp32s31", cycles=1, poll_ms=10.0, run_mock=True, simulate_saves=True,
        )
        self.assertFalse(rep_nc["ok"])
        self.assertEqual(rep_nc["samples"][0]["outcome_category"], "outcome_unknown")

        # D. Save-wait timeout when file is never modified
        dev_mock = MockDeviceTransport(target="esp32s31", dict_codec=self.codec)
        h_wt = MdlHarness(dev_mock, dict_codec=self.codec)
        with tempfile.TemporaryDirectory() as td:
            unchanged = Path(td) / "module.c"
            unchanged.write_text("int module_init(const void *h){return 0;}\n", encoding="utf-8")
            rep_wt = s2e.run_save_to_effective(
                unchanged, harness=h_wt, target="esp32s31", cycles=1, poll_ms=10.0,
                save_timeout_s=0.06, run_mock=True, simulate_saves=False,
            )
        self.assertFalse(rep_wt["ok"])
        self.assertEqual(rep_wt["samples"][0]["outcome_category"], "timeout")
        self.assertEqual(rep_wt["samples"][0]["error_code"], "save_wait_timeout")

    def test_06_cli_transport_guardrails_never_open_serial_on_bad_args(self) -> None:
        with mock.patch("mdl.tools.harness.cli.SerialDeviceTransport") as mock_ser:
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(io.StringIO()):
                rc_none = harness_cli.main(["watch-e2e", str(K01_SOURCE), "--json"])
            self.assertEqual(rc_none, EXIT_ARG_ERROR)

            buf2 = io.StringIO()
            with redirect_stdout(buf2), redirect_stderr(io.StringIO()):
                rc_both = harness_cli.main(["watch-e2e", str(K01_SOURCE), "--mock", "--port", "COM7", "--json"])
            self.assertEqual(rc_both, EXIT_ARG_ERROR)
            mock_ser.assert_not_called()

    def test_07_both_clis_and_push_reject_synthetic_with_port_before_constructing_transport(self) -> None:
        # 1. `harness watch-e2e --port NO_DEVICE --synthetic`
        with (
            mock.patch("mdl.tools.harness.cli.SerialDeviceTransport") as mock_cli_ser,
            mock.patch("mdl.tools.harness.cli.run_save_to_effective") as mock_cli_s2e,
        ):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = harness_cli.main(
                    ["watch-e2e", str(K01_SOURCE), "--port", "NO_DEVICE", "--synthetic", "--json"]
                )
            self.assertEqual(rc, EXIT_ARG_ERROR)
            self.assertEqual(json.loads(out.getvalue())["error"]["code"], "synthetic_forbidden_on_serial")
            mock_cli_ser.assert_not_called()
            mock_cli_s2e.assert_not_called()

        # 2. `save_to_effective.main --port NO_DEVICE --synthetic`
        with (
            mock.patch("mdl.tools.harness.save_to_effective.SerialDeviceTransport") as mock_s2e_ser,
            mock.patch("mdl.tools.harness.save_to_effective.run_save_to_effective") as mock_s2e_fn,
        ):
            out2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(io.StringIO()):
                rc2 = s2e.main([str(K01_SOURCE), "--port", "NO_DEVICE", "--synthetic", "--json"])
            self.assertEqual(rc2, EXIT_ARG_ERROR)
            self.assertEqual(json.loads(out2.getvalue())["error"]["code"], "synthetic_forbidden_on_serial")
            mock_s2e_ser.assert_not_called()
            mock_s2e_fn.assert_not_called()

        # 3. Ordinary `harness push --port NO_DEVICE --synthetic`
        with mock.patch("mdl.tools.harness.cli.SerialDeviceTransport") as mock_push_ser:
            out3 = io.StringIO()
            with redirect_stdout(out3), redirect_stderr(io.StringIO()):
                rc3 = harness_cli.main(
                    ["push", str(K01_SOURCE), "--target", "esp32s31", "--port", "NO_DEVICE", "--synthetic", "--json"]
                )
            self.assertEqual(rc3, EXIT_ARG_ERROR)
            self.assertEqual(json.loads(out3.getvalue())["error"]["code"], "synthetic_forbidden_on_serial")
            mock_push_ser.assert_not_called()

        # 4. Offline `--mock --synthetic` remains supported and cleanly marked simulated
        out4 = io.StringIO()
        with redirect_stdout(out4), redirect_stderr(io.StringIO()):
            rc4 = harness_cli.main(
                [
                    "watch-e2e",
                    str(K01_SOURCE),
                    "--target",
                    "esp32s31",
                    "--mock",
                    "--synthetic",
                    "--simulate-saves",
                    "--cycles",
                    "1",
                    "--poll-ms",
                    "10",
                    "--json",
                ]
            )
        rep4 = json.loads(out4.getvalue())
        self.assertEqual(rep4["measurement_mode"], "SIMULATED_SYNTHETIC")
        self.assertFalse(rep4["hardware_e2e_verified"])
        self.assertTrue(rep4["environment"]["offline_only"])
        self.assertFalse(rep4["environment"]["serial_port_opened"])
        # Because --mock-run was omitted, missing mock node must still prevent E2E pass
        self.assertEqual(rc4, EXIT_DEVICE_ERROR)
        self.assertIn("mock", rep4["samples"][0]["missing_nodes"])

    def test_08_python_apis_forbid_synthetic_on_physical_serial_zero_open_zero_send(self) -> None:
        dev = SerialDeviceTransport("NO_DEVICE", 921600, target="esp32s31", timeout=0.2)
        h = MdlHarness(dev, dict_codec=self.codec)

        with (
            mock.patch.object(dev, "_open", wraps=dev._open) as spy_open,
            mock.patch.object(dev, "push", wraps=dev.push) as spy_push,
        ):
            # A. Python API run_save_to_effective forbids synthetic on physical serial
            with self.assertRaises(ValueError):
                s2e.run_save_to_effective(
                    K01_SOURCE,
                    harness=h,
                    target="esp32s31",
                    cycles=1,
                    poll_ms=10.0,
                    run_mock=True,
                    synthetic=True,
                    simulate_saves=True,
                )
            spy_open.assert_not_called()
            spy_push.assert_not_called()
            self.assertEqual(dev.serial_open_count, 0)
            self.assertFalse(dev.serial_opened)
            self.assertFalse(dev.physical_serial_opened)

            # B. Ordinary MdlHarness.push() also refuses synthetic on physical serial
            res = h.push(K01_SOURCE, target="esp32s31", synthetic=True)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "synthetic_forbidden_on_serial")
            self.assertEqual(res["error"]["exit_code"], EXIT_ARG_ERROR)
            self.assertFalse(res["error"]["details"]["device_send_attempted"])
            self.assertFalse(res["error"]["details"]["serial_port_opened"])
            spy_open.assert_not_called()
            spy_push.assert_not_called()
            self.assertEqual(dev.serial_open_count, 0)

    def test_09_unknown_transport_cannot_claim_hil_or_offline_and_rejects_synthetic(self) -> None:
        class _UnknownTransport:
            def __init__(self) -> None:
                self.push_calls = 0
                self._crc = "0x11223344"

            def inspect(self) -> dict:
                return {
                    "transport": "custom://unknown",
                    "arch_id": MDL_ARCH_RV32,
                    "board_id": 2,
                    "target_name": "esp32s31",
                    "chip": "ESP32-S31",
                    "board": "custom",
                    "abi_ver": 10,
                    "firmware_build": "custom-sim",
                    "uptime_ms": 100,
                    "max_slots": 32,
                    "memory_regions": {},
                    "slots": [
                        {
                            "slot": 0,
                            "state": "running",
                            "name": "k01_bench",
                            "crc32": self._crc,
                            "persisted": False,
                        }
                    ],
                    "persisted_modules": [],
                    "persisted_modules_reported": True,
                }

            def push(self, image: bytes, *, name: str, **_kw) -> dict:
                self.push_calls += 1
                self._crc = parse_mdl_image(image)["crc32"]
                return {
                    "name": name,
                    "persisted": False,
                    "image_bytes": len(image),
                    "frame_bytes": len(image) + 13,
                    "ack_code": proto.RESP_OK,
                    "ack_received": True,
                    "tx_timing_ms": {"send_ms": 1.0, "device_ack_ms": 2.0},
                    "device_response": "OK",
                }

            def close(self) -> None:
                pass

        unk = _UnknownTransport()
        h = MdlHarness(unk, dict_codec=self.codec)  # type: ignore[arg-type]

        # 1. Synthetic rejected on unknown transport (zero push calls)
        r_syn = h.push(K01_SOURCE, target="esp32s31", synthetic=True)
        self.assertFalse(r_syn["ok"])
        self.assertEqual(r_syn["error"]["code"], "synthetic_forbidden_on_serial")
        self.assertEqual(unk.push_calls, 0)
        with self.assertRaises(ValueError):
            s2e.run_save_to_effective(
                K01_SOURCE, harness=h, target="esp32s31", cycles=1, poll_ms=10.0, synthetic=True, simulate_saves=True
            )

        # 2. Non-synthetic run on unknown transport MUST NOT claim HIL or offline!
        h.check = self._make_fake_real_check(h, run_real_mock=False)
        rep = s2e.run_save_to_effective(
            K01_SOURCE, harness=h, target="esp32s31", cycles=1, poll_ms=10.0, run_mock=True, simulate_saves=True
        )
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["verdict"], "UNVERIFIED_UNKNOWN_TRANSPORT")
        self.assertEqual(rep["measurement_mode"], "UNKNOWN_TRANSPORT")
        self.assertFalse(rep["hardware_e2e_verified"])
        self.assertFalse(rep["real_2s_claim_allowed"])
        self.assertEqual(rep["environment"]["transport_class"], "unknown")
        self.assertIsNone(rep["environment"]["offline_only"])
        self.assertIsNone(rep["environment"]["serial_port_opened"])
        self.assertEqual(rep["samples"][0]["outcome_category"], "unverified_unknown_transport")

    def test_10_real_open_event_telemetry_for_mock_fail_and_timeout(self) -> None:
        # A. Physical SerialDeviceTransport with failing mock_host:
        #    MUST report mock_failed, zero open, zero send, offline_only=False (not guessed offline!)
        phys_dev = SerialDeviceTransport("NO_DEVICE", 921600, target="esp32s31", timeout=0.2)
        h_phys = MdlHarness(phys_dev, dict_codec=self.codec)
        h_phys.check = self._make_fake_real_check(h_phys, run_real_mock=True)

        def write_bad(path: Path, _c: int) -> float:
            path.write_text("int module_init(const void *h) { BROKEN_P31 }\n", encoding="utf-8")
            return time.perf_counter()

        with mock.patch.object(phys_dev, "_open", wraps=phys_dev._open) as spy_open:
            rep_mf = s2e.run_save_to_effective(
                K01_SOURCE,
                harness=h_phys,
                target="esp32s31",
                cycles=1,
                poll_ms=10.0,
                run_mock=True,
                save_trigger=write_bad,
            )
        spy_open.assert_not_called()
        self.assertFalse(rep_mf["ok"])
        self.assertEqual(rep_mf["samples"][0]["outcome_category"], "mock_failed")
        self.assertFalse(rep_mf["samples"][0]["nodes"]["send"]["attempted"])
        self.assertFalse(rep_mf["environment"]["serial_port_opened"])
        self.assertFalse(rep_mf["environment"]["transport_opened"])
        self.assertEqual(rep_mf["environment"]["serial_open_count"], 0)
        self.assertFalse(rep_mf["environment"]["offline_only"])

        # B. In-memory SerialDeviceTransport with ACK timeout:
        #    transport_opened=True (factory opened once), serial_port_opened=False (no OS port!), timeout real
        port_to = _ScriptedSerialPort(lambda raw: _make_s31_json_reply([]) if raw.startswith(b"json") else b"")
        sim_dev = SerialDeviceTransport(
            "COM_INMEM_P31_TO",
            921600,
            target="esp32s31",
            timeout=0.12,
            serial_factory=lambda *a, **kw: port_to,
        )
        orig_rf = sim_dev.request_frame
        sim_dev.request_frame = lambda cmd, payload=b"", timeout=None: orig_rf(cmd, payload, timeout=0.12)
        h_sim = MdlHarness(sim_dev, dict_codec=self.codec)
        h_sim.check = self._make_fake_real_check(h_sim, run_real_mock=False)
        rep_to = s2e.run_save_to_effective(
            K01_SOURCE,
            harness=h_sim,
            target="esp32s31",
            cycles=1,
            poll_ms=10.0,
            run_mock=True,
            simulate_saves=True,
        )
        self.assertFalse(rep_to["ok"])
        self.assertEqual(rep_to["samples"][0]["outcome_category"], "timeout")
        self.assertEqual(rep_to["samples"][0]["error_code"], "timeout")
        self.assertTrue(rep_to["samples"][0]["nodes"]["send"]["attempted"])
        self.assertFalse(rep_to["samples"][0]["nodes"]["device_ack"]["ack_received"])
        self.assertTrue(rep_to["environment"]["transport_opened"])
        self.assertEqual(rep_to["environment"]["serial_open_count"], 1)
        self.assertFalse(rep_to["environment"]["serial_port_opened"])
        self.assertTrue(rep_to["environment"]["offline_only"])


if __name__ == "__main__":
    unittest.main()
