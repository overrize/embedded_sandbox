"""
Comprehensive stdlib unittest suite for the cross-architecture MDL dictionary
specification and Agent-Ready Harness SDK.

Run with:
    python -m unittest mdl/tools/harness/test_harness.py -v
"""
from __future__ import annotations

import copy
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import (  # noqa: E402
    DEFAULT_C_HEADER_PATH,
    DEFAULT_DICT_PATH,
    DICT_META_HEADER_SIZE,
    DictCodec,
    DictError,
    PARAM_FLAG_PERSISTENT,
    PARAM_FLAG_WRITABLE,
    compute_dict_crc32,
)
from mdl.tools.harness.mcp_adapter import McpAdapter  # noqa: E402
from mdl.tools.harness.targets import (  # noqa: E402
    MDL_ARCH_ARMV7M,
    MDL_ARCH_RV32,
    get_target,
    list_targets,
    probe_toolchain,
)
from mdl.tools.harness.transport import (  # noqa: E402
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MockDeviceTransport,
    SerialDeviceTransport,
    build_synthetic_mdl_image,
    mdl_proto,
    parse_mdl_image,
)

MLP_META: dict[str, Any] = {
    "category": "ai",
    "role": "ai_mlp_int8",
    "capabilities": ["ai_int8", "runtime_params", "psram_weights", "flash_persist"],
    "tpl_args": [28, 28, 10],
    "param_defs": [
        {"key": "confidence_pct", "default": 75, "min": 0, "max": 100, "writable": True},
        {"key": "enable", "default": 1, "min": 0, "max": 1, "writable": True},
        {"key": "batch_size", "default": 1, "min": 1, "max": 8, "writable": False},
    ],
    "custom_tag": "mnist",
    "module_ver": "1.2",
}

LED_META: dict[str, Any] = {
    "category": "ui",
    "role": "ui_led_indicator",
    "capabilities": ["gpio", "runtime_params"],
    "tpl_args": [0, 500],
    "param_defs": [
        {"key": "period_ms", "default": 500, "min": 20, "max": 5000, "writable": True},
    ],
    "custom_tag": "alive",
    "module_ver": "1.0",
}

SAMPLE_C_MLP = """
#include "host_api.h"
MDL_MODULE_ABI_DECLARE();
int module_init(const host_api_t *host) { (void)host; return 0; }
"""

SAMPLE_C_LED = """
#include "host_api.h"
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_RESOURCES(MDL_RES_GPIO(0));
int module_init(const host_api_t *host) { (void)host; return 0; }
"""

SAMPLE_C_BTN = """
/* @mdl_meta {
  "category": "driver",
  "role": "drv_gpio_button",
  "capabilities": ["gpio", "gpio_irq", "event_driven", "runtime_params"],
  "tpl_args": [1, 30],
  "param_defs": [{"key": "debounce_ms", "default": 30, "min": 5, "max": 500}],
  "custom_tag": "sw3",
  "module_ver": "1.1"
} */
#include "host_api.h"
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("btn_irq");
MDL_MODULE_COMMAND("btnstat");
MDL_MODULE_RESOURCES(MDL_RES_GPIO_IRQ(1, MDL_EDGE_FALLING));
MDL_MODULE_EVENTS(8, 50);
int module_init(const host_api_t *host) { (void)host; return 0; }
"""


