"""K5.6-E / K5.7-B Offline Unit Tests for Staged HIL Acceptance Scripts (L0/L1/L2/L3).

Uses a deterministic in-memory MockKernelSession (ZERO COM7 / serial access)
emitting authentic firmware console formats and strict JSON schema.
"""

from __future__ import annotations

import hashlib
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
SAFE_BOOT_DIR = REPO_ROOT / "docs" / "safe_boot"
sys.path.insert(0, str(HIL_DIR))
sys.path.insert(0, str(SAFE_BOOT_DIR))

import mdb1_verify  # noqa: E402
from hil_common import AUTHORIZED_BACKUP_REGIONS  # noqa: E402
from run_hil_l0 import run_l0  # noqa: E402
from run_hil_l1 import run_l1  # noqa: E402
from run_hil_l2 import run_l2  # noqa: E402
from run_hil_l3 import run_l3  # noqa: E402
from run_hil_suite import run_staged_suite  # noqa: E402

AUTH_ELF_SHA = "deadbeef12345678"
TEST_MAC = "aa:bb:cc:dd:ee:ff"


def make_stub_mdl(name: str, payload: bytes | None = None) -> bytes:
    if payload is None:
        payload = (b"\x13\x00\x00\x00" * 4) + name.encode("ascii")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(96)
    struct.pack_into("<IHHI", hdr, 0, 0x304C444D, 10, 2, crc)
    nb = name.encode("ascii")[:15]
    hdr[72 : 72 + len(nb)] = nb
    return bytes(hdr) + payload


def _build_mdb1_bank(seq: int, modules: list[bytes]) -> bytes:
    body = bytearray()
    for img in modules:
        body += struct.pack("<I", len(img))
        body += img
        pad = ((len(img) + 3) & ~3) - len(img)
        body += b"\x00" * pad
    crc = zlib.crc32(body) & 0xFFFFFFFF
    hdr = struct.pack("<5I", mdb1_verify.BANK_MAGIC, seq, len(modules), len(body), crc)
    bank = bytearray(b"\xff" * mdb1_verify.BANK_SIZE)
    bank[: len(hdr)] = hdr
    bank[len(hdr) : len(hdr) + len(body)] = body
    return bytes(bank)


def _default_persisted_mdl_images() -> list[tuple[str, bytes]]:
    return [
        ("app_handwrite", make_stub_mdl("app_handwrite", b"\x11\x22\x33\x44" * 16)),
        ("app_rgb_lab", make_stub_mdl("app_rgb_lab", b"\x55\x66\x77\x88" * 12)),
        ("smart_pad", make_stub_mdl("smart_pad", b"\x99\xAA\xBB\xCC" * 20)),
    ]


def default_persisted_modules_meta() -> list[dict[str, Any]]:
    out = []
    for name, img in _default_persisted_mdl_images():
        crc = struct.unpack_from("<I", img, 8)[0]
        out.append({"name": name, "stored_bytes": len(img), "crc32": f"0x{crc:08X}"})
    return out


