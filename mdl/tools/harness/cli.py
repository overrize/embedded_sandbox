#!/usr/bin/env python3
"""
Unified CLI entry point for the cross-architecture MDL Harness SDK.

Callable identically as:
    python -m mdl.tools.harness <command> [options] [--json]
    python mdl/tools/harness/cli.py <command> [options] [--json]

Exit codes:
    0 = success
    2 = invalid arguments / missing input file
    3 = build / compile / pack / dictionary validation error
    4 = device / transport / OOM / ABI / arch error
    5 = resource / slot / command conflict error
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Support direct execution (`python mdl/tools/harness/cli.py`) as well as `-m mdl.tools.harness`
if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.offline_bench import (  # noqa: E402
    format_human_report as format_offline_bench_human,
    run_offline_benchmark,
)
from mdl.tools.harness.save_to_effective import (  # noqa: E402
    format_e2e_human,
    run_save_to_effective,
)
from mdl.tools.harness.watch_dev import (  # noqa: E402
    DEFAULT_DEBOUNCE_MS,
    DEFAULT_POLL_MS,
    DEFAULT_WATCH_BAUD,
    DEFAULT_WATCH_TARGET,
    _require_finite_float,
    format_watch_event_human,
    resolve_watch_source,
    run_dev_watch,
    safe_dump_json_for_stream,
    safe_write_text,
    validate_watch_output_paths,
)
from mdl.tools.harness.dict_codec import (  # noqa: E402
    DEFAULT_C_HEADER_PATH,
    DEFAULT_DICT_PATH,
    DictCodec,
    DictError,
    stamp_dict_file,
)
from mdl.tools.harness.transport import (  # noqa: E402
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MockDeviceTransport,
    SerialDeviceTransport,
)


def _parse_extra_mem(items: list[str] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for raw in items or []:
        if "=" not in raw:
            raise ValueError(f"Invalid --mem '{raw}': expected region=bytes (e.g. psram=65536)")
        k, v = raw.split("=", 1)
        out[k.strip()] = int(v.strip(), 0)
    return out


def _make_common_parser(*, suppress_defaults: bool) -> argparse.ArgumentParser:
    d = argparse.SUPPRESS if suppress_defaults else None
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Emit deterministic structured JSON on stdout (for dsh, scripts, and Coding Agents).",
    )
    p.add_argument(
        "--mock",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Use in-memory MockDeviceTransport instead of a hardware serial port.",
    )
    p.add_argument(
        "--mock-target",
        default=d if suppress_defaults else "at32f435",
        help="Target profile for --mock (at32f435 or esp32s31; default: at32f435).",
    )
    p.add_argument(
        "--mock-state",
        default=d,
        help="Optional JSON file to persist raw MockDeviceTransport state across CLI calls.",
    )
    p.add_argument("--port", default=d, help="Hardware serial port (e.g. COM5 or /dev/ttyACM0).")
    p.add_argument(
        "--baud",
        type=int,
        default=d if suppress_defaults else 115200,
        help="Serial baud rate (default: 115200).",
    )
    p.add_argument(
        "--dict",
        dest="dict_path",
        default=d if suppress_defaults else str(DEFAULT_DICT_PATH),
        help="Path to versioned dictionary JSON (default: mdl/spec/dict_v1.json).",
    )
    return p


def _build_parser() -> argparse.ArgumentParser:
    root_common = _make_common_parser(suppress_defaults=False)
    sub_common = _make_common_parser(suppress_defaults=True)

    ap = argparse.ArgumentParser(
        prog="mdl-harness",
        description="Cross-architecture MDL self-description & Agent-Ready Harness CLI.",
        parents=[root_common],
    )
    sub = ap.add_subparsers(dest="command", required=True)

    # inspect
    sub.add_parser("inspect", parents=[sub_common], help="Zero-cache full device panorama.")

    # check
    p_chk = sub.add_parser(
        "check", parents=[sub_common], help="Offline compile, pack, and dict metadata precheck."
    )
    p_chk.add_argument("source", help="Path to module.c, module directory, or prebuilt .mdl.")
    p_chk.add_argument("--target", default="at32f435", help="Target profile (at32f435 | esp32s31).")
    p_chk.add_argument("--name", default=None, help="Override module name.")
    p_chk.add_argument("--meta-file", default=None, help="Optional JSON file with module dict metadata.")
    p_chk.add_argument("--mock-run", action="store_true", help="Run native mock_host precheck.")
    p_chk.add_argument(
        "--synthetic",
        action="store_true",
        help="Build a format-valid synthetic .mdl (for offline/CI or RV32 transport testing).",
    )
    p_chk.add_argument(
        "--mem",
        action="append",
        default=None,
        help="Additional memory region hint (e.g. --mem psram=65536 --mem dma=4096).",
    )
    p_chk.add_argument(
        "--against-device",
        action="store_true",
        help="Also verify ABI/arch compatibility against the connected device.",
    )

    # push
    p_push = sub.add_parser(
        "push", parents=[sub_common], help="Check, pack, transfer, and verify a module on device."
    )
    p_push.add_argument("source", help="Path to module.c, module directory, or prebuilt .mdl.")
    p_push.add_argument("--target", default=None, help="Target profile (inferred from device if omitted).")
    p_push.add_argument("--name", default=None, help="Override module name.")
    p_push.add_argument("--persist", action="store_true", help="Persist module in Flash across reboots.")
    p_push.add_argument("--meta-file", default=None, help="Optional JSON file with module dict metadata.")
    p_push.add_argument("--mock-run", action="store_true", help="Run native mock_host precheck.")
    p_push.add_argument("--synthetic", action="store_true", help="Use synthetic .mdl builder.")
    p_push.add_argument("--mem", action="append", default=None, help="Additional memory hint (region=bytes).")

    # unload
    p_un = sub.add_parser("unload", parents=[sub_common], help="Unload a module from device.")
    p_un.add_argument("name", nargs="?", default=None, help="Module name (optional if single active).")
    p_un.add_argument("--forget", action="store_true", help="Also erase from Flash persist store.")

    # param
    p_par = sub.add_parser("param", parents=[sub_common], help="Live parameter get/set.")
    par_sub = p_par.add_subparsers(dest="param_cmd", required=True)
    p_pg = par_sub.add_parser("get", parents=[sub_common], help="Read one or all live parameters.")
    p_pg.add_argument("module", help="Loaded module name.")
    p_pg.add_argument("key", nargs="?", default=None, help="Optional parameter key or numeric key_id.")

    p_ps = par_sub.add_parser("set", parents=[sub_common], help="Hot-update a live parameter.")
    p_ps.add_argument("module", help="Loaded module name.")
    p_ps.add_argument("key", help="Parameter key name or numeric key_id.")
    p_ps.add_argument("value", help="New integer/boolean value.")

    # logs
    p_log = sub.add_parser("logs", parents=[sub_common], help="Read recent device console logs.")
    p_log.add_argument("--max-lines", type=int, default=50, help="Maximum lines to return.")

    # bench
    p_b = sub.add_parser("bench", parents=[sub_common], help="Measure and summarize latency.")
    p_b.add_argument("--iterations", type=int, default=5, help="Number of measured inspect iterations.")

    # bench-offline
    p_bo = sub.add_parser(
        "bench-offline",
        parents=[sub_common],
        help="Offline PC compile/link/pack/mock benchmark (never opens serial).",
    )
    p_bo.add_argument("--target", default="esp32s31", help="Target profile (default: esp32s31).")
    p_bo.add_argument(
        "--modules",
        nargs="+",
        default=None,
        help="Module .c file(s) or directories to benchmark.",
    )
    p_bo.add_argument("--warm-runs", type=int, default=10, help="Warm iterations per module (default: 10).")
    p_bo.add_argument("--no-mock", action="store_true", help="Skip native mock_host stage.")
    p_bo.add_argument("--out", default=None, help="Optional JSON report output file path.")

    # watch (K5.9-O daily continuous developer hot-reload, RAM-only)
    p_w = sub.add_parser(
        "watch",
        parents=[sub_common],
        help="Continuously watch a real module.c and hot-reload RAM-only on save until Ctrl+C.",
    )
    p_w.add_argument("source", help="Path to real module.c or module directory (NEVER modified).")
    p_w.add_argument(
        "--target",
        default=DEFAULT_WATCH_TARGET,
        help=f"Target profile (default: {DEFAULT_WATCH_TARGET}).",
    )
    p_w.add_argument("--name", default=None, help="Override module name.")
    p_w.add_argument(
        "--no-mock",
        action="store_true",
        help="Disable default native mock_host precheck (enabled by default).",
    )
    p_w.add_argument(
        "--no-initial-push",
        action="store_true",
        help="Do not push on startup; wait for the first subsequent file save.",
    )
    p_w.add_argument(
        "--poll-ms",
        type=float,
        default=DEFAULT_POLL_MS,
        help=f"File watcher poll interval in ms (default: {DEFAULT_POLL_MS}).",
    )
    p_w.add_argument(
        "--debounce-ms",
        type=float,
        default=DEFAULT_DEBOUNCE_MS,
        help=f"Debounce settle window in ms for atomic editor saves (default: {DEFAULT_DEBOUNCE_MS}).",
    )
    p_w.add_argument(
        "--max-cycles",
        type=int,
        default=0,
        help="Bounded test mode: stop after N non-duplicate save cycles (0 = watch until Ctrl+C).",
    )
    p_w.add_argument(
        "--expected-elf-sha256",
        default="",
        help="Optional pinned device app_elf_sha256 identity (fail-closed if mismatched).",
    )
    p_w.add_argument(
        "--require-safe-boot",
        action="store_true",
        help="Fail-closed unless device reports read-only SAFE_BOOT.",
    )
    p_w.add_argument(
        "--require-empty-target-slot",
        action="store_true",
        help="Fail-closed on startup if the watched module name is already loaded in RAM.",
    )
    p_w.add_argument(
        "--unload-on-exit",
        action="store_true",
        help="On clean Ctrl+C / max-cycles exit, RAM-unload ONLY the watched module (never --forget, never others).",
    )
    p_w.add_argument(
        "--synthetic",
        action="store_true",
        help="Offline --mock only: use synthetic .mdl builder (strictly forbidden with --port).",
    )
    p_w.add_argument("--event-log", default=None, help="Optional JSONL path for structured watch events.")
    p_w.add_argument("--out", default=None, help="Optional final JSON summary output path.")

    # watch-e2e
    p_we = sub.add_parser(
        "watch-e2e",
        parents=[sub_common],
        help="Measure save-to-effective (< 2s) across all 7 milestones reusing Harness.push().",
    )
    p_we.add_argument("source", help="Path to module.c or module directory.")
    p_we.add_argument("--target", default="esp32s31", help="Target profile (default: esp32s31).")
    p_we.add_argument("--name", default=None, help="Override module name.")
    p_we.add_argument("--mock-run", action="store_true", help="Run native mock_host check (required for all-7-nodes pass).")
    p_we.add_argument("--persist", action="store_true", help="Persist to Flash (default: False, RAM-only).")
    p_we.add_argument("--synthetic", action="store_true", help="Use synthetic .mdl instead of real cross-compiler.")
    p_we.add_argument("--simulate-saves", action="store_true", help="Trigger real file saves on an isolated temp copy.")
    p_we.add_argument("--cycles", type=int, default=1, help="Number of save-to-effective cycles (default: 1).")
    p_we.add_argument("--poll-ms", type=float, default=20.0, help="File watcher poll interval in ms (default: 20).")
    p_we.add_argument("--save-timeout", type=float, default=60.0, help="Seconds to wait for each save event.")
    p_we.add_argument("--out", default=None, help="Optional JSON report output file path.")

    # targets
    p_t = sub.add_parser("targets", parents=[sub_common], help="List supported cross-arch target profiles.")
    p_t.add_argument("--probe", action="store_true", help="Probe local cross-compiler toolchains.")

    # mock-reboot
    sub.add_parser(
        "mock-reboot",
        parents=[sub_common],
        help="Simulate power-cycle reboot on MockDeviceTransport (drops RAM, restores Flash).",
    )

    # dict
    p_d = sub.add_parser("dict", parents=[sub_common], help="Dictionary inspection & header generation.")
    d_sub = p_d.add_subparsers(dest="dict_cmd", required=True)
    d_sub.add_parser("info", parents=[sub_common], help="Show dictionary version, CRC32, and counts.")
    d_sub.add_parser("stamp", parents=[sub_common], help="Recompute and stamp dict_crc32 in dict JSON.")
    p_gh = d_sub.add_parser("gen-header", parents=[sub_common], help="Generate C header mdl_dict_v1.h.")
    p_gh.add_argument("--out", default=str(DEFAULT_C_HEADER_PATH), help="Output header path.")
    p_gh.add_argument("--check", action="store_true", help="Verify header matches dict without overwriting.")
    p_dec = d_sub.add_parser("decode", parents=[sub_common], help="Expand compact hex or JSON metadata.")
    p_dec.add_argument("payload", help="Compact metadata hex string or JSON string.")

    return ap


def _open_transport(args: argparse.Namespace, codec: DictCodec) -> tuple[Any, Path | None]:
    state_path = Path(args.mock_state) if getattr(args, "mock_state", None) else None
    if getattr(args, "mock", False):
        if state_path and state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            return MockDeviceTransport.from_device_state(state, dict_codec=codec), state_path
        return MockDeviceTransport(target=args.mock_target, dict_codec=codec), state_path
    if getattr(args, "port", None):
        target = getattr(args, "target", None) or getattr(args, "mock_target", "at32f435")
        return SerialDeviceTransport(args.port, args.baud, target=target), None
    return None, None


def _save_mock_state(transport: Any, state_path: Path | None) -> None:
    if state_path is not None and isinstance(transport, MockDeviceTransport):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(transport.export_device_state(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def _format_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        err = result.get("error", {})
        lines = [
            f"[ERROR] ({err.get('code', 'error')}, exit={err.get('exit_code', 1)}): {err.get('message', '')}",
        ]
        if err.get("next_action"):
            lines.append(f"  next_action: {err['next_action']}")
        return "\n".join(lines)

    action = result.get("action", "")
    data = result.get("data", {})
    timing = result.get("timing_ms", {})
    lines = [f"[OK] {action} ({timing.get('total', 0.0)} ms)"]

    if action == "inspect":
        dev = data["device"]
        lines.append(
            f"  device : {dev.get('chip')} ({dev['arch']['key']}) ABI v{dev.get('abi_ver')} "
            f"slots={dev.get('active_slots')}/{dev.get('max_slots')} transport={dev.get('transport')}"
        )
        for rk, r in data["memory"]["regions"].items():
            lines.append(
                f"  mem[{rk}] : used={r['used_bytes']}B free={r['free_bytes']}B total={r['total_bytes']}B"
            )
        for m in data["modules"]:
            pflag = "FLASH" if m["persisted"] else "RAM"
            lines.append(
                f"  slot[{m['slot']}] {m['name']} v{m.get('version') or '?'} ({pflag}): {m['summary']}"
            )
        if data.get("persisted_modules"):
            p_desc = ", ".join(
                f"{pm['name']}({pm.get('stored_bytes', 0)}B)" for pm in data["persisted_modules"]
            )
            lines.append(f"  flash_store : {len(data['persisted_modules'])} persisted [{p_desc}]")
        for w in data.get("warnings", []):
            lines.append(f"  WARN[{w['code']}]: {w['message']}")
    elif action == "push":
        lines.append(
            f"  pushed '{data['name']}' target={data['target']} persist={data['persisted']} "
            f"replaced={data['replaced']} image={data['image_bytes']}B meta={data['dict_meta_size_bytes']}B"
        )
    elif action == "check":
        lines.append(
            f"  checked '{data['name']}' target={data['target']} mode={data['build_mode']} "
            f"meta={data['dict_meta_size_bytes']}B summary=\"{data['dict_meta_expanded']['summary']}\""
        )
    elif action == "param_get":
        if "params" in data:
            for p in data["params"]:
                lines.append(f"  {p['key']} (id={p['key_id']}) = {p['value']} {p['unit']} [{p['min']}..{p['max']}]")
        elif "param" in data:
            p = data["param"]
            lines.append(f"  {p['key']} (id={p['key_id']}) = {p['value']} {p['unit']} [{p['min']}..{p['max']}]")
    elif action == "param_set":
        lines.append(
            f"  {data.get('module')}.{data.get('key', data.get('key_id'))}: "
            f"{data.get('old_value')} -> {data.get('new_value')} {data.get('unit', '')}"
        )
    else:
        lines.append("  " + json.dumps(data, ensure_ascii=False))
    return "\n".join(lines)


def _emit(result: dict[str, Any], as_json: bool) -> int:
    if as_json:
        safe_write_text(sys.stdout, safe_dump_json_for_stream(result, sys.stdout) + "\n")
    else:
        safe_write_text(sys.stdout, _format_human(result) + "\n")
    if result.get("ok"):
        return EXIT_OK
    return int(result.get("error", {}).get("exit_code", EXIT_DEVICE_ERROR))


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv

    try:
        args = ap.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_ARG_ERROR
        if code == 0:
            return 0
        if want_json:
            return _emit(
                {
                    "ok": False,
                    "action": "cli_parse",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "Invalid CLI arguments.",
                        "next_action": "Run `python -m mdl.tools.harness --help` for usage.",
                        "details": {"argv": raw_argv},
                    },
                },
                True,
            )
        return EXIT_ARG_ERROR

    as_json = bool(args.json)

    # Handle `dict` utility subcommands directly
    if args.command == "dict":
        try:
            if args.dict_cmd == "stamp":
                crc = stamp_dict_file(Path(args.dict_path))
                return _emit(
                    {
                        "ok": True,
                        "action": "dict_stamp",
                        "timing_ms": {"total": 0.0},
                        "data": {"dict_path": args.dict_path, "dict_crc32": f"0x{crc:08X}"},
                    },
                    as_json,
                )
            codec = DictCodec.load(args.dict_path)
            if args.dict_cmd == "info":
                return _emit(
                    {"ok": True, "action": "dict_info", "timing_ms": {"total": 0.0}, "data": codec.info()},
                    as_json,
                )
            if args.dict_cmd == "gen-header":
                if args.check:
                    ok, msg = codec.verify_c_header_sync(args.out)
                    if not ok:
                        return _emit(
                            {
                                "ok": False,
                                "action": "dict_gen_header",
                                "timing_ms": {"total": 0.0},
                                "error": {
                                    "code": "header_out_of_sync",
                                    "exit_code": EXIT_BUILD_ERROR,
                                    "message": msg,
                                    "next_action": "Run `python -m mdl.tools.harness dict gen-header` to sync.",
                                },
                            },
                            as_json,
                        )
                    return _emit(
                        {
                            "ok": True,
                            "action": "dict_gen_header",
                            "timing_ms": {"total": 0.0},
                            "data": {"synced": True, "message": msg},
                        },
                        as_json,
                    )
                out_p = codec.write_c_header(args.out)
                return _emit(
                    {
                        "ok": True,
                        "action": "dict_gen_header",
                        "timing_ms": {"total": 0.0},
                        "data": {"header_path": str(out_p), "dict_crc32": codec.info()["dict_crc32"]},
                    },
                    as_json,
                )
            if args.dict_cmd == "decode":
                expanded = codec.expand_meta(args.payload)
                return _emit(
                    {"ok": True, "action": "dict_decode", "timing_ms": {"total": 0.0}, "data": expanded},
                    as_json,
                )
        except (DictError, ValueError, OSError) as exc:
            return _emit(
                {
                    "ok": False,
                    "action": f"dict_{args.dict_cmd}",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "dict_error",
                        "exit_code": EXIT_BUILD_ERROR,
                        "message": str(exc),
                        "next_action": "Inspect mdl/spec/dict_v1.json and payload encoding.",
                    },
                },
                as_json,
            )

    try:
        codec = DictCodec.load(args.dict_path)
    except DictError as exc:
        return _emit(
            {
                "ok": False,
                "action": args.command,
                "timing_ms": {"total": 0.0},
                "error": {
                    "code": "dict_load_error",
                    "exit_code": EXIT_BUILD_ERROR,
                    "message": str(exc),
                    "next_action": "Verify --dict points to a valid dict_v1.json.",
                },
            },
            as_json,
        )

    # Handle `bench-offline` strictly offline BEFORE opening any transport
    if args.command == "bench-offline":
        if getattr(args, "port", None):
            return _emit(
                {
                    "ok": False,
                    "action": "bench_offline",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "offline_only",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "`bench-offline` is strictly offline and does not accept --port.",
                        "next_action": "Re-run without --port.",
                    },
                },
                as_json,
            )
        try:
            cli_cmd = "python -m mdl.tools.harness " + " ".join(raw_argv)
            report = run_offline_benchmark(
                modules=args.modules,
                target=args.target,
                warm_runs=args.warm_runs,
                run_mock=not bool(args.no_mock),
                dict_path=args.dict_path,
                cli_command=cli_cmd.strip(),
            )
        except (ValueError, KeyError, DictError, OSError) as exc:
            return _emit(
                {
                    "ok": False,
                    "action": "bench_offline",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": str(exc),
                        "next_action": "Check --target, --modules, --warm-runs, and --dict.",
                    },
                },
                as_json,
            )
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if as_json:
            sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_offline_bench_human(report) + "\n")
        return int(report["exit_code"])

    # Handle `watch` (K5.9-O daily continuous developer hot-reload, strictly RAM-only)
    if args.command == "watch":
        use_mock = bool(getattr(args, "mock", False))
        use_port = getattr(args, "port", None)
        if use_mock == bool(use_port):
            return _emit(
                {
                    "ok": False,
                    "action": "watch",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "Specify exactly one transport: --port <PORT> (hardware) or --mock (offline simulation).",
                        "next_action": "Pass `--port COM7` for ESP32-S31 hardware or `--mock` for offline simulation.",
                    },
                },
                as_json,
            )
        if bool(args.synthetic) and bool(use_port):
            return _emit(
                {
                    "ok": False,
                    "action": "watch",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "synthetic_forbidden_on_serial",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "Refusing `watch --synthetic` with physical `--port`: synthetic images are restricted to offline `--mock`.",
                        "next_action": "Omit `--synthetic` when watching against hardware `--port`.",
                    },
                },
                as_json,
            )
        baud_explicit = any(a == "--baud" or a.startswith("--baud=") for a in raw_argv)
        watch_baud = int(args.baud) if baud_explicit else (
            DEFAULT_WATCH_BAUD if args.target == DEFAULT_WATCH_TARGET else int(args.baud)
        )
        # Validate arguments, source file, and output path collisions strictly BEFORE constructing/opening any transport!
        raw_mock_state = getattr(args, "mock_state", None)
        try:
            _require_finite_float("--poll-ms", args.poll_ms, allow_zero=False)
            _require_finite_float("--debounce-ms", args.debounce_ms, allow_zero=True)
            if args.max_cycles < 0:
                raise ValueError(f"--max-cycles must be >= 0, got {args.max_cycles}")
            resolved_src, _ = resolve_watch_source(args.source, name_override=args.name)
            validate_watch_output_paths(
                resolved_src,
                source_input=args.source,
                out_path=args.out,
                event_log_path=args.event_log,
                mock_state_path=raw_mock_state,
            )
        except (FileNotFoundError, ValueError, KeyError, OSError) as exc:
            return _emit(
                {
                    "ok": False,
                    "action": "watch",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": str(exc),
                        "next_action": "Verify source path, output paths, --target, --poll-ms, --debounce-ms, and --max-cycles.",
                    },
                },
                as_json,
            )
        dw_transport: Any = None
        dw_state_path = Path(raw_mock_state) if raw_mock_state else None
        try:
            if use_mock:
                if dw_state_path and dw_state_path.is_file():
                    dw_state = json.loads(dw_state_path.read_text(encoding="utf-8"))
                    dw_transport = MockDeviceTransport.from_device_state(dw_state, dict_codec=codec)
                else:
                    dw_transport = MockDeviceTransport(target=args.target, dict_codec=codec)
            else:
                dw_transport = SerialDeviceTransport(use_port, watch_baud, target=args.target)
            dw_harness = MdlHarness(transport=dw_transport, dict_codec=codec)
            cli_cmd = "python -m mdl.tools.harness " + " ".join(raw_argv)
            ev_cb = None if as_json else (lambda ev: safe_write_text(sys.stdout, format_watch_event_human(ev) + "\n"))
            report = run_dev_watch(
                args.source,
                harness=dw_harness,
                target=args.target,
                name=args.name,
                run_mock=not bool(args.no_mock),
                synthetic=bool(args.synthetic),
                initial_push=not bool(args.no_initial_push),
                poll_ms=args.poll_ms,
                debounce_ms=args.debounce_ms,
                max_cycles=args.max_cycles,
                expected_elf_sha256=args.expected_elf_sha256,
                require_safe_boot=bool(args.require_safe_boot),
                require_empty_target_slot=bool(args.require_empty_target_slot),
                unload_on_exit=bool(args.unload_on_exit),
                event_log_path=args.event_log,
                out_path=args.out,
                mock_state_path=raw_mock_state,
                event_callback=ev_cb,
                cli_command=cli_cmd.strip(),
            )
            if use_mock and dw_state_path is not None and report.get("ok"):
                _save_mock_state(dw_transport, dw_state_path)
        except (FileNotFoundError, ValueError, KeyError, DictError, OSError) as exc:
            return _emit(
                {
                    "ok": False,
                    "action": "watch",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": str(exc),
                        "next_action": "Verify source path, output paths, --target, --poll-ms, --debounce-ms, and --max-cycles.",
                    },
                },
                as_json,
            )
        finally:
            if dw_transport is not None:
                dw_transport.close()
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if as_json:
            safe_write_text(sys.stdout, safe_dump_json_for_stream(report, sys.stdout) + "\n")
        return int(report["exit_code"])

    # Handle `watch-e2e` (reuses MdlHarness.push() + explicit transport selection)
    if args.command == "watch-e2e":
        use_mock = bool(getattr(args, "mock", False))
        use_port = getattr(args, "port", None)
        if use_mock == bool(use_port):
            return _emit(
                {
                    "ok": False,
                    "action": "watch_e2e",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "Specify exactly one transport: --mock (offline simulation) or --port <PORT> (hardware HIL).",
                        "next_action": "Pass either `--mock` or `--port COM7`.",
                    },
                },
                as_json,
            )
        if bool(args.synthetic) and bool(use_port):
            return _emit(
                {
                    "ok": False,
                    "action": "watch_e2e",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "synthetic_forbidden_on_serial",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "Refusing `--synthetic` with physical `--port`: synthetic images are restricted to offline `--mock`.",
                        "next_action": "Use `--mock --synthetic` for offline simulation, or omit `--synthetic` for hardware HIL.",
                    },
                },
                as_json,
            )
        w_transport: Any = None
        try:
            if use_mock:
                w_transport = MockDeviceTransport(target=args.target, dict_codec=codec)
            else:
                w_transport = SerialDeviceTransport(use_port, args.baud, target=args.target)
            w_harness = MdlHarness(transport=w_transport, dict_codec=codec)
            cli_cmd = "python -m mdl.tools.harness " + " ".join(raw_argv)
            report = run_save_to_effective(
                args.source,
                harness=w_harness,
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
        except (FileNotFoundError, ValueError, KeyError, DictError, OSError) as exc:
            return _emit(
                {
                    "ok": False,
                    "action": "watch_e2e",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "invalid_arguments",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": str(exc),
                        "next_action": "Verify source path, --target, --cycles, and --poll-ms.",
                    },
                },
                as_json,
            )
        finally:
            if w_transport is not None:
                w_transport.close()
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if as_json:
            sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_e2e_human(report) + "\n")
        return int(report["exit_code"])

    if args.command == "push" and bool(getattr(args, "synthetic", False)) and bool(getattr(args, "port", None)):
        return _emit(
            {
                "ok": False,
                "action": "push",
                "timing_ms": {"total": 0.0},
                "error": {
                    "code": "synthetic_forbidden_on_serial",
                    "exit_code": EXIT_ARG_ERROR,
                    "message": "Refusing `push --synthetic` with physical `--port`: synthetic images are restricted to offline `--mock`.",
                    "next_action": "Use `--mock --synthetic` for offline testing, or omit `--synthetic` to push a real build.",
                },
            },
            as_json,
        )

    transport = None
    state_path = None
    try:
        transport, state_path = _open_transport(args, codec)
        harness = MdlHarness(transport=transport, dict_codec=codec)

        if args.command == "targets":
            res = harness.targets_info(probe=bool(args.probe))
        elif args.command == "inspect":
            res = harness.inspect()
        elif args.command == "check":
            extra_mem = _parse_extra_mem(args.mem)
            res = harness.check(
                args.source,
                target=args.target,
                name=args.name,
                meta_file=args.meta_file,
                run_mock=bool(args.mock_run),
                synthetic=bool(args.synthetic),
                extra_mem=extra_mem,
                against_device=bool(args.against_device),
            )
        elif args.command == "push":
            extra_mem = _parse_extra_mem(args.mem)
            res = harness.push(
                args.source,
                target=args.target,
                name=args.name,
                persist=bool(args.persist),
                meta_file=args.meta_file,
                run_mock=bool(args.mock_run),
                synthetic=bool(args.synthetic),
                extra_mem=extra_mem,
            )
            if res["ok"]:
                _save_mock_state(transport, state_path)
        elif args.command == "unload":
            res = harness.unload(args.name, forget_persist=bool(args.forget))
            if res["ok"]:
                _save_mock_state(transport, state_path)
        elif args.command == "param":
            if args.param_cmd == "get":
                res = harness.param_get(args.module, args.key)
            else:
                res = harness.param_set(args.module, args.key, args.value)
                if res["ok"]:
                    _save_mock_state(transport, state_path)
        elif args.command == "logs":
            res = harness.logs(max_lines=args.max_lines)
        elif args.command == "bench":
            res = harness.bench_summary(iterations=args.iterations)
        elif args.command == "mock-reboot":
            if not isinstance(transport, MockDeviceTransport):
                res = {
                    "ok": False,
                    "action": "mock_reboot",
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "mock_required",
                        "exit_code": EXIT_ARG_ERROR,
                        "message": "`mock-reboot` is only supported with --mock.",
                        "next_action": "Pass --mock (and optionally --mock-state <file>).",
                    },
                }
            else:
                rb = transport.simulate_reboot()
                _save_mock_state(transport, state_path)
                res = {"ok": True, "action": "mock_reboot", "timing_ms": {"total": 0.0}, "data": rb}
        else:
            res = {
                "ok": False,
                "action": str(args.command),
                "timing_ms": {"total": 0.0},
                "error": {
                    "code": "unknown_command",
                    "exit_code": EXIT_ARG_ERROR,
                    "message": f"Unknown command: {args.command}",
                    "next_action": "Run --help to view supported commands.",
                },
            }
        return _emit(res, as_json)
    except ValueError as exc:
        return _emit(
            {
                "ok": False,
                "action": args.command,
                "timing_ms": {"total": 0.0},
                "error": {
                    "code": "invalid_arguments",
                    "exit_code": EXIT_ARG_ERROR,
                    "message": str(exc),
                    "next_action": "Check CLI option syntax (e.g. --mem psram=65536).",
                },
            },
            as_json,
        )
    finally:
        if transport is not None:
            transport.close()


if __name__ == "__main__":
    sys.exit(main())