class TestDictCodecAndHeader(unittest.TestCase):
    def setUp(self) -> None:
        self.codec = DictCodec.load(DEFAULT_DICT_PATH)

    def test_dict_loads_and_crc_matches(self) -> None:
        info = self.codec.info()
        self.assertEqual(info["dict_ver"], 1)
        self.assertEqual(info["dict_policy"], "append-only")
        self.assertEqual(self.codec.declared_crc32, self.codec.computed_crc32)
        self.assertGreaterEqual(info["counts"]["roles"], 15)
        self.assertGreaterEqual(info["counts"]["param_keys"], 15)

    def test_tampered_dict_crc_raises(self) -> None:
        bad_raw = copy.deepcopy(self.codec.raw)
        bad_raw["categories"]["1"]["label"] = "Tampered UI"
        with self.assertRaises(DictError) as ctx:
            DictCodec(bad_raw, verify_crc=True)
        self.assertIn("CRC32 mismatch", str(ctx.exception))

    def test_compact_binary_roundtrip_is_small_and_exact(self) -> None:
        # 28x28->10 INT8 MLP with 0 params -> 20B hdr + 12B args + 5B tag = 37 bytes!
        tiny_mlp = {
            "category": "ai",
            "role": "ai_mlp_int8",
            "capabilities": ["ai_int8", "psram_weights"],
            "tpl_args": [28, 28, 10],
            "custom_tag": "mnist",
            "module_ver": "1.0",
        }
        blob = self.codec.encode_binary(tiny_mlp)
        self.assertEqual(len(blob), DICT_META_HEADER_SIZE + 3 * 4 + len(b"mnist"))
        self.assertLess(len(blob), 64)

        expanded = self.codec.expand_meta(blob)
        self.assertEqual(expanded["dict_status"], "exact")
        self.assertEqual(expanded["dict_warnings"], [])
        self.assertEqual(expanded["category"]["key"], "ai")
        self.assertEqual(expanded["role"]["key"], "ai_mlp_int8")
        self.assertEqual(expanded["summary"], "28x28->10 INT8 MLP [mnist]")
        self.assertEqual(expanded["tpl_args_named"], {"in_w": 28, "in_h": 28, "out_classes": 10})
        self.assertEqual(expanded["capability_keys"], ["ai_int8", "psram_weights"])

    def test_version_conflict_device_newer_and_unknown_ids_preserved(self) -> None:
        future_meta = {
            "dict_ver": 2,  # newer than local v1
            "dict_hash": 0xDEADBEEF,
            "category_id": 99,  # unknown category
            "role_id": 777,  # unknown role
            "cap_bits": (1 << 9) | (1 << 29),  # bit 9 known (ai_int8), bit 29 unknown
            "tpl_args": [64, 16],
            "param_defs": [
                {"key_id": 10, "value_type": 1, "flags": PARAM_FLAG_WRITABLE, "default_val": 80, "min_val": 0, "max_val": 100},
                {"key_id": 500, "value_type": 0, "flags": PARAM_FLAG_WRITABLE, "default_val": 42, "min_val": 0, "max_val": 999},
            ],
            "custom_tag": "v2mod",
            "module_ver": 0x0203,
        }
        blob = self.codec.encode_binary(future_meta, allow_unknown=True)
        expanded = self.codec.expand_meta(blob, live_params={500: 123})

        self.assertEqual(expanded["dict_status"], "device_newer")
        warning_codes = {w["code"] for w in expanded["dict_warnings"]}
        self.assertIn("device_dict_newer", warning_codes)
        self.assertIn("unknown_category_id", warning_codes)
        self.assertIn("unknown_role_id", warning_codes)
        self.assertIn("unknown_capability_bits", warning_codes)
        self.assertIn("unknown_param_key_ids", warning_codes)

        # Verify raw IDs are preserved verbatim (never dropped or guessed)
        self.assertEqual(expanded["unknown_ids"]["category_id"], 99)
        self.assertEqual(expanded["unknown_ids"]["role_id"], 777)
        self.assertEqual(expanded["unknown_ids"]["cap_bits"], [29])
        self.assertEqual(expanded["unknown_ids"]["param_key_ids"], [500])

        self.assertFalse(expanded["category"]["known"])
        self.assertEqual(expanded["category"]["id"], 99)
        self.assertFalse(expanded["role"]["known"])
        self.assertEqual(expanded["role"]["id"], 777)
        # Known bit 9 still expanded alongside unknown bit 29
        cap_by_bit = {c["bit"]: c for c in expanded["capabilities"]}
        self.assertTrue(cap_by_bit[9]["known"])
        self.assertEqual(cap_by_bit[9]["key"], "ai_int8")
        self.assertFalse(cap_by_bit[29]["known"])
        # Unknown param key_id=500 still keeps its live value 123
        p_by_id = {p["key_id"]: p for p in expanded["params"]}
        self.assertTrue(p_by_id[10]["known"])
        self.assertEqual(p_by_id[10]["key"], "confidence_pct")
        self.assertFalse(p_by_id[500]["known"])
        self.assertEqual(p_by_id[500]["value"], 123)

    def test_same_version_hash_mismatch_emits_warning(self) -> None:
        meta = dict(LED_META)
        meta["dict_hash"] = 0x12345678
        blob = self.codec.encode_binary(meta)
        expanded = self.codec.expand_meta(blob)
        self.assertEqual(expanded["dict_status"], "hash_mismatch")
        self.assertTrue(any(w["code"] == "dict_hash_mismatch" for w in expanded["dict_warnings"]))

    def test_backward_compatibility_older_device_dict(self) -> None:
        # Simulate a newer local v2 dictionary expanding v1 device metadata
        raw_v2 = copy.deepcopy(self.codec.raw)
        raw_v2["dict_ver"] = 2
        raw_v2["dict_crc32"] = f"0x{compute_dict_crc32(raw_v2):08X}"
        codec_v2 = DictCodec(raw_v2)

        blob_v1 = self.codec.encode_binary(MLP_META)
        expanded = codec_v2.expand_meta(blob_v1)
        self.assertEqual(expanded["dict_status"], "backward_compatible")
        self.assertEqual(expanded["dict_warnings"], [])
        self.assertEqual(expanded["summary"], "28x28->10 INT8 MLP [mnist]")

    def test_c_header_matches_dict_single_source_of_truth(self) -> None:
        ok, msg = self.codec.verify_c_header_sync(DEFAULT_C_HEADER_PATH)
        self.assertTrue(ok, msg)
        header_text = DEFAULT_C_HEADER_PATH.read_text(encoding="utf-8")
        self.assertIn("#define MDL_DICT_ARCH_ARMV7M", header_text)
        self.assertIn("#define MDL_DICT_ARCH_RV32", header_text)
        self.assertIn("#define MDL_DICT_ROLE_AI_MLP_INT8", header_text)
        self.assertIn("_Static_assert(sizeof(mdl_dict_meta_hdr_t) == 20u", header_text)
        self.assertIn("_Static_assert(sizeof(mdl_dict_param_def_t) == 16u", header_text)
        self.assertIn(self.codec.info()["dict_crc32"], header_text)


