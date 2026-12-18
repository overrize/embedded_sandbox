#!/usr/bin/env python3
"""K5.6-E Independent HIL L0 Acceptance Script (Read-Only Safe-Boot Bringup).

Verifies:
  1. Kernel booted (`esp32s31-kernel-v1`).
  2. Safe-boot mode active (`safe_boot=true`, `auto_restore=false`, `persist_write=false`).
  3. UART management console alive (`json`, `mem`, `slots`, `services`, `irqs`, `hb`).
  4. All 3 persisted user apps readable in `mdl_store` (`app_handwrite`, `app_rgb_lab`,
     `smart_pad`) AND NOT executed (`slots` empty).
  5. Safe-boot rejects persistence write (`forget` / `CMD_LOAD_PERSIST`) without modifying `mdl_store`.
  6. Memory baseline (IRAM/DRAM/DMA/PSRAM) and 1 kHz hardware timer heartbeat established.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[4]
sys.path.insert(0, str(SCRIPT_DIR))

from hil_common import (  # noqa: E402
    REQUIRED_USER_APPS,
    KernelSession,
    SerialKernelSession,
    StageReport,
    assert_persisted_unchanged,
    git_head_info,
    snapshot_persisted,
)


def run_l0(
    session: KernelSession,
    evidence_dir: Path,
    port: str = "COM7",
    mode: str = "HIL",
    hb_interval_s: float = 1.0,
) -> StageReport:
    rep = StageReport(stage="L0", port=port, mode=mode, git=git_head_info(REPO_ROOT))
    out_path = evidence_dir / "hil_l0_report.json"

    try:
        js0 = session.query_json()
        rep.log_raw("json_initial", js0)
        rep.firmware = {
            "build": js0.get("build"),
            "kernel_profile": js0.get("kernel_profile"),
            "app_elf_sha256": js0.get("app_elf_sha256"),
            "isolation_model": js0.get("isolation_model"),
        }

        rep.record(
            "kernel_boot_identity",
            js0.get("build") == "esp32s31-kernel-v1" and js0.get("abi") == 10 and js0.get("arch") == 2,
            {"build": js0.get("build"), "abi": js0.get("abi"), "arch": js0.get("arch")},
        )
        rep.record(
            "safe_boot_flags_active",
            js0.get("safe_boot") is True
            and js0.get("auto_restore") is False
            and js0.get("persist_write") is False,
            {
                "safe_boot": js0.get("safe_boot"),
                "auto_restore": js0.get("auto_restore"),
                "persist_write": js0.get("persist_write"),
            },
        )

        # Verify UART management commands responsive
        for cmd in ("mem", "slots", "services", "irqs", "hb"):
            out = session.console_cmd(cmd)
            rep.log_raw(f"cmd_{cmd}", out)
            rep.record(f"uart_cmd_{cmd}_alive", len(out.strip()) > 0, {"bytes": len(out)})

        # Verify 3 persisted user apps readable in mdl_store and NOT executed
        persisted_names = [m.get("name") for m in js0.get("persisted_modules", [])]
        missing = [m for m in REQUIRED_USER_APPS if m not in persisted_names]
        rep.record(
            "persisted_3_apps_readable",
            len(missing) == 0 and len(persisted_names) >= 3,
            {"found": persisted_names, "missing": missing},
        )
        rep.record(
            "empty_slots_no_auto_exec",
            len(js0.get("slots", [])) == 0,
            {"slots": js0.get("slots", [])},
        )

        # Verify memory baseline & 1 kHz heartbeat progression
        mem_reg = js0.get("memory_regions", {})
        iram_free = mem_reg.get("iram", {}).get("free_bytes", 0)
        dram_free = mem_reg.get("dram", {}).get("free_bytes", 0)
        rep.record(
            "memory_baseline_valid",
            iram_free > 0 and dram_free > 0,
            {"boot_memory": js0.get("boot_memory"), "memory_regions": mem_reg},
        )

        hb0 = js0.get("heartbeat_1khz", {}).get("ticks", 0)
        time.sleep(hb_interval_s)
        js1 = session.query_json()
        rep.log_raw("json_after_hb", js1)
        hb1 = js1.get("heartbeat_1khz", {}).get("ticks", 0)
        delta_hb = hb1 - hb0
        min_expected = int(hb_interval_s * 750) if hb_interval_s > 0 else 1
        rep.record(
            "heartbeat_1khz_running",
            delta_hb >= max(1, min_expected),
            {"hb0": hb0, "hb1": hb1, "delta": delta_hb, "interval_s": hb_interval_s},
        )

        # Verify persist-write protection actively rejects writes without altering mdl_store
        before_store = snapshot_persisted(js0)
        ok_p, msg_p = session.mdlc_load(b"NOT_A_VALID_PERSIST_IMAGE", persist=True)
        rep.record(
            "safe_boot_rejects_persist_load",
            (not ok_p) and ("read-only" in msg_p.lower() or "safe-boot" in msg_p.lower() or "disabled" in msg_p.lower()),
            {"ok": ok_p, "msg": msg_p},
        )
        js2 = session.query_json()
        assert_persisted_unchanged(before_store, snapshot_persisted(js2), rep, "mdl_store_unchanged_after_l0")

        rep.finalize(out_path, passed=True)
    except Exception as exc:
        rep.finalize(out_path, passed=False, error=str(exc))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="K5.6-E HIL L0 Read-Only Safe-Boot Acceptance")
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--evidence-dir", type=Path, default=REPO_ROOT / "docs" / "evidence" / "hil_runs")
    ap.add_argument("--hb-interval-s", type=float, default=1.0)
    args = ap.parse_args(argv)

    sess = SerialKernelSession(port=args.port, baud=args.baud)
    try:
        rep = run_l0(sess, args.evidence_dir, port=args.port, hb_interval_s=args.hb_interval_s)
    finally:
        sess.close()

    print(f"[L0] passed={rep.passed} checks={len(rep.checks)} error={rep.error!r}")
    return 0 if rep.passed else 1


if __name__ == "__main__":
    sys.exit(main())
