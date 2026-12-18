"""K5.6-E Offline Unit Tests for Staged HIL Acceptance Scripts (L0/L1/L2/L3).

Uses a deterministic in-memory MockKernelSession (ZERO COM7 / serial access)
to verify:
  1. Strict precondition gating (cannot skip prior stages).
  2. Fail-fast stop on prior-stage failure (never auto-advances).
  3. Explicit L3 authorization barrier (--authorize-l3-fault-injection).
  4. Full L0 -> L1 -> L2 -> L3 happy-path execution & raw JSON evidence emission.
  5. L3 board-reset detection (uptime wrap/drop fails closed, never false-PASS).
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
sys.path.insert(0, str(HIL_DIR))

from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from run_hil_l2 import run_l2  # noqa: E402
from run_hil_l3 import run_l3  # noqa: E402
from run_hil_suite import run_staged_suite  # noqa: E402


def make_stub_mdl(name: str) -> bytes:
    payload = b"\x13\x00\x00\x00" * 4
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, 0x304C444D, 10, 2, crc)
    nb = name.encode("ascii")[:15]
    hdr[72 : 72 + len(nb)] = nb
    return bytes(hdr) + payload


class MockKernelSession:
    """In-memory behavioral twin of esp32s31_kernel SAFE_BOOT for script verification."""

    def __init__(self, *, safe_boot: bool = True, l3_triggers_reset: bool = False) -> None:
        self.safe_boot = safe_boot
        self.l3_triggers_reset = l3_triggers_reset
        self.uptime_ms = 5000
        self.hb_ticks = 1000
        self.slots: dict[str, dict[str, Any]] = {}
        self.services: dict[str, dict[str, Any]] = {}
        self.svc_gen = 0
        self.timer_hw_isr = 0
        self.rmt_hw_isr = 0
        self.rpc_total = 0
        self.fault: dict[str, Any] | None = None
        self.persisted_modules = [
            {"name": "app_handwrite", "stored_bytes": 12400, "crc32": "0x11111111"},
            {"name": "app_rgb_lab", "stored_bytes": 8200, "crc32": "0x22222222"},
            {"name": "smart_pad", "stored_bytes": 14100, "crc32": "0x33333333"},
        ]

    def close(self) -> None:
        pass

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        self.uptime_ms += 100
        self.hb_ticks += 1000
        return {
            "abi": 10,
            "arch": 2,
            "board": 1,
            "build": "esp32s31-kernel-v1",
            "kernel_profile": "k5-safe-boot" if self.safe_boot else "k5-microkernel",
            "safe_boot": self.safe_boot,
            "auto_restore": not self.safe_boot,
            "persist_write": not self.safe_boot,
            "isolation_model": "trusted-native-plugin: per-task+hw-stack-guard+4way-trap-classify+watchdog (NO PMP write-isolation)",
            "app_elf_sha256": "deadbeef12345678",
            "uptime_ms": self.uptime_ms,
            "heartbeat_1khz": {"ticks": self.hb_ticks, "min_us": 998, "max_us": 1004, "over_1100us": 0},
            "boot_memory": {"iram_exec_free": 180000, "iram_exec_largest": 140000, "dram_free": 200000, "psram_free": 16000000},
            "memory_regions": {
                "iram": {"total_bytes": 300000, "used_bytes": 120000, "free_bytes": 180000, "largest_block_bytes": 140000},
                "dram": {"total_bytes": 350000, "used_bytes": 150000, "free_bytes": 200000, "largest_block_bytes": 150000},
            },
            "slots": list(self.slots.values()),
            "persisted_modules": list(self.persisted_modules),
            "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
            "services": list(self.services.values()),
            "rpc_pool": {"cap": 16, "in_use": 0, "hwm": 1, "total": self.rpc_total, "late": 0, "exhausted": 0},
            "fault": self.fault,
        }

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        if c == "mem":
            return "iram_exec: free=180000B largest=140000B\r\n> "
        if c == "slots":
            return f"{len(self.slots)} active modules\r\n> "
        if c == "services":
            return f"{len(self.services)} active services\r\n> "
        if c == "hb":
            return f"hb_1khz: ticks={self.hb_ticks}\r\n> "
        if c == "irqs":
            lines = []
            if "gt1151_touch" in self.slots:
                self.timer_hw_isr += 10
                lines.append(f"irq[0] TIMER  param=20000 slot=1 gen=2 fired={self.timer_hw_isr} (hw_isr={self.timer_hw_isr} task=0 sim=0)")
            if "ws2812_drv" in self.slots:
                lines.append(f"irq[1] RMT_TX param=0 slot=0 gen=1 fired={self.rmt_hw_isr} (hw_isr={self.rmt_hw_isr} task=0 sim=0)")
            lines.append(f"{len(lines)} active IRQ routes")
            return "\r\n".join(lines) + "\r\n> "
        if c == "fault clear":
            self.fault = None
            return "fault cleared\r\n> "
        if c == "k01":
            return "k01_bench sum=499500\r\ncmd_ret=0\r\n> "
        if c == "touch_led":
            self.rpc_total += 2
            self.rmt_hw_isr += 1
            return "touch_led ok\r\ncmd_ret=0\r\n> "
        if c == "k1_hang":
            self.fault = {
                "slot": 0,
                "module": "k1_hang_cmd",
                "mcause": 0xFFFF0001,
                "mepc": "0x00000000",
                "mtval": "0x00000000",
                "text_offset": 0xFFFFFFFF,
                "uptime_ms": self.uptime_ms,
                "reason": "watchdog_timeout",
            }
            return "cmd_ret=-129\r\n> "
        if c in ("k1_null", "k1_ill"):
            if self.l3_triggers_reset:
                self.uptime_ms = 200  # Simulate unwanted board reset!
                self.fault = None
                return "Guru Meditation Error: Core 0 panic'ed\r\n"
            mod_name = "k1_fault_null" if c == "k1_null" else "k1_fault_ill"
            self.fault = {
                "slot": 0,
                "module": mod_name,
                "mcause": 7 if c == "k1_null" else 2,
                "mepc": "0x40810040",
                "mtval": "0x00000000",
                "text_offset": 0x40,
                "uptime_ms": self.uptime_ms,
                "reason": "store_access_fault" if c == "k1_null" else "illegal_instruction",
            }
            return "cmd_ret=-128\r\n> "
        return "unknown command\r\n> "

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        if persist and self.safe_boot:
            return False, "persist write disabled in safe-boot mode (mdl_store is read-only)"
        name = image[72:88].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        if name == "ws2812_fail_v3":
            return False, "module_init() returned -42; rolled back to `ws2812_drv`"
        if name == "k1_hang_init":
            return False, "module_init() timed out after 2000ms; rolled back"
        if name.startswith("ws2812_rgb_ord"):
            # Same-slot replacement for ws2812_drv -> bumps led.rgb to v1.1 + new gen
            self.slots["ws2812_drv"] = {"name": "ws2812_drv", "state": "RUNNING"}
            self.svc_gen += 1
            self.services["led.rgb"] = {"name": "led.rgb", "ver": "1.1", "gen": self.svc_gen, "slot": 0}
            return True, ""

        self.slots[name] = {"name": name, "state": "RUNNING"}
        if name == "ws2812_drv":
            self.svc_gen += 1
            self.services["led.rgb"] = {"name": "led.rgb", "ver": "1.0", "gen": self.svc_gen, "slot": 0}
        elif name == "gt1151_touch":
            self.svc_gen += 1
            self.services["input.touch"] = {"name": "input.touch", "ver": "1.0", "gen": self.svc_gen, "slot": 1}
        return True, ""

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        if name in self.slots:
            del self.slots[name]
            if name == "ws2812_drv":
                self.services.pop("led.rgb", None)
            elif name == "gt1151_touch":
                self.services.pop("input.touch", None)
            return True, ""
        return False, f"no loaded module named `{name}`"


def populate_stub_modules(mod_dir: Path) -> None:
    specs = [
        ("k01_bench", "k01_bench"),
        ("ws2812_drv", "ws2812_drv"),
        ("ws2812_rgb_order_drv", "ws2812_rgb_ord"),
        ("ws2812_fail_v3", "ws2812_fail_v3"),
        ("gt1151_touch", "gt1151_touch"),
        ("app_touch_led_demo", "app_touch_led"),
        ("k1_hang_init", "k1_hang_init"),
        ("k1_hang_cmd", "k1_hang_cmd"),
        ("k1_fault_null", "k1_fault_null"),
        ("k1_fault_illegal", "k1_fault_ill"),
    ]
    for stem, mod_name in specs:
        (mod_dir / f"{stem}.mdl").write_bytes(make_stub_mdl(mod_name))


class K56EHilScriptsTests(unittest.TestCase):
    def test_01_preconditions_block_out_of_order_stages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_dir = Path(td) / "ev"
            mod_dir = Path(td) / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            sess = MockKernelSession()

            r1 = run_l1(sess, ev_dir, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r1.passed)
            self.assertIn("PRECONDITION FAILED", r1.error)

            r2 = run_l2(sess, ev_dir, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r2.passed)
            self.assertIn("PRECONDITION FAILED", r2.error)

            r3 = run_l3(sess, ev_dir, authorized=True, modules_dir=mod_dir, mode="MOCK")
            self.assertFalse(r3.passed)
            self.assertIn("PRECONDITION FAILED", r3.error)

    def test_02_suite_stops_immediately_when_l0_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_dir = Path(td) / "ev"
            mod_dir = Path(td) / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            # Safe boot OFF -> L0 MUST fail and NEVER advance to L1/L2!
            sess = MockKernelSession(safe_boot=False)
            res = run_staged_suite(
                sess,
                ev_dir,
                max_stage="L2",
                modules_dir=mod_dir,
                mode="MOCK",
                hb_interval_s=0.0,
                irq_wait_s=0.0,
                rpc_rounds=5,
            )
            self.assertEqual(res, {"L0": False})
            self.assertFalse((ev_dir / "hil_l1_report.json").exists())

    def test_03_l3_requires_explicit_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_dir = Path(td) / "ev"
            mod_dir = Path(td) / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            sess = MockKernelSession()

            res = run_staged_suite(
                sess,
                ev_dir,
                max_stage="L3",
                authorize_l3=False,
                modules_dir=mod_dir,
                mode="MOCK",
                hb_interval_s=0.0,
                irq_wait_s=0.0,
                rpc_rounds=5,
            )
            self.assertEqual(res, {"L0": True, "L1": True, "L2": True, "L3": False})
            l3_json = json.loads((ev_dir / "hil_l3_report.json").read_text(encoding="utf-8"))
            self.assertIn("L3 AUTHORIZATION REQUIRED", l3_json["error"])

    def test_04_full_l0_to_l3_authorized_mock_pass_and_reset_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_dir = Path(td) / "ev"
            mod_dir = Path(td) / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            sess = MockKernelSession()

            res = run_staged_suite(
                sess,
                ev_dir,
                max_stage="L3",
                authorize_l3=True,
                modules_dir=mod_dir,
                mode="MOCK",
                hb_interval_s=0.0,
                irq_wait_s=0.0,
                rpc_rounds=10,
            )
            self.assertEqual(res, {"L0": True, "L1": True, "L2": True, "L3": True})

            # Verify L3 detects unwanted board reset and fails closed
            ev_dir2 = Path(td) / "ev_reset"
            sess_rst = MockKernelSession(l3_triggers_reset=True)
            res2 = run_staged_suite(
                sess_rst,
                ev_dir2,
                max_stage="L3",
                authorize_l3=True,
                modules_dir=mod_dir,
                mode="MOCK",
                hb_interval_s=0.0,
                irq_wait_s=0.0,
                rpc_rounds=5,
            )
            self.assertEqual(res2, {"L0": True, "L1": True, "L2": True, "L3": False})
            l3_rst = json.loads((ev_dir2 / "hil_l3_report.json").read_text(encoding="utf-8"))
            self.assertTrue(l3_rst["raw_logs"][0]["content"]["board_reset_detected"])


if __name__ == "__main__":
    unittest.main()