class TestTargetProfiles(unittest.TestCase):
    def test_builtin_arm_and_rv32_profiles(self) -> None:
        arm = get_target("at32f435")
        rv32 = get_target("esp32s31")

        self.assertEqual(arm.arch_id, MDL_ARCH_ARMV7M)
        self.assertEqual(rv32.arch_id, MDL_ARCH_RV32)
        self.assertEqual(get_target("arm").name, "at32f435")
        self.assertEqual(get_target(MDL_ARCH_RV32).name, "esp32s31")

        self.assertIn("-msingle-pic-base", arm.toolchain.cflags)
        self.assertIn("-mno-relax", rv32.toolchain.cflags)

        arm_mem = arm.memory_map()
        self.assertIn("sram_arena", arm_mem)
        self.assertIn("flash_persist", arm_mem)

        rv32_mem = rv32.memory_map()
        for region in ("iram", "dram", "dma", "psram", "flash_persist"):
            self.assertIn(region, rv32_mem)

        all_t = list_targets(probe=False)
        self.assertEqual(len(all_t), 2)

    def test_toolchain_probe_handles_env_override_and_missing(self) -> None:
        rv32 = get_target("esp32s31")
        # Probe without crashing even if C:\esp-tools is restricted or absent
        res = probe_toolchain(rv32, query_version=False)
        self.assertIn("checked_locations", res)
        self.assertTrue(any("riscv32-esp-elf" in loc for loc in res["checked_locations"]))

        # Test env override pointing to an existing executable (python itself as dummy binary)
        old_env = os.environ.get(rv32.toolchain.env_var)
        try:
            os.environ[rv32.toolchain.env_var] = sys.executable
            res_env = probe_toolchain(rv32, query_version=True)
            self.assertTrue(res_env["found"])
            self.assertEqual(res_env["source"], "env")
            self.assertEqual(res_env["compiler_path"], sys.executable)
        finally:
            if old_env is None:
                os.environ.pop(rv32.toolchain.env_var, None)
            else:
                os.environ[rv32.toolchain.env_var] = old_env


