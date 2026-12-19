"""Local Codex -> agy handoff. One explicit goal per invocation."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

ROOT = Path(__file__).resolve().parents[2]
BOX = ROOT / ".agents" / "handoffs"
SESSION = os.getenv("MDL_AGY_SESSION", "").strip()


def publish(path, text):
    tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def head():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def dispatch(goal, worker, simulate=False):
    BOX.mkdir(parents=True, exist_ok=True)
    ident = uuid.uuid4().hex
    job = BOX / ident
    job.mkdir()
    goal = goal.replace("\r\n", "\n")
    publish(job / "GOAL.md", goal)
    state = dict(id=ident, base=head(), goal_sha256=digest(goal), simulated=simulate)

    def signal(status):
        state["status"] = status
        publish(job / "state.json", json.dumps(state, ensure_ascii=False, indent=2))

    signal("READY")
    print(ident, flush=True)
    lock = BOX / "worker.lock"
    try:
        with lock.open("x") as f:
            f.write(ident)
    except FileExistsError:
        signal("BUSY")
        raise RuntimeError("已有执行者，请检查 worker.lock，不自动重试")
    try:
        signal("RUNNING")
        report = worker(ident, goal).strip().replace("\r\n", "\n")
        if not report:
            raise ValueError("反馈为空")
        publish(job / "REPORT.md", report)
        state.update(end=head(), report_sha256=digest(report))
        signal("BLOCKED" if report.startswith("BLOCKED") else "REVIEW")
    except BaseException as exc:
        state["error"] = str(exc)
        signal("BLOCKED")
        raise
    finally:
        lock.unlink()
    return ident


def read(ident, *, quiet=False):
    if not re.fullmatch("[0-9a-f]{32}", ident):
        raise ValueError("无效 ID")
    job = BOX / ident
    state = json.loads((job / "state.json").read_text(encoding="utf-8"))
    if state["id"] != ident or state["status"] not in ("REVIEW", "BLOCKED"):
        raise ValueError(str(state))
    for name in (("goal", "report") if "report_sha256" in state else ("goal",)):
        text = (job / (name.upper() + ".md")).read_text(encoding="utf-8")
        if digest(text) != state[name + "_sha256"]:
            raise ValueError(name + " 文件已变化，停止交接")
    if not quiet:
        print(state["status"], ident, state["base"][:8], state["end"][:8])
        print(state.get("error", text))
    return job


def idle(session):
    if not session:
        return False
    if session != SESSION or str(uuid.UUID(session)) != session:
        raise ValueError("只允许复用原始 agy 会话")
    saved = subprocess.check_output(["agy", "conversations", "list", "--limit", "0"],
                                    encoding="utf-8", cwd=ROOT)
    return any(re.match(r"^" + re.escape(session) + r"\s+[\d.,]+\s*(?:[KMGT]i?)?B\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+idle\b", row)
               for row in saved.splitlines())


def invoke(session, ident, goal):
    if not idle(session):
        raise RuntimeError("会话未确认 idle，禁止并发续接")
    if (BOX / ident / "GOAL.md").read_text(encoding="utf-8") != goal:
        raise RuntimeError("Goal 已变化")
    prompt = (f"按 docs/GOAL.md 执行 .agents/handoffs/{ident}/GOAL.md。仅仓库离线，不碰设备、不推送、不派工。"
              "只回增量摘要、提交号、验证结果、未验证项和证据路径。受阻时首行以 BLOCKED 开头。不改 .agents。")
    if (ROOT / ".agents" / "STOP").exists():
        raise RuntimeError("STOP")
    return subprocess.check_output(["agy", f"--conversation={SESSION}", "--disable-slash-commands",
                                    "--print-timeout", "30m", "--print", prompt],
                                   cwd=ROOT, encoding="utf-8", timeout=1860)
