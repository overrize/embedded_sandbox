#!/usr/bin/env python3
"""
Ultra-thin MCP (Model Context Protocol) stdio JSON-RPC 2.0 adapter for MdlHarness.

Zero duplicated business logic: every MCP tool directly delegates to `MdlHarness`,
guaranteeing identical JSON schemas, error codes, `next_action` hints, and
millisecond timing breakdowns between CLI (`cli.py`) and MCP clients.

Usage:
    python mdl/tools/harness/mcp_adapter.py --mock --mock-target esp32s31
    python mdl/tools/harness/mcp_adapter.py --port COM5 --target at32f435
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from mdl.tools.harness.core import MdlHarness  # noqa: E402
from mdl.tools.harness.dict_codec import DEFAULT_DICT_PATH, DictCodec  # noqa: E402
from mdl.tools.harness.transport import MockDeviceTransport, SerialDeviceTransport  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "mdl-harness", "version": "1.0.0"}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "mdl_inspect",
        "description": (
            "Zero-cache full device panorama: arch, board, segmented memory "
            "(IRAM/DRAM/DMA/PSRAM/SRAM Arena/Flash), active modules with "
            "dictionary-expanded roles/capabilities/params, and dict warnings."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mdl_check",
        "description": (
            "Offline compile, pack, and compact dictionary metadata check without "
            "modifying the device. Accepts file/dir path or inline C source."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Path to module.c/dir/.mdl OR inline C source."},
                "is_inline_source": {"type": "boolean", "default": False},
                "target": {"type": "string", "default": "at32f435"},
                "name": {"type": "string"},
                "meta": {"type": "object", "description": "Compact dict metadata descriptor."},
                "synthetic": {"type": "boolean", "default": False},
                "extra_mem": {"type": "object"},
                "against_device": {"type": "boolean", "default": False},
            },
            "required": ["source"],
        },
    },
    {
        "name": "mdl_push",
        "description": (
            "Check, pack, transfer, and verify a module on the connected device. "
            "Returns per-stage millisecond timing breakdown; never touches device if check fails."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "is_inline_source": {"type": "boolean", "default": False},
                "target": {"type": "string"},
                "name": {"type": "string"},
                "persist": {"type": "boolean", "default": False},
                "meta": {"type": "object"},
                "synthetic": {"type": "boolean", "default": False},
                "extra_mem": {"type": "object"},
            },
            "required": ["source"],
        },
    },
    {
        "name": "mdl_unload",
        "description": "Unload a resident module by name (or active slot if omitted) and reclaim memory/resources.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "forget_persist": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mdl_param_get",
        "description": "Read one or all live parameters from a loaded module, enriched with dictionary labels/units.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "module": {"type": "string"},
                "key": {"description": "Parameter key name or numeric key_id (optional)."},
            },
            "required": ["module"],
        },
    },
    {
        "name": "mdl_param_set",
        "description": "Hot-update a live parameter on a loaded module without reloading.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "module": {"type": "string"},
                "key": {"description": "Parameter key name or numeric key_id."},
                "value": {"description": "New integer or boolean value."},
            },
            "required": ["module", "key", "value"],
        },
    },
    {
        "name": "mdl_logs",
        "description": "Read recent device console/module log lines.",
        "inputSchema": {
            "type": "object",
            "properties": {"max_lines": {"type": "integer", "default": 50}},
        },
    },
    {
        "name": "mdl_bench_summary",
        "description": "Measure inspect latency across iterations or summarize supplied timing samples.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "iterations": {"type": "integer", "default": 5},
                "samples": {"type": "array"},
            },
        },
    },
    {
        "name": "mdl_targets",
        "description": "List cross-architecture target profiles (at32f435, esp32s31) and optionally probe toolchains.",
        "inputSchema": {
            "type": "object",
            "properties": {"probe": {"type": "boolean", "default": False}},
        },
    },
]


class McpAdapter:
    """Thin JSON-RPC 2.0 dispatcher delegating 1:1 to MdlHarness."""

    def __init__(self, harness: MdlHarness) -> None:
        self.harness = harness

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        h = self.harness
        if name == "mdl_inspect":
            return h.inspect()
        if name == "mdl_check":
            return h.check(
                args["source"],
                target=args.get("target", "at32f435"),
                name=args.get("name"),
                meta=args.get("meta"),
                is_inline_source=bool(args.get("is_inline_source", False)),
                synthetic=bool(args.get("synthetic", False)),
                extra_mem=args.get("extra_mem"),
                against_device=bool(args.get("against_device", False)),
            )
        if name == "mdl_push":
            return h.push(
                args["source"],
                target=args.get("target"),
                name=args.get("name"),
                persist=bool(args.get("persist", False)),
                meta=args.get("meta"),
                is_inline_source=bool(args.get("is_inline_source", False)),
                synthetic=bool(args.get("synthetic", False)),
                extra_mem=args.get("extra_mem"),
            )
        if name == "mdl_unload":
            return h.unload(args.get("name"), forget_persist=bool(args.get("forget_persist", False)))
        if name == "mdl_param_get":
            return h.param_get(args["module"], args.get("key"))
        if name == "mdl_param_set":
            return h.param_set(args["module"], args["key"], args["value"])
        if name == "mdl_logs":
            return h.logs(max_lines=int(args.get("max_lines", 50)))
        if name == "mdl_bench_summary":
            return h.bench_summary(
                samples=args.get("samples"),
                iterations=int(args.get("iterations", 5)),
            )
        if name == "mdl_targets":
            return h.targets_info(probe=bool(args.get("probe", False)))
        raise KeyError(f"Unknown MCP tool: {name}")

    def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        mid = msg.get("id")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": MCP_TOOLS}}
        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                result = self._dispatch_tool(tool_name, tool_args)
            except KeyError as exc:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": str(exc)}}
            except Exception as exc:  # noqa: BLE001
                result = {
                    "ok": False,
                    "action": tool_name,
                    "timing_ms": {"total": 0.0},
                    "error": {
                        "code": "internal_error",
                        "exit_code": 4,
                        "message": repr(exc),
                        "next_action": "Check tool arguments and traceback.",
                        "details": {"traceback": traceback.format_exc()},
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "isError": not bool(result.get("ok", False)),
                },
            }
        if mid is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32601, "message": f"Unknown JSON-RPC method: {method}"},
        }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mock", action="store_true", help="Run against in-memory MockDeviceTransport.")
    ap.add_argument("--mock-target", default="at32f435", help="Mock target: at32f435 or esp32s31.")
    ap.add_argument("--port", default=None, help="Hardware serial port (e.g. COM5).")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--target", default="at32f435", help="Hardware target profile.")
    ap.add_argument("--dict", dest="dict_path", default=str(DEFAULT_DICT_PATH))
    args = ap.parse_args(argv)

    codec = DictCodec.load(args.dict_path)
    if args.mock or not args.port:
        transport: Any = MockDeviceTransport(target=args.mock_target, dict_codec=codec)
    else:
        transport = SerialDeviceTransport(args.port, args.baud, target=args.target)

    adapter = McpAdapter(MdlHarness(transport=transport, dict_codec=codec))
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            reply = adapter.handle(msg)
            if reply is not None:
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        transport.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