class TestCrossHostInspectPersistReplaceParams(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.hello_dir = REPO_ROOT / "mdl" / "tests" / "modules" / "hello"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_zero_cache_cross_host_inspect_reconstruction(self) -> None:
        # Host A pushes two modules onto an ESP32-S31 RV32 mock device
        dev_a = MockDeviceTransport(target="esp32s31")
        harness_a = MdlHarness(transport=dev_a)

        r1 = harness_a.push(
            self.hello_dir,
            target="esp32s31",
            name="mnist_mlp",
            persist=True,
            meta=MLP_META,
            synthetic=True,
            extra_mem={"psram": 65536, "dma": 4096},
        )
        self.assertTrue(r1["ok"], r1)
        self.assertIn("transfer", r1["timing_ms"])
        self.assertIn("verify", r1["timing_ms"])

        r2 = harness_a.push(
            SAMPLE_C_BTN,
            target="esp32s31",
            is_inline_source=True,
            synthetic=True,
        )
        self.assertTrue(r2["ok"], r2)

        # Transfer ONLY raw device state (compact hex bytes, zero expanded text) to Host B
        raw_device_state = dev_a.export_device_state()
        for slot in raw_device_state["slots"]:
            if slot is not None:
                self.assertNotIn("summary", slot)
                self.assertNotIn("capabilities", slot)
                self.assertTrue(isinstance(slot["dict_meta_hex"], str))

        dev_b = MockDeviceTransport.from_device_state(raw_device_state)
        harness_b = MdlHarness(transport=dev_b)  # Brand new harness, zero local cache!

        pano = harness_b.inspect()
        self.assertTrue(pano["ok"], pano)
        d = pano["data"]
        self.assertEqual(d["device"]["arch"]["key"], "rv32")
        self.assertEqual(d["device"]["board"]["key"], "esp32s31")
        self.assertEqual(d["device"]["active_slots"], 2)
        self.assertEqual(d["memory"]["regions"]["psram"]["used_bytes"], 65536)
        self.assertEqual(d["memory"]["regions"]["dma"]["used_bytes"], 4096)
        self.assertGreater(d["memory"]["regions"]["iram"]["used_bytes"], 0)
        self.assertGreater(d["memory"]["regions"]["dram"]["used_bytes"], 0)
        self.assertGreater(d["memory"]["regions"]["flash_persist"]["used_bytes"], 0)

        by_name = {m["name"]: m for m in d["modules"]}
        self.assertEqual(by_name["mnist_mlp"]["summary"], "28x28->10 INT8 MLP [mnist]")
        self.assertEqual(by_name["mnist_mlp"]["version"], "1.2")
        self.assertTrue(by_name["mnist_mlp"]["persisted"])
        self.assertIn("ai_int8", by_name["mnist_mlp"]["capability_keys"])
        self.assertEqual(by_name["btn_irq"]["summary"], "GPIO pin 1 IRQ button (30ms debounce) [sw3]")
        self.assertFalse(by_name["btn_irq"]["persisted"])

    def test_ram_temporary_vs_flash_persistent_across_reboot(self) -> None:
        dev = MockDeviceTransport(target="at32f435")
        h = MdlHarness(transport=dev)

        r_ram = h.push(
            SAMPLE_C_LED, is_inline_source=True, target="at32f435", name="ram_led", persist=False, meta=LED_META, synthetic=True
        )
        r_flash = h.push(
            SAMPLE_C_MLP, is_inline_source=True, target="at32f435", name="flash_mlp", persist=True, meta=MLP_META, synthetic=True
        )
        self.assertTrue(r_ram["ok"], r_ram)
        self.assertTrue(r_flash["ok"], r_flash)

        # Reboot device
        rb = dev.simulate_reboot()
        self.assertEqual(rb["dropped_ram_modules"], ["ram_led"])
        self.assertEqual(rb["restored_persisted_modules"], ["flash_mlp"])

        pano = h.inspect()
        names = [m["name"] for m in pano["data"]["modules"]]
        self.assertEqual(names, ["flash_mlp"])
        self.assertEqual(pano["data"]["modules"][0]["summary"], "28x28->10 INT8 MLP [mnist]")
        self.assertTrue(pano["data"]["modules"][0]["persisted"])

    def test_same_name_atomic_replacement_and_rollback_on_failure(self) -> None:
        dev = MockDeviceTransport(target="esp32s31")
        h = MdlHarness(transport=dev)

        v1_meta = dict(MLP_META, module_ver="1.0", custom_tag="v1")
        v2_meta = dict(MLP_META, module_ver="2.0", custom_tag="v2")
        v3_meta = dict(MLP_META, module_ver="3.0", custom_tag="v3")

        r1 = h.push(self.hello_dir, name="mlp", meta=v1_meta, synthetic=True, extra_mem={"psram": 32768})
        self.assertTrue(r1["ok"], r1)
        self.assertFalse(r1["data"]["replaced"])

        # Hot-update parameter on v1 before replacing
        self.assertTrue(h.param_set("mlp", "confidence_pct", 88)["ok"])

        # Valid same-name replacement succeeds atomically
        r2 = h.push(self.hello_dir, name="mlp", meta=v2_meta, synthetic=True, extra_mem={"psram": 40960})
        self.assertTrue(r2["ok"], r2)
        self.assertTrue(r2["data"]["replaced"])
        self.assertEqual(h.inspect()["data"]["modules"][0]["version"], "2.0")
        self.assertEqual(h.inspect()["data"]["memory"]["regions"]["psram"]["used_bytes"], 40960)

        # Failed replacement (injected OOM) MUST roll back and leave v2 untouched!
        dev.inject_fault("oom", region="psram")
        r3 = h.push(self.hello_dir, name="mlp", meta=v3_meta, synthetic=True, extra_mem={"psram": 40960})
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "oom")
        self.assertEqual(r3["error"]["exit_code"], EXIT_DEVICE_ERROR)
        self.assertTrue(r3["error"]["next_action"])

        after = h.inspect()["data"]
        self.assertEqual(len(after["modules"]), 1)
        self.assertEqual(after["modules"][0]["version"], "2.0")
        self.assertEqual(after["modules"][0]["summary"], "28x28->10 INT8 MLP [v2]")
        self.assertEqual(after["memory"]["regions"]["psram"]["used_bytes"], 40960)

        # Failed replacement due to natural PSRAM OOM (>16MB) also leaves v2 intact
        r4 = h.push(self.hello_dir, name="mlp", meta=v3_meta, synthetic=True, extra_mem={"psram": 32 * 1024 * 1024})
        self.assertFalse(r4["ok"])
        self.assertEqual(r4["error"]["code"], "oom")
        self.assertEqual(h.inspect()["data"]["modules"][0]["version"], "2.0")

    def test_fault_injection_abi_arch_and_resource_conflicts(self) -> None:
        dev_rv32 = MockDeviceTransport(target="esp32s31")
        h = MdlHarness(transport=dev_rv32)

        # 1. Arch mismatch: push an ARM .mdl to an RV32 device
        arm_mdl = self.tmp_path / "arm_only.mdl"
        arm_mdl.write_bytes(
            build_synthetic_mdl_image(name="arm_mod", arch=MDL_ARCH_ARMV7M, abi_ver=dev_rv32.abi_ver)
        )
        r_arch = h.push(arm_mdl, target="at32f435")
        self.assertFalse(r_arch["ok"])
        self.assertEqual(r_arch["error"]["code"], "arch_mismatch")
        self.assertEqual(r_arch["error"]["exit_code"], EXIT_DEVICE_ERROR)

        # 2. ABI mismatch: build RV32 .mdl with stale ABI
        stale_mdl = self.tmp_path / "stale_abi.mdl"
        stale_mdl.write_bytes(
            build_synthetic_mdl_image(name="stale_mod", arch=MDL_ARCH_RV32, abi_ver=dev_rv32.abi_ver - 1)
        )
        r_abi = h.push(stale_mdl, target="esp32s31")
        self.assertFalse(r_abi["ok"])
        self.assertEqual(r_abi["error"]["code"], "abi_mismatch")

        # 3. Cross-slot GPIO resource conflict
        src_a = '#include "host_api.h"\nMDL_MODULE_RESOURCES(MDL_RES_GPIO(2));\nint module_init(const host_api_t *h){return 0;}'
        src_b = '#include "host_api.h"\nMDL_MODULE_RESOURCES(MDL_RES_GPIO(2));\nint module_init(const host_api_t *h){return 0;}'
        self.assertTrue(h.push(src_a, is_inline_source=True, name="mod_a", synthetic=True)["ok"])
        r_conf = h.push(src_b, is_inline_source=True, name="mod_b", synthetic=True)
        self.assertFalse(r_conf["ok"])
        self.assertEqual(r_conf["error"]["code"], "resource_conflict")
        self.assertEqual(r_conf["error"]["exit_code"], EXIT_CONFLICT_ERROR)
        self.assertIn("mod_a", r_conf["error"]["message"])

        # 4. Host HARD-owned pin conflict (GPIO 5 = GPIO19 USB D- on esp32s31)
        src_usb = '#include "host_api.h"\nMDL_MODULE_RESOURCES(MDL_RES_GPIO(5));\nint module_init(const host_api_t *h){return 0;}'
        r_hard = h.push(src_usb, is_inline_source=True, name="bad_usb", synthetic=True)
        self.assertFalse(r_hard["ok"])
        self.assertEqual(r_hard["error"]["code"], "resource_conflict")
        self.assertEqual(r_hard["error"]["exit_code"], EXIT_CONFLICT_ERROR)

    def test_online_param_hot_update_and_validation(self) -> None:
        dev = MockDeviceTransport(target="esp32s31")
        h = MdlHarness(transport=dev)
        self.assertTrue(h.push(self.hello_dir, name="mnist_mlp", meta=MLP_META, synthetic=True)["ok"])

        # Read all params
        all_p = h.param_get("mnist_mlp")
        self.assertTrue(all_p["ok"])
        self.assertEqual(len(all_p["data"]["params"]), 3)

        # Read single param by key name
        p1 = h.param_get("mnist_mlp", "confidence_pct")
        self.assertTrue(p1["ok"])
        self.assertEqual(p1["data"]["param"]["value"], 75)
        self.assertEqual(p1["data"]["param"]["unit"], "%")

        # Hot-update by key name
        upd = h.param_set("mnist_mlp", "confidence_pct", 92)
        self.assertTrue(upd["ok"], upd)
        self.assertEqual(upd["data"]["old_value"], 75)
        self.assertEqual(upd["data"]["new_value"], 92)
        self.assertEqual(upd["data"]["unit"], "%")

        # Read back by numeric key_id (10 = confidence_pct) and via inspect()
        p2 = h.param_get("mnist_mlp", 10)
        self.assertEqual(p2["data"]["param"]["value"], 92)
        insp_params = {p["key"]: p["value"] for p in h.inspect()["data"]["modules"][0]["params"]}
        self.assertEqual(insp_params["confidence_pct"], 92)

        # Out-of-range rejected
        bad_range = h.param_set("mnist_mlp", "confidence_pct", 150)
        self.assertFalse(bad_range["ok"])
        self.assertEqual(bad_range["error"]["code"], "param_out_of_range")
        self.assertEqual(bad_range["error"]["exit_code"], EXIT_ARG_ERROR)

        # Read-only param rejected
        bad_ro = h.param_set("mnist_mlp", "batch_size", 4)
        self.assertFalse(bad_ro["ok"])
        self.assertEqual(bad_ro["error"]["code"], "param_readonly")

    def test_bench_summary_and_logs(self) -> None:
        dev = MockDeviceTransport(target="at32f435")
        h = MdlHarness(transport=dev)
        b_live = h.bench_summary(iterations=5)
        self.assertTrue(b_live["ok"])
        self.assertEqual(b_live["data"]["count"], 5)
        self.assertLessEqual(b_live["data"]["min_ms"], b_live["data"]["p50_ms"])
        self.assertLessEqual(b_live["data"]["p50_ms"], b_live["data"]["p95_ms"])
        self.assertLessEqual(b_live["data"]["p95_ms"], b_live["data"]["max_ms"])

        b_custom = h.bench_summary(
            samples=[
                {"compile": 120.0, "transfer": 20.0, "total": 140.0},
                {"compile": 100.0, "transfer": 30.0, "total": 130.0},
                {"compile": 140.0, "transfer": 10.0, "total": 150.0},
            ]
        )
        self.assertTrue(b_custom["ok"])
        self.assertEqual(b_custom["data"]["avg_ms"], 140.0)
        self.assertEqual(b_custom["data"]["stage_avg_ms"]["compile"], 120.0)

        logs = h.logs(max_lines=10)
        self.assertTrue(logs["ok"])
        self.assertGreaterEqual(logs["data"]["count"], 1)


