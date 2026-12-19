"""K5.9-N Offline Regression Tests: Behavioral Save-to-Verified-Answer (< 2s) Hot-Swap.

Strictly offline: NEVER opens COM7 or any physical serial device.
Exercises the real `wait_for_file_save()` watcher, real `MdlHarness.push()`
(RAM-only `persist=False` + CRC32 readback), real `SerialDeviceTransport` +
`SerialTransportConsoleBridge` (single open handle, K5.9-L1 adaptive prompt-safe
console reader over an in-memory simulated UART byte stream speaking real MDLC
frames), and real host C compilation/execution of `live_exec_probe/module.c`
across all mutated algebraic logic modes.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_VERIFY_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
for _p in (str(REPO_ROOT), str(HIL_VERIFY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mdl.tools.mdl_proto as mdl_proto  # noqa: E402
from mdl.tools.harness import save_to_effective  # noqa: E402
from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import DictCodec  # noqa: E402
from mdl.tools.harness.targets import MDL_ARCH_RV32  # noqa: E402
from mdl.tools.harness.transport import (  # noqa: E402
    MDL_HEADER_FMT,
    MDL_HEADER_SIZE,
    MDL_MAGIC,
    SerialDeviceTransport,
    parse_mdl_image,
)
import run_hil_watch_exec_e2e as k59n  # noqa: E402

FIXED_ELF_SHA = "e" * 16
FIXED_MAC = "AA:BB:CC:DD:EE:FF"
FIXED_RUN_ID = "k59n-test-run-001"
FIXED_PERSISTED = [
    {"name": "app_a", "stored_bytes": 1200, "crc32": "0x11111111"},
    {"name": "app_b", "stored_bytes": 1400, "crc32": "0x22222222"},
    {"name": "app_c", "stored_bytes": 1600, "crc32": "0x33333333"},
]


def _write_passing_l1(
    evidence_dir: Path,
    *,
    mode: str = "HIL",
    run_id: str = FIXED_RUN_ID,
    device_mac: str = FIXED_MAC,
    elf_sha: str = FIXED_ELF_SHA,
) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "stage": "L1",
        "mode": mode,
        "passed": True,
        "run_id": run_id,
        "device_mac": device_mac,
        "firmware": {"app_elf_sha256": elf_sha},
        "checks": [
            {
                "name": "mdl_store_unchanged_after_l1",
                "passed": True,
                "detail": {
                    "after": {
                        "persist_bank": {"active_bank": 0, "seq": 7, "count": 3},
                        "persisted_modules": FIXED_PERSISTED,
                    }
                },
            }
        ],
    }
    p = evidence_dir / "hil_l1_report.json"
    p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return p


def _pack_probe_mdl_image(source_text: str, *, force_crc_salt: bytes = b"") -> bytes:
    """Build a valid RV32 MDL1 binary encoding the mutated revision spec in its text payload."""
    m_rev = re.search(r"#define\s+LIVE_EXEC_REV_ID\s+(\d+)u", source_text)
    m_mult = re.search(r"#define\s+LIVE_EXEC_MULT\s+(\d+)u", source_text)
    m_add = re.search(r"#define\s+LIVE_EXEC_ADD\s+(\d+)u", source_text)
    m_xor = re.search(r"#define\s+LIVE_EXEC_XOR\s+0x([0-9A-Fa-f]+)u", source_text)
    m_mix = re.search(r"#define\s+LIVE_EXEC_MIX\s+(\d+)u", source_text)
    rev = int(m_rev.group(1)) if m_rev else 1
    mult = int(m_mult.group(1)) if m_mult else 17
    add = int(m_add.group(1)) if m_add else 31
    xor_mask = int(m_xor.group(1), 16) if m_xor else 0x5A3C
    mix = int(m_mix.group(1)) if m_mix else 13
    mode = (rev - 1) % 4

    meta_blob = json.dumps(
        {"rev": rev, "mode": mode, "mult": mult, "add": add, "xor_mask": xor_mask, "mix": mix},
        separators=(",", ":"),
    ).encode("ascii")
    payload = b"EXEC" + struct.pack("<H", len(meta_blob)) + meta_blob + force_crc_salt
    # 4-byte align text
    pad = (-len(payload)) % 4
    text_bytes = payload + (b"\x00" * pad)

    name_b = k59n.PROBE_MODULE_NAME.encode("ascii")[:15].ljust(16, b"\x00")
    cmd_b = k59n.PROBE_CMD_NAME.encode("ascii")[:15].ljust(16, b"\x00")
    crc = zlib.crc32(text_bytes) & 0xFFFFFFFF
    hdr = struct.pack(
        MDL_HEADER_FMT,
        MDL_MAGIC,      # magic ('MDL0')
        10,             # abi_ver
        MDL_ARCH_RV32,  # arch
        crc,            # crc32
        len(text_bytes),# text_size
        0,              # data_size
        4,              # bss_size
        0,              # got_off
        0,              # got_count
        0,              # init_off
        0,              # reloc_off
        0,              # reloc_count
        0,              # cmd_off
        0,              # res_off
        0,              # res_count
        cmd_b,          # cmd_name
        name_b,         # name
        0,              # evt_off
        0,              # evt_queue_depth
        0,              # evt_rate_hz
    )
    return hdr + text_bytes


class InMemoryKernelUART:
    """In-memory simulated ESP32-S31 SAFE_BOOT UART speaking real MDLC frames & text console."""

    def __init__(
        self,
        *,
        safe_boot: bool = True,
        auto_restore: bool = False,
        persist_write: bool = False,
        initial_slots: list[dict[str, Any]] | None = None,
        active_irq_routes: int = 0,
        persisted_modules: list[dict[str, Any]] | None = None,
        behavior_fault: str | None = None,
        inject_fake_prompt_in_exec: bool = False,
        exec_delay_s: float = 0.0,
    ) -> None:
        self.safe_boot = safe_boot
        self.auto_restore = auto_restore
        self.persist_write = persist_write
        self.active_irq_routes = active_irq_routes
        self.persisted_modules = list(persisted_modules) if persisted_modules is not None else list(FIXED_PERSISTED)
        self.behavior_fault = behavior_fault
        self.inject_fake_prompt_in_exec = inject_fake_prompt_in_exec
        self.exec_delay_s = exec_delay_s

        self.timeout: float = 0.2
        self.dtr: bool = False
        self.rts: bool = False
        self.is_open: bool = True
        self._rx = bytearray()
        self._tx_line = bytearray()
        self._frame_buf = bytearray()
        self._in_frame = False

        self.uptime_ms = 50_000
        self.hb_ticks = 50_000
        self.slots: dict[str, dict[str, Any]] = {}
        for s in (initial_slots or []):
            self.slots[str(s["name"])] = dict(s)

        self.prev_spec: k59n.RoundLogicSpec | None = None
        self.active_spec: k59n.RoundLogicSpec | None = None
        self.last_answer: int | None = None
        self.call_count: int = 0
        self.console_history: list[str] = []
        self.mdlc_cmds: list[int] = []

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
            time.sleep(min(0.003, max(0.001, float(self.timeout))))
            return b""
        n = min(size, len(self._rx))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def write(self, data: bytes) -> int:
        self.uptime_ms += 10
        self.hb_ticks += 10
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
                self._handle_console_line(line)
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

        payload = frame[9 : 9 + plen]
        crc_got = struct.unpack("<I", frame[9 + plen : total])[0]
        crc_exp = zlib.crc32(frame[4 : 9 + plen]) & 0xFFFFFFFF
        self.mdlc_cmds.append(cmd)
        if crc_got != crc_exp:
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"crc_error"))
            return
        if cmd == mdl_proto.CMD_LOAD_PERSIST:
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"safe_boot_ro"))
            return
        if cmd == mdl_proto.CMD_LOAD:
            parsed = parse_mdl_image(payload)
            text = payload[MDL_HEADER_SIZE : MDL_HEADER_SIZE + parsed["text_size"]]
            if not text.startswith(b"EXEC"):
                self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"bad_probe_payload"))
                return
            mlen = struct.unpack("<H", text[4:6])[0]
            meta = json.loads(text[6 : 6 + mlen].decode("ascii"))
            new_spec = k59n.RoundLogicSpec(
                rev_id=int(meta["rev"]),
                mode=int(meta["mode"]),
                mult=int(meta["mult"]),
                add=int(meta["add"]),
                xor_mask=int(meta["xor_mask"]),
                mix=int(meta["mix"]),
            )
            self.prev_spec = self.active_spec
            self.active_spec = new_spec
            self.call_count = 0
            crc_hex = f"0x{parsed['crc32']:08X}" if isinstance(parsed["crc32"], int) else str(parsed["crc32"])
            self.slots[parsed["name"]] = {
                "i": 0,
                "name": parsed["name"],
                "state": "running",
                "crc32": crc_hex,
                "cmd": parsed["cmd_name"],
                "persisted": False,
            }
            self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_OK, b"loaded"))
            return
        self._rx.extend(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"unsupported_cmd"))

    def _json_snapshot(self) -> dict[str, Any]:
        return {
            "arch": MDL_ARCH_RV32,
            "board": 2,
            "abi": 10,
            "build": "esp32s31-k5-microkernel-safe-boot",
            "kernel_profile": "esp32s31-k5-microkernel",
            "app_elf_sha256": FIXED_ELF_SHA,
            "safe_boot": self.safe_boot,
            "auto_restore": self.auto_restore,
            "persist_write": self.persist_write,
            "named_unload": True,
            "uptime_ms": self.uptime_ms,
            "max_slots": 4,
            "slots": list(self.slots.values()),
            "services": [],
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
            "stored": len(self.persisted_modules),
            "persist_bank": {"active_bank": 0, "seq": 7, "count": len(self.persisted_modules)},
            "persisted_modules": list(self.persisted_modules),
            "heartbeat_1khz": {"ticks": self.hb_ticks, "min_us": 990, "max_us": 1010, "over_1100us": 0},
            "boot_memory": {
                "iram_exec_free": 126976,
                "iram_exec_largest": 122880,
                "dram_free": 229376,
                "psram_free": 4128768,
            },
            "memory_regions": {
                "iram": {"total_bytes": 131072, "used_bytes": 4096, "free_bytes": 126976, "largest_block_bytes": 122880},
                "dram": {"total_bytes": 262144, "used_bytes": 32768, "free_bytes": 229376, "largest_block_bytes": 200000},
                "dma": {"total_bytes": 131072, "used_bytes": 8192, "free_bytes": 122880, "largest_block_bytes": 114688},
                "psram": {"total_bytes": 4194304, "used_bytes": 65536, "free_bytes": 4128768, "largest_block_bytes": 4000000},
                "flash_persist": {"total_bytes": 524288, "used_bytes": 4200, "free_bytes": 520088, "largest_block_bytes": 520088},
            },
            "fault": None,
        }

    def _handle_console_line(self, line: str) -> None:
        self.console_history.append(line)
        parts = line.split()
        verb = parts[0]

        if verb == "json":
            self._rx.extend((json.dumps(self._json_snapshot()) + "\r\n> ").encode("utf-8"))
            return

        if verb == "irqs":
            self._rx.extend(f"{self.active_irq_routes} active IRQ routes\r\n> ".encode("utf-8"))
            return

        if verb == "unload":
            if len(parts) < 2 or "--forget" in parts:
                self._rx.extend(b"error: refused unsafe unload\r\n> ")
                return
            name = parts[1]
            if name in self.slots:
                del self.slots[name]
                if name == k59n.PROBE_MODULE_NAME:
                    self.active_spec = None
                    self.call_count = 0
                self._rx.extend(b"unload ok\r\n> ")
            else:
                self._rx.extend(f"error: module '{name}' not loaded\r\n> ".encode("utf-8"))
            return

        if verb == k59n.PROBE_CMD_NAME:
            if self.exec_delay_s > 0.0:
                time.sleep(self.exec_delay_s)
            if self.active_spec is None:
                self._rx.extend(f"unknown command: {verb}\r\n> ".encode("utf-8"))
                return
            ch = int(parts[1])
            self.call_count += 1
            spec = self.active_spec

            if self.behavior_fault == "fake_prompt_truncate_stall" and spec.rev_id >= 2:
                # Sends ONLY a fake prompt and stalls without LIVE_EXEC_OK/cmd_ret
                self._rx.extend(b"[live_exec_probe] partial log\r\n> ")
                return

            if self.behavior_fault == "stale_old_logic_on_cycle2" and spec.rev_id == 2 and self.prev_spec is not None:
                # CRC32 and RUNNING updated, but board executes OLD formula!
                ans = k59n.compute_expected_answer(self.prev_spec, ch)
                rev_reported = spec.rev_id
                calls_reported = 1
            elif self.behavior_fault == "cached_answer_on_cycle2" and spec.rev_id == 2 and self.last_answer is not None:
                ans = self.last_answer
                rev_reported = spec.rev_id
                calls_reported = 1
            elif self.behavior_fault == "stale_calls_count_on_cycle2" and spec.rev_id == 2:
                ans = k59n.compute_expected_answer(spec, ch)
                rev_reported = spec.rev_id
                calls_reported = 2
            else:
                ans = k59n.compute_expected_answer(spec, ch)
                rev_reported = spec.rev_id
                calls_reported = self.call_count
                self.last_answer = ans

            prefix = "[live_exec_probe] trace\r\n> fake prompt inside log\r\n" if self.inject_fake_prompt_in_exec else ""
            reply = f"{prefix}LIVE_EXEC_OK: rev={rev_reported} ch={ch} ans={ans} calls={calls_reported}\r\ncmd_ret={ans}\r\n> "
            self._rx.extend(reply.encode("utf-8"))
            return

        self._rx.extend(f"unknown command: {verb}\r\n> ".encode("utf-8"))


def _make_harness_with_sim_uart(
    uart: InMemoryKernelUART,
    *,
    force_constant_crc: bool = False,
) -> tuple[MdlHarness, k59n.SerialTransportConsoleBridge, SerialDeviceTransport]:
    transport = SerialDeviceTransport(
        port="SIM_COM7",
        baud=921600,
        target="esp32s31",
        serial_factory=lambda *_args, **_kwargs: uart,
    )
    codec = DictCodec.load()
    harness = MdlHarness(transport=transport, dict_codec=codec)
    orig_check = harness.check

    first_img_cache: dict[str, bytes | None] = {"img": None}

    def _offline_check(source_or_dir: str | Path, target: str, **kwargs: Any) -> dict[str, Any]:
        p = Path(source_or_dir)
        src_txt = p.read_text(encoding="utf-8")
        if force_constant_crc and first_img_cache["img"] is not None:
            img = first_img_cache["img"]
        else:
            img = _pack_probe_mdl_image(src_txt)
            if first_img_cache["img"] is None:
                first_img_cache["img"] = img
        parsed = parse_mdl_image(img)
        crc_hex = f"0x{parsed['crc32']:08X}" if isinstance(parsed["crc32"], int) else str(parsed["crc32"]).upper()
        harness._last_checked_image = img
        harness._last_checked_meta = b""
        return {
            "ok": True,
            "action": "check",
            "timing_ms": {
                "prepare": 0.2,
                "dict_encode": 0.1,
                "mock_host": 1.2,
                "compile": 2.5,
                "link": 0.8,
                "pack": 0.3,
                "total": 5.1,
            },
            "data": {
                "name": k59n.PROBE_MODULE_NAME,
                "target": target,
                "arch_id": MDL_ARCH_RV32,
                "arch_name": "rv32",
                "build_mode": "offline_sim_compiler",
                "mdl_path": None,
                "manifest": {
                    "name": parsed["name"],
                    "arch": MDL_ARCH_RV32,
                    "abi_ver": 10,
                    "crc32": crc_hex,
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

    del orig_check
    harness.check = _offline_check  # type: ignore[assignment]
    bridge = k59n.SerialTransportConsoleBridge(transport)
    return harness, bridge, transport


class TestK59NWatchExecE2E(unittest.TestCase):
    def test_01_source_contract_mutations_and_host_c_oracle_agreement(self) -> None:
        self.assertTrue(k59n.PROBE_SOURCE_PATH.is_file())
        src = k59n.PROBE_SOURCE_PATH.read_text(encoding="utf-8")
        self.assertIn('MDL_MODULE_NAME("live_exec_probe")', src)
        self.assertIn('MDL_MODULE_COMMAND("exec_probe")', src)
        self.assertNotIn("MDL_MODULE_RESOURCES", src)
        self.assertIn(k59n.LOGIC_BEGIN_MARKER, src)
        self.assertIn(k59n.LOGIC_END_MARKER, src)

        # Verify missing marker rejected
        with self.assertRaises(ValueError):
            k59n.mutate_temp_source_with_logic("int x = 0;", k59n.make_round_logic_spec(1))

        # Verify 4 cycles generate 4 distinct algebraic formulas with distinct outputs on same challenge
        specs = [k59n.make_round_logic_spec(c) for c in range(1, 5)]
        self.assertEqual([s.mode for s in specs], [0, 1, 2, 3])
        rendered = [k59n.render_round_logic_c(s) for s in specs]
        self.assertEqual(len(set(rendered)), 4)
        same_ch_answers = [k59n.compute_expected_answer(s, 12345) for s in specs]
        self.assertEqual(len(set(same_ch_answers)), 4)

        # Real host C compilation & execution oracle verification (all 4 algebraic modes x 2 cycles each)
        cc = shutil.which("gcc") or shutil.which("clang")
        if cc:
            driver_c = (
                '#include <stdio.h>\n'
                '#include <stdlib.h>\n'
                '#include <stdint.h>\n'
                '#include "host_api.h"\n'
                'extern int module_init(const host_api_t *host);\n'
                'extern int module_cmd(const host_api_t *host, int argc, const char *const *argv);\n'
                'static void _log(const char *s) { printf("%s\\n", s); }\n'
                'static int _atoi(const char *s) { return atoi(s); }\n'
                'int main(int argc, char **argv) {\n'
                '    host_api_t h = {0}; h.log = _log; h.atoi = _atoi;\n'
                '    if (module_init(&h) != 0) return 99;\n'
                '    const char *av[2] = {"exec_probe", argv[1]};\n'
                '    int rc = module_cmd(&h, 2, av);\n'
                '    printf("cmd_ret=%d\\n", rc);\n'
                '    if (argc >= 3 && atoi(argv[2]) == 2) {\n'
                '        int rc2 = module_cmd(&h, 2, av);\n'
                '        printf("cmd_ret=%d\\n", rc2);\n'
                '    }\n'
                '    return 0;\n'
                '}\n'
            )
            with tempfile.TemporaryDirectory(prefix="k59n_c_oracle_") as td:
                tdp = Path(td)
                drv = tdp / "driver.c"
                drv.write_text(driver_c, encoding="utf-8")
                for cyc in range(1, 9):
                    spec = k59n.make_round_logic_spec(cyc)
                    mc = tdp / f"mod_{cyc}.c"
                    exe = tdp / f"mod_{cyc}.exe"
                    mc.write_text(k59n.mutate_temp_source_with_logic(src, spec), encoding="utf-8")
                    subprocess.run(
                        [
                            cc,
                            "-std=c11",
                            "-Wall",
                            "-Wextra",
                            "-Werror",
                            "-I",
                            str(REPO_ROOT / "mdl" / "host"),
                            "-I",
                            str(REPO_ROOT / "mdl" / "core"),
                            "-I",
                            str(REPO_ROOT / "mdl" / "spec"),
                            str(mc),
                            str(drv),
                            "-o",
                            str(exe),
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    for ch in (1, 7, 1337, 42001, 65535):
                        out = subprocess.check_output([str(exe), str(ch)], text=True)
                        exp = k59n.compute_expected_answer(spec, ch)
                        ok, reason, parsed = k59n.validate_live_exec_output(
                            out + "> ",
                            expected_rev=cyc,
                            expected_challenge=ch,
                            expected_ans=exp,
                            expected_calls=1,
                        )
                        self.assertTrue(ok, f"cyc={cyc} ch={ch} failed: {reason} raw={out!r}")
                        assert parsed is not None
                        self.assertEqual(parsed["ans"], exp)
                        self.assertEqual(parsed["cmd_ret"], exp)

    def test_02_validate_live_exec_output_strict_negatives(self) -> None:
        good = "LIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=1\r\ncmd_ret=778899\r\n> "
        ok, _, parsed = k59n.validate_live_exec_output(
            good,
            expected_rev=2,
            expected_challenge=4321,
            expected_ans=778899,
            expected_calls=1,
            forbidden_old_answers={112233},
        )
        self.assertTrue(ok)
        assert parsed is not None
        self.assertEqual(parsed["rev"], 2)

        bad_cases = [
            # stale rev
            ("LIVE_EXEC_OK: rev=1 ch=4321 ans=778899 calls=1\r\ncmd_ret=778899\r\n> ", "stale/wrong rev"),
            # wrong/cached challenge
            ("LIVE_EXEC_OK: rev=2 ch=9999 ans=778899 calls=1\r\ncmd_ret=778899\r\n> ", "cached/wrong challenge"),
            # forbidden old answer
            ("LIVE_EXEC_OK: rev=2 ch=4321 ans=112233 calls=1\r\ncmd_ret=112233\r\n> ", "stale/cached old answer"),
            # wrong answer
            ("LIVE_EXEC_OK: rev=2 ch=4321 ans=555555 calls=1\r\ncmd_ret=555555\r\n> ", "answer mismatch"),
            # cmd_ret mismatch
            ("LIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=1\r\ncmd_ret=1\r\n> ", "cmd_ret mismatch"),
            # calls != 1 (not freshly hot-replaced)
            ("LIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=2\r\ncmd_ret=778899\r\n> ", "not freshly hot-replaced"),
            # LIVE_EXEC_ERR
            ("LIVE_EXEC_ERR: challenge out of range\r\ncmd_ret=-2\r\n> ", "LIVE_EXEC_ERR"),
            # unknown command
            ("unknown command: exec_probe\r\n> ", "unknown command"),
            # truncated / empty
            ("LIVE_EXEC_OK: rev=2 ch=4321\r\n> ", "malformed or truncated"),
            ("", "empty"),
            # wrong order
            ("cmd_ret=778899\r\nLIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=1\r\n> ", "must precede"),
            # duplicate output lines
            (
                "LIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=1\r\n"
                "LIVE_EXEC_OK: rev=2 ch=4321 ans=778899 calls=1\r\ncmd_ret=778899\r\n> ",
                "expected exactly 1 LIVE_EXEC_OK",
            ),
        ]
        for raw, needle in bad_cases:
            ok_b, reason_b, _ = k59n.validate_live_exec_output(
                raw,
                expected_rev=2,
                expected_challenge=4321,
                expected_ans=778899,
                expected_calls=1,
                forbidden_old_answers={112233},
            )
            self.assertFalse(ok_b, f"Expected failure for {raw!r}")
            self.assertIn(needle.lower(), reason_b.lower(), f"Expected {needle!r} in {reason_b!r}")

    def test_03_end_to_end_positive_with_fake_prompt_disambiguation_and_cleanup(self) -> None:
        src_sha_before = hashlib.sha256(k59n.PROBE_SOURCE_PATH.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="k59n_pos_") as td:
            ev_dir = Path(td) / "evidence"
            out_dir = Path(td) / "out"
            _write_passing_l1(ev_dir, mode="MOCK")

            uart = InMemoryKernelUART(inject_fake_prompt_in_exec=True)
            harness, bridge, transport = _make_harness_with_sim_uart(uart)
            try:
                rep = k59n.run_watch_exec_e2e(
                    harness,
                    bridge,
                    ev_dir,
                    out_dir,
                    cycles=4,
                    poll_ms=5.0,
                    budget_ms=2000.0,
                    run_id=FIXED_RUN_ID,
                    device_mac=FIXED_MAC,
                    expected_elf_sha256=FIXED_ELF_SHA,
                    port="SIM_COM7",
                    mode="MOCK",
                    challenge_salt=1234,
                )
            finally:
                transport.close()

            self.assertTrue(rep["passed"], f"Unexpected error: {rep['error']} checks={rep['checks']}")
            self.assertEqual(rep["cycles_behavior_passed"], 4)
            self.assertEqual(rep["cycles_failed"], 0)
            self.assertEqual(rep["cycles_under_2s"], 4)
            self.assertTrue(rep["all_cycles_under_2s"])
            self.assertTrue(rep["crc_is_not_execution_proof"])
            # Simulated transport NEVER claims HIL!
            self.assertFalse(rep["hil_verified"])
            self.assertFalse(rep["hil_watch_exec_under_2s_accepted"])
            self.assertEqual(rep["acceptance_verdict"], "MOCK_WATCH_EXEC_E2E_NOT_HIL")

            # Separate metrics reported
            lat = rep["latency_metrics_ms"]
            self.assertEqual(lat["save_to_crc_verify_ms_legacy_metric"]["count"], 4)
            self.assertEqual(lat["save_to_verified_answer_ms"]["count"], 4)
            self.assertEqual(lat["exec_cmd_ms"]["count"], 4)
            self.assertGreaterEqual(
                lat["save_to_verified_answer_ms"]["max"],
                lat["save_to_crc_verify_ms_legacy_metric"]["min"],
            )

            # Verify rounds.jsonl has 4 distinct CRCs, 4 distinct challenges, 4 distinct answers
            rpath = Path(rep["rounds_jsonl"])
            self.assertTrue(rpath.is_file())
            rows = [json.loads(ln) for ln in rpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 4)
            self.assertEqual(len({r["crc32_after"] for r in rows}), 4)
            self.assertEqual(len({r["challenge"] for r in rows}), 4)
            self.assertEqual(len({r["expected_answer"] for r in rows}), 4)
            self.assertTrue(all(r["persist"] is False and r["behavior_verified"] for r in rows))

            # Strictly RAM-only MDLC loads and strictly named unload ONLY for live_exec_probe
            self.assertTrue(all(c == mdl_proto.CMD_LOAD for c in uart.mdlc_cmds))
            self.assertNotIn(mdl_proto.CMD_LOAD_PERSIST, uart.mdlc_cmds)
            unload_cmds = [c for c in uart.console_history if c.startswith("unload")]
            self.assertEqual(unload_cmds, ["unload live_exec_probe"])
            self.assertEqual(uart.slots, {})

        src_sha_after = hashlib.sha256(k59n.PROBE_SOURCE_PATH.read_bytes()).hexdigest()
        self.assertEqual(src_sha_before, src_sha_after)

    def test_04_anti_false_pass_crc_passes_but_behavior_fails(self) -> None:
        faults = [
            ("stale_old_logic_on_cycle2", "answer mismatch"),
            ("cached_answer_on_cycle2", "stale/cached old answer"),
            ("stale_calls_count_on_cycle2", "not freshly hot-replaced"),
            ("fake_prompt_truncate_stall", "expected exactly 1 LIVE_EXEC_OK"),
        ]
        for fault_kind, expected_err in faults:
            with self.subTest(fault=fault_kind), tempfile.TemporaryDirectory(prefix=f"k59n_{fault_kind}_") as td:
                ev_dir = Path(td) / "evidence"
                out_dir = Path(td) / "out"
                _write_passing_l1(ev_dir, mode="MOCK")

                uart = InMemoryKernelUART(behavior_fault=fault_kind)
                harness, bridge, transport = _make_harness_with_sim_uart(uart)
                try:
                    rep = k59n.run_watch_exec_e2e(
                        harness,
                        bridge,
                        ev_dir,
                        out_dir,
                        cycles=3,
                        poll_ms=5.0,
                        exec_timeout_s=0.15,
                        run_id=FIXED_RUN_ID,
                        device_mac=FIXED_MAC,
                        expected_elf_sha256=FIXED_ELF_SHA,
                        port="SIM_COM7",
                        mode="MOCK",
                        challenge_salt=5678,
                    )
                finally:
                    transport.close()

                self.assertFalse(rep["passed"], f"Fault {fault_kind} MUST NOT pass!")
                self.assertEqual(rep["acceptance_verdict"], "FAILED")
                self.assertGreater(rep["cycles_failed"], 0)
                self.assertIn(expected_err.lower(), rep["error"].lower())
                # Cleanup MUST have unloaded ONLY live_exec_probe and kept slots empty & store intact
                self.assertEqual(uart.slots, {})
                unload_cmds = [c for c in uart.console_history if c.startswith("unload")]
                self.assertEqual(unload_cmds, ["unload live_exec_probe"])
                self.assertIsNotNone(rep["cleanup_on_failure"])
                self.assertTrue(rep["cleanup_on_failure"]["unloaded_ok"])
                self.assertTrue(rep["cleanup_on_failure"]["mdl_store_unchanged"])

    def test_05_same_crc_across_cycles_and_over_2s_budget_rejected(self) -> None:
        # 5a: Identical CRC32 across cycles MUST fail
        with tempfile.TemporaryDirectory(prefix="k59n_samecrc_") as td:
            ev_dir = Path(td) / "evidence"
            out_dir = Path(td) / "out"
            _write_passing_l1(ev_dir, mode="MOCK")
            uart = InMemoryKernelUART()
            harness, bridge, transport = _make_harness_with_sim_uart(uart, force_constant_crc=True)
            try:
                rep = k59n.run_watch_exec_e2e(
                    harness,
                    bridge,
                    ev_dir,
                    out_dir,
                    cycles=2,
                    poll_ms=5.0,
                    run_id=FIXED_RUN_ID,
                    device_mac=FIXED_MAC,
                    expected_elf_sha256=FIXED_ELF_SHA,
                    port="SIM_COM7",
                    mode="MOCK",
                )
            finally:
                transport.close()
            self.assertFalse(rep["passed"])
            self.assertIn("crc32 did not change", rep["error"].lower())
            self.assertEqual(uart.slots, {})

        # 5b: Over-budget round marks all_cycles_under_2s=False even when behavior passes
        with tempfile.TemporaryDirectory(prefix="k59n_budget_") as td:
            ev_dir = Path(td) / "evidence"
            out_dir = Path(td) / "out"
            _write_passing_l1(ev_dir, mode="MOCK")
            uart = InMemoryKernelUART(exec_delay_s=0.04)
            harness, bridge, transport = _make_harness_with_sim_uart(uart)
            try:
                rep = k59n.run_watch_exec_e2e(
                    harness,
                    bridge,
                    ev_dir,
                    out_dir,
                    cycles=2,
                    poll_ms=5.0,
                    budget_ms=10.0,
                    run_id=FIXED_RUN_ID,
                    device_mac=FIXED_MAC,
                    expected_elf_sha256=FIXED_ELF_SHA,
                    port="SIM_COM7",
                    mode="MOCK",
                )
            finally:
                transport.close()
            self.assertTrue(rep["passed"])
            self.assertEqual(rep["cycles_behavior_passed"], 2)
            self.assertEqual(rep["cycles_under_2s"], 0)
            self.assertFalse(rep["all_cycles_under_2s"])
            self.assertFalse(rep["hil_watch_exec_under_2s_accepted"])

    def test_06_pre_serial_and_pre_run_fail_closed_gates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59n_gates_") as td:
            tdp = Path(td)
            out_dir = tdp / "out"

            # 6a: CLI rejects missing L1, MOCK L1 in HIL, identity mismatch, out-of-range cycles BEFORE opening serial
            with mock.patch.object(k59n, "SerialDeviceTransport", side_effect=AssertionError("MUST NOT OPEN SERIAL")):
                # Missing L1
                rc = k59n.main(["--evidence-dir", str(tdp / "missing"), "--out-dir", str(out_dir)])
                self.assertEqual(rc, 1)
                # Out-of-range cycles
                rc = k59n.main(["--cycles", "0", "--evidence-dir", str(tdp / "missing"), "--out-dir", str(out_dir)])
                self.assertEqual(rc, 2)
                rc = k59n.main(["--cycles", "51", "--evidence-dir", str(tdp / "missing"), "--out-dir", str(out_dir)])
                self.assertEqual(rc, 2)
                # MOCK L1 rejected for HIL CLI
                mock_ev = tdp / "mock_ev"
                _write_passing_l1(mock_ev, mode="MOCK")
                rc = k59n.main(["--evidence-dir", str(mock_ev), "--out-dir", str(out_dir)])
                self.assertEqual(rc, 1)
                # ELF mismatch rejected
                hil_ev = tdp / "hil_ev"
                _write_passing_l1(hil_ev, mode="HIL")
                rc = k59n.main([
                    "--evidence-dir", str(hil_ev),
                    "--out-dir", str(out_dir),
                    "--expected-elf-sha256", "0" * 16,
                ])
                self.assertEqual(rc, 1)

            # 6b: Pre-run live device gates reject unsafe states with ZERO pushes
            unsafe_uarts = [
                ("not_safe_boot", InMemoryKernelUART(safe_boot=False, persist_write=True)),
                ("non_empty_slots", InMemoryKernelUART(initial_slots=[{"i": 0, "name": "stale_mod", "state": "running", "crc32": "0xAAAAAAAA"}])),
                ("residual_irqs", InMemoryKernelUART(active_irq_routes=1)),
                ("store_drift", InMemoryKernelUART(persisted_modules=[{"name": "tampered", "stored_bytes": 100, "crc32": "0xDEADBEEF"}])),
            ]
            for label, uart in unsafe_uarts:
                with self.subTest(gate=label):
                    harness, bridge, transport = _make_harness_with_sim_uart(uart)
                    try:
                        rep = k59n.run_watch_exec_e2e(
                            harness,
                            bridge,
                            mock_ev,
                            out_dir,
                            cycles=1,
                            poll_ms=5.0,
                            run_id=FIXED_RUN_ID,
                            device_mac=FIXED_MAC,
                            expected_elf_sha256=FIXED_ELF_SHA,
                            port="SIM_COM7",
                            mode="MOCK",
                        )
                    finally:
                        transport.close()
                    self.assertFalse(rep["passed"], f"Unsafe gate {label} MUST fail!")
                    self.assertEqual(rep["acceptance_verdict"], "FAILED")
                    self.assertTrue(any(not c["passed"] for c in rep["checks"]))
                    self.assertEqual(uart.mdlc_cmds, [], f"Unsafe gate {label} MUST execute ZERO pushes!")

    def test_07_static_safety_and_legacy_watch_e2e_preserved(self) -> None:
        script_src = Path(k59n.__file__).read_text(encoding="utf-8")
        self.assertNotIn("persist=True", script_src)
        self.assertNotIn("forget_persist=True", script_src)
        self.assertNotIn("--forget", script_src)
        self.assertNotIn(".agents/", script_src)
        # Legacy watch-e2e intact
        self.assertEqual(save_to_effective.BUDGET_E2E_MS, 2000.0)
        self.assertEqual(len(save_to_effective.REQUIRED_E2E_NODES), 7)
        self.assertTrue(callable(save_to_effective.wait_for_file_save))


if __name__ == "__main__":
    unittest.main()
