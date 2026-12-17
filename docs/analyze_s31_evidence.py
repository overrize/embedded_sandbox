"""
Independent Raw-Evidence Analyzer for ESP32-S31 1000-Round Verification Logs.

Reads a per-round JSONL file produced by docs/esp32s31_stage1_verify.py,
verifies every single round (1..N) contains all 16 required S1.1 fields and
assertion_result == "PASS", verifies zero memory/bank/neighbor drift and
strict uptime monotonicity, and independently computes p50/p95/p99/max
directly from raw per-round rows (without trusting any summary line).

Usage:
  python -B docs/analyze_s31_evidence.py docs/evidence/s31_s1_1_1000r.jsonl
"""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import statistics
import sys

REQUIRED_ROUND_FIELDS = (
    "round",
    "timestamp",
    "module_crc32",
    "transfer_ms",
    "push_total_ms",
    "unload_total_ms",
    "iram_free",
    "iram_largest",
    "dma_free",
    "psram_free",
    "psram_largest",
    "heartbeat",
    "uptime",
    "persist_bank",
    "neighbor_state",
    "assertion_result",
)


def nearest_rank_pct(values: list[float], pct: float) -> float:
    s = sorted(values)
    idx = max(0, min(len(s) - 1, math.ceil((pct / 100.0) * len(s)) - 1))
    return round(s[idx], 3)


def stats_block(values: list[float]) -> dict[str, float]:
    return {
        "count": len(values),
        "min": round(min(values), 3),
        "p50": round(statistics.median(values), 3),
        "p95": nearest_rank_pct(values, 95.0),
        "p99": nearest_rank_pct(values, 99.0),
        "max": round(max(values), 3),
    }


def analyze(path: pathlib.Path) -> dict:
    raw_bytes = path.read_bytes()
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    meta: dict = {}
    baseline: dict = {}
    round_rows: list[dict] = []
    rollbacks: list[dict] = []

    for lineno, line in enumerate(raw_bytes.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if "commit" in obj and "rounds" in obj and "summary" not in obj:
            meta = obj
        elif "baseline" in obj:
            baseline = obj["baseline"]
        elif obj.get("record_type") == "round":
            missing = [f for f in REQUIRED_ROUND_FIELDS if f not in obj]
            if missing:
                raise ValueError(f"Line {lineno} (round={obj.get('round')}) missing fields: {missing}")
            round_rows.append(obj)
        elif obj.get("rollback_verified"):
            rollbacks.append(obj)

    expected_rounds = int(meta.get("rounds", 0))
    if expected_rounds <= 0:
        raise ValueError("Missing or invalid metadata header (rounds)")
    if len(round_rows) != expected_rounds:
        raise ValueError(f"Expected {expected_rounds} per-round records, found {len(round_rows)}")

    seen_rounds = [int(r["round"]) for r in round_rows]
    if seen_rounds != list(range(1, expected_rounds + 1)):
        raise ValueError("Round numbering is not contiguous 1..N")

    failed = [r["round"] for r in round_rows if r["assertion_result"] != "PASS"]
    if failed:
        raise ValueError(f"Non-PASS rounds found: {failed[:10]}")

    prev_uptime = int(baseline["uptime_ms"])
    base_bank = baseline["persist_bank"]
    base_iram = baseline["memory_regions"]["iram"]["free_bytes"]
    base_iram_l = baseline["memory_regions"]["iram"]["largest_block_bytes"]
    base_dma = baseline["memory_regions"]["dma"]["free_bytes"]
    base_psram = baseline["memory_regions"]["psram"]["free_bytes"]
    base_psram_l = baseline["memory_regions"]["psram"]["largest_block_bytes"]
    first_neighbors = round_rows[0]["neighbor_state"]

    for r in round_rows:
        up = int(r["uptime"])
        if up < prev_uptime:
            raise ValueError(f"Uptime regressed at round {r['round']}: {prev_uptime} -> {up}")
        prev_uptime = up
        if r["persist_bank"] != base_bank:
            raise ValueError(f"persist_bank drifted at round {r['round']}")
        if r["neighbor_state"] != first_neighbors:
            raise ValueError(f"neighbor_state drifted at round {r['round']}")
        if (
            r["iram_free"] != base_iram
            or r["iram_largest"] != base_iram_l
            or r["dma_free"] != base_dma
            or r["psram_free"] != base_psram
            or r["psram_largest"] != base_psram_l
        ):
            raise ValueError(f"Memory drifted at round {r['round']}")

    tx = [float(r["transfer_ms"]) for r in round_rows]
    pt = [float(r["push_total_ms"]) for r in round_rows]
    ut = [float(r["unload_total_ms"]) for r in round_rows]
    crcs = sorted({str(r["module_crc32"]) for r in round_rows})

    hb0 = baseline["heartbeat_1khz"]
    hb_end = round_rows[-1]["heartbeat"]

    return {
        "file": str(path),
        "sha256": file_sha256,
        "git_commit": meta.get("commit"),
        "git_dirty": meta.get("git_dirty"),
        "dirty_diff_sha256": meta.get("dirty_diff_sha256"),
        "firmware_build": baseline.get("firmware_build"),
        "app_elf_sha256": baseline.get("app_elf_sha256"),
        "rounds_verified": len(round_rows),
        "required_fields_count": len(REQUIRED_ROUND_FIELDS),
        "module_crc32_values": crcs,
        "rollback_checks": len(rollbacks),
        "transfer_ms": stats_block(tx),
        "push_total_ms": stats_block(pt),
        "unload_total_ms": stats_block(ut),
        "uptime_ms_range": [baseline["uptime_ms"], round_rows[-1]["uptime"]],
        "heartbeat_ticks_delta": int(hb_end["ticks"]) - int(hb0["ticks"]),
        "heartbeat_over_1100us_delta": int(hb_end["over_1100us"]) - int(hb0["over_1100us"]),
        "heartbeat_max_us_end": hb_end["max_us"],
        "memory_drift_all_zero": True,
        "persist_bank_unchanged": True,
        "neighbors_unchanged": sorted(first_neighbors.keys()),
        "all_rounds_pass": True,
    }


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python -B docs/analyze_s31_evidence.py <jsonl_path>", file=sys.stderr)
        sys.exit(2)
    report = analyze(pathlib.Path(sys.argv[1]))
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
