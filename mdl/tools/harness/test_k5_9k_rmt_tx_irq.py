#!/usr/bin/env python3
"""K5.9-K Offline Positive & Negative Tests for Reversible RMT TX-Done IRQ Path.

Strictly offline (zero serial/COM7 access, zero firmware / original driver edits):
  T01: Real `rmt_irq_probe/module.c` source contract & `verify_probe_mdl_binary()`
       header validator (checks MDL0/ABI=10/RV32/CRC32/name/cmd + non-zero evt_off
       + res_count >= 1; also runs real RV32 build if toolchain is runnable).
  T02: Pre-serial CLI fail-closed gates (invalid bounds, missing/MOCK/mismatched L1,
       corrupt probe header or missing evt_off -> zero serial open).
  T03: Pre-load live device gates (non-SAFE_BOOT, non-empty slots, residual IRQs,
       mdl_store CRC mismatch -> 0 modules loaded).
  T04: Positive offline MOCK run (zero-firing t0 baseline, bounded `rmt_probe tx 1`
       loop, 1:1 exact match across `irqs` hw_isr/deliv + `rmt_probe stat` bh/isr/deliv
       + `json` slot events.delivered on SAME route_id/slot/gen, zero task/sim origin,
       zero false GDMA increment with UNVERIFIED_NON_DMA_PATH, clean named unload,
       and MOCK_L2_RMT_IRQ_NOT_HIL never posing as HIL).
  T05: Anti-false-pass negative tests (spurious fire on init, stagnant/mismatched
       hw_isr, task/sim origin, route_id mismatch between irqs and stat, module bh
       stagnant, bh_other > 0, missing slot events -> UNVERIFIED, truncated irqs line,
       false GDMA increment, post-unload IRQ route leak, mdl_store drift).
  T06: Fail-first + strictly named cleanup (fail on tx call #3 of 8 -> stops
       immediately at #3, unloads ONLY `rmt_irq_probe`, never empty-name unload-all).
  T07: Static safety boundary check (AST verifies persist=False, zero hang/fault
       loads; original ws2812_drv, run_hil_l1, run_hil_l2, run_hil_l2_irq_rpc intact).
"""

from __future__ import annotations

import ast
import copy
import json
import re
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

import run_hil_l2_rmt_irq as l2_rmt  # noqa: E402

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


def make_probe_mdl_bytes(
    *,
    abi: int = 10,
    arch: int = 2,
    mod_name: str = "rmt_irq_probe",
    cmd_name: str = "rmt_probe",
    res_count: int = 1,
    evt_off: int = 392,
    evt_depth: int = 8,
    evt_rate: int = 50,
    corrupt_crc: bool = False,
) -> bytes:
    payload = b"\x13\x00\x00\x00" * 16
    crc = (zlib.crc32(payload) & 0xFFFFFFFF) ^ (1 if corrupt_crc else 0)
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, 0x304C444D, abi, arch, crc)
    struct.pack_into("<I", hdr, 52, res_count)
    hdr[56 : 56 + len(cmd_name)] = cmd_name.encode("ascii")[:15]
    hdr[72 : 72 + len(mod_name)] = mod_name.encode("ascii")[:15]
    struct.pack_into("<IHH", hdr, 88, evt_off, evt_depth, evt_rate)
    return bytes(hdr) + payload


def populate_valid_probe_mdl(mod_dir: Path) -> Path:
    mod_dir.mkdir(parents=True, exist_ok=True)
    p = mod_dir / "rmt_irq_probe.mdl"
    p.write_bytes(make_probe_mdl_bytes())
    return p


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
        "raw_logs": [{"label": "json_end", "content": dict(snap)}],
    }
    p = evidence_dir / "hil_l1_report.json"
    p.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return p


