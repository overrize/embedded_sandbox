#!/usr/bin/env python3
"""K5.6-E / K5.7-A Shared HIL Verification Infrastructure (Unified mdl_proto Wire Layer).

All MDLC wire constants, framing, CRC32 verification, and status decoding are
imported directly from the single source of truth `mdl/tools/mdl_proto.py`
(matching `mdl/transport/protocol.h`: RESP_OK=0x81, RESP_ERROR=0x82, RESP_STATUS=0x83).
Zero duplicate protocol constants live in HIL code.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT_DEFAULT = Path(__file__).resolve().parents[5]
MDL_TOOLS_DIR = REPO_ROOT_DEFAULT / "mdl" / "tools"
if str(MDL_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(MDL_TOOLS_DIR))

import mdl_proto  # noqa: E402

REQUIRED_USER_APPS = ["app_handwrite", "app_rgb_lab", "smart_pad"]


class ProtocolError(RuntimeError):
    """Raised on malformed or unexpected MDLC wire responses."""


def git_head_info(repo_root: Path) -> dict[str, Any]:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=repo_root, text=True, stderr=subprocess.DEVNULL
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=repo_root, text=True, stderr=subprocess.DEVNULL
            ).strip()
        )
        return {"commit": sha, "dirty": dirty}
    except Exception:
        return {"commit": "unknown", "dirty": None}


class ByteStream(Protocol):
    """Minimal byte-stream abstraction shared by real pyserial and wire-level tests."""

    def read(self, size: int = 4096) -> bytes: ...
    def write(self, data: bytes) -> int: ...
    def flush(self) -> None: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


class KernelSession(Protocol):
    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str: ...
    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]: ...
    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]: ...
    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]: ...
    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]: ...
    def close(self) -> None: ...


class ByteStreamKernelSession:
    """Real byte-stream session speaking both text console and mdl_proto MDLC frames.

    Preserves unconsumed bytes across calls so sticky frames (粘包), fragmented
    reads (分包), and interleaved console logs + binary frames are all decoded
    faithfully using `mdl_proto.build_frame` / `mdl_proto.parse_frame`.
    """

    def __init__(self, stream: ByteStream) -> None:
        self._stream = stream
        self._rx_buf = bytearray()
        self.last_leading_text: bytes = b""

    def close(self) -> None:
        self._stream.close()

    def clear_rx(self) -> None:
        self._rx_buf.clear()
        self._stream.reset_input_buffer()

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        self.clear_rx()
        self._stream.write((cmd.strip() + "\r\n").encode("utf-8"))
        self._stream.flush()
        chunks: list[str] = []
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            data = self._stream.read(4096)
            if data:
                txt = data.decode("utf-8", errors="replace")
                chunks.append(txt)
                joined = "".join(chunks)
                if "\n> " in joined or joined.rstrip().endswith(">"):
                    break
            else:
                time.sleep(0.002)
        return "".join(chunks)

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        raw = self.console_cmd("json", timeout_s=timeout_s)
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        raise RuntimeError(f"No valid JSON object returned from 'json' command. Raw={raw!r}")

    def _read_next_mdlc_frame(self, timeout_s: float) -> tuple[int, bytes, bytes]:
        deadline = time.monotonic() + timeout_s
        while True:
            # First check buffered bytes (handles sticky frames without extra read!)
            parsed = mdl_proto.parse_frame(bytes(self._rx_buf))
            if parsed is not None:
                resp_code, payload, consumed, leading_text = parsed
                del self._rx_buf[:consumed]
                self.last_leading_text = leading_text
                return resp_code, payload, leading_text

            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for MDLC response frame after {timeout_s}s "
                    f"(buffered={len(self._rx_buf)}B)"
                )

            chunk = self._stream.read(4096)
            if chunk:
                self._rx_buf.extend(chunk)
            else:
                time.sleep(0.002)

    def mdlc_exchange(self, cmd: int, payload: bytes, timeout_s: float = 10.0) -> tuple[int, bytes]:
        frame = mdl_proto.build_frame(cmd, payload)
        self._stream.write(frame)
        self._stream.flush()
        resp_code, resp_payload, _ = self._read_next_mdlc_frame(timeout_s=timeout_s)
        if resp_code not in (mdl_proto.RESP_OK, mdl_proto.RESP_ERROR, mdl_proto.RESP_STATUS):
            raise ProtocolError(
                f"Unknown MDLC response code 0x{resp_code:02X} for cmd 0x{cmd:02X} "
                f"(expected 0x81/0x82/0x83)"
            )
        return resp_code, resp_payload

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        cmd = mdl_proto.CMD_LOAD_PERSIST if persist else mdl_proto.CMD_LOAD
        code, pay = self.mdlc_exchange(cmd, image, timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace").rstrip("\x00")
        if code == mdl_proto.RESP_OK:
            return True, msg
        if code == mdl_proto.RESP_ERROR:
            return False, msg
        raise ProtocolError(f"Unexpected MDLC response {mdl_proto.resp_name(code)} (0x{code:02X}) to LOAD")

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        code, pay = self.mdlc_exchange(mdl_proto.CMD_UNLOAD, name.encode("ascii"), timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace").rstrip("\x00")
        if code == mdl_proto.RESP_OK:
            return True, msg
        if code == mdl_proto.RESP_ERROR:
            return False, msg
        raise ProtocolError(f"Unexpected MDLC response {mdl_proto.resp_name(code)} (0x{code:02X}) to UNLOAD")

    def mdlc_status(self, timeout_s: float = 5.0) -> dict[str, Any]:
        code, pay = self.mdlc_exchange(mdl_proto.CMD_STATUS, b"", timeout_s=timeout_s)
        if code != mdl_proto.RESP_STATUS:
            raise ProtocolError(
                f"Expected RESP_STATUS (0x{mdl_proto.RESP_STATUS:02X}), got 0x{code:02X}"
            )
        decoded = mdl_proto.decode_status(pay)
        if not decoded:
            raise ProtocolError(f"Truncated RESP_STATUS payload ({len(pay)}B, expected >=12B)")
        return decoded


class SerialKernelSession(ByteStreamKernelSession):
    """Real UART0 session; sets DTR=False & RTS=False BEFORE opening port to prevent board reset."""

    def __init__(self, port: str = "COM7", baud: int = 921600) -> None:
        import serial  # type: ignore

        self.port = port
        self.baud = baud
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.timeout = 0.2
        ser.dtr = False
        ser.rts = False
        ser.open()
        time.sleep(0.1)
        ser.reset_input_buffer()
        super().__init__(ser)


@dataclass
class StageReport:
    stage: str
    port: str
    mode: str
    started_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_utc: str = ""
    git: dict[str, Any] = field(default_factory=dict)
    firmware: dict[str, Any] = field(default_factory=dict)
    precondition_checked: str = ""
    passed: bool = False
    checks: list[dict[str, Any]] = field(default_factory=list)
    raw_logs: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def record(self, name: str, ok: bool, detail: Any = None) -> None:
        self.checks.append({"name": name, "passed": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"[{self.stage}] Check failed: {name} -> {detail}")

    def log_raw(self, label: str, content: Any) -> None:
        self.raw_logs.append({"label": label, "content": content})

    def finalize(self, out_path: Path, passed: bool, error: str = "") -> Path:
        self.passed = bool(passed) and all(c["passed"] for c in self.checks)
        self.error = error
        self.finished_utc = datetime.now(timezone.utc).isoformat()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(self.__dict__, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return out_path


def require_prior_stage(evidence_dir: Path, prior_stage: str) -> dict[str, Any]:
    """Fail closed unless prior stage JSON exists and has passed==True."""
    p = evidence_dir / f"hil_{prior_stage.lower()}_report.json"
    if not p.exists():
        raise RuntimeError(
            f"PRECONDITION FAILED: required prior stage report not found: {p}. "
            f"Run {prior_stage} first; auto-advancing is forbidden."
        )
    data = json.loads(p.read_text(encoding="utf-8"))
    if not data.get("passed", False):
        raise RuntimeError(
            f"PRECONDITION FAILED: prior stage {prior_stage} did NOT pass ({p}). Stopping immediately."
        )
    return data


def snapshot_persisted(js: dict[str, Any]) -> dict[str, Any]:
    return {
        "persist_bank": js.get("persist_bank"),
        "persisted_modules": js.get("persisted_modules", []),
    }


def assert_persisted_unchanged(before: dict[str, Any], after: dict[str, Any], report: StageReport, label: str) -> None:
    same = (before == after)
    report.record(
        label,
        same,
        {"before": before, "after": after},
    )


def find_built_mdl(repo_root: Path, mod_name: str, extra_dir: Path | None = None) -> Path:
    candidates: list[Path] = []
    if extra_dir is not None:
        candidates.append(extra_dir / f"{mod_name}.mdl")
    candidates.extend(
        [
            repo_root / "mdl" / "tests" / "modules" / mod_name / "build" / f"{mod_name}.mdl",
            repo_root / "mdl" / "tests" / "modules" / mod_name / f"{mod_name}.mdl",
            repo_root / "mdl" / "build_rv32" / f"{mod_name}.mdl",
        ]
    )
    for c in candidates:
        if c.exists():
            return c
    raise FileNotFoundError(
        f"Prebuilt RV32 module '{mod_name}.mdl' not found in {[str(c) for c in candidates]}. "
        "Build RV32 modules first or pass --modules-dir."
    )