def write_mock_backup_manifest(
    dirpath: Path,
    *,
    mac: str = TEST_MAC,
    seq: int = 3,
    crc_handwrite: str | None = None,
    with_utf8_bom: bool = False,
    ref_pt_out: Path | None = None,
) -> Path:
    """Create a production-format backup directory (5 region files + mdb1_verification.json + manifest)
    anchored to an isolated 3072B trusted reference partition table written to `ref_pt_out`
    (defaults to `dirpath / 'trusted_ref_partition_table.bin'`).
    """
    images = _default_persisted_mdl_images()
    if crc_handwrite is not None:
        # Produce an authentic different payload for app_handwrite so binary, mdb1 report, and manifest stay consistent
        # while differing from MockKernelSession's device readback CRC!
        images = [
            ("app_handwrite", make_stub_mdl("app_handwrite", b"\xDE\xAD\xBE\xEF" * 16)),
            images[1],
            images[2],
        ]

    b0 = _build_mdb1_bank(seq, [img for _, img in images])
    b1 = b"\xff" * mdb1_verify.BANK_SIZE
    store_bytes = b0 + b1

    ref_pt_bytes = b"\xAA\x50" + bytes((i * 17 + 3) & 0xFF for i in range(3070))
    ref_path = ref_pt_out if ref_pt_out is not None else (dirpath / "trusted_ref_partition_table.bin")
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    ref_path.write_bytes(ref_pt_bytes)

    region_files = {
        "bootloader": ("bootloader_0x2000.bin", b"\xAA" * AUTHORIZED_BACKUP_REGIONS["bootloader"]["size"]),
        "partition_table": (
            "partition_table_0x8000.bin",
            ref_pt_bytes + b"\xFF" * (AUTHORIZED_BACKUP_REGIONS["partition_table"]["size"] - len(ref_pt_bytes)),
        ),
        "nvs": ("nvs_0x9000.bin", b"\xFF" * AUTHORIZED_BACKUP_REGIONS["nvs"]["size"]),
        "factory": ("factory_0x10000.bin", b"\xE9\x04\x02\x30" + b"\x00" * (AUTHORIZED_BACKUP_REGIONS["factory"]["size"] - 4)),
        "mdl_store": ("mdl_store_0x190000.bin", store_bytes),
    }

    regions_entries = []
    for rname, spec in AUTHORIZED_BACKUP_REGIONS.items():
        fname, rdata = region_files[rname]
        rpath = dirpath / fname
        rpath.write_bytes(rdata)
        regions_entries.append(
            {
                "name": rname,
                "offset": f"0x{spec['offset']:X}",
                "end": f"0x{spec['offset'] + spec['size']:X}",
                "size": spec["size"],
                "file": fname,
                "sha256": hashlib.sha256(rdata).hexdigest(),
            }
        )

    store_path = dirpath / "mdl_store_0x190000.bin"
    mdb1 = mdb1_verify.verify_mdl_store(store_path)
    assert mdb1["ok"], mdb1
    (dirpath / "mdb1_verification.json").write_text(
        json.dumps(mdb1, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    ref_pt_sha = hashlib.sha256(region_files["partition_table"][1][:3072]).hexdigest()
    manifest = {
        "schema_version": "k5.7-d-v1",
        "timestamp_utc": "2026-12-18T00:00:00Z",
        "device_identity": {"chip": "ESP32-S31", "mac": mac, "port": "COM7"},
        "partition_table_verified": True,
        "ref_partition_table_sha256": ref_pt_sha,
        "mdb1_verified": True,
        "mdb1_summary": {
            "active_bank": mdb1["active_bank"],
            "active_seq": mdb1["active_seq"],
            "active_count": mdb1["active_count"],
            "modules": mdb1["active_module_names"],
        },
        "regions": regions_entries,
    }
    p = dirpath / "backup_sha256_manifest.json"
    enc = "utf-8-sig" if with_utf8_bom else "utf-8"
    p.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding=enc)
    return p


class MockKernelSession:
    """In-memory behavioral twin of esp32s31_kernel SAFE_BOOT matching exact output formats."""

    def __init__(
        self,
        *,
        safe_boot: bool = True,
        l3_triggers_reset: bool = False,
        elf_sha: str = AUTH_ELF_SHA,
    ) -> None:
        self.safe_boot = safe_boot
        self.l3_triggers_reset = l3_triggers_reset
        self.elf_sha = elf_sha
        self.uptime_ms = 5000
        self.hb_ticks = 1000
        self.slots: dict[str, dict[str, Any]] = {}
        self.services: dict[str, dict[str, Any]] = {}
        self.svc_gen = 0
        self.timer_hw_isr = 0
        self.rmt_hw_isr = 0
        self.rpc_total = 0
        self.fault: dict[str, Any] | None = None
        self.mdlc_load_calls = 0
        self.persisted_modules = default_persisted_modules_meta()

    def close(self) -> None:
        pass

    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]:
        return {"slot_state": 0, "fault_pc": 0, "fault_text_offset": None}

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
            "app_elf_sha256": self.elf_sha,
            "uptime_ms": self.uptime_ms,
            "heartbeat_1khz": {"ticks": self.hb_ticks, "min_us": 998, "max_us": 1004, "over_1100us": 0},
            "boot_memory": {"iram_exec_free": 180000, "iram_exec_largest": 140000, "dram_free": 200000, "psram_free": 16000000},
            "memory_regions": {
                "iram": {"total_bytes": 300000, "used_bytes": 120000, "free_bytes": 180000, "largest_block_bytes": 140000},
                "dram": {"total_bytes": 350000, "used_bytes": 150000, "free_bytes": 200000, "largest_block_bytes": 150000},
                "dma": {"total_bytes": 200000, "used_bytes": 50000, "free_bytes": 150000, "largest_block_bytes": 120000},
                "psram": {"total_bytes": 16777216, "used_bytes": 100000, "free_bytes": 16677216, "largest_block_bytes": 16000000},
                "flash_persist": {"total_bytes": 131072, "used_bytes": 34700, "free_bytes": 96372, "largest_block_bytes": 96372},
            },
            "slots": list(self.slots.values()),
            "persisted_modules": list(self.persisted_modules),
            "persist_bank": {"active_bank": 0, "seq": 3, "count": 3},
            "services": list(self.services.values()),
            "rpc_pool": {"cap": 16, "in_use": 0, "hwm": 1, "total": self.rpc_total, "late": 0, "exhausted": 0},
            "deferred_reclaim": {
                "cap": 32,
                "pending": 0,
                "reserved": 0,
                "in_slot_retiring": 0,
                "total": 0,
                "recovered": 0,
                "overflows": 0,
                "items": [],
            },
            "fault": self.fault,
        }

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        c = cmd.strip()
        if c == "mem":
            return (
                "iram_exec: free=180000B largest=140000B total=300000B (boot_free=180000B boot_largest=140000B)\r\n"
                "dram: free=200000B largest=150000B total=350000B | dma: free=150000B largest=120000B\r\n"
                "psram: free=16677216B largest=16000000B total=16777216B | flash_persist: free=96372B used=34700B total=131072B\r\n> "
            )
        if c == "slots":
            lines = []
            for idx, (nm, info) in enumerate(self.slots.items()):
                st = info.get("state", "RUNNING")
                lines.append(
                    f"slot[{idx}] {nm:<16s} state={st:<7s} task=1 cmd={'-':<12s} text=0x40810000 alloc=512B"
                )
            lines.append(
                f"{len(self.slots)} active modules | deferred_reclaim=0/32 (in_slot_retiring=0) "
                f"| Flash: 34700/131072B ({len(self.persisted_modules)} persisted)"
            )
            return "\r\n".join(lines) + "\r\n> "
        if c == "services":
            return f"{len(self.services)} active services\r\n> "
        if c == "hb":
            return f"hb_1khz: ticks={self.hb_ticks} min=998us max=1004us over_1100us=0\r\n> "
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
        if c == "k01" or c.startswith("k01 "):
            parts = c.split()
            trials = 100
            if len(parts) >= 2:
                try:
                    req = int(parts[1], 10)
                    if 4 <= req <= 200:
                        trials = req
                except ValueError:
                    pass
            return (
                f"K01_DYN: trials={trials} fail=0 "
                "cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1\r\n"
                "cmd_ret=185565\r\n> "
            )
        if c == "touch_led":
            self.rpc_total += 2
            self.rmt_hw_isr += 1
            return "[app_touch_led] synced touch -> led.rgb ok\r\ncmd_ret=0\r\n> "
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
                self.uptime_ms = 200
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
        return "unknown command: " + c + "\r\n> "

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        self.mdlc_load_calls += 1
        if persist and self.safe_boot:
            return False, "persist write disabled in safe-boot mode (mdl_store is read-only)"
        name = image[72:88].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        if name == "ws2812_fail_v3":
            return False, "module_init() returned -42; rolled back to `ws2812_drv`"
        if name == "k1_hang_init":
            return False, "module_init() timed out after 2000ms; rolled back"
        if name.startswith("ws2812_rgb_ord"):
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
            tdir = Path(td)
            ev_dir = tdir / "ev"
            mod_dir = tdir / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession(safe_boot=False)
            res = run_staged_suite(
                sess,
                ev_dir,
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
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
            tdir = Path(td)
            ev_dir = tdir / "ev"
            mod_dir = tdir / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession()

            res = run_staged_suite(
                sess,
                ev_dir,
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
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
            tdir = Path(td)
            ev_dir = tdir / "ev"
            mod_dir = tdir / "mods"
            mod_dir.mkdir(parents=True)
            populate_stub_modules(mod_dir)
            bm = write_mock_backup_manifest(tdir)
            ref_pt = tdir / "trusted_ref_partition_table.bin"
            sess = MockKernelSession()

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

            ev_dir2 = tdir / "ev_reset"
            sess_rst = MockKernelSession(l3_triggers_reset=True)
            res2 = run_staged_suite(
                sess_rst,
                ev_dir2,
                expected_elf_sha256=AUTH_ELF_SHA,
                backup_manifest=bm,
                ref_partition_table=ref_pt,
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