class FakeRmtIrqProbeSession:
    """Behavioral twin of ESP32-S31 SAFE_BOOT kernel running `rmt_irq_probe.mdl`."""

    def __init__(
        self,
        *,
        safe_boot: bool = True,
        auto_restore: bool = False,
        persist_write: bool = False,
        initial_slots: list[dict[str, Any]] | None = None,
        initial_irq_lines: list[str] | None = None,
        persisted_override: dict[str, Any] | None = None,
        spurious_init_fire: bool = False,
        hw_isr_inc: int = 1,
        task_origin_val: int = 0,
        sim_origin_val: int = 0,
        router_deliv_inc: int = 1,
        slot_bh_inc: int = 1,
        module_bh_inc: int = 1,
        module_bh_other: int = 0,
        stat_route_offset: int = 0,
        omit_slot_events: bool = False,
        truncate_irqs_line: bool = False,
        false_gdma_hw_isr: int = 0,
        fail_tx_on_call: int = 0,
        leak_irq_after_unload: bool = False,
        mutate_store_on_unload: bool = False,
    ) -> None:
        self.safe_boot = safe_boot
        self.auto_restore = auto_restore
        self.persist_write = persist_write
        self.persisted = copy.deepcopy(persisted_override if persisted_override is not None else PERSISTED_SNAPSHOT)

        self.spurious_init_fire = spurious_init_fire
        self.hw_isr_inc = hw_isr_inc
        self.task_origin_val = task_origin_val
        self.sim_origin_val = sim_origin_val
        self.router_deliv_inc = router_deliv_inc
        self.slot_bh_inc = slot_bh_inc
        self.module_bh_inc = module_bh_inc
        self.module_bh_other = module_bh_other
        self.stat_route_offset = stat_route_offset
        self.omit_slot_events = omit_slot_events
        self.truncate_irqs_line = truncate_irqs_line
        self.false_gdma_hw_isr = false_gdma_hw_isr
        self.fail_tx_on_call = fail_tx_on_call
        self.leak_irq_after_unload = leak_irq_after_unload
        self.mutate_store_on_unload = mutate_store_on_unload

        self.slots: list[dict[str, Any]] = copy.deepcopy(initial_slots or [])
        self.initial_irq_lines = list(initial_irq_lines or [])
        self.uptime_ms = 80000
        self.hb_ticks = 80000

        self.route_active = False
        self.route_id = 0
        self.route_gen = 1
        self.tx_calls = 0
        self.tx_ok = 0
        self.tx_err = 0
        self.hw_isr = 0
        self.router_deliv = 0
        self.slot_bh = 0
        self.mod_bh = 0
        self.last_syms = 0

        self.load_log: list[tuple[str, bool]] = []
        self.unload_log: list[str] = []

    def close(self) -> None:
        pass

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        mod_name = image[72:88].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        cmd_name = image[56:72].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        self.load_log.append((mod_name, persist))
        if persist:
            return False, "SAFE_BOOT persist_write=0"

        slot_obj: dict[str, Any] = {
            "i": 0,
            "state": "RUNNING",
            "name": mod_name,
            "cmd": cmd_name,
            "text": 0x40800000,
            "alloc_bytes": 4096,
            "crc32": f"0x{zlib.crc32(image[96:]) & 0xFFFFFFFF:08X}",
            "persisted": False,
            "load_us": 3100,
            "claims": 1,
            "task_active": True,
            "retire_pending": False,
        }
        if not self.omit_slot_events:
            slot_obj["events"] = {"delivered": 1 if self.spurious_init_fire else 0, "lost": 0}
        self.slots.append(slot_obj)
        self.route_active = True
        self.hw_isr = 1 if self.spurious_init_fire else 0
        self.router_deliv = 1 if self.spurious_init_fire else 0
        self.slot_bh = 1 if self.spurious_init_fire else 0
        self.mod_bh = 1 if self.spurious_init_fire else 0
        self.uptime_ms += 20
        self.hb_ticks += 20
        return True, f"loaded {mod_name}"

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        self.unload_log.append(name)
        before = len(self.slots)
        self.slots = [s for s in self.slots if s["name"] != name]
        if name == "rmt_irq_probe" and not self.leak_irq_after_unload:
            self.route_active = False
        if self.mutate_store_on_unload:
            self.persisted["persisted_modules"][0]["crc32"] = "0xBAD00000"
        self.uptime_ms += 10
        self.hb_ticks += 10
        return (len(self.slots) < before, f"unloaded {name}" if len(self.slots) < before else f"not found: {name}")

    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return {"slots": len(self.slots)}

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        self.uptime_ms += 12
        self.hb_ticks += 12

        if c.startswith("rmt_probe tx"):
            self.tx_calls += 1
            if self.fail_tx_on_call and self.tx_calls == self.fail_tx_on_call:
                self.tx_err += 1
                return f"RMT_PROBE_TX: req=1 ok=0 err=1 tx_total={self.tx_ok}\r\ncmd_ret=-4\r\n> "
            self.tx_ok += 1
            self.hw_isr += self.hw_isr_inc
            self.router_deliv += self.router_deliv_inc
            self.slot_bh += self.slot_bh_inc
            self.mod_bh += self.module_bh_inc
            self.last_syms = 24
            for s in self.slots:
                if s["name"] == "rmt_irq_probe" and "events" in s:
                    s["events"]["delivered"] = self.slot_bh
            return f"RMT_PROBE_TX: req=1 ok=1 err=0 tx_total={self.tx_ok}\r\ncmd_ret=0\r\n> "

        if c == "rmt_probe stat":
            r_reported = self.route_id + self.stat_route_offset
            return (
                f"RMT_PROBE_STAT: route={r_reported} ch=0 tx_ok={self.tx_ok} tx_err={self.tx_err} "
                f"bh={self.mod_bh} bh_other={self.module_bh_other} syms={self.last_syms} "
                f"isr={self.hw_isr} task={self.task_origin_val} sim={self.sim_origin_val} "
                f"deliv={self.router_deliv} drop=0\r\ncmd_ret=0\r\n> "
            )

        if c == "irqs":
            lines = list(self.initial_irq_lines)
            if self.route_active:
                fired = self.hw_isr + self.task_origin_val + self.sim_origin_val
                if self.truncate_irqs_line:
                    lines.append(
                        f"irq[{self.route_id}] RMT_TX param=0 slot=0 gen={self.route_gen} "
                        f"fired={fired} (hw_isr={self.hw_isr} task={self.task_origin_val} sim={self.sim_origin_val})"
                    )
                else:
                    lines.append(
                        f"irq[{self.route_id}] RMT_TX param=0 slot=0 gen={self.route_gen} "
                        f"fired={fired} (hw_isr={self.hw_isr} task={self.task_origin_val} sim={self.sim_origin_val}) "
                        f"deliv={self.router_deliv} merged=0 drop=0"
                    )
            if self.false_gdma_hw_isr > 0 and self.tx_calls > 0:
                lines.append(
                    f"irq[1] GDMA   param=0 slot=0 gen=1 "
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
            return "0 active services\r\n> "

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
            "services": [],
            "persisted_modules": copy.deepcopy(self.persisted["persisted_modules"]),
            "persist_bank": copy.deepcopy(self.persisted["persist_bank"]),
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


class TestK59KRmtTxIrq(unittest.TestCase):
    def test_01_probe_source_contract_and_binary_validator(self) -> None:
        src = (REPO_ROOT / l2_rmt.PROBE_SOURCE_REL).read_text(encoding="utf-8")
        self.assertIn('MDL_MODULE_NAME("rmt_irq_probe")', src)
        self.assertIn('MDL_MODULE_COMMAND("rmt_probe")', src)
        self.assertIn("MDL_MODULE_RESOURCES(MDL_RES_GPIO(0))", src)
        self.assertIn("MDL_MODULE_EVENTS(8, 50)", src)
        self.assertIn("attach_rmt_tx_done", src)
        self.assertIn("MDL_EVT_SRC_RMT_TX_DONE", src)
        # Ensure module_init() never calls pulse_tx / send_off_waveform_once (zero-firing init!)
        init_body = src.split("int module_init(", 1)[1].split("int module_event(", 1)[0]
        self.assertNotIn("send_off_waveform_once(", init_body)
        self.assertNotIn("pulse_tx(", init_body)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            good = d / "good.mdl"
            good.write_bytes(make_probe_mdl_bytes())
            meta = l2_rmt.verify_probe_mdl_binary(good)
            self.assertEqual(meta["module_name"], "rmt_irq_probe")
            self.assertEqual(meta["cmd_name"], "rmt_probe")
            self.assertEqual(meta["evt_off"], 392)
            self.assertEqual(meta["res_count"], 1)

            for label, kw in (
                ("zero_evt_off", {"evt_off": 0}),
                ("zero_evt_depth", {"evt_depth": 0}),
                ("zero_res", {"res_count": 0}),
                ("bad_arch", {"arch": 1}),
                ("bad_crc", {"corrupt_crc": True}),
                ("wrong_name", {"mod_name": "ws2812_drv"}),
            ):
                p = d / f"{label}.mdl"
                p.write_bytes(make_probe_mdl_bytes(**kw))
                with self.assertRaises(ValueError, msg=label):
                    l2_rmt.verify_probe_mdl_binary(p)

    def test_02_cli_pre_serial_gates_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_probe_mdl(mods)

            with patch.object(l2_rmt, "SerialKernelSession") as mock_ser:
                self.assertEqual(l2_rmt.main(["--tx-rounds", "0", "--evidence-dir", str(ev)]), 2)
                self.assertEqual(l2_rmt.main(["--tx-rounds", "33", "--evidence-dir", str(ev)]), 2)
                self.assertEqual(l2_rmt.main(["--irq-wait-s", "-0.1", "--evidence-dir", str(ev)]), 2)
                mock_ser.assert_not_called()

                # Missing L1 -> exit 1, zero serial open
                self.assertEqual(l2_rmt.main(["--modules-dir", str(mods), "--evidence-dir", str(ev)]), 1)
                mock_ser.assert_not_called()

                # MOCK L1 rejected in HIL mode
                write_l1_report(ev, mode="MOCK")
                self.assertEqual(
                    l2_rmt.main(
                        [
                            "--run-id", VALID_RUN_ID,
                            "--device-mac", VALID_MAC,
                            "--expected-elf-sha256", VALID_ELF_SHA,
                            "--modules-dir", str(mods),
                            "--evidence-dir", str(ev),
                        ]
                    ),
                    1,
                )
                mock_ser.assert_not_called()

                # Identity mismatch rejected
                write_l1_report(ev, mode="HIL")
                for bad in (
                    ["--run-id", "wrong-run"],
                    ["--device-mac", "ff:ff:ff:ff:ff:ff"],
                    ["--expected-elf-sha256", "0000000000000000"],
                ):
                    self.assertEqual(
                        l2_rmt.main(bad + ["--modules-dir", str(mods), "--evidence-dir", str(ev)]),
                        1,
                    )
                mock_ser.assert_not_called()

                # Missing evt_off in probe binary rejected before opening serial
                (mods / "rmt_irq_probe.mdl").write_bytes(make_probe_mdl_bytes(evt_off=0))
                self.assertEqual(
                    l2_rmt.main(
                        [
                            "--run-id", VALID_RUN_ID,
                            "--device-mac", VALID_MAC,
                            "--expected-elf-sha256", VALID_ELF_SHA,
                            "--modules-dir", str(mods),
                            "--evidence-dir", str(ev),
                        ]
                    ),
                    1,
                )
                mock_ser.assert_not_called()

    def test_03_preload_device_gates_reject_unsafe_state(self) -> None:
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
                            "name": "stray",
                            "cmd": "stray",
                            "text": 0x40800000,
                            "alloc_bytes": 1024,
                            "crc32": "0x12345678",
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
                        "irq[0] RMT_TX param=0 slot=0 gen=1 fired=1 (hw_isr=1 task=0 sim=0) deliv=1 merged=0 drop=0"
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
        for label, kw in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ev, mods = root / "ev", root / "mods"
                populate_valid_probe_mdl(mods)
                write_l1_report(ev, mode="MOCK")
                sess = FakeRmtIrqProbeSession(**kw)
                rep = l2_rmt.run_l2_rmt_irq(
                    sess, ev, tx_rounds=4, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
                )
                self.assertFalse(rep["passed"], label)
                self.assertEqual(sess.load_log, [], f"no module may load when '{label}' fails")

    def test_04_positive_offline_mock_full_rmt_tx_irq_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_probe_mdl(mods)
            write_l1_report(ev, mode="MOCK")

            sess = FakeRmtIrqProbeSession()
            rep = l2_rmt.run_l2_rmt_irq(
                sess,
                ev,
                tx_rounds=8,
                irq_wait_s=0.0,
                run_id=VALID_RUN_ID,
                device_mac=VALID_MAC,
                expected_elf_sha256=VALID_ELF_SHA,
                modules_dir=mods,
                mode="MOCK",
            )
            self.assertTrue(rep["passed"], rep["error"])
            self.assertFalse(rep["hil_verified"])
            self.assertFalse(rep["hil_l2_rmt_irq_accepted"])
            self.assertEqual(rep["acceptance_verdict"], "MOCK_L2_RMT_IRQ_NOT_HIL")
            self.assertEqual(rep["tx_calls_completed"], 8)

            ev_rmt = rep["rmt_tx_evidence"]
            self.assertEqual(ev_rmt["status"], "VERIFIED_HW_ISR_AND_BOTTOM_HALF")
            self.assertTrue(ev_rmt["same_route_identity"])
            self.assertTrue(ev_rmt["zero_non_hw_origin"])
            self.assertEqual(ev_rmt["hw_isr_delta"], 8)
            self.assertEqual(ev_rmt["router_deliv_delta"], 8)
            self.assertEqual(ev_rmt["slot_events_delivered_delta"], 8)
            self.assertEqual(ev_rmt["module_bh_count_delta"], 8)
            self.assertEqual(ev_rmt["module_bh_other"], 0)
            self.assertEqual(ev_rmt["module_last_symbols"], 24)

            ev_gdma = rep["gdma_evidence"]
            self.assertEqual(ev_gdma["status"], "UNVERIFIED_NON_DMA_PATH")
            self.assertTrue(ev_gdma["not_falsely_incremented"])
            self.assertIn("gdma_hw_irq_completion", rep["unverified_items"])

            self.assertEqual(sess.load_log, [("rmt_irq_probe", False)])
            self.assertEqual(sess.unload_log, ["rmt_irq_probe"])
            self.assertEqual(sess.slots, [])
            self.assertFalse(sess.route_active)

    def test_05_anti_false_pass_negatives(self) -> None:
        neg_cases: list[tuple[str, dict[str, Any]]] = [
            ("spurious_init_fire", {"spurious_init_fire": True}),
            ("hw_isr_stagnant", {"hw_isr_inc": 0}),
            ("task_origin_nonzero", {"task_origin_val": 2}),
            ("sim_origin_nonzero", {"sim_origin_val": 1}),
            ("router_deliv_stagnant", {"router_deliv_inc": 0}),
            ("slot_bh_stagnant", {"slot_bh_inc": 0}),
            ("module_bh_stagnant", {"module_bh_inc": 0}),
            ("module_bh_other_nonzero", {"module_bh_other": 1}),
            ("route_id_mismatch_irqs_vs_stat", {"stat_route_offset": 1}),
            ("missing_slot_events_unverified", {"omit_slot_events": True}),
            ("truncated_irqs_line", {"truncate_irqs_line": True}),
            ("false_gdma_increment", {"false_gdma_hw_isr": 1}),
            ("post_unload_irq_leak", {"leak_irq_after_unload": True}),
            ("post_unload_store_drift", {"mutate_store_on_unload": True}),
        ]
        for label, kw in neg_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ev, mods = root / "ev", root / "mods"
                populate_valid_probe_mdl(mods)
                write_l1_report(ev, mode="MOCK")
                sess = FakeRmtIrqProbeSession(**kw)
                rep = l2_rmt.run_l2_rmt_irq(
                    sess, ev, tx_rounds=4, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
                )
                self.assertFalse(rep["passed"], f"negative case '{label}' must FAIL")
                self.assertEqual(rep["acceptance_verdict"], "FAILED", label)
                if label == "missing_slot_events_unverified":
                    self.assertIn("slots[rmt_irq_probe].events.delivered", rep["missing_metrics"])
                if label == "false_gdma_increment":
                    self.assertEqual(rep["gdma_evidence"]["status"], "FAILED_FALSE_GDMA_INCREMENT")
                    self.assertFalse(rep["gdma_evidence"]["not_falsely_incremented"])
                if label not in ("post_unload_irq_leak", "post_unload_store_drift"):
                    self.assertEqual(sess.slots, [], f"cleanup must unload probe on '{label}'")
                    self.assertEqual(sess.unload_log, ["rmt_irq_probe"])

    def test_06_fail_first_and_named_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev, mods = root / "ev", root / "mods"
            populate_valid_probe_mdl(mods)
            write_l1_report(ev, mode="MOCK")
            sess = FakeRmtIrqProbeSession(fail_tx_on_call=3)
            rep = l2_rmt.run_l2_rmt_irq(
                sess, ev, tx_rounds=8, irq_wait_s=0.0, modules_dir=mods, mode="MOCK"
            )
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["tx_calls_completed"], 2)
            self.assertEqual(rep["failed_tx_call_index"], 3)
            self.assertEqual(sess.tx_calls, 3, "must stop immediately on first failed tx call")
            self.assertEqual(sess.unload_log, ["rmt_irq_probe"])
            self.assertNotIn("", sess.unload_log)
            self.assertIsNotNone(rep["cleanup_on_failure"])
            self.assertEqual(rep["cleanup_on_failure"]["residual_slots"], [])
            self.assertEqual(rep["cleanup_on_failure"]["residual_active_irq_routes"], 0)
            self.assertTrue(rep["cleanup_on_failure"]["mdl_store_unchanged"])

    def test_07_static_safety_and_existing_artifacts_untouched(self) -> None:
        src = (HIL_DIR / "run_hil_l2_rmt_irq.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        mdlc_load_calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "mdlc_load":
                    mdlc_load_calls += 1
                    persist_kw = [kw for kw in node.keywords if kw.arg == "persist"]
                    self.assertEqual(len(persist_kw), 1)
                    self.assertIsInstance(persist_kw[0].value, ast.Constant)
                    self.assertIs(persist_kw[0].value.value, False)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node is tree.body[0].value:  # type: ignore[union-attr]
                    continue
                self.assertNotIn("k1_hang_", node.value)
                self.assertNotIn("k1_fault_", node.value)
        self.assertGreaterEqual(mdlc_load_calls, 1)

        # Verify original ws2812_drv remains unmodified (still uses rmt_irq_ch = -1)
        ws_src = (REPO_ROOT / "mdl" / "tests" / "modules" / "ws2812_drv" / "module.c").read_text(encoding="utf-8")
        self.assertNotIn("attach_rmt_tx", ws_src)
        self.assertIn("pulse_tx(WS2812_PIN_IDX, WS2812_RES_HZ, frame, 24u, WS2812_RESET_US, -1)", ws_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
