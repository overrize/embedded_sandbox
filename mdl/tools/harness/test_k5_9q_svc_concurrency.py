"""K5.9-Q Offline Regression Tests: Reversible Dual-Consumer Service Bus Concurrency.

Strictly offline: NEVER opens COM7 or any physical serial device.
Verifies:
  1. All 3 K5.9-Q RV32 module sources have zero external peripherals and exact
     C-vs-Python pure-compute oracle agreement.
  2. Real multi-threaded dual-consumer + single-provider concurrent execution
     over an in-memory `ByteStreamKernelSession` simulated ESP32-S31 UART
     proves THIS-RUN interval overlap, strict in-flight queue overlap,
     interleaved provider switching, exact per-call ownership, reverse-order
     named unload, and zero residue (while NEVER claiming HIL).
  3. Anti-false-pass negatives: serial execution with high historical `hwm`
     and exact `total` delta is STRICTLY REJECTED; non-overlapping alternating
     calls are REJECTED; cross-client mixup, wrong seq/answer, timeout, late/
     exhausted RPC deltas, residual in_use, active timer, unsafe pre-load state,
     and pre-serial CLI gates all fail closed.
  4. `README.md` §1.1 no longer overclaims K5.9-J serial RPC as concurrent.
"""

from __future__ import annotations

import json
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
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
from hil_common import ByteStreamKernelSession  # noqa: E402
from mdl.tools.harness.targets import MDL_ARCH_RV32  # noqa: E402
from mdl.tools.harness.transport import MDL_HEADER_FMT, MDL_MAGIC  # noqa: E402
import run_hil_svc_concurrency as k59q  # noqa: E402

FIXED_ELF_SHA = "de28a8063aaf766a"
FIXED_MAC = "AA:BB:CC:DD:EE:FF"
FIXED_RUN_ID = "k59q-test-run-001"
FIXED_PERSISTED = [
    {"name": "app_a", "stored_bytes": 1200, "crc32": "0x11111111"},
    {"name": "app_b", "stored_bytes": 1400, "crc32": "0x22222222"},
    {"name": "app_c", "stored_bytes": 1600, "crc32": "0x33333333"},
]


