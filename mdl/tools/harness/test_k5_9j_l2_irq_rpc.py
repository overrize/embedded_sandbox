#!/usr/bin/env python3
"""K5.9-J Offline Positive & Negative Regression Tests for Reversible L2 IRQ/RPC Entrypoint.

Strictly offline (zero serial/COM7 access, zero firmware changes):
  T01: Pre-serial CLI fail-closed gates (invalid bounds, missing/MOCK/mismatched L1,
       corrupt RV32 .mdl header -> zero serial open).
  T02: Pre-load live device gates (non-SAFE_BOOT, non-empty slots, residual IRQs,
       mdl_store CRC mismatch vs L1 -> 0 modules loaded).
  T03: Positive offline MOCK run matching real ESP32-S31 L1 modules (TIMER hw_isr +
       bottom-half VERIFIED, RPC delta >= 2*rounds VERIFIED, RMT_TX explicitly marked
       UNVERIFIED_NO_RMT_TX_ROUTE_ATTACHED, GDMA explicitly marked UNVERIFIED_NON_DMA_PATH
       with not_falsely_incremented=True, reverse-order named cleanup, MOCK never HIL).
  T04: RMT_TX route attached cases (pure HW ISR + BH verified, HW ISR only -> BH unverified,
       stagnant/task/sim RMT_TX -> FAIL + cleanup).
  T05: Anti-false-pass IRQ & RPC negatives (stagnant TIMER hw_isr, task/sim TIMER,
       zero bottom-half delivery, missing slot events -> UNVERIFIED, truncated irqs line,
       false GDMA increment, insufficient RPC delta, RPC exhaustion, post-unload IRQ leak).
  T06: Fail-first + reverse-order named cleanup (touch_led fails on call #3 -> stops
       immediately at #3, unloads ONLY app_touch_led->gt1151_touch->ws2812_drv; load
       failure on module #2 cleans up ONLY ws2812_drv; never empty-name unload-all).
  T07: Static safety boundary check (no hang/fault/persist loads in run_hil_l2_irq_rpc.py;
       original run_hil_l2.py intact).
"""

from __future__ import annotations

import ast
import copy
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
HIL_DIR = REPO_ROOT / "mdl" / "tests" / "hil" / "esp32s31_kernel" / "hil_verify"
if str(HIL_DIR) not in sys.path:
    sys.path.insert(0, str(HIL_DIR))

import build_l1_rv32_modules as l1_builder  # noqa: E402
import run_hil_l2_irq_rpc as l2_rev  # noqa: E402

VALID_ELF_SHA = "de28a8063aaf766a"
VALID_MAC = "aa:bb:cc:dd:ee:01"
VALID_RUN_ID = "hil-20261218T172122Z-8c5c0f5f"

PERSISTED_SNAPSHOT = {
    "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
    "persisted_modules": [
        {"name": "app_handwrite", "stored_bytes": 4096, "crc32": "0x11111111"},
        {"name": "app_rgb_lab", "stored_bytes": 4096, "crc32": "0x22222222"},
        {"name": "smart_pad", "stored_bytes": 4096, "crc32": "0x33333333"},
    ],
}


def make_valid_mdl_bytes(mod_name: str, cmd_name: str, payload: bytes = b"\x13\x00\x00\x00" * 16) -> bytes:
    """Build a synthetic 96B MDL0 header + payload passing verify_mdl_against_spec."""
    hdr = bytearray(96)
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    struct.pack_into("<IHHI", hdr, 0, 0x304C444D, 10, 2, crc)
    cmd_b = cmd_name.encode("ascii")[:15]
    mod_b = mod_name.encode("ascii")[:15]
    hdr[56 : 56 + len(cmd_b)] = cmd_b
    hdr[72 : 72 + len(mod_b)] = mod_b
    return bytes(hdr) + payload


def populate_valid_three_mdls(mod_dir: Path) -> None:
    mod_dir.mkdir(parents=True, exist_ok=True)
    for spec in l2_rev.L2_REVERSIBLE_SPECS:
        data = make_valid_mdl_bytes(spec.expected_module_name, spec.expected_cmd_name)
        (mod_dir / f"{spec.file_stem}.mdl").write_bytes(data)