class _FakeSerialPort:
    """In-memory serial stream emulating AT32F435 M4 JSON console + MDLC binary frames."""

    def __init__(self, port: str, baud: int, timeout: float = 0.05) -> None:
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self._rx = bytearray()
        self.closed = False
        self._loaded = True
        self._crc32 = "0x11111111"

    @property
    def in_waiting(self) -> int:
        return len(self._rx)

    def reset_input_buffer(self) -> None:
        self._rx.clear()

    def write(self, data: bytes) -> int:
        if data.startswith(mdl_proto.MAGIC):
            cmd = data[4]
            if cmd in (mdl_proto.CMD_LOAD, mdl_proto.CMD_LOAD_PERSIST):
                self._loaded = True
                payload_len = struct.unpack_from("<I", data, 5)[0]
                payload = data[9 : 9 + payload_len]
                try:
                    self._crc32 = parse_mdl_image(payload)["crc32"]
                except Exception:
                    self._crc32 = "0x00000000"
                self._rx += mdl_proto.build_frame(mdl_proto.RESP_OK, b"loaded")
            elif cmd == mdl_proto.CMD_UNLOAD:
                self._loaded = False
                self._rx += mdl_proto.build_frame(mdl_proto.RESP_OK, b"unloaded")
            elif cmd == mdl_proto.CMD_STATUS:
                self._rx += mdl_proto.build_frame(mdl_proto.RESP_STATUS, b"\x02\x00\x00\x00" + b"\x00" * 8)
            # Note: CMD_PARAM_GET / CMD_PARAM_SET intentionally unanswered to verify legacy M4 fallback
        elif data.strip() == b"json":
            line = json.dumps(
                {
                    "abi": 10,
                    "build": "Sep 14 2026 12:00:00",
                    "max_slots": 4,
                    "slots": [
                        {"i": 0, "state": "running", "name": "hello", "cmd": "", "text": 537001984, "claims": 1, "crc32": self._crc32}
                        if self._loaded else {"i": 0, "state": "empty"},
                        {"i": 1, "state": "empty"},
                        {"i": 2, "state": "empty"},
                        {"i": 3, "state": "empty"},
                    ],
                    "arena": {"free": 114688, "largest": 65536},
                    "stored": 1,
                    "fault": None,
                }
            )
            self._rx += (f"json\r\n{line}\r\nmdl> ").encode("utf-8")
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, n: int = 1) -> bytes:
        if not self._rx:
            return b""
        chunk = bytes(self._rx[:n])
        del self._rx[:n]
        return chunk

    def close(self) -> None:
        self.closed = True