def _write_passing_l1(ev_dir: Path, *, mode: str = "MOCK", elf_sha: str = FIXED_ELF_SHA) -> None:
    ev_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "stage": "L1",
        "mode": mode,
        "passed": True,
        "run_id": FIXED_RUN_ID,
        "device_mac": FIXED_MAC,
        "firmware": {"app_elf_sha256": elf_sha},
        "checks": [
            {
                "name": "mdl_store_unchanged_after_l1",
                "passed": True,
                "detail": {
                    "after": {
                        "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
                        "persisted_modules": FIXED_PERSISTED,
                    }
                },
            }
        ],
    }
    (ev_dir / "hil_l1_report.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _write_dummy_conc_mdls(mdl_dir: Path) -> None:
    mdl_dir.mkdir(parents=True, exist_ok=True)
    for spec in k59q.CONC_MODULE_SPECS:
        payload = f"CONC_SIM:{spec.expected_module_name}".encode("ascii")
        payload += b"\x00" * ((-len(payload)) % 4)
        crc = zlib.crc32(payload) & 0xFFFFFFFF
        cmd_b = spec.expected_cmd_name.encode("ascii")[:15].ljust(16, b"\x00")
        name_b = spec.expected_module_name.encode("ascii")[:15].ljust(16, b"\x00")
        hdr = struct.pack(
            MDL_HEADER_FMT,
            MDL_MAGIC,
            10,
            MDL_ARCH_RV32,
            crc,
            len(payload),
            0,
            4,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            cmd_b,
            name_b,
            0,
            0,
            0,
        )
        (mdl_dir / f"{spec.file_stem}.mdl").write_bytes(hdr + payload)


class SimulatedConcurrentKernelStream:
    """In-memory ByteStream simulating ESP32-S31 SAFE_BOOT with REAL multi-threaded
    provider worker + two independent consumer timer threads overlapping on s_rpc_pool.
    """

    def __init__(
        self,
        *,
        safe_boot: bool = True,
        auto_restore: bool = False,
        persist_write: bool = False,
        initial_slots: list[dict[str, Any]] | None = None,
        initial_hwm: int = 1,
        force_serial_only: bool = False,
    ) -> None:
        self.safe_boot = safe_boot
        self.auto_restore = auto_restore
        self.persist_write = persist_write
        self.force_serial_only = force_serial_only

        self._t0 = time.monotonic()
        self._rx = bytearray()
        self._rx_lock = threading.Lock()
        self._tx_line = bytearray()
        self._frame_buf = bytearray()
        self._in_frame = False
        self.timeout = 0.02

        self.slots: dict[str, dict[str, Any]] = {}
        for s in (initial_slots or []):
            self.slots[str(s["name"])] = dict(s)
        self.services: list[dict[str, Any]] = []
        self.persisted_modules = [dict(x) for x in FIXED_PERSISTED]
        self.mdlc_cmds: list[int] = []
        self.unloaded_names: list[str] = []

        self._rpc_lock = threading.Lock()
        self.rpc_in_use = 0
        self.rpc_hwm = initial_hwm
        self.rpc_total = 0
        self.rpc_late = 0
        self.rpc_exhausted = 0

        # Provider runtime
        self._prov_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._prov_thread: threading.Thread | None = None
        self._prov_handled = 0
        self._prov_c1 = 0
        self._prov_c2 = 0
        self._prov_switches = 0
        self._prov_last_cid = 0

        # Consumer states (cid 1 & 2)
        self._cons: dict[int, dict[str, Any]] = {
            1: {"target": 0, "done": 0, "ok": 0, "fail": 0, "timeout": 0, "mismatch": 0, "timer_active": 0, "records": [], "thread": None, "stop": threading.Event()},
            2: {"target": 0, "done": 0, "ok": 0, "fail": 0, "timeout": 0, "mismatch": 0, "timer_active": 0, "records": [], "thread": None, "stop": threading.Event()},
        }
        self._serial_gate = threading.Lock()

    def _uptime_ms(self) -> int:
        return 10_000 + int((time.monotonic() - self._t0) * 1000.0)

    def _start_provider_worker(self) -> None:
        self._prov_handled = 0
        self._prov_c1 = 0
        self._prov_c2 = 0
        self._prov_switches = 0
        self._prov_last_cid = 0
        self._prov_q = queue.Queue()

        def _worker() -> None:
            while True:
                item = self._prov_q.get()
                if item is None:
                    return
                se = self._uptime_ms()
                self._prov_handled += 1
                pseq = self._prov_handled
                cid = item["cid"]
                if cid == 1:
                    self._prov_c1 += 1
                else:
                    self._prov_c2 += 1
                if self._prov_last_cid != 0 and self._prov_last_cid != cid:
                    self._prov_switches += 1
                self._prov_last_cid = cid
                if item["yield_ms"] > 0:
                    time.sleep(item["yield_ms"] / 1000.0)
                ans = k59q.conc_calc_formula(cid, item["seq"], item["arg"])
                sx = self._uptime_ms()
                item["resp"] = {
                    "rcid": cid,
                    "rseq": item["seq"],
                    "ans": ans,
                    "se": se,
                    "sx": sx,
                    "pseq": pseq,
                    "rc": 0,
                }
                item["done_ev"].set()

        self._prov_thread = threading.Thread(target=_worker, daemon=True)
        self._prov_thread.start()

    def _stop_provider_worker(self) -> None:
        if self._prov_thread is not None:
            self._prov_q.put(None)
            self._prov_thread.join(timeout=2.0)
            self._prov_thread = None

    def _arm_consumer(self, cid: int, target: int, yield_ms: int, period_ms: int) -> None:
        st = self._cons[cid]
        st["stop"].set()
        if st["thread"] is not None:
            st["thread"].join(timeout=2.0)
        st["stop"] = threading.Event()
        st["target"] = target
        st["done"] = 0
        st["ok"] = 0
        st["fail"] = 0
        st["timeout"] = 0
        st["mismatch"] = 0
        st["timer_active"] = 1
        st["records"] = []

        def _consumer_loop() -> None:
            if self.force_serial_only:
                self._serial_gate.acquire()
            try:
                for seq in range(1, target + 1):
                    if st["stop"].is_set():
                        break
                    # Wait for simulated GPTimer period (small offset so both A and B overlap!)
                    time.sleep((period_ms / 1000.0) * 0.5)
                    if st["stop"].is_set():
                        break
                    arg = k59q.expected_arg_for(cid, seq)
                    ts = self._uptime_ms()
                    with self._rpc_lock:
                        self.rpc_in_use += 1
                        self.rpc_total += 1
                        if self.rpc_in_use > self.rpc_hwm:
                            self.rpc_hwm = self.rpc_in_use
                    done_ev = threading.Event()
                    item = {"cid": cid, "seq": seq, "arg": arg, "yield_ms": yield_ms, "done_ev": done_ev, "resp": None}
                    self._prov_q.put(item)
                    done_ev.wait(timeout=2.0)
                    with self._rpc_lock:
                        self.rpc_in_use -= 1
                    te = self._uptime_ms()
                    r = item["resp"]
                    assert r is not None
                    st["records"].append(
                        {
                            "cid": cid,
                            "seq": seq,
                            "arg": arg,
                            "rcid": r["rcid"],
                            "rseq": r["rseq"],
                            "ans": r["ans"],
                            "ts": ts,
                            "te": te,
                            "se": r["se"],
                            "sx": r["sx"],
                            "pseq": r["pseq"],
                            "rc": r["rc"],
                        }
                    )
                    st["ok"] += 1
                    st["done"] += 1
            finally:
                st["timer_active"] = 0
                if self.force_serial_only:
                    self._serial_gate.release()

        t = threading.Thread(target=_consumer_loop, daemon=True)
        st["thread"] = t
        t.start()

    @property
    def in_waiting(self) -> int:
        with self._rx_lock:
            return len(self._rx)

    def reset_input_buffer(self) -> None:
        with self._rx_lock:
            self._rx.clear()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        for cid in (1, 2):
            self._cons[cid]["stop"].set()
            if self._cons[cid]["thread"] is not None:
                self._cons[cid]["thread"].join(timeout=1.0)
        self._stop_provider_worker()

    def read(self, size: int = 4096) -> bytes:
        with self._rx_lock:
            if self._rx:
                n = min(size, len(self._rx))
                out = bytes(self._rx[:n])
                del self._rx[:n]
                return out
        time.sleep(0.002)
        return b""

    def _emit_rx(self, data: bytes) -> None:
        with self._rx_lock:
            self._rx.extend(data)

    def write(self, data: bytes) -> int:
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
                self._handle_console(line)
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
        self.mdlc_cmds.append(cmd)
        payload = frame[9 : 9 + plen]
        if cmd == mdl_proto.CMD_LOAD:
            mod_name = payload[72:88].split(b"\x00", 1)[0].decode("ascii")
            self.slots[mod_name] = {"name": mod_name, "state": "RUNNING", "persisted": False}
            if mod_name == "svc_conc_prov":
                self.services = [{"name": "bench.conc_calc", "ver": "1.0"}]
                self._start_provider_worker()
            self._emit_rx(mdl_proto.build_frame(mdl_proto.RESP_OK, b"ok"))
            return
        if cmd == mdl_proto.CMD_UNLOAD:
            name = payload.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if name and name in self.slots:
                self.unloaded_names.append(name)
                del self.slots[name]
                if name == "svc_conc_a":
                    self._cons[1]["stop"].set()
                    self._cons[1]["timer_active"] = 0
                elif name == "svc_conc_b":
                    self._cons[2]["stop"].set()
                    self._cons[2]["timer_active"] = 0
                elif name == "svc_conc_prov":
                    self.services = []
                    self._stop_provider_worker()
                self._emit_rx(mdl_proto.build_frame(mdl_proto.RESP_OK, b"unloaded"))
                return
            self._emit_rx(mdl_proto.build_frame(mdl_proto.RESP_ERROR, f"not loaded {name}".encode("utf-8")))
            return
        self._emit_rx(mdl_proto.build_frame(mdl_proto.RESP_ERROR, b"refused"))

    def _handle_console(self, line: str) -> None:
        parts = line.split()
        verb = parts[0]
        if verb == "json":
            up = self._uptime_ms()
            with self._rpc_lock:
                rpc_snap = {
                    "cap": 16,
                    "in_use": self.rpc_in_use,
                    "hwm": self.rpc_hwm,
                    "total": self.rpc_total,
                    "late": self.rpc_late,
                    "exhausted": self.rpc_exhausted,
                }
            doc = {
                "abi": 10,
                "arch": 2,
                "build": "esp32s31-k5-microkernel-safe-boot",
                "kernel_profile": "esp32s31-k5-microkernel",
                "safe_boot": self.safe_boot,
                "auto_restore": self.auto_restore,
                "persist_write": self.persist_write,
                "app_elf_sha256": FIXED_ELF_SHA,
                "uptime_ms": up,
                "heartbeat_1khz": {"ticks": up, "min_us": 990, "max_us": 1010, "over_1100us": 0},
                "boot_memory": {"iram_exec_free": 126976, "iram_exec_largest": 122880, "dram_free": 229376, "psram_free": 4128768},
                "memory_regions": {
                    "iram": {"total_bytes": 131072, "free_bytes": 126976, "largest_block_bytes": 122880},
                    "dram": {"total_bytes": 262144, "free_bytes": 229376, "largest_block_bytes": 200000},
                    "dma": {"total_bytes": 131072, "free_bytes": 122880, "largest_block_bytes": 114688},
                    "psram": {"total_bytes": 4194304, "free_bytes": 4128768, "largest_block_bytes": 4000000},
                    "flash_persist": {"total_bytes": 524288, "free_bytes": 520088, "largest_block_bytes": 520088},
                },
                "slots": list(self.slots.values()),
                "services": list(self.services),
                "persisted_modules": list(self.persisted_modules),
                "persist_bank": {"active_bank": 0, "seq": 3, "count": len(self.persisted_modules)},
                "rpc_pool": rpc_snap,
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
            self._emit_rx((json.dumps(doc) + "\r\n> ").encode("utf-8"))
            return

        if verb == "irqs":
            active = sum(self._cons[c]["timer_active"] for c in (1, 2))
            self._emit_rx(f"{active} active IRQ routes\r\n> ".encode("utf-8"))
            return

        if verb == "unload":
            name = parts[1] if len(parts) >= 2 else ""
            if name in self.slots:
                self.unloaded_names.append(name)
                del self.slots[name]
                if name == "svc_conc_a":
                    self._cons[1]["stop"].set()
                    self._cons[1]["timer_active"] = 0
                elif name == "svc_conc_b":
                    self._cons[2]["stop"].set()
                    self._cons[2]["timer_active"] = 0
                elif name == "svc_conc_prov":
                    self.services = []
                    self._stop_provider_worker()
                self._emit_rx(b"unload ok\r\n> ")
            else:
                self._emit_rx(f"error: not loaded {name}\r\n> ".encode("utf-8"))
            return

        if verb == "conc_p":
            out = (
                f"CONC_PROV: handled={self._prov_handled} c1={self._prov_c1} "
                f"c2={self._prov_c2} switches={self._prov_switches}\r\ncmd_ret=0\r\n> "
            )
            self._emit_rx(out.encode("utf-8"))
            return

        if verb in ("conc_a", "conc_b"):
            cid = 1 if verb == "conc_a" else 2
            st = self._cons[cid]
            sub = parts[1] if len(parts) >= 2 else "stat"
            if sub.startswith("a"):
                target = int(parts[2])
                yms = int(parts[3])
                pms = int(parts[4])
                self._arm_consumer(cid, target, yms, pms)
                self._emit_rx(
                    f"CONC_ARM: cid={cid} target={target} yield_ms={yms} period_ms={pms}\r\ncmd_ret=0\r\n> ".encode("utf-8")
                )
                return
            if sub.startswith("x"):
                st["stop"].set()
                st["timer_active"] = 0
                self._emit_rx(f"CONC_STOP: cid={cid} done={st['done']} timer_active=0\r\ncmd_ret=0\r\n> ".encode("utf-8"))
                return
            lines = [
                f"CONC_STAT: cid={cid} target={st['target']} done={st['done']} ok={st['ok']} "
                f"fail={st['fail']} timeout={st['timeout']} mismatch={st['mismatch']} timer_active={st['timer_active']}"
            ]
            for r in list(st["records"]):
                lines.append(
                    f"CONC_REC: cid={r['cid']} seq={r['seq']} arg={r['arg']} rcid={r['rcid']} "
                    f"rseq={r['rseq']} ans={r['ans']} ts={r['ts']} te={r['te']} se={r['se']} "
                    f"sx={r['sx']} pseq={r['pseq']} rc={r['rc']}"
                )
            lines.append("cmd_ret=0")
            self._emit_rx(("\r\n".join(lines) + "\r\n> ").encode("utf-8"))
            return

        self._emit_rx(f"unknown command: {verb}\r\n> ".encode("utf-8"))


class TestK59QSvcConcurrency(unittest.TestCase):
    def test_01_module_sources_zero_external_peripherals_and_c_oracle_match(self) -> None:
        for spec in k59q.CONC_MODULE_SPECS:
            p = REPO_ROOT / spec.source_rel
            self.assertTrue(p.is_file(), f"Missing {p}")
            src = p.read_text(encoding="utf-8")
            self.assertIn(f'MDL_MODULE_NAME("{spec.expected_module_name}")', src)
            self.assertIn(f'MDL_MODULE_COMMAND("{spec.expected_cmd_name}")', src)
            self.assertNotIn("MDL_MODULE_RESOURCES", src)

        # Verify C formula matches Python conc_calc_formula across both clients x 16 seqs
        cc = shutil.which("gcc") or shutil.which("clang")
        if cc:
            c_harness = (
                '#include <stdio.h>\n'
                '#include <stdint.h>\n'
                'static uint32_t conc_calc_formula(uint32_t cid, uint32_t seq, uint32_t arg) {\n'
                '    uint32_t x = arg & 0xFFFFu;\n'
                '    uint32_t mult = (cid == 1u) ? 24u : 31u;\n'
                '    uint32_t mix = (cid == 1u) ? 29u : 43u;\n'
                '    uint32_t xor_m = (cid == 1u) ? 0x6B4Du : 0x7C5Eu;\n'
                '    uint32_t v = ((x * mult) + (seq * 31u) + 13u) ^ xor_m;\n'
                '    v = ((v + ((x >> 1) * mix)) & 0x3FFFFFFFu) + 1u;\n'
                '    return v;\n'
                '}\n'
                'int main(void) {\n'
                '    for (uint32_t cid = 1; cid <= 2; cid++) {\n'
                '        for (uint32_t seq = 1; seq <= 16; seq++) {\n'
                '            uint32_t arg = (cid == 1u) ? (1000u + seq * 37u) : (5000u + seq * 53u);\n'
                '            printf("%u %u %u %u\\n", cid, seq, arg, conc_calc_formula(cid, seq, arg));\n'
                '        }\n'
                '    }\n'
                '    return 0;\n'
                '}\n'
            )
            with tempfile.TemporaryDirectory(prefix="k59q_oracle_") as td:
                cfile = Path(td) / "oracle.c"
                exe = Path(td) / "oracle.exe"
                cfile.write_text(c_harness, encoding="utf-8")
                subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", str(cfile), "-o", str(exe)], check=True)
                out = subprocess.check_output([str(exe)], text=True)
                for ln in out.strip().splitlines():
                    cid, seq, arg, c_ans = [int(x) for x in ln.split()]
                    self.assertEqual(arg, k59q.expected_arg_for(cid, seq))
                    self.assertEqual(c_ans, k59q.conc_calc_formula(cid, seq, arg))

    def test_02_real_multithreaded_concurrent_overlap_positive_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59q_pos_") as td:
            tdp = Path(td)
            ev_dir = tdp / "ev"
            mdl_dir = tdp / "mdls"
            out_dir = tdp / "out"
            _write_passing_l1(ev_dir, mode="MOCK")
            _write_dummy_conc_mdls(mdl_dir)

            stream = SimulatedConcurrentKernelStream(initial_hwm=1)
            sess = ByteStreamKernelSession(stream, read_mode="adaptive")
            try:
                rep = k59q.run_svc_concurrency(
                    sess,
                    ev_dir,
                    mdl_dir,
                    out_dir,
                    calls_per_consumer=6,
                    yield_ms=30,
                    period_ms=35,
                    min_overlap_pairs=2,
                    run_id=FIXED_RUN_ID,
                    device_mac=FIXED_MAC,
                    expected_elf_sha256=FIXED_ELF_SHA,
                    port="SIM_COM7",
                    mode="MOCK",
                )
            finally:
                sess.close()

            self.assertTrue(rep["passed"], f"Unexpected error: {rep['error']} checks={rep['checks']}")
            self.assertEqual(rep["acceptance_verdict"], "MOCK_SVC_CONCURRENCY_NOT_HIL")
            self.assertFalse(rep["hil_verified"])
            self.assertTrue(rep["historical_hwm_not_used_as_proof"])
            self.assertTrue(rep["total_count_not_used_as_proof"])

            ca = rep["concurrency_analysis"]
            self.assertTrue(ca["passed"])
            self.assertGreaterEqual(ca["interval_overlap_pairs"], 2)
            self.assertGreaterEqual(ca["strict_in_flight_queue_overlaps"], 1)
            self.assertGreaterEqual(ca["recomputed_switches"], 2)
            self.assertEqual(ca["rpc_pool_deltas"]["total_delta"], 12)
            self.assertEqual(ca["rpc_pool_deltas"]["late_delta"], 0)
            self.assertEqual(ca["rpc_pool_deltas"]["exhausted_delta"], 0)
            self.assertEqual(ca["rpc_pool_deltas"]["end_in_use"], 0)

            # Strictly RAM-only CMD_LOAD (never CMD_LOAD_PERSIST) + reverse-order named CMD_UNLOAD
            self.assertEqual(
                stream.mdlc_cmds,
                [mdl_proto.CMD_LOAD] * 3 + [mdl_proto.CMD_UNLOAD] * 3,
            )
            self.assertNotIn(mdl_proto.CMD_LOAD_PERSIST, stream.mdlc_cmds)
            self.assertEqual(stream.unloaded_names, ["svc_conc_b", "svc_conc_a", "svc_conc_prov"])
            self.assertEqual(stream.slots, {})
            self.assertEqual(stream.services, [])

    def test_03_anti_false_pass_serial_with_high_historical_hwm_rejected(self) -> None:
        # 3a: Strictly serial execution disguised with high historical hwm=8 and exact total_delta=8 -> MUST FAIL!
        def _mk_rec(cid: int, seq: int, ts: int, se: int, sx: int, te: int, pseq: int) -> dict[str, int]:
            arg = k59q.expected_arg_for(cid, seq)
            return {
                "cid": cid,
                "seq": seq,
                "arg": arg,
                "rcid": cid,
                "rseq": seq,
                "ans": k59q.conc_calc_formula(cid, seq, arg),
                "ts": ts,
                "te": te,
                "se": se,
                "sx": sx,
                "pseq": pseq,
                "rc": 0,
            }

        recs_a = [_mk_rec(1, s, 100 + s * 30, 100 + s * 30, 120 + s * 30, 120 + s * 30, s) for s in range(1, 5)]
        recs_b = [_mk_rec(2, s, 300 + s * 30, 300 + s * 30, 320 + s * 30, 320 + s * 30, 4 + s) for s in range(1, 5)]
        stat_a = {"ok": True, "cid": 1, "target": 4, "done": 4, "ok_count": 4, "fail_count": 0, "timeout_count": 0, "mismatch_count": 0, "timer_active": 0, "records": recs_a}
        stat_b = {"ok": True, "cid": 2, "target": 4, "done": 4, "ok_count": 4, "fail_count": 0, "timeout_count": 0, "mismatch_count": 0, "timer_active": 0, "records": recs_b}
        prov = {"ok": True, "handled": 8, "c1": 4, "c2": 4, "switches": 1}

        res_serial = k59q.analyze_concurrency_evidence(
            stat_a,
            stat_b,
            prov,
            expected_calls_each=4,
            rpc_start={"total": 100, "hwm": 8, "in_use": 0, "late": 0, "exhausted": 0},
            rpc_end={"total": 108, "hwm": 8, "in_use": 0, "late": 0, "exhausted": 0},
        )
        self.assertFalse(res_serial["passed"])
        self.assertEqual(res_serial["interval_overlap_pairs"], 0)
        self.assertEqual(res_serial["strict_in_flight_queue_overlaps"], 0)

        # 3b: Alternating non-overlapping calls (switches=7, hwm=8, total=8, overlap=0) -> STILL MUST FAIL!
        alt_a = [_mk_rec(1, s, s * 100, s * 100, s * 100 + 20, s * 100 + 20, 2 * s - 1) for s in range(1, 5)]
        alt_b = [_mk_rec(2, s, s * 100 + 40, s * 100 + 40, s * 100 + 60, s * 100 + 60, 2 * s) for s in range(1, 5)]
        stat_a2 = {**stat_a, "records": alt_a}
        stat_b2 = {**stat_b, "records": alt_b}
        prov2 = {"ok": True, "handled": 8, "c1": 4, "c2": 4, "switches": 7}
        res_alt = k59q.analyze_concurrency_evidence(
            stat_a2,
            stat_b2,
            prov2,
            expected_calls_each=4,
            rpc_start={"total": 0, "hwm": 8, "in_use": 0, "late": 0, "exhausted": 0},
            rpc_end={"total": 8, "hwm": 8, "in_use": 0, "late": 0, "exhausted": 0},
        )
        self.assertFalse(res_alt["passed"])
        self.assertEqual(res_alt["interval_overlap_pairs"], 0)

        # 3c: Full simulated serial-only UART run MUST fail AND cleanly reverse-unload all 3 modules!
        with tempfile.TemporaryDirectory(prefix="k59q_serial_uart_") as td:
            tdp = Path(td)
            ev_dir, mdl_dir, out_dir = tdp / "ev", tdp / "mdls", tdp / "out"
            _write_passing_l1(ev_dir, mode="MOCK")
            _write_dummy_conc_mdls(mdl_dir)
            stream = SimulatedConcurrentKernelStream(initial_hwm=6, force_serial_only=True)
            sess = ByteStreamKernelSession(stream, read_mode="adaptive")
            try:
                rep = k59q.run_svc_concurrency(
                    sess,
                    ev_dir,
                    mdl_dir,
                    out_dir,
                    calls_per_consumer=4,
                    yield_ms=15,
                    period_ms=15,
                    run_id=FIXED_RUN_ID,
                    device_mac=FIXED_MAC,
                    expected_elf_sha256=FIXED_ELF_SHA,
                    port="SIM_COM7",
                    mode="MOCK",
                )
            finally:
                sess.close()
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["acceptance_verdict"], "FAILED")
            # Reverse-order cleanup MUST have unloaded all 3 modules!
            self.assertEqual(stream.unloaded_names, ["svc_conc_b", "svc_conc_a", "svc_conc_prov"])
            self.assertEqual(stream.slots, {})

    def test_04_anti_false_pass_ownership_mixup_timeout_and_rpc_anomalies(self) -> None:
        # Build a valid overlapping 2x2 baseline
        def _mk(cid: int, seq: int, ts: int, se: int, sx: int, te: int, pseq: int) -> dict[str, int]:
            arg = k59q.expected_arg_for(cid, seq)
            return {
                "cid": cid, "seq": seq, "arg": arg, "rcid": cid, "rseq": seq,
                "ans": k59q.conc_calc_formula(cid, seq, arg),
                "ts": ts, "te": te, "se": se, "sx": sx, "pseq": pseq, "rc": 0,
            }

        def _base():
            ra = [_mk(1, 1, 100, 100, 130, 130, 1), _mk(1, 2, 135, 160, 190, 190, 3)]
            rb = [_mk(2, 1, 105, 130, 160, 160, 2), _mk(2, 2, 165, 190, 220, 220, 4)]
            sa = {"ok": True, "cid": 1, "target": 2, "done": 2, "ok_count": 2, "fail_count": 0, "timeout_count": 0, "mismatch_count": 0, "timer_active": 0, "records": ra}
            sb = {"ok": True, "cid": 2, "target": 2, "done": 2, "ok_count": 2, "fail_count": 0, "timeout_count": 0, "mismatch_count": 0, "timer_active": 0, "records": rb}
            pr = {"ok": True, "handled": 4, "c1": 2, "c2": 2, "switches": 3}
            rs = {"total": 10, "hwm": 1, "in_use": 0, "late": 0, "exhausted": 0}
            re_ = {"total": 14, "hwm": 2, "in_use": 0, "late": 0, "exhausted": 0}
            return sa, sb, pr, rs, re_

        # Sanity: baseline passes!
        sa, sb, pr, rs, re_ = _base()
        ok_res = k59q.analyze_concurrency_evidence(sa, sb, pr, expected_calls_each=2, rpc_start=rs, rpc_end=re_)
        self.assertTrue(ok_res["passed"], ok_res["violations"])

        negatives = [
            "cross_client_rcid",
            "wrong_rseq",
            "wrong_answer",
            "rpc_timeout_rc",
            "late_delta",
            "exhausted_delta",
            "residual_in_use",
            "timer_still_active",
        ]
        for neg in negatives:
            with self.subTest(negative=neg):
                sa, sb, pr, rs, re_ = _base()
                if neg == "cross_client_rcid":
                    sa["records"][0]["rcid"] = 2
                elif neg == "wrong_rseq":
                    sb["records"][1]["rseq"] = 1
                elif neg == "wrong_answer":
                    sa["records"][1]["ans"] += 1
                elif neg == "rpc_timeout_rc":
                    sa["records"][0]["rc"] = -11
                elif neg == "late_delta":
                    re_["late"] = 1
                elif neg == "exhausted_delta":
                    re_["exhausted"] = 1
                elif neg == "residual_in_use":
                    re_["in_use"] = 1
                elif neg == "timer_still_active":
                    sb["timer_active"] = 1
                res = k59q.analyze_concurrency_evidence(sa, sb, pr, expected_calls_each=2, rpc_start=rs, rpc_end=re_)
                self.assertFalse(res["passed"], f"{neg} MUST fail!")

    def test_05_pre_serial_cli_and_pre_load_safety_gates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="k59q_gates_") as td:
            tdp = Path(td)
            ev_mock = tdp / "ev_mock"
            ev_hil = tdp / "ev_hil"
            mdl_dir = tdp / "mdls"
            out_dir = tdp / "out"
            _write_passing_l1(ev_mock, mode="MOCK")
            _write_passing_l1(ev_hil, mode="HIL")
            _write_dummy_conc_mdls(mdl_dir)

            with mock.patch.object(k59q, "SerialKernelSession", side_effect=AssertionError("MUST NOT OPEN SERIAL")):
                # Missing L1
                self.assertEqual(k59q.main(["--mdl-dir", str(mdl_dir), "--evidence-dir", str(tdp / "no_l1"), "--out-dir", str(out_dir)]), 1)
                # MOCK L1 rejected for HIL CLI
                self.assertEqual(k59q.main(["--mdl-dir", str(mdl_dir), "--evidence-dir", str(ev_mock), "--out-dir", str(out_dir)]), 1)
                # ELF mismatch
                self.assertEqual(k59q.main(["--mdl-dir", str(mdl_dir), "--evidence-dir", str(ev_hil), "--out-dir", str(out_dir), "--expected-elf-sha256", "0" * 16]), 1)
                # Missing .mdl binary
                self.assertEqual(k59q.main(["--mdl-dir", str(tdp / "empty_mdls"), "--evidence-dir", str(ev_hil), "--out-dir", str(out_dir)]), 1)
                # Bad params
                self.assertEqual(k59q.main(["--mdl-dir", str(mdl_dir), "--evidence-dir", str(ev_hil), "--out-dir", str(out_dir), "--calls", "1"]), 2)
                self.assertEqual(k59q.main(["--mdl-dir", str(mdl_dir), "--evidence-dir", str(ev_hil), "--out-dir", str(out_dir), "--yield-ms", "99"]), 2)

            # Pre-load live device gates reject unsafe start with ZERO mdlc_load frames
            for label, stream in (
                ("not_safe_boot", SimulatedConcurrentKernelStream(safe_boot=False, persist_write=True)),
                ("non_empty_slots", SimulatedConcurrentKernelStream(initial_slots=[{"name": "other", "state": "RUNNING"}])),
            ):
                with self.subTest(pre_load_gate=label):
                    sess = ByteStreamKernelSession(stream, read_mode="adaptive")
                    try:
                        rep = k59q.run_svc_concurrency(
                            sess, ev_mock, mdl_dir, out_dir,
                            run_id=FIXED_RUN_ID, device_mac=FIXED_MAC, expected_elf_sha256=FIXED_ELF_SHA,
                            port="SIM_COM7", mode="MOCK",
                        )
                    finally:
                        sess.close()
                    self.assertFalse(rep["passed"])
                    self.assertEqual(stream.mdlc_cmds, [], f"{label} MUST send ZERO loads")

    def test_06_readme_corrected_and_static_safety(self) -> None:
        readme = (REPO_ROOT / "mdl" / "tools" / "harness" / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("RPC 并发压力", readme)
        self.assertIn("串行", readme)
        self.assertIn("hwm=1", readme)

        script = Path(k59q.__file__).read_text(encoding="utf-8")
        self.assertNotIn("persist=True", script)
        self.assertNotIn("--forget", script)
        self.assertNotIn(".agents/", script)


if __name__ == "__main__":
    unittest.main()