def write_l1_report(
    evidence_dir: Path,
    *,
    mode: str = "HIL",
    passed: bool = True,
    run_id: str = VALID_RUN_ID,
    device_mac: str = VALID_MAC,
    elf_sha: str = VALID_ELF_SHA,
    persisted: dict[str, Any] | None = None,
) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    snap = persisted if persisted is not None else PERSISTED_SNAPSHOT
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
            {"name": "mdl_store_unchanged_after_l1", "passed": passed, "detail": {"before": snap, "after": snap}},
        ],
        "raw_logs": [
            {"label": "json_end", "content": dict(snap)},
        ],
    }
    p = evidence_dir / "hil_l1_report.json"
    p.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return p


class FakeReversibleL2Session:
    """Deterministic behavioral twin of ESP32-S31 SAFE_BOOT kernel for reversible L2 IRQ/RPC."""

    def __init__(
        self,
        *,
        safe_boot: bool = True,
        auto_restore: bool = False,
        persist_write: bool = False,
        initial_slots: list[dict[str, Any]] | None = None,
        initial_irq_lines: list[str] | None = None,
        persisted_override: dict[str, Any] | None = None,
        timer_hw_inc_per_call: int = 2,
        timer_task_val: int = 0,
        timer_sim_val: int = 0,
        timer_deliv_inc_per_call: int = 2,
        slot_bh_inc_per_call: int = 2,
        omit_slot_events: bool = False,
        truncate_irqs_line: bool = False,
        attach_rmt_tx: bool = False,
        rmt_tx_hw_inc_per_call: int = 1,
        rmt_tx_task_val: int = 0,
        rmt_tx_sim_val: int = 0,
        rmt_tx_deliv_inc_per_call: int = 1,
        rmt_tx_slot_bh_inc_per_call: int = 1,
        false_gdma_hw_isr: int = 0,
        rpc_inc_per_call: int = 2,
        rpc_exhausted_on_call: int = 0,
        fail_touch_led_on_call: int = 0,
        fail_load_module_name: str = "",
        leak_irq_after_unload: bool = False,
    ) -> None:
        self.safe_boot = safe_boot
        self.auto_restore = auto_restore
        self.persist_write = persist_write
        self.persisted = persisted_override if persisted_override is not None else PERSISTED_SNAPSHOT

        self.timer_hw_inc_per_call = timer_hw_inc_per_call
        self.timer_task_val = timer_task_val
        self.timer_sim_val = timer_sim_val
        self.timer_deliv_inc_per_call = timer_deliv_inc_per_call
        self.slot_bh_inc_per_call = slot_bh_inc_per_call
        self.omit_slot_events = omit_slot_events
        self.truncate_irqs_line = truncate_irqs_line

        self.attach_rmt_tx = attach_rmt_tx
        self.rmt_tx_hw_inc_per_call = rmt_tx_hw_inc_per_call
        self.rmt_tx_task_val = rmt_tx_task_val
        self.rmt_tx_sim_val = rmt_tx_sim_val
        self.rmt_tx_deliv_inc_per_call = rmt_tx_deliv_inc_per_call
        self.rmt_tx_slot_bh_inc_per_call = rmt_tx_slot_bh_inc_per_call
        self.false_gdma_hw_isr = false_gdma_hw_isr

        self.rpc_inc_per_call = rpc_inc_per_call
        self.rpc_exhausted_on_call = rpc_exhausted_on_call
        self.fail_touch_led_on_call = fail_touch_led_on_call
        self.fail_load_module_name = fail_load_module_name
        self.leak_irq_after_unload = leak_irq_after_unload

        self.slots: list[dict[str, Any]] = list(initial_slots or [])
        self.initial_irq_lines = list(initial_irq_lines or [])
        self.services: list[dict[str, Any]] = []
        self.uptime_ms = 50000
        self.hb_ticks = 50000
        self.rpc_total = 10
        self.rpc_late = 0
        self.rpc_exhausted = 0

        self.timer_active = False
        self.timer_hw_isr = 1
        self.timer_deliv = 1
        self.gt_slot_bh = 1

        self.rmt_active = False
        self.rmt_hw_isr = 0
        self.rmt_deliv = 0
        self.ws_slot_bh = 0

        self.touch_led_calls = 0
        self.load_log: list[tuple[str, bool]] = []
        self.unload_log: list[str] = []

    def close(self) -> None:
        pass

    def _next_slot_idx(self) -> int:
        used = {s["i"] for s in self.slots}
        for i in range(8):
            if i not in used:
                return i
        return 7

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        mod_name = image[72:88].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        cmd_name = image[56:72].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        self.load_log.append((mod_name, persist))
        if persist:
            return False, "SAFE_BOOT persist_write=0"
        if self.fail_load_module_name and mod_name == self.fail_load_module_name:
            return False, f"simulated init failure for {mod_name}"

        idx = self._next_slot_idx()
        slot_obj: dict[str, Any] = {
            "i": idx,
            "state": "RUNNING",
            "name": mod_name,
            "cmd": cmd_name,
            "text": 0x40800000 + idx * 0x1000,
            "alloc_bytes": 4096,
            "crc32": f"0x{zlib.crc32(image[96:]) & 0xFFFFFFFF:08X}",
            "persisted": False,
            "load_us": 4200,
            "claims": 1 if mod_name in ("ws2812_drv", "gt1151_touch") else 0,
            "task_active": True,
            "retire_pending": False,
        }
        if not self.omit_slot_events:
            slot_obj["events"] = {"delivered": 0, "lost": 0}
        self.slots.append(slot_obj)

        if mod_name == "ws2812_drv":
            self.services.append({"name": "led.rgb", "ver": "1.0", "slot": idx, "gen": 1})
            if self.attach_rmt_tx:
                self.rmt_active = True
                self.rmt_hw_isr = 1
                self.rmt_deliv = 1 if self.rmt_tx_deliv_inc_per_call > 0 else 0
                self.ws_slot_bh = 1 if self.rmt_tx_slot_bh_inc_per_call > 0 else 0
                if "events" in slot_obj:
                    slot_obj["events"]["delivered"] = self.ws_slot_bh
        elif mod_name == "gt1151_touch":
            self.services.append({"name": "input.touch", "ver": "1.0", "slot": idx, "gen": 2})
            self.timer_active = True
            self.timer_hw_isr = 2
            self.timer_deliv = 2
            self.gt_slot_bh = 2
            if "events" in slot_obj:
                slot_obj["events"]["delivered"] = self.gt_slot_bh

        self.uptime_ms += 25
        self.hb_ticks += 25
        return True, f"loaded {mod_name}"

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        self.unload_log.append(name)
        before = len(self.slots)
        self.slots = [s for s in self.slots if s["name"] != name]
        if name == "ws2812_drv":
            self.services = [s for s in self.services if s["name"] != "led.rgb"]
            self.rmt_active = False
        elif name == "gt1151_touch":
            self.services = [s for s in self.services if s["name"] != "input.touch"]
            if not self.leak_irq_after_unload:
                self.timer_active = False
        self.uptime_ms += 10
        self.hb_ticks += 10
        if len(self.slots) == before:
            return False, f"not found: {name}"
        return True, f"unloaded {name}"

    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return {"slots": len(self.slots)}

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        self.uptime_ms += 15
        self.hb_ticks += 15
        if c == "touch_led":
            self.touch_led_calls += 1
            if self.fail_touch_led_on_call and self.touch_led_calls == self.fail_touch_led_on_call:
                return "[app_touch_led] led.rgb call failed\r\ncmd_ret=-1\r\n> "
            self.rpc_total += self.rpc_inc_per_call
            if self.rpc_exhausted_on_call and self.touch_led_calls == self.rpc_exhausted_on_call:
                self.rpc_exhausted += 1
            if self.timer_active:
                self.timer_hw_isr += self.timer_hw_inc_per_call
                self.timer_deliv += self.timer_deliv_inc_per_call
                self.gt_slot_bh += self.slot_bh_inc_per_call
                for s in self.slots:
                    if s["name"] == "gt1151_touch" and "events" in s:
                        s["events"]["delivered"] = self.gt_slot_bh
            if self.rmt_active:
                self.rmt_hw_isr += self.rmt_tx_hw_inc_per_call
                self.rmt_deliv += self.rmt_tx_deliv_inc_per_call
                self.ws_slot_bh += self.rmt_tx_slot_bh_inc_per_call
                for s in self.slots:
                    if s["name"] == "ws2812_drv" and "events" in s:
                        s["events"]["delivered"] = self.ws_slot_bh
            return "[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\n> "

        if c == "irqs":
            lines: list[str] = list(self.initial_irq_lines)
            if self.timer_active:
                gt_slot = next((s["i"] for s in self.slots if s["name"] == "gt1151_touch"), 1)
                fired = self.timer_hw_isr + self.timer_task_val + self.timer_sim_val
                if self.truncate_irqs_line:
                    lines.append(
                        f"irq[0] TIMER  param=20000 slot={gt_slot} gen=2 "
                        f"fired={fired} (hw_isr={self.timer_hw_isr} task={self.timer_task_val} sim={self.timer_sim_val})"
                    )
                else:
                    lines.append(
                        f"irq[0] TIMER  param=20000 slot={gt_slot} gen=2 "
                        f"fired={fired} (hw_isr={self.timer_hw_isr} task={self.timer_task_val} sim={self.timer_sim_val}) "
                        f"deliv={self.timer_deliv} merged=0 drop=0"
                    )
            if self.rmt_active:
                ws_slot = next((s["i"] for s in self.slots if s["name"] == "ws2812_drv"), 0)
                rfired = self.rmt_hw_isr + self.rmt_tx_task_val + self.rmt_tx_sim_val
                lines.append(
                    f"irq[1] RMT_TX param=0 slot={ws_slot} gen=1 "
                    f"fired={rfired} (hw_isr={self.rmt_hw_isr} task={self.rmt_tx_task_val} sim={self.rmt_tx_sim_val}) "
                    f"deliv={self.rmt_deliv} merged=0 drop=0"
                )
            if self.false_gdma_hw_isr > 0 and self.slots:
                lines.append(
                    f"irq[2] GDMA   param=0 slot=0 gen=1 "
                    f"fired={self.false_gdma_hw_isr} (hw_isr={self.false_gdma_hw_isr} task=0 sim=0) "
                    f"deliv=0 merged=0 drop=0"
                )
            lines.append(f"{len(lines)} active IRQ routes")
            return "\r\n".join(lines) + "\r\n> "

        if c == "slots":
            lines = []
            for s in self.slots:
                lines.append(
                    f"slot[{s['i']}] {s['name']} state={s['state']} task=1 cmd={s['cmd']} "
                    f"text=0x{s['text']:08x} alloc={s['alloc_bytes']}B"
                )
            lines.append(
                f"{len(self.slots)} active modules | deferred_reclaim=0/8 (in_slot_retiring=0) | "
                f"Flash: 12288/262144B ({len(self.persisted['persisted_modules'])} persisted)"
            )
            return "\r\n".join(lines) + "\r\n> "

        if c == "services":
            lines = [f"svc {s['name']} v{s['ver']}" for s in self.services]
            lines.append(f"{len(self.services)} active services")
            return "\r\n".join(lines) + "\r\n> "

        return f"unknown command: {c}\r\n> "

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        self.uptime_ms += 10
        self.hb_ticks += 10
        return {
            "abi": 10,
            "arch": 2,
            "build": "esp32s31_kernel-safe-boot",
            "kernel_profile": "minimal-safe-boot",
            "safe_boot": self.safe_boot,
            "auto_restore": self.auto_restore,
            "persist_write": self.persist_write,
            "app_elf_sha256": VALID_ELF_SHA,
            "uptime_ms": self.uptime_ms,
            "heartbeat_1khz": {"ticks": self.hb_ticks, "min_us": 995, "max_us": 1012, "over_1100us": 0},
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
            "slots": copy.deepcopy(self.slots),
            "services": copy.deepcopy(self.services),
            "persisted_modules": list(self.persisted["persisted_modules"]),
            "persist_bank": dict(self.persisted["persist_bank"]),
            "rpc_pool": {
                "cap": 16,
                "in_use": 0,
                "hwm": 2,
                "total": self.rpc_total,
                "late": self.rpc_late,
                "exhausted": self.rpc_exhausted,
            },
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


class TestK59JL2IrqRpc(unittest.TestCase):
    def test_01_cli_pre_serial_gates_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev = root / "ev"
            mods = root / "mods"
            populate_valid_three_mdls(mods)

            with patch.object(l2_rev, "SerialKernelSession") as mock_ser:
                # Bad rpc-rounds / irq-wait-s -> exit 2, zero serial open
                self.assertEqual(l2_rev.main(["--rpc-rounds", "0", "--evidence-dir", str(ev)]), 2)
                self.assertEqual(l2_rev.main(["--rpc-rounds", "201", "--evidence-dir", str(ev)]), 2)
                self.assertEqual(l2_rev.main(["--irq-wait-s", "0.01", "--evidence-dir", str(ev)]), 2)
                mock_ser.assert_not_called()

                # Missing L1 -> exit 1, zero serial open
                rc = l2_rev.main(["--modules-dir", str(mods), "--evidence-dir", str(ev)])
                self.assertEqual(rc, 1)
                mock_ser.assert_not_called()

                # MOCK L1 rejected in HIL mode -> exit 1, zero serial open
                write_l1_report(ev, mode="MOCK")
                rc = l2_rev.main(
                    [
                        "--run-id", VALID_RUN_ID,
                        "--device-mac", VALID_MAC,
                        "--expected-elf-sha256", VALID_ELF_SHA,
                        "--modules-dir", str(mods),
                        "--evidence-dir", str(ev),
                    ]
                )
                self.assertEqual(rc, 1)
                mock_ser.assert_not_called()

                # Valid HIL L1, but mismatched run_id / device_mac / elf_sha -> exit 1, zero serial open
                write_l1_report(ev, mode="HIL")
                for bad_args in (
                    ["--run-id", "wrong-run"],
                    ["--device-mac", "ff:ff:ff:ff:ff:ff"],
                    ["--expected-elf-sha256", "0000000000000000"],
                ):
                    rc = l2_rev.main(
                        bad_args + ["--modules-dir", str(mods), "--evidence-dir", str(ev)]
                    )
                    self.assertEqual(rc, 1)
                mock_ser.assert_not_called()

                # Corrupted RV32 module header -> exit 1, zero serial open
                (mods / "ws2812_drv.mdl").write_bytes(b"BAD!" * 32)
                rc = l2_rev.main(
                    [
                        "--run-id", VALID_RUN_ID,
                        "--device-mac", VALID_MAC,
                        "--expected-elf-sha256", VALID_ELF_SHA,
                        "--modules-dir", str(mods),
                        "--evidence-dir", str(ev),
                    ]
                )
                self.assertEqual(rc, 1)
                mock_ser.assert_not_called()

    def test_02_preload_device_gates_reject_unsafe_state(self) -> None:
        cases = [
            ("non_safe_boot", {"safe_boot": False}),
            ("persist_write_enabled", {"persist_write": True}),
            (
                "non_empty_slots",
                {
                    "initial_slots": [
                        {
                            "i": 0,
                            "state": "RUNNING",
                            "name": "stray_mod",
                            "cmd": "stray",
                            "text": 0x40800000,
                            "alloc_bytes": 1024,
                            "crc32": "0xAAAAAAAA",
                            "persisted": False,
                            "load_us": 100,
                            "claims": 0,
                            "task_active": True,
                            "retire_pending": False,
                        }
                    ]
                },
            ),
            (
                "residual_irqs",
                {
                    "initial_irq_lines": [
                        "irq[0] TIMER  param=20000 slot=0 gen=1 fired=5 (hw_isr=5 task=0 sim=0) deliv=5 merged=0 drop=0"
                    ]
                },
            ),
            (
                "store_crc_mismatch",
                {
                    "persisted_override": {
                        "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
                        "persisted_modules": [
                            {"name": "app_handwrite", "stored_bytes": 4096, "crc32": "0xDEADBEEF"},
                            {"name": "app_rgb_lab", "stored_bytes": 4096, "crc32": "0x22222222"},
                            {"name": "smart_pad", "stored_bytes": 4096, "crc32": "0x33333333"},
                        ],
                    }
                },
            ),
        ]
        for label, kwargs in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ev = root / "ev"
                mods = root / "mods"
                populate_valid_three_mdls(mods)
                write_l1_report(ev, mode="MOCK")
                sess = FakeReversibleL2Session(**kwargs)
                rep = l2_rev.run_l2_irq_rpc(
                    sess,
                    ev,
                    rpc_rounds=5,
                    irq_wait_s=0.0,
                    run_id=VALID_RUN_ID,
                    device_mac=VALID_MAC,
                    expected_elf_sha256=VALID_ELF_SHA,
                    modules_dir=mods,
                    mode="MOCK",
                )
                self.assertFalse(rep["passed"], label)
                self.assertEqual(rep["acceptance_verdict"], "FAILED", label)
                self.assertEqual(sess.load_log, [], f"no module may load when pre-load gate '{label}' fails")

    def test_03_positive_offline_mock_real_l1_modules_no_rmt_route(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev = root / "ev"
            mods = root / "mods"
            populate_valid_three_mdls(mods)
            write_l1_report(ev, mode="MOCK")

            sess = FakeReversibleL2Session(attach_rmt_tx=False)
            rep = l2_rev.run_l2_irq_rpc(
                sess,
                ev,
                rpc_rounds=10,
                irq_wait_s=0.0,
                run_id=VALID_RUN_ID,
                device_mac=VALID_MAC,
                expected_elf_sha256=VALID_ELF_SHA,
                modules_dir=mods,
                mode="MOCK",
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertFalse(rep["hil_verified"])
            self.assertFalse(rep["hil_l2_irq_rpc_accepted"])
            self.assertEqual(rep["acceptance_verdict"], "MOCK_L2_IRQ_RPC_NOT_HIL")
            self.assertEqual(rep["rpc_calls_completed"], 10)

            # TIMER top-half & bottom-half verified
            t_ev = rep["irq_evidence"]["timer"]
            self.assertEqual(t_ev["status"], "VERIFIED_HW_ISR_AND_BOTTOM_HALF")
            self.assertEqual(t_ev["hw_isr_delta"], 20)
            self.assertEqual(t_ev["router_deliv_delta"], 20)
            self.assertEqual(t_ev["slot_events_delivered_delta"], 20)
            self.assertTrue(t_ev["origin_pure_hw_isr"])

            # RMT_TX honestly marked UNVERIFIED (never falsely claimed verified!)
            rmt_ev = rep["irq_evidence"]["rmt_tx"]
            self.assertEqual(rmt_ev["status"], "UNVERIFIED_NO_RMT_TX_ROUTE_ATTACHED")
            self.assertIn("rmt_tx_hw_irq_route", rep["unverified_items"])

            # GDMA honestly marked UNVERIFIED & verified not falsely incremented
            gdma_ev = rep["irq_evidence"]["gdma"]
            self.assertEqual(gdma_ev["status"], "UNVERIFIED_NON_DMA_PATH")
            self.assertTrue(gdma_ev["not_falsely_incremented"])
            self.assertIn("gdma_hw_irq_completion", rep["unverified_items"])

            # RPC verified (>= 2 * 10 = 20)
            self.assertEqual(rep["rpc_evidence"]["status"], "VERIFIED")
            self.assertEqual(rep["rpc_evidence"]["total_delta"], 20)

            # Strict RAM-only load & reverse-order named unload
            self.assertEqual(
                sess.load_log,
                [("ws2812_drv", False), ("gt1151_touch", False), ("app_touch_led", False)],
            )
            self.assertEqual(sess.unload_log, ["app_touch_led", "gt1151_touch", "ws2812_drv"])
            self.assertEqual(sess.slots, [])
            self.assertFalse(sess.timer_active)

    def test_04_rmt_tx_route_attached_positive_and_negative(self) -> None:
        # A: RMT_TX attached + hw_isr + BH verified
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_three_mdls(mods)
            write_l1_report(ev, mode="MOCK")
            sess = FakeReversibleL2Session(attach_rmt_tx=True)
            rep = l2_rev.run_l2_irq_rpc(
                sess, ev, rpc_rounds=6, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertEqual(rep["irq_evidence"]["rmt_tx"]["status"], "VERIFIED_HW_ISR_AND_BOTTOM_HALF")
            self.assertEqual(rep["irq_evidence"]["rmt_tx"]["hw_isr_delta"], 6)
            self.assertNotIn("rmt_tx_hw_irq_route", rep["unverified_items"])

        # B: RMT_TX attached + hw_isr increments, but no BH delivery -> honest partial status
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_three_mdls(mods)
            write_l1_report(ev, mode="MOCK")
            sess = FakeReversibleL2Session(
                attach_rmt_tx=True, rmt_tx_deliv_inc_per_call=0, rmt_tx_slot_bh_inc_per_call=0
            )
            rep = l2_rev.run_l2_irq_rpc(
                sess, ev, rpc_rounds=4, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertEqual(rep["irq_evidence"]["rmt_tx"]["status"], "VERIFIED_HW_ISR_ONLY_BH_UNVERIFIED")
            self.assertIn("rmt_tx_bottom_half", rep["unverified_items"])

        # C: RMT_TX attached, but hw_isr stagnant OR task-context fake -> FAIL + cleanup
        for label, kw in (
            ("rmt_stagnant", {"attach_rmt_tx": True, "rmt_tx_hw_inc_per_call": 0}),
            ("rmt_task_fake", {"attach_rmt_tx": True, "rmt_tx_task_val": 3}),
            ("rmt_sim_fake", {"attach_rmt_tx": True, "rmt_tx_sim_val": 2}),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ev, mods = root / "ev", root / "mods"
                populate_valid_three_mdls(mods)
                write_l1_report(ev, mode="MOCK")
                sess = FakeReversibleL2Session(**kw)
                rep = l2_rev.run_l2_irq_rpc(
                    sess, ev, rpc_rounds=4, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
                )
                self.assertFalse(rep["passed"], label)
                self.assertEqual(rep["irq_evidence"]["rmt_tx"]["status"], "FAILED", label)
                self.assertEqual(sess.unload_log, ["app_touch_led", "gt1151_touch", "ws2812_drv"])

    def test_05_anti_false_pass_irq_and_rpc_negatives(self) -> None:
        neg_cases: list[tuple[str, dict[str, Any]]] = [
            ("timer_hw_isr_stagnant", {"timer_hw_inc_per_call": 0}),
            ("timer_task_origin", {"timer_task_val": 5}),
            ("timer_sim_origin", {"timer_sim_val": 4}),
            ("timer_router_deliv_zero", {"timer_deliv_inc_per_call": 0}),
            ("timer_slot_bh_zero", {"slot_bh_inc_per_call": 0}),
            ("slot_events_missing_unverified", {"omit_slot_events": True}),
            ("truncated_irqs_line", {"truncate_irqs_line": True}),
            ("false_gdma_increment", {"false_gdma_hw_isr": 1}),
            ("rpc_delta_too_small", {"rpc_inc_per_call": 1}),
            ("rpc_pool_exhausted", {"rpc_exhausted_on_call": 2}),
            ("irq_leak_after_unload", {"leak_irq_after_unload": True}),
        ]
        for label, kw in neg_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ev, mods = root / "ev", root / "mods"
                populate_valid_three_mdls(mods)
                write_l1_report(ev, mode="MOCK")
                sess = FakeReversibleL2Session(**kw)
                rep = l2_rev.run_l2_irq_rpc(
                    sess, ev, rpc_rounds=5, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
                )
                self.assertFalse(rep["passed"], f"negative case '{label}' must FAIL")
                self.assertEqual(rep["acceptance_verdict"], "FAILED", label)
                if label == "slot_events_missing_unverified":
                    self.assertEqual(rep["irq_evidence"]["timer"]["status"], "UNVERIFIED")
                    self.assertIn("slots[gt1151_touch].events.delivered", rep["missing_metrics"])
                if label == "false_gdma_increment":
                    self.assertEqual(rep["irq_evidence"]["gdma"]["status"], "FAILED_FALSE_GDMA_INCREMENT")
                    self.assertFalse(rep["irq_evidence"]["gdma"]["not_falsely_incremented"])
                if label != "irq_leak_after_unload":
                    self.assertEqual(sess.slots, [], f"cleanup must clear slots on '{label}'")
                    self.assertEqual(sess.unload_log, ["app_touch_led", "gt1151_touch", "ws2812_drv"])

    def test_06_fail_first_and_reverse_named_cleanup(self) -> None:
        # A: touch_led fails on call #3 of 10 -> stops immediately at #3, unloads 3 modules in reverse order
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_three_mdls(mods)
            write_l1_report(ev, mode="MOCK")
            sess = FakeReversibleL2Session(fail_touch_led_on_call=3)
            rep = l2_rev.run_l2_irq_rpc(
                sess, ev, rpc_rounds=10, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["rpc_calls_completed"], 2)
            self.assertEqual(rep["failed_rpc_call_index"], 3)
            self.assertEqual(sess.touch_led_calls, 3, "must stop immediately on first failed call (fail-first)")
            self.assertEqual(sess.unload_log, ["app_touch_led", "gt1151_touch", "ws2812_drv"])
            self.assertNotIn("", sess.unload_log)
            self.assertIsNotNone(rep["cleanup_on_failure"])
            self.assertEqual(rep["cleanup_on_failure"]["residual_slots"], [])
            self.assertEqual(rep["cleanup_on_failure"]["residual_active_irq_routes"], 0)
            self.assertTrue(rep["cleanup_on_failure"]["mdl_store_unchanged"])

        # B: load fails on 2nd module (gt1151_touch) -> never loads app_touch_led, unloads ONLY ws2812_drv
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_three_mdls(mods)
            write_l1_report(ev, mode="MOCK")
            sess = FakeReversibleL2Session(fail_load_module_name="gt1151_touch")
            rep = l2_rev.run_l2_irq_rpc(
                sess, ev, rpc_rounds=5, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(sess.load_log, [("ws2812_drv", False), ("gt1151_touch", False)])
            self.assertEqual(sess.unload_log, ["ws2812_drv"])
            self.assertEqual(sess.slots, [])

    def test_07_static_safety_and_original_l2_preserved(self) -> None:
        src = (HIL_DIR / "run_hil_l2_irq_rpc.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        mdlc_load_calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "mdlc_load":
                    mdlc_load_calls += 1
                    persist_kw = [kw for kw in node.keywords if kw.arg == "persist"]
                    self.assertEqual(len(persist_kw), 1, "mdlc_load must explicitly pass persist=False")
                    self.assertIsInstance(persist_kw[0].value, ast.Constant)
                    self.assertIs(persist_kw[0].value.value, False)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Ignore module docstring; verify no runtime code string references hang/fault modules
                if node is tree.body[0].value:  # type: ignore[union-attr]
                    continue
                self.assertNotIn("k1_hang_init", node.value)
                self.assertNotIn("k1_hang_cmd", node.value)
                self.assertNotIn("k1_fault_", node.value)
        self.assertGreaterEqual(mdlc_load_calls, 1)
        self.assertEqual(
            l2_rev.ALLOWED_MODULE_STEMS,
            ("ws2812_drv", "gt1151_touch", "app_touch_led_demo"),
        )
        # Original run_hil_l2.py must remain intact with its original hang tests
        orig_l2 = (HIL_DIR / "run_hil_l2.py").read_text(encoding="utf-8")
        self.assertIn("k1_hang_init", orig_l2)
        self.assertIn("k1_hang_cmd", orig_l2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
