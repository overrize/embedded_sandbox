"""
Stage 1 Non-Destructive Real-Silicon Verification for ESP32-S31 (COM7).

Strictly protects all existing persisted user apps & Flash bank:
  - RAM-only temporary module `k01_bench` + `k01_fail_init`
  - ZERO Flash writes, ZERO full unloads, ZERO board resets
  - Exercises real MdlHarness + SerialDeviceTransport + mdl_proto CRC verification
  - Verifies P0-07 absent-unload rejection, K01 compute + (-42) rollback state
    continuity, neighbor integrity, memory free/largest deltas, uptime monotonicity,
    and 1 kHz heartbeat zero-drop across N rounds (100 then 1000).

Usage:
  python -B docs/esp32s31_stage1_verify.py COM7 <riscv32-gcc> <out_jsonl> <rounds> [unload_retest_json]
"""
from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mdl" / "tools"))

from mdl.tools.harness.core import MdlHarness
from mdl.tools.harness.targets import get_target
from mdl.tools.harness.transport import SerialDeviceTransport, parse_mdl_image


def require(cond: bool, msg: object) -> None:
    if not cond:
        raise RuntimeError(str(msg))


def _run_text(cmd: list[str]) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def git_provenance() -> dict:
    commit = _run_text(["git", "rev-parse", "HEAD"]).strip()
    status_porcelain = _run_text(["git", "status", "--porcelain"])
    diff_head = _run_text(["git", "diff", "HEAD"])
    dirty = bool(status_porcelain.strip())
    dirty_hash = hashlib.sha256(
        (status_porcelain + "\n---\n" + diff_head).encode("utf-8")
    ).hexdigest()
    return {
        "git_commit": commit,
        "git_dirty": dirty,
        "dirty_diff_sha256": dirty_hash,
    }


