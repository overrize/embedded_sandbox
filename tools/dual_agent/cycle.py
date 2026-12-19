"""One transition per call. Only the independent reviewer issues decisions."""
import json
import subprocess
import sys
import relay as r

HERE = r.ROOT / ".agents"
SESSION = r.SESSION


def note(name):
    data = (HERE / name).read_text(encoding="utf-8-sig").strip()
    if not data:
        raise ValueError(name)
    return data


def latest():
    for f in sorted(r.BOX.glob("*/state.json"), key=lambda p: p.parent.stat().st_ctime_ns, reverse=True):
        state = json.loads(f.read_text(encoding="utf-8"))
        if not state["simulated"]:
            return state
    return dict(status="NEW", id=None)


def transition(args):
    s = latest()
    i = s["id"]
    if args == ["start"] and not i:
        if subprocess.check_output(["git", "status", "--porcelain"], cwd=r.ROOT):
            raise RuntimeError("工作树不干净")
        return send(note("next.md"))
    if not i or len(args) < 2 or args[1] != i:
        raise ValueError("任务已变化或参数错误")
    job = r.BOX / i
    if args[0] == "decide" and len(args) == 3:
        r.read(i, quiet=True)
        if s["status"] == "BLOCKED" and args[2] != "REJECTED":
            raise ValueError(s)
        if s["status"] == "BLOCKED" and (HERE / "next.md").exists():
            raise RuntimeError("先核对执行者状态并归档残留 next.md")
        if args[2] not in ("ACCEPTED", "REJECTED"):
            raise ValueError(args)
        if s.get("end") != r.head() and s["status"] == "REVIEW":
            raise RuntimeError("HEAD 与交付不一致，先人工核对")
        result = note("verdict.md")
        r.publish(job / "REVIEW.md", result)
        s.update(status=args[2], review_sha256=r.digest(result), reviewed_at=r.head())
        r.publish(job / "state.json", json.dumps(s, ensure_ascii=False, indent=2))
        (HERE / "verdict.md").unlink()
        return
    if args != ["send", i] or s["status"] not in ("ACCEPTED", "REJECTED"):
        raise ValueError(s)
    if r.head() != s["reviewed_at"] or subprocess.check_output(["git", "status", "--porcelain"], cwd=r.ROOT):
        raise RuntimeError("工作树或 HEAD 已变化，先复核")
    goal = note("next.md")
    prev = job / "REVIEW.md"
    if r.digest(prev.read_text(encoding="utf-8")) != s["review_sha256"]:
        raise RuntimeError("复核记录已变化")
    return send(goal, f"前轮 {i} {s['status']}，参阅 .agents/handoffs/{i}/REVIEW.md\n")


def send(goal, prefix=""):
    if not r.idle(SESSION):
        print("WAIT_SESSION")
        return

    ident = r.dispatch(prefix + goal, lambda i, prompt: r.invoke(SESSION, i, prompt))
    if note("next.md") == goal:
        (HERE / "next.md").unlink()
    return ident


def poll():
    if (HERE / "STOP").exists():
        return "STOP"
    s = latest()
    status = s["status"]
    lock = HERE / "cycle.lock"
    worker = r.BOX / "worker.lock"
    if lock.exists() or worker.exists():
        import time
        f = lock if lock.exists() else worker
        if time.time() - f.stat().st_mtime > 1920:
            return "CHECK_LOCK"
        return "WAIT"
    if status in ("RUNNING", "READY", "BUSY"):
        return "CHECK_LOCK " + s["id"]
    if status in ("ACCEPTED", "REJECTED") and (HERE / "next.md").exists():
        if not r.idle(SESSION):
            return "WAIT_SESSION " + s["id"]
        return "SEND " + s["id"]
    if status == "NEW":
        return "START" if (HERE / "next.md").exists() else "NEW"
    return status + " " + str(s["id"])


def main(args):
    HERE.mkdir(exist_ok=True)
    if len(args) == 2 and args[0] == "read":
        r.read(args[1])
        return
    stopped = (HERE / "STOP").exists()
    lock = HERE / "cycle.lock"
    if args == ["poll"]:
        signal = poll()
        subprocess.run([sys.executable, "-B", "-X", "utf8", str(r.ROOT / "tools/dual_agent/progress.py")],
                       check=True, stdout=subprocess.DEVNULL)
        print(signal)
        return
    if args == ["status"]:
        print(dict(stop=stopped, locked=lock.exists(), worker=(r.BOX / "worker.lock").exists(), latest=latest()))
        return
    if stopped:
        raise RuntimeError("STOP")
    with lock.open("x") as f:
        f.write(str(r.os.getpid()))
    try:
        ident = transition(args)
        if ident:
            r.read(ident, quiet=True)
            print(latest()["status"], ident)
    finally:
        lock.unlink()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1:])
