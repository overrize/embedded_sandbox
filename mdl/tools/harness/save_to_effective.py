#!/usr/bin/env python3
"""
ESP32-S31 Save-to-Effective (< 2s) End-to-End Measurement Path (P3).

Reuses existing repository infrastructure with ZERO parallel compile/pack/transfer:
  - mdl/tools/harness/core.py          (MdlHarness.push -> check + transfer + inspect)
  - mdl/tools/harness/transport.py     (SerialDeviceTransport / MockDeviceTransport)
  - mdl/tools/mock_host/run.py         (via MdlHarness.check, P2 hot-path cache)
  - mdl/tools/packer.py                (via MdlHarness.check)
  - mdl/tools/harness/offline_bench.py (summarize_series, collect_environment_info)

Required distinguishable milestones (missing ANY node -> cannot report E2E PASS):
  1. save            - file save / content change timestamp
  2. detect          - watcher detects file change
  3. mock            - native mock_host build & run (failure MUST NOT send to device)
  4. compile_pack    - cross-compile + link + .mdl pack
  5. send            - MDLC CMD_LOAD frame write & flush
  6. device_ack      - device RESP_OK (0x81) reply
  7. readback_verify - post-push inspect() confirming name + exact new CRC32 + RUNNING

Strictly distinguishes:
  - failed samples, timeouts, stale/old CRC, outcome_unknown, incomplete nodes,
  - simulated transport results (SIMULATED_MOCK_TRANSPORT, hardware_e2e_pass=False)
    vs real hardware serial measurements (HARDWARE_HIL).

Default persistence policy is preserved (`persist=False`, RAM-only unless `--persist`).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from mdl.tools import mdl_proto  # noqa: E402
from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import DEFAULT_DICT_PATH, DictCodec, DictError  # noqa: E402
from mdl.tools.harness.offline_bench import (  # noqa: E402
    REPO_ROOT,
    collect_environment_info,
    summarize_series,
)
from mdl.tools.harness.targets import get_target  # noqa: E402
from mdl.tools.harness.transport import (  # noqa: E402
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MockDeviceTransport,
    SerialDeviceTransport,
    classify_transport,
    is_synthetic_allowed_transport,
    transport_open_telemetry,
)

REQUIRED_E2E_NODES: tuple[str, ...] = (
    "save",
    "detect",
    "mock",
    "compile_pack",
    "send",
    "device_ack",
    "readback_verify",
)

BUDGET_E2E_MS = 2000.0

E2E_STAGE_METRICS: tuple[str, ...] = (
    "detect_ms",
    "mock_ms",
    "compile_ms",
    "link_ms",
    "pack_ms",
    "compile_pack_ms",
    "pre_inspect_ms",
    "send_ms",
    "device_ack_ms",
    "transfer_ms",
    "verify_ms",
    "end_to_end_ms",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm_crc32(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.lower().startswith("0x") and len(s) == 10:
        return "0x" + s[2:].upper()
    return s


def _snapshot_file(path: Path) -> tuple[int, int, str]:
    st = path.stat()
    raw = path.read_bytes()
    return st.st_mtime_ns, st.st_size, _sha256_bytes(raw)


def wait_for_file_save(
    path: Path,
    baseline: tuple[int, int, str],
    *,
    poll_interval_s: float = 0.02,
    timeout_s: float = 60.0,
    save_perf_ref: Callable[[], float | None] | None = None,
) -> dict[str, Any] | None:
    """Poll `path` until mtime_ns, size, or SHA256 changes from `baseline`.

    Returns save/detect milestone metadata, or None on wait timeout.
    """
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() <= deadline:
        try:
            snap = _snapshot_file(path)
        except OSError:
            time.sleep(poll_interval_s)
            continue
        if snap != baseline:
            detect_perf_s = time.perf_counter()
            detect_wall_ns = time.time_ns()
            save_perf_s = save_perf_ref() if save_perf_ref is not None else None
            if save_perf_s is not None:
                detect_ms = max(0.0, round((detect_perf_s - save_perf_s) * 1000.0, 3))
                clock_source = "perf_counter_save_ref"
            else:
                # External editor save: estimate from OS mtime_ns to detection wall clock
                detect_ms = max(0.0, round((detect_wall_ns - snap[0]) / 1_000_000.0, 3))
                clock_source = "file_mtime_ns_wall_clock"
            return {
                "snapshot": snap,
                "file_mtime_ns": snap[0],
                "file_size_bytes": snap[1],
                "content_sha256": snap[2],
                "save_perf_s": save_perf_s,
                "detect_perf_s": detect_perf_s,
                "detect_ms": detect_ms,
                "save_ts_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "clock_source": clock_source,
            }
        time.sleep(poll_interval_s)
    return None


def _classify_error_category(error_code: str | None) -> str:
    if not error_code:
        return "unknown_error"
    if error_code == "mock_host_failed":
        return "mock_failed"
    if error_code in (
        "compile_error",
        "link_error",
        "pack_error",
        "toolchain_unavailable",
        "dict_meta_error",
        "packer_arch_pending",
        "invalid_input",
        "unknown_target",
    ):
        return "compile_pack_failed"
    if error_code in ("timeout", "disconnect"):
        return "timeout"
    if error_code == "crc_mismatch_after_push":
        return "stale_crc"
    if error_code in ("outcome_unknown", "corrupt_response"):
        return "outcome_unknown"
    if error_code in (
        "post_push_missing",
        "post_push_not_running",
        "neighbor_changed",
        "persist_not_recorded",
        "persist_crc_mismatch",
        "missing_completion_proof",
    ):
        return "readback_failed"
    if error_code == "synthetic_forbidden_on_serial":
        return "invalid_transport_combination"
    if error_code in ("port_open_failed", "missing_dependency"):
        return "port_open_failed"
    if error_code in (
        "device_error",
        "resource_conflict",
        "oom",
        "abi_mismatch",
        "arch_mismatch",
        "slot_full",
        "cmd_conflict",
    ):
        return "device_rejected"
    return "unknown_error"


def evaluate_e2e_sample(
    *,
    cycle: int,
    module_name: str,
    source_label: str,
    save_event: dict[str, Any] | None,
    push_res: dict[str, Any],
    verify_done_perf_s: float,
    run_mock: bool,
    synthetic: bool,
    transport_is_simulated: bool | None = None,
    transport_class: str | None = None,
    physical_serial_opened: bool | None = None,
    previous_crc32: str | None = None,
) -> dict[str, Any]:
    """Assemble and strictly validate all 7 save-to-effective milestones for one cycle."""
    ok = bool(push_res.get("ok"))
    t_raw = push_res.get("timing_ms") or {}
    data = push_res.get("data") or {}
    err = push_res.get("error") or {}
    err_code = None if ok else str(err.get("code") or "unknown_error")
    err_msg = None if ok else str(err.get("message") or "Unknown error")
    err_details = err.get("details") if isinstance(err.get("details"), dict) else {}

    def _opt(key: str) -> float | None:
        v = t_raw.get(key)
        return round(float(v), 3) if v is not None else None

    # 1. save & 2. detect
    save_present = save_event is not None and (
        save_event.get("save_perf_s") is not None or save_event.get("file_mtime_ns") is not None
    )
    detect_ms = (
        round(float(save_event["detect_ms"]), 3)
        if (save_event is not None and save_event.get("detect_ms") is not None)
        else None
    )
    detect_present = save_event is not None and detect_ms is not None

    # 3. mock
    mock_ms = _opt("mock_host")
    mock_present = bool(run_mock) and (mock_ms is not None)
    mock_passed = mock_present and err_code != "mock_host_failed"

    # 4. compile_pack
    compile_ms = _opt("compile")
    link_ms = _opt("link")
    pack_ms = _opt("pack")
    compile_pack_ms = _opt("compile_pack")
    if compile_pack_ms is None and compile_ms is not None and pack_ms is not None:
        compile_pack_ms = round(compile_ms + (link_ms or 0.0) + pack_ms, 3)

    build_mode = data.get("build_mode") or err_details.get("build_mode")
    compile_pack_present = compile_pack_ms is not None and (compile_ms is not None and pack_ms is not None)
    compile_pack_passed = (
        compile_pack_present
        and err_code not in (
            "mock_host_failed",
            "compile_error",
            "link_error",
            "pack_error",
            "toolchain_unavailable",
            "dict_meta_error",
            "packer_arch_pending",
            "invalid_input",
        )
    )

    # 5. send & 6. device_ack
    send_ms = _opt("send")
    device_ack_ms = _opt("device_ack")
    transfer_ms = _opt("transfer")
    if ok:
        send_attempted = True
        ack_received = bool(data.get("ack_received", False))
        ack_code = data.get("ack_code")
        frame_bytes = data.get("frame_bytes")
    else:
        if "device_send_attempted" in err_details:
            send_attempted = bool(err_details["device_send_attempted"])
        else:
            send_attempted = transfer_ms is not None
        ack_received = bool(err_details.get("ack_received", False)) if not ok else False
        # Post-transfer readback errors happened AFTER device returned RESP_OK!
        if err_code in (
            "crc_mismatch_after_push",
            "outcome_unknown",
            "post_push_missing",
            "post_push_not_running",
            "neighbor_changed",
            "persist_not_recorded",
            "persist_crc_mismatch",
            "missing_completion_proof",
        ) and transfer_ms is not None:
            send_attempted = True
            ack_received = True
        ack_code = mdl_proto.RESP_OK if ack_received else None
        frame_bytes = (
            (err_details.get("tx_timing_ms") or {}).get("frame_bytes")
            if isinstance(err_details.get("tx_timing_ms"), dict)
            else None
        )

    send_present = send_attempted and (send_ms is not None)
    send_passed = send_present and err_code != "disconnect"

    ack_present = ack_received and (device_ack_ms is not None)
    ack_passed = ack_present and (ack_code == mdl_proto.RESP_OK)

    # 7. readback_verify (name + exact new CRC32 + RUNNING)
    verify_ms = _opt("verify")
    rb = data.get("readback_verified") if isinstance(data.get("readback_verified"), dict) else None
    expected_crc = _norm_crc32((data.get("manifest") or {}).get("crc32") or err_details.get("expected_crc32"))
    reported_crc = _norm_crc32(rb.get("crc32") if rb is not None else err_details.get("reported_crc32"))
    reported_name = rb.get("name") if rb is not None else None
    reported_state = rb.get("state") if rb is not None else None

    readback_present = (
        verify_ms is not None
        and rb is not None
        and bool(reported_name)
        and bool(reported_crc)
        and bool(reported_state)
    )
    readback_passed = (
        ok
        and readback_present
        and reported_name == data.get("name")
        and expected_crc is not None
        and reported_crc == expected_crc
        and str(reported_state).lower() == "running"
    )

    nodes: dict[str, dict[str, Any]] = {
        "save": {
            "present": save_present,
            "passed": save_present,
            "save_ts_utc": save_event.get("save_ts_utc") if save_event else None,
            "file_mtime_ns": save_event.get("file_mtime_ns") if save_event else None,
            "content_sha256": save_event.get("content_sha256") if save_event else None,
            "clock_source": save_event.get("clock_source") if save_event else None,
        },
        "detect": {
            "present": detect_present,
            "passed": detect_present,
            "timing_ms": detect_ms,
        },
        "mock": {
            "present": mock_present,
            "passed": mock_passed,
            "requested": bool(run_mock),
            "timing_ms": mock_ms,
        },
        "compile_pack": {
            "present": compile_pack_present,
            "passed": compile_pack_passed,
            "build_mode": build_mode,
            "compile_ms": compile_ms,
            "link_ms": link_ms,
            "pack_ms": pack_ms,
            "timing_ms": compile_pack_ms,
        },
        "send": {
            "present": send_present,
            "passed": send_passed,
            "attempted": send_attempted,
            "frame_bytes": frame_bytes,
            "timing_ms": send_ms,
        },
        "device_ack": {
            "present": ack_present,
            "passed": ack_passed,
            "ack_received": ack_received,
            "ack_code": f"0x{ack_code:02X}" if isinstance(ack_code, int) else None,
            "timing_ms": device_ack_ms,
        },
        "readback_verify": {
            "present": readback_present,
            "passed": readback_passed,
            "expected_name": data.get("name") or module_name,
            "reported_name": reported_name,
            "expected_crc32": expected_crc,
            "reported_crc32": reported_crc,
            "previous_crc32": previous_crc32,
            "crc_changed_from_previous": (
                (expected_crc != previous_crc32)
                if (expected_crc and previous_crc32)
                else None
            ),
            "reported_state": reported_state,
            "timing_ms": verify_ms,
        },
    }

    missing_nodes = [n for n in REQUIRED_E2E_NODES if not nodes[n]["present"]]
    failed_nodes = [n for n in REQUIRED_E2E_NODES if nodes[n]["present"] and not nodes[n]["passed"]]

    # End-to-end wall clock from save -> readback_verify done
    end_to_end_ms: float | None = None
    if save_event is not None:
        if save_event.get("save_perf_s") is not None:
            end_to_end_ms = round((verify_done_perf_s - float(save_event["save_perf_s"])) * 1000.0, 3)
        elif detect_ms is not None and _opt("total") is not None:
            end_to_end_ms = round(detect_ms + float(_opt("total") or 0.0), 3)

    # Resolve transport classification strictly (NEVER misclassify unknown as HIL or offline)
    resolved_tclass = transport_class or data.get("transport_class")
    if resolved_tclass is None:
        if transport_is_simulated is True or data.get("transport_simulated") is True:
            resolved_tclass = "mock"
        elif transport_is_simulated is False and data.get("transport_simulated") is False:
            resolved_tclass = "physical_serial"
        else:
            resolved_tclass = "unknown"

    resolved_phys_opened = physical_serial_opened
    if resolved_phys_opened is None:
        tele_in_data = data.get("serial_open_telemetry")
        if isinstance(tele_in_data, dict):
            resolved_phys_opened = tele_in_data.get("serial_port_opened")
        elif resolved_tclass in ("mock", "simulated_serial"):
            resolved_phys_opened = False

    if resolved_tclass == "unknown":
        is_simulated: bool | None = None
        measurement_mode = "UNKNOWN_TRANSPORT"
    elif resolved_tclass in ("mock", "simulated_serial"):
        is_simulated = True
        measurement_mode = "SIMULATED_SYNTHETIC" if synthetic else "SIMULATED_MOCK_TRANSPORT"
    else:  # physical_serial
        is_simulated = False
        measurement_mode = "HARDWARE_HIL"

    if not ok:
        outcome_category = _classify_error_category(err_code)
        all_nodes_passed = False
    elif missing_nodes or failed_nodes:
        outcome_category = "incomplete_nodes"
        all_nodes_passed = False
    elif resolved_tclass == "unknown":
        outcome_category = "unverified_unknown_transport"
        all_nodes_passed = False
    elif resolved_tclass == "physical_serial" and synthetic:
        outcome_category = "invalid_transport_combination"
        all_nodes_passed = False
    else:
        all_nodes_passed = True
        if resolved_tclass in ("mock", "simulated_serial"):
            outcome_category = "simulated_all_nodes_ok"
        elif resolved_phys_opened is not True:
            outcome_category = "unverified_serial_open_state"
            all_nodes_passed = False
        else:
            outcome_category = (
                "hil_pass_under_2s"
                if (end_to_end_ms is not None and end_to_end_ms < BUDGET_E2E_MS)
                else "hil_over_2s_budget"
            )

    within_2s = bool(all_nodes_passed and end_to_end_ms is not None and end_to_end_ms < BUDGET_E2E_MS)
    hardware_e2e_pass = bool(
        within_2s
        and resolved_tclass == "physical_serial"
        and resolved_phys_opened is True
        and not synthetic
        and build_mode == "real_toolchain"
    )
    simulated_e2e_pass = bool(within_2s and resolved_tclass in ("mock", "simulated_serial"))

    timing_summary = {
        "detect_ms": detect_ms,
        "mock_ms": mock_ms,
        "compile_ms": compile_ms,
        "link_ms": link_ms,
        "pack_ms": pack_ms,
        "compile_pack_ms": compile_pack_ms,
        "pre_inspect_ms": _opt("pre_inspect"),
        "send_ms": send_ms,
        "device_ack_ms": device_ack_ms,
        "transfer_ms": transfer_ms,
        "verify_ms": verify_ms,
        "push_total_ms": _opt("total"),
        "end_to_end_ms": end_to_end_ms,
    }

    return {
        "cycle": cycle,
        "module": module_name,
        "source": source_label,
        "transport_class": resolved_tclass,
        "serial_port_opened": resolved_phys_opened,
        "measurement_mode": measurement_mode,
        "is_simulated": is_simulated,
        "ok": all_nodes_passed,
        "outcome_category": outcome_category,
        "error_code": err_code,
        "error_message": err_msg,
        "missing_nodes": missing_nodes,
        "failed_nodes": failed_nodes,
        "within_2s_budget": within_2s,
        "hardware_e2e_pass": hardware_e2e_pass,
        "simulated_e2e_pass": simulated_e2e_pass,
        "real_2s_claim_allowed": hardware_e2e_pass,
        "timing_ms": timing_summary,
        "nodes": nodes,
    }


def _mutate_source_for_revision(src_text: str, cycle: int) -> str:
    """Produce a valid C revision whose compiled .mdl has a genuinely distinct CRC32."""
    # On ELF (RV32/ARM), `retain` sets SHF_GNU_RETAIN so `-Wl,--gc-sections` keeps
    # the revision tag in `.rodata`, guaranteeing every save produces a fresh CRC32.
    marker = (
        "\n#if defined(__ELF__)\n"
        "__attribute__((used, retain))\n"
        "#else\n"
        "__attribute__((used))\n"
        "#endif\n"
        f"static const char _mdl_e2e_rev[] = \"e2e_rev_{cycle:04d}\";\n"
    )
    cleaned = re.sub(
        r"\n#if defined\(__ELF__\)\n__attribute__\(\(used, retain\)\)\n#else\n__attribute__\(\(used\)\)\n#endif\nstatic const char _mdl_e2e_rev\[\] = \"e2e_rev_\d+\";\n",
        "",
        src_text,
    )
    return cleaned + marker


def _build_hil_preconditions(target: str) -> dict[str, Any]:
    return {
        "target": target,
        "goal": "save-to-effective < 2000 ms (real ESP32-S31 hardware)",
        "hardware_verified_in_this_run": False,
        "preconditions": [
            "1. Explicit user authorization to connect COM7 (no unauthorized flash/erase/reset).",
            "2. ESP32-S31-Korvo-1 V1.0 connected via CP210x UART0 (921600 bps) or USB HS OTG, running firmware that reports `json` per-slot `name`, `crc32`, and `state=RUNNING`.",
            "3. Existing persisted user apps protected: keep default `--persist` OFF (RAM-only hot-load) and operate in a free RAM slot (e.g. `k01_bench`).",
            "4. Real RV32 cross-toolchain (`riscv32-esp-elf-gcc`) and native host C compiler (`gcc`) available with warm P2 mock_host cache.",
            "5. Run WITHOUT `--mock` and WITHOUT `--synthetic`, with `--mock-run` enabled so all 7 milestones (save, detect, mock, compile_pack, send, device_ack, readback_verify) are genuinely measured on wire.",
        ],
        "minimal_hil_command": (
            "python -m mdl.tools.harness watch-e2e mdl/tests/modules/k01_bench/module.c "
            "--target esp32s31 --port COM7 --baud 921600 --mock-run --cycles 5 --poll-ms 20 "
            "--out docs/evidence/esp32s31_e2e_hil.json"
        ),
        "minimal_offline_mock_command": (
            "python -m mdl.tools.harness watch-e2e mdl/tests/modules/k01_bench/module.c "
            "--target esp32s31 --mock --mock-run --simulate-saves --cycles 5 --poll-ms 20 "
            "--out docs/evidence/p3_esp32s31_e2e_mock.json"
        ),
    }


def run_save_to_effective(
    source_or_dir: str | Path,
    *,
    harness: MdlHarness,
    target: str = "esp32s31",
    name: str | None = None,
    cycles: int = 1,
    poll_ms: float = 20.0,
    save_timeout_s: float = 60.0,
    run_mock: bool = True,
    persist: bool = False,
    synthetic: bool = False,
    simulate_saves: bool = False,
    save_trigger: Callable[[Path, int], float] | None = None,
    env_info: dict[str, Any] | None = None,
    cli_command: str | None = None,
) -> dict[str, Any]:
    """Run 1..N save-to-effective measurement cycles reusing MdlHarness.push().

    - When `simulate_saves=True` (or `save_trigger` is supplied): copies source into
      an isolated TemporaryDirectory so repository files are NEVER modified, triggers
      a real file write+flush on each cycle, lets `wait_for_file_save()` detect it,
      and runs `harness.push(...)`.
    - When `simulate_saves=False` and `save_trigger=None`: watches the real `module.c`
      on disk for external editor saves.
    """
    if cycles < 1:
        raise ValueError(f"cycles must be >= 1, got {cycles}")
    if poll_ms <= 0:
        raise ValueError(f"poll_ms must be > 0, got {poll_ms}")

    profile = get_target(target)
    src_path = Path(source_or_dir)
    if src_path.is_dir():
        src_path = src_path / "module.c"
    if not src_path.is_file():
        raise FileNotFoundError(f"Module source not found: {src_path}")

    resolved_src = src_path.resolve()
    try:
        rel_src = str(resolved_src.relative_to(REPO_ROOT)).replace("\\", "/")
    except ValueError:
        rel_src = str(resolved_src).replace("\\", "/")
    mod_label = name or (resolved_src.parent.name if resolved_src.name == "module.c" else resolved_src.stem)

    dev = harness.transport
    tclass = classify_transport(dev)
    if synthetic and not is_synthetic_allowed_transport(dev):
        raise ValueError(
            f"Refusing synthetic=True on transport class '{tclass}'; "
            f"synthetic images are restricted to offline mock or in-memory simulated serial."
        )

    transport_is_simulated: bool | None = (
        True if tclass in ("mock", "simulated_serial") else (False if tclass == "physical_serial" else None)
    )
    if tclass == "unknown":
        top_measurement_mode = "UNKNOWN_TRANSPORT"
    elif tclass in ("mock", "simulated_serial"):
        top_measurement_mode = "SIMULATED_SYNTHETIC" if synthetic else "SIMULATED_MOCK_TRANSPORT"
    else:
        top_measurement_mode = "HARDWARE_HIL"

    base_env = env_info if env_info is not None else collect_environment_info(profile.name)

    samples: list[dict[str, Any]] = []
    poll_s = poll_ms / 1000.0
    prev_crc: str | None = None

    def _run_cycles_on(watch_file: Path, *, use_trigger: bool) -> None:
        nonlocal prev_crc
        base_text = watch_file.read_text(encoding="utf-8")
        baseline = _snapshot_file(watch_file)

        for cyc in range(1, cycles + 1):
            save_perf_box: dict[str, float | None] = {"t": None}

            if use_trigger:
                def _do_write(c: int = cyc) -> None:
                    # Brief delay so watcher enters polling loop before save occurs
                    time.sleep(max(0.005, poll_s * 0.5))
                    if save_trigger is not None:
                        save_perf_box["t"] = save_trigger(watch_file, c)
                    else:
                        new_text = _mutate_source_for_revision(base_text, c)
                        tmp_w = watch_file.parent / f".{watch_file.name}.tmp.{c}"
                        with tmp_w.open("w", encoding="utf-8", newline="\n") as fh:
                            fh.write(new_text)
                            fh.flush()
                        tmp_w.replace(watch_file)
                        save_perf_box["t"] = time.perf_counter()

                writer_t = threading.Thread(target=_do_write, daemon=True)
                writer_t.start()
                save_ev = wait_for_file_save(
                    watch_file,
                    baseline,
                    poll_interval_s=poll_s,
                    timeout_s=save_timeout_s,
                    save_perf_ref=lambda: save_perf_box["t"],
                )
                writer_t.join(timeout=2.0)
            else:
                save_ev = wait_for_file_save(
                    watch_file,
                    baseline,
                    poll_interval_s=poll_s,
                    timeout_s=save_timeout_s,
                )

            if save_ev is None:
                tele_now = transport_open_telemetry(dev)
                samples.append(
                    {
                        "cycle": cyc,
                        "module": mod_label,
                        "source": rel_src,
                        "transport_class": tclass,
                        "serial_port_opened": tele_now["serial_port_opened"],
                        "measurement_mode": top_measurement_mode,
                        "is_simulated": transport_is_simulated,
                        "ok": False,
                        "outcome_category": "timeout",
                        "error_code": "save_wait_timeout",
                        "error_message": f"No file save detected on '{watch_file.name}' within {save_timeout_s}s.",
                        "missing_nodes": list(REQUIRED_E2E_NODES),
                        "failed_nodes": [],
                        "within_2s_budget": False,
                        "hardware_e2e_pass": False,
                        "simulated_e2e_pass": False,
                        "real_2s_claim_allowed": False,
                        "timing_ms": {k: None for k in E2E_STAGE_METRICS},
                        "nodes": {n: {"present": False, "passed": False} for n in REQUIRED_E2E_NODES},
                    }
                )
                continue

            baseline = save_ev["snapshot"]
            push_res = harness.push(
                watch_file,
                target=profile.name,
                name=mod_label,
                persist=persist,
                run_mock=run_mock,
                synthetic=synthetic,
            )
            verify_done_perf_s = time.perf_counter()
            tele_after = transport_open_telemetry(dev)
            sample = evaluate_e2e_sample(
                cycle=cyc,
                module_name=mod_label,
                source_label=rel_src,
                save_event=save_ev,
                push_res=push_res,
                verify_done_perf_s=verify_done_perf_s,
                run_mock=run_mock,
                synthetic=synthetic,
                transport_is_simulated=transport_is_simulated,
                transport_class=tclass,
                physical_serial_opened=tele_after["serial_port_opened"],
                previous_crc32=prev_crc,
            )
            rb_crc = sample["nodes"]["readback_verify"].get("reported_crc32")
            if sample["ok"] and rb_crc:
                prev_crc = rb_crc
            samples.append(sample)

    if simulate_saves or save_trigger is not None:
        with tempfile.TemporaryDirectory(prefix=f"mdl_e2e_{mod_label}_") as td:
            tmp_dir = Path(td) / mod_label
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp_mod = tmp_dir / "module.c"
            tmp_mod.write_bytes(resolved_src.read_bytes())
            _run_cycles_on(tmp_mod, use_trigger=True)
    else:
        _run_cycles_on(resolved_src, use_trigger=False)

    # Capture ACTUAL observed serial-open telemetry AFTER execution (never guessed)
    final_tele = transport_open_telemetry(dev)
    environment = {
        **base_env,
        "transport_kind": type(dev).__name__ if dev is not None else "None",
        **final_tele,
    }

    # Aggregate statistics across valid (all-7-nodes-passed) samples only
    valid_samples = [s for s in samples if s["ok"]]
    stage_stats: dict[str, dict[str, Any]] = {}
    for key in E2E_STAGE_METRICS:
        vals = [
            float(s["timing_ms"][key])
            for s in valid_samples
            if s.get("timing_ms", {}).get(key) is not None
        ]
        stage_stats[key] = summarize_series(vals)

    category_counts: dict[str, int] = {}
    for s in samples:
        cat = str(s["outcome_category"])
        category_counts[cat] = category_counts.get(cat, 0) + 1

    failed_samples = [s for s in samples if not s["ok"]]
    all_cycles_ok = len(failed_samples) == 0 and len(valid_samples) == cycles
    all_within_2s = all_cycles_ok and all(s["within_2s_budget"] for s in valid_samples)
    hardware_e2e_verified = bool(
        all_within_2s
        and tclass == "physical_serial"
        and final_tele["serial_port_opened"] is True
        and all(s["hardware_e2e_pass"] for s in valid_samples)
    )

    if tclass == "unknown":
        verdict = "UNVERIFIED_UNKNOWN_TRANSPORT"
    elif hardware_e2e_verified:
        verdict = "HIL_E2E_PASS_UNDER_2S"
    elif all_cycles_ok and tclass in ("mock", "simulated_serial"):
        verdict = "SIMULATED_E2E_ALL_NODES_OK_NOT_HIL"
    elif all_cycles_ok and tclass == "physical_serial":
        verdict = "HIL_E2E_OVER_2S_BUDGET"
    else:
        verdict = "E2E_FAILED_OR_INCOMPLETE"

    exit_code = EXIT_OK if all_cycles_ok else EXIT_DEVICE_ERROR
    if failed_samples and all(
        s["outcome_category"] in ("mock_failed", "compile_pack_failed") for s in failed_samples
    ):
        exit_code = EXIT_BUILD_ERROR

    return {
        "schema_version": "mdl.p3.save_to_effective.v1",
        "ok": all_cycles_ok,
        "verdict": verdict,
        "measurement_mode": top_measurement_mode,
        "hardware_e2e_verified": hardware_e2e_verified,
        "real_2s_claim_allowed": hardware_e2e_verified,
        "exit_code": exit_code,
        "command": cli_command,
        "environment": environment,
        "config": {
            "target": profile.name,
            "module": mod_label,
            "source": rel_src,
            "cycles": cycles,
            "poll_ms": poll_ms,
            "run_mock": run_mock,
            "persist": persist,
            "synthetic": synthetic,
            "simulate_saves": simulate_saves,
            "budget_ms": BUDGET_E2E_MS,
            "required_nodes": list(REQUIRED_E2E_NODES),
        },
        "summary": {
            "cycles_total": len(samples),
            "cycles_all_nodes_passed": len(valid_samples),
            "cycles_failed_or_incomplete": len(failed_samples),
            "cycles_within_2s_budget": sum(1 for s in valid_samples if s["within_2s_budget"]),
            "outcome_counts": category_counts,
            "stage_stats_ms": stage_stats,
        },
        "samples": samples,
        "failures": [
            {
                "cycle": s["cycle"],
                "outcome_category": s["outcome_category"],
                "error_code": s["error_code"],
                "error_message": s["error_message"],
                "missing_nodes": s["missing_nodes"],
                "failed_nodes": s["failed_nodes"],
            }
            for s in failed_samples
        ],
        "hil_measurement_preconditions": _build_hil_preconditions(profile.name),
    }


def format_e2e_human(report: dict[str, Any]) -> str:
    cfg = report.get("config") or {}
    summ = report.get("summary") or {}
    st = summ.get("stage_stats_ms") or {}
    lines = [
        f"[{report.get('verdict')}] target={cfg.get('target')} module={cfg.get('module')} "
        f"mode={report.get('measurement_mode')} persist={cfg.get('persist')} "
        f"cycles={summ.get('cycles_all_nodes_passed')}/{summ.get('cycles_total')}",
        f"  outcomes : {summ.get('outcome_counts')}",
    ]
    e2e = st.get("end_to_end_ms") or {}
    if e2e.get("count"):
        lines.append(
            "  stages p50 (ms): "
            f"detect={st['detect_ms']['p50_ms']} "
            f"mock={st['mock_ms']['p50_ms']} "
            f"compile+pack={st['compile_pack_ms']['p50_ms']} "
            f"send={st['send_ms']['p50_ms']} "
            f"ack={st['device_ack_ms']['p50_ms']} "
            f"verify={st['verify_ms']['p50_ms']} | "
            f"e2e p50={e2e['p50_ms']} p95={e2e['p95_ms']} max={e2e['max_ms']}"
        )
    if not report.get("real_2s_claim_allowed"):
        lines.append(
            "  NOTE: Real hardware `<2s` NOT verified in this run "
            f"(hardware_e2e_verified={report.get('hardware_e2e_verified')})."
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="mdl-watch-e2e",
        description="ESP32-S31 save-to-effective (< 2s) 7-node measurement runner reusing Harness.push().",
    )
    ap.add_argument("source", help="Path to module.c or module directory.")
    ap.add_argument("--target", default="esp32s31", help="Target profile (default: esp32s31).")
    ap.add_argument("--name", default=None, help="Override module name.")
    ap.add_argument("--port", default=None, help="Hardware serial port (e.g. COM7).")
    ap.add_argument("--baud", type=int, default=921600, help="Serial baud rate (default: 921600).")
    ap.add_argument("--mock", action="store_true", help="Use MockDeviceTransport (offline simulation).")
    ap.add_argument("--mock-run", action="store_true", help="Execute native mock_host check (required for all-7-nodes pass).")
    ap.add_argument("--persist", action="store_true", help="Persist to Flash (default: False, RAM-only).")
    ap.add_argument("--synthetic", action="store_true", help="Use synthetic .mdl instead of real cross-compiler.")
    ap.add_argument("--simulate-saves", action="store_true", help="Trigger real file saves on an isolated temp copy.")
    ap.add_argument("--cycles", type=int, default=1, help="Number of save-to-effective cycles (default: 1).")
    ap.add_argument("--poll-ms", type=float, default=20.0, help="File watcher polling interval in ms (default: 20).")
    ap.add_argument("--save-timeout", type=float, default=60.0, help="Seconds to wait for each save event.")
    ap.add_argument("--dict", dest="dict_path", default=str(DEFAULT_DICT_PATH), help="Dictionary JSON path.")
    ap.add_argument("--out", default=None, help="Optional JSON report output file path.")
    ap.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_arg_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = ap.parse_args(raw_argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_ARG_ERROR

    if bool(args.mock) == bool(args.port):
        msg = "Specify exactly one transport: either --mock (offline simulation) or --port <PORT> (hardware HIL)."
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": {"code": "invalid_arguments", "message": msg}}, indent=2) + "\n")
        else:
            sys.stderr.write(f"[ERROR] {msg}\n")
        return EXIT_ARG_ERROR

    if bool(args.synthetic) and bool(args.port):
        msg = "Refusing `--synthetic` with physical `--port`: synthetic images are restricted to offline `--mock`."
        if args.json:
            sys.stdout.write(
                json.dumps({"ok": False, "error": {"code": "synthetic_forbidden_on_serial", "message": msg}}, indent=2)
                + "\n"
            )
        else:
            sys.stderr.write(f"[ERROR] {msg}\n")
        return EXIT_ARG_ERROR

    try:
        codec = DictCodec.load(args.dict_path)
        transport: Any = (
            MockDeviceTransport(target=args.target, dict_codec=codec)
            if args.mock
            else SerialDeviceTransport(args.port, args.baud, target=args.target)
        )
    except (DictError, KeyError, ValueError) as exc:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": {"code": "invalid_arguments", "message": str(exc)}}, indent=2) + "\n")
        else:
            sys.stderr.write(f"[ERROR] {exc}\n")
        return EXIT_ARG_ERROR

    try:
        harness = MdlHarness(transport=transport, dict_codec=codec)
        cli_cmd = "python -m mdl.tools.harness.save_to_effective " + " ".join(raw_argv)
        report = run_save_to_effective(
            args.source,
            harness=harness,
            target=args.target,
            name=args.name,
            cycles=args.cycles,
            poll_ms=args.poll_ms,
            save_timeout_s=args.save_timeout,
            run_mock=bool(args.mock_run),
            persist=bool(args.persist),
            synthetic=bool(args.synthetic),
            simulate_saves=bool(args.simulate_saves),
            cli_command=cli_cmd.strip(),
        )
    except (FileNotFoundError, ValueError, KeyError, OSError) as exc:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": {"code": "invalid_arguments", "message": str(exc)}}, indent=2) + "\n")
        else:
            sys.stderr.write(f"[ERROR] {exc}\n")
        return EXIT_ARG_ERROR
    finally:
        transport.close()

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_e2e_human(report) + "\n")
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