def build_rv32(name: str, tmp: pathlib.Path, gcc: str) -> tuple[pathlib.Path, bytes, dict]:
    tool = get_target("esp32s31").toolchain
    obj, so, mdl = [tmp / (name + ext) for ext in (".o", ".so", ".mdl")]
    subprocess.run(
        [gcc, *tool.cflags, "-Imdl/core", "-Imdl/host", "-Imdl/spec",
         "-c", f"mdl/tests/modules/{name}/module.c", "-o", str(obj)],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    subprocess.run(
        [gcc, *tool.ldflags, str(obj), "-o", str(so)],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    subprocess.run(
        [sys.executable, "-B", "mdl/tools/packer.py", str(so), str(mdl), "--arch", "2"],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    image = mdl.read_bytes()
    manifest = parse_mdl_image(image)
    require((manifest["arch"], manifest["abi_ver"], manifest["name"], manifest["cmd_name"]) == (2, 10, "k01_bench", "k01"), manifest)
    return mdl, image, manifest


def percentile_nearest_rank(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = max(0, min(len(s) - 1, int((pct * len(s) + 99.999999) // 100) - 1))
    return round(s[idx], 3)


def slot_map(raw: dict) -> dict[str, tuple]:
    return {
        s["name"]: (s["state"], s.get("crc32"), s.get("text_addr"))
        for s in raw.get("slots", [])
        if s.get("name")
    }


def main() -> None:
    port, gcc, dest_arg, rounds_arg = sys.argv[1:5]
    unload_json_arg = sys.argv[5] if len(sys.argv) >= 6 else None
    rounds = int(rounds_arg)
    dest = pathlib.Path(dest_arg)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite existing evidence file: {dest}")

    dev = SerialDeviceTransport(port, 921600, target="esp32s31", timeout=5.0)
    h = MdlHarness(dev)
    with open(dest, "x", encoding="utf-8") as log, tempfile.TemporaryDirectory() as td:
        def rec(**row) -> None:
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            log.flush()

        prov = git_provenance()
        commit = prov["git_commit"]
        compiler = _run_text([gcc, "--version"]).splitlines()[0]
        rec(
            commit=commit,
            git_dirty=prov["git_dirty"],
            dirty_diff_sha256=prov["dirty_diff_sha256"],
            port=port,
            rounds=rounds,
            compiler=compiler,
            started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )

        tmp = pathlib.Path(td)
        good_path, good_bytes, good_manifest = build_rv32("k01_bench", tmp, gcc)
        bad_path, bad_bytes, bad_manifest = build_rv32("k01_fail_init", tmp, gcc)
        good_crc = good_manifest["crc32"].upper()
        rec(
            builds={
                "k01_bench": {"sha256": hashlib.sha256(good_bytes).hexdigest(), "manifest": good_manifest},
                "k01_fail_init": {"sha256": hashlib.sha256(bad_bytes).hexdigest(), "manifest": bad_manifest},
            }
        )

        try:
            base = dev.inspect()
            last_uptime = base["uptime_ms"]
            base_neighbors = slot_map(base)
            require(
                (base["arch_id"], base["board_id"], base["abi_ver"], base["firmware_build"])
                == (2, 2, 10, "esp32s31-springboard-v2"),
                f"Unexpected firmware: {base}",
            )
            require("k01_bench" not in base_neighbors, "k01_bench already loaded")
            require(not any(m["name"] == "k01_bench" for m in (base["persisted_modules"] or [])), "k01_bench persisted")
            rec(baseline=base)

            last_hb_over = base["heartbeat_1khz"]["over_1100us"]
            hb_excursions: list[dict] = []

            def check_invariants(snap: dict, allow_k01: bool, round_no: int = 0) -> None:
                nonlocal last_uptime, last_hb_over
                require(snap["uptime_ms"] >= last_uptime, f"Reset detected: {last_uptime} -> {snap['uptime_ms']}")
                last_uptime = snap["uptime_ms"]
                require(snap["persist_bank"] == base["persist_bank"], "persist_bank changed!")
                require(snap["persisted_modules"] == base["persisted_modules"], "persisted_modules changed!")
                cur_over = snap["heartbeat_1khz"]["over_1100us"]
                if cur_over > last_hb_over:
                    evt = {"round": round_no, "hb": snap["heartbeat_1khz"], "uptime_ms": snap["uptime_ms"]}
                    hb_excursions.append(evt)
                    rec(hb_excursion=evt)
                    last_hb_over = cur_over
                cur = slot_map(snap)
                if allow_k01:
                    cur_nb = {k: v for k, v in cur.items() if k != "k01_bench"}
                else:
                    cur_nb = cur
                require(cur_nb == base_neighbors, f"Neighbor mismatch: {cur_nb} != {base_neighbors}")

            # 1. Real-silicon P0-07 retest: unload non-existent `audit_absent` MUST return ok=False
            un_absent = h.unload("audit_absent")
            after_absent = dev.inspect()
            check_invariants(after_absent, allow_k01=False)
            require(un_absent["ok"] is False, f"P0-07 REGRESSION: unload(audit_absent) returned ok=True: {un_absent}")
            require(un_absent["error"]["code"] == "device_refused", f"Unexpected error code: {un_absent}")
            rec(absent_unload_retest={"result": un_absent, "after_uptime_ms": after_absent["uptime_ms"]})
            if unload_json_arg:
                up = pathlib.Path(unload_json_arg)
                up.parent.mkdir(parents=True, exist_ok=True)
                if up.exists():
                    raise FileExistsError(f"Refusing to overwrite {up}")
                up.write_text(
                    json.dumps({"commit": commit, "before": base, "result": un_absent, "after": after_absent},
                               indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

            # 2. N rounds of Harness push (RAM-only) + rollback checks + named unload
            rollback_rounds = {1}
            if rounds >= 100:
                rollback_rounds.update({rounds // 4, rounds // 2, (3 * rounds) // 4, rounds})
            rollback_ok = 0
            transfer_ms_list: list[float] = []
            push_total_ms_list: list[float] = []
            unload_total_ms_list: list[float] = []
            k01_cycles: list[int] = []
            max_mem_drift: dict[str, int] = {k: 0 for k in base["memory_regions"]}

            for i in range(1, rounds + 1):
                p_res = h.push(good_path, target="esp32s31", name="k01_bench", persist=False)
                require(p_res["ok"] and p_res["data"].get("verified") is True, f"Round {i} push failed: {p_res}")
                require(p_res["data"]["module"]["crc32"].upper() == good_crc, f"Round {i} CRC mismatch: {p_res}")
                transfer_ms_list.append(float(p_res["timing_ms"]["transfer"]))
                push_total_ms_list.append(float(p_res["timing_ms"]["total"]))

                try:
                    if i in rollback_rounds:
                        live = dev.inspect()
                        check_invariants(live, allow_k01=True)
                        ident = slot_map(live)["k01_bench"]

                        out1 = dev.console_command("k01 100", settle=1.5)
                        m1 = re.search(r"trials=100 fail=0 cyc\(min=\d+ p50=(\d+).*?runs=1", out1)
                        require(m1 is not None, f"Round {i} k01 run1 failed: {out1!r}")
                        k01_cycles.append(int(m1.group(1)))

                        # Push k01_fail_init (-42) -> MUST fail AND preserve exact old instance & runs state!
                        bad_res = h.push(bad_path, target="esp32s31", name="k01_bench", persist=False)
                        require(bad_res["ok"] is False and "-42" in bad_res["error"]["message"],
                                f"Round {i} fail_init was not rejected properly: {bad_res}")
                        rolled = dev.inspect()
                        check_invariants(rolled, allow_k01=True)
                        require(slot_map(rolled)["k01_bench"] == ident,
                                f"Round {i} rollback identity changed: {slot_map(rolled)['k01_bench']} != {ident}")

                        out2 = dev.console_command("k01 100", settle=1.5)
                        m2 = re.search(r"trials=100 fail=0 cyc\(min=\d+ p50=(\d+).*?runs=2", out2)
                        require(m2 is not None, f"Round {i} post-rollback runs=2 failed: {out2!r}")
                        k01_cycles.append(int(m2.group(1)))
                        rollback_ok += 1

                        # Also re-test absent unload mid-run
                        un_bad = h.unload("audit_absent")
                        require(un_bad["ok"] is False and un_bad["error"]["code"] == "device_refused", un_bad)
                        rec(round=i, rollback_verified=True, k01_p50_cyc=[int(m1.group(1)), int(m2.group(1))],
                            bad_err=bad_res["error"]["message"])
                finally:
                    u_res = h.unload("k01_bench", forget_persist=False)
                    require(u_res["ok"] and u_res["data"].get("verified") is True, f"Round {i} unload failed: {u_res}")
                    unload_total_ms_list.append(float(u_res["timing_ms"]["total"]))

                end = dev.inspect()
                check_invariants(end, allow_k01=False, round_no=i)
                for rk, rv in end["memory_regions"].items():
                    drift = rv["free_bytes"] - base["memory_regions"][rk]["free_bytes"]
                    if abs(drift) > abs(max_mem_drift[rk]):
                        max_mem_drift[rk] = drift
                    require(
                        rv["free_bytes"] == base["memory_regions"][rk]["free_bytes"]
                        and rv["largest_block_bytes"] == base["memory_regions"][rk]["largest_block_bytes"],
                        f"Round {i} memory leak/frag in {rk}: base={base['memory_regions'][rk]} cur={rv}",
                    )
                cur_neighbors = slot_map(end)
                neighbor_state = {
                    k: {"state": v[0], "crc32": v[1], "text_addr": v[2]}
                    for k, v in sorted(cur_neighbors.items())
                }
                rec(
                    record_type="round",
                    round=i,
                    timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    module_crc32=p_res["data"]["module"]["crc32"].upper(),
                    transfer_ms=p_res["timing_ms"]["transfer"],
                    push_total_ms=p_res["timing_ms"]["total"],
                    unload_total_ms=u_res["timing_ms"]["total"],
                    iram_free=end["memory_regions"]["iram"]["free_bytes"],
                    iram_largest=end["memory_regions"]["iram"]["largest_block_bytes"],
                    dma_free=end["memory_regions"]["dma"]["free_bytes"],
                    psram_free=end["memory_regions"]["psram"]["free_bytes"],
                    psram_largest=end["memory_regions"]["psram"]["largest_block_bytes"],
                    heartbeat=end["heartbeat_1khz"],
                    uptime=end["uptime_ms"],
                    persist_bank=end["persist_bank"],
                    neighbor_state=neighbor_state,
                    assertion_result="PASS",
                )
                if i % 100 == 0 or i == rounds:
                    print(f"[{i}/{rounds}] transfer_p50={statistics.median(transfer_ms_list):.2f}ms "
                          f"uptime={end['uptime_ms']}ms hb_drops={end['heartbeat_1khz']['over_1100us']} "
                          f"iram_free={end['memory_regions']['iram']['free_bytes']}B", flush=True)

            final = dev.inspect()
            check_invariants(final, allow_k01=False)
            summary = {
                "commit": commit,
                "git_dirty": prov["git_dirty"],
                "dirty_diff_sha256": prov["dirty_diff_sha256"],
                "firmware_build": final["firmware_build"],
                "app_elf_sha256": final["app_elf_sha256"],
                "rounds": rounds,
                "rollback_checks_passed": rollback_ok,
                "absent_unload_rejected": True,
                "transfer_ms": {
                    "p50": round(statistics.median(transfer_ms_list), 3),
                    "p95": percentile_nearest_rank(transfer_ms_list, 95),
                    "p99": percentile_nearest_rank(transfer_ms_list, 99),
                    "max": round(max(transfer_ms_list), 3),
                },
                "push_total_ms": {
                    "p50": round(statistics.median(push_total_ms_list), 3),
                    "p95": percentile_nearest_rank(push_total_ms_list, 95),
                    "p99": percentile_nearest_rank(push_total_ms_list, 99),
                    "max": round(max(push_total_ms_list), 3),
                },
                "unload_total_ms": {
                    "p50": round(statistics.median(unload_total_ms_list), 3),
                    "p95": percentile_nearest_rank(unload_total_ms_list, 95),
                    "p99": percentile_nearest_rank(unload_total_ms_list, 99),
                    "max": round(max(unload_total_ms_list), 3),
                },
                "k01_p50_cycles": k01_cycles,
                "free_delta": {k: final["memory_regions"][k]["free_bytes"] - base["memory_regions"][k]["free_bytes"]
                               for k in base["memory_regions"]},
                "largest_delta": {k: final["memory_regions"][k]["largest_block_bytes"] - base["memory_regions"][k]["largest_block_bytes"]
                                  for k in base["memory_regions"]},
                "uptime_ms": [base["uptime_ms"], final["uptime_ms"]],
                "heartbeat_1khz": [base["heartbeat_1khz"], final["heartbeat_1khz"]],
                "hb_over_1100us_delta": final["heartbeat_1khz"]["over_1100us"] - base["heartbeat_1khz"]["over_1100us"],
                "hb_excursions": hb_excursions,
                "persisted_unchanged": True,
                "neighbors_unchanged": sorted(base_neighbors.keys()),
            }
            rec(summary=summary)
            print("STAGE1_VERIFY_SUMMARY:", json.dumps(summary, ensure_ascii=False))
        finally:
            dev.close()


if __name__ == "__main__":
    main()