class TestSerialTransportCompatibility(unittest.TestCase):
    def test_serial_transport_at32_m4_protocol(self) -> None:
        ser_t = SerialDeviceTransport(
            "COM_FAKE",
            115200,
            target="at32f435",
            timeout=0.15,
            serial_factory=lambda port, baud, timeout=0.05: _FakeSerialPort(port, baud, timeout),
        )
        h = MdlHarness(transport=ser_t)
        try:
            insp = h.inspect()
            self.assertTrue(insp["ok"], insp)
            self.assertEqual(insp["data"]["device"]["abi_ver"], 10)
            self.assertEqual(insp["data"]["device"]["active_slots"], 1)
            self.assertEqual(insp["data"]["modules"][0]["name"], "hello")
            self.assertEqual(insp["data"]["memory"]["regions"]["sram_arena"]["free_bytes"], 114688)

            # Push synthetic ARM image over MDLC frame
            res_push = h.push(
                REPO_ROOT / "mdl" / "tests" / "modules" / "hello",
                target="at32f435",
                synthetic=True,
                meta=LED_META,
            )
            self.assertTrue(res_push["ok"], res_push)
            self.assertIn("OK", res_push["data"]["device_response"])

            # Unload over MDLC frame
            res_un = h.unload()
            self.assertTrue(res_un["ok"], res_un)

            # Legacy M4 firmware does not answer CMD_PARAM_GET -> clear actionable error
            res_p = h.param_get("hello", "period_ms")
            self.assertFalse(res_p["ok"])
            self.assertEqual(res_p["error"]["code"], "unsupported_by_firmware")
            self.assertIn("CMD_PARAM_GET", res_p["error"]["next_action"])
        finally:
            ser_t.close()


class TestCliAndMcpEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, *args: str, use_module: bool = True) -> tuple[int, dict[str, Any]]:
        if use_module:
            cmd = [sys.executable, "-m", "mdl.tools.harness", *args]
        else:
            cmd = [sys.executable, str(REPO_ROOT / "mdl" / "tools" / "harness" / "cli.py"), *args]
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        data = json.loads(proc.stdout)
        return proc.returncode, data

    def test_cli_json_end_to_end_and_exit_codes(self) -> None:
        state_file = str(self.tmp_path / "dev_state.json")
        meta_file = self.tmp_path / "mlp_meta.json"
        meta_file.write_text(json.dumps(MLP_META), encoding="utf-8")

        # 1. targets --json via `python -m mdl.tools.harness`
        rc, out = self._run_cli("targets", "--json", use_module=True)
        self.assertEqual(rc, EXIT_OK)
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["data"]["targets"]), 2)

        # 2. dict gen-header --check via direct `cli.py`
        rc, out = self._run_cli("dict", "gen-header", "--check", "--json", use_module=False)
        self.assertEqual(rc, EXIT_OK)
        self.assertTrue(out["data"]["synced"])

        # 3. push persistent MLP module to ESP32-S31 mock state file
        rc, out = self._run_cli(
            "push",
            str(REPO_ROOT / "mdl" / "tests" / "modules" / "hello"),
            "--mock",
            "--mock-target",
            "esp32s31",
            "--mock-state",
            state_file,
            "--synthetic",
            "--name",
            "mnist_mlp",
            "--persist",
            "--meta-file",
            str(meta_file),
            "--mem",
            "psram=65536",
            "--json",
            use_module=True,
        )
        self.assertEqual(rc, EXIT_OK, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["data"]["module"]["summary"], "28x28->10 INT8 MLP [mnist]")

        # 4. Separate process zero-cache inspect via direct cli.py
        rc, out = self._run_cli(
            "inspect", "--mock", "--mock-state", state_file, "--json", use_module=False
        )
        self.assertEqual(rc, EXIT_OK, out)
        self.assertEqual(out["data"]["modules"][0]["summary"], "28x28->10 INT8 MLP [mnist]")

        # 5. param set & param get across processes
        rc, out = self._run_cli(
            "param", "set", "mnist_mlp", "confidence_pct", "83",
            "--mock", "--mock-state", state_file, "--json",
        )
        self.assertEqual(rc, EXIT_OK, out)
        self.assertEqual(out["data"]["new_value"], 83)

        rc, out = self._run_cli(
            "param", "get", "mnist_mlp", "confidence_pct",
            "--mock", "--mock-state", state_file, "--json",
        )
        self.assertEqual(rc, EXIT_OK, out)
        self.assertEqual(out["data"]["param"]["value"], 83)

        # 6. Exit code 2 (ARG_ERROR): missing source file
        rc, out = self._run_cli("check", str(self.tmp_path / "does_not_exist.c"), "--synthetic", "--json")
        self.assertEqual(rc, EXIT_ARG_ERROR)
        self.assertFalse(out["ok"])

        # 7. Exit code 3 (BUILD_ERROR): invalid dictionary role in metadata
        bad_meta = self.tmp_path / "bad_meta.json"
        bad_meta.write_text(json.dumps({"role": "nonexistent_role_xyz"}), encoding="utf-8")
        rc, out = self._run_cli(
            "check",
            str(REPO_ROOT / "mdl" / "tests" / "modules" / "hello"),
            "--meta-file",
            str(bad_meta),
            "--synthetic",
            "--json",
        )
        self.assertEqual(rc, EXIT_BUILD_ERROR)
        self.assertFalse(out["ok"])

        # 8. Exit code 4 (DEVICE_ERROR): unload non-existent module
        rc, out = self._run_cli(
            "unload", "ghost_module", "--mock", "--mock-state", state_file, "--json"
        )
        self.assertEqual(rc, EXIT_DEVICE_ERROR)
        self.assertFalse(out["ok"])

        # 9. Exit code 5 (CONFLICT_ERROR): push a module claiming host HARD pin GPIO5 on esp32s31
        bad_pin_c = self.tmp_path / "bad_pin.c"
        bad_pin_c.write_text(
            '#include "host_api.h"\nMDL_MODULE_RESOURCES(MDL_RES_GPIO(5));\nint module_init(const host_api_t *h){return 0;}\n',
            encoding="utf-8",
        )
        rc, out = self._run_cli(
            "push", str(bad_pin_c), "--mock", "--mock-state", state_file, "--synthetic", "--json"
        )
        self.assertEqual(rc, EXIT_CONFLICT_ERROR)
        self.assertFalse(out["ok"])

    def test_thin_mcp_adapter_jsonrpc(self) -> None:
        dev = MockDeviceTransport(target="esp32s31")
        adapter = McpAdapter(MdlHarness(transport=dev))

        init = adapter.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "mdl-harness")
        self.assertIsNone(adapter.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        tools_reply = adapter.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_reply["result"]["tools"]}
        self.assertTrue({"mdl_inspect", "mdl_check", "mdl_push", "mdl_unload", "mdl_param_get", "mdl_param_set"}.issubset(tool_names))

        push_reply = adapter.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "mdl_push",
                    "arguments": {
                        "source": SAMPLE_C_BTN,
                        "is_inline_source": True,
                        "target": "esp32s31",
                        "synthetic": True,
                    },
                },
            }
        )
        self.assertFalse(push_reply["result"]["isError"])
        push_payload = json.loads(push_reply["result"]["content"][0]["text"])
        self.assertTrue(push_payload["ok"])
        self.assertEqual(push_payload["data"]["name"], "btn_irq")

        ps_reply = adapter.handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "mdl_param_set",
                    "arguments": {"module": "btn_irq", "key": "debounce_ms", "value": 45},
                },
            }
        )
        self.assertFalse(ps_reply["result"]["isError"])
        ps_payload = json.loads(ps_reply["result"]["content"][0]["text"])
        self.assertEqual(ps_payload["data"]["new_value"], 45)

        unknown = adapter.handle(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "no_such_tool", "arguments": {}},
            }
        )
        self.assertEqual(unknown["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
