#!/usr/bin/env python3
"""K5.6-E Shared HIL Verification Infrastructure (Transport + Stage Gate + Evidence).

Supports both real ESP32-S31 UART0 (921600 bps, MDLC binary frames + text console)
and an offline MockKernelSession for deterministic CI verification without COM7.
"""

from __future__ import annotations

import json
import struct
import subprocess
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

MDL_PROTO_MAGIC = b"MDLC"
MDL_CMD_LOAD = 0x01
MDL_CMD_UNLOAD = 0x02
MDL_CMD_STATUS = 0x03
MDL_CMD_LOAD_PERSIST = 0x04

MDL_RESP_OK = 0x80
MDL_RESP_ERROR = 0x81
MDL_RESP_STATUS = 0x82

REQUIRED_USER_APPS = ["app_handwrite", "app_rgb_lab", "smart_pad"]


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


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


class KernelSession(Protocol):
    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str: ...
    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]: ...
    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]: ...
    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]: ...
    def close(self) -> None: ...


class SerialKernelSession:
    """Real UART0 session speaking both text console and MDLC binary protocol."""

    def __init__(self, port: str = "COM7", baud: int = 921600) -> None:
        import serial  # type: ignore

        self.port = port
        self.baud = baud
        self._ser = serial.Serial(port, baud, timeout=0.2)
        time.sleep(0.1)
        self._ser.reset_input_buffer()

    def close(self) -> None:
        if self._ser is not None and self._ser.is_open:
            self._ser.close()

    def console_cmd(self, cmd: str, timeout_s: float = 3.0) -> str:
        self._ser.reset_input_buffer()
        self._ser.write((cmd.strip() + "\r\n").encode("utf-8"))
        self._ser.flush()
        chunks: list[str] = []
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            data = self._ser.read(4096)
            if data:
                txt = data.decode("utf-8", errors="replace")
                chunks.append(txt)
                joined = "".join(chunks)
                if "\n> " in joined or joined.rstrip().endswith(">"):
                    break
        return "".join(chunks)

    def query_json(self, timeout_s: float = 3.0) -> dict[str, Any]:
        raw = self.console_cmd("json", timeout_s=timeout_s)
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        raise RuntimeError(f"No valid JSON object returned from 'json' command. Raw={raw!r}")

    def _mdlc_exchange(self, cmd: int, payload: bytes, timeout_s: float) -> tuple[int, bytes]:
        self._ser.reset_input_buffer()
        body = struct.pack("<BI", cmd, len(payload)) + payload
        crc = crc32_ieee(body)
        frame = MDL_PROTO_MAGIC + body + struct.pack("<I", crc)
        self._ser.write(frame)
        self._ser.flush()

        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            chunk = self._ser.read(4096)
            if chunk:
                buf.extend(chunk)
                idx = buf.find(MDL_PROTO_MAGIC)
                if idx >= 0 and len(buf) >= idx + 9:
                    resp_code = buf[idx + 4]
                    resp_len = struct.unpack_from("<I", buf, idx + 5)[0]
                    total = idx + 9 + resp_len + 4
                    if len(buf) >= total:
                        resp_payload = bytes(buf[idx + 9 : idx + 9 + resp_len])
                        got_crc = struct.unpack_from("<I", buf, idx + 9 + resp_len)[0]
                        calc_crc = crc32_ieee(bytes(buf[idx + 4 : idx + 9 + resp_len]))
                        if got_crc != calc_crc:
                            raise RuntimeError(
                                f"MDLC response CRC mismatch: got=0x{got_crc:08X} calc=0x{calc_crc:08X}"
                            )
                        return resp_code, resp_payload
        raise TimeoutError(f"MDLC cmd 0x{cmd:02X} timed out after {timeout_s}s")

    def mdlc_load(self, image: bytes, persist: bool = False, timeout_s: float = 10.0) -> tuple[bool, str]:
        cmd = MDL_CMD_LOAD_PERSIST if persist else MDL_CMD_LOAD
        code, pay = self._mdlc_exchange(cmd, image, timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace")
        return (code == MDL_RESP_OK), msg

    def mdlc_unload(self, name: str, timeout_s: float = 5.0) -> tuple[bool, str]:
        code, pay = self._mdlc_exchange(MDL_CMD_UNLOAD, name.encode("ascii"), timeout_s=timeout_s)
        msg = pay.decode("utf-8", errors="replace")
        return (code == MDL_RESP_OK), msg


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
