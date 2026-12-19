"""Render offline evidence. --snapshot never reads .agents."""
import json
import statistics
import sys
from datetime import datetime
from html import escape
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "docs/evidence/dual_agent"


def samples(name, count, field, index="round"):
    rows = [json.loads(line) for line in (DATA / (name + ".jsonl")).read_text().splitlines()]
    if len(rows) != count:
        raise ValueError(name)
    for i, r in enumerate(rows, 1):
        if r[index] != i or r["ok"] is not True or r["persist"] is not False:
            raise ValueError((name, i))
    if index == "cycle":
        if len({r["crc32_after"] for r in rows}) != count:
            raise ValueError("duplicate revision")
        for r in rows:
            x = r["parsed_exec"]
            if (x["rev"], x["ch"], x["ans"], x["cmd_ret"]) != (
                r["rev_id"], r["challenge"], r["expected_answer"], r["expected_answer"]
            ) or x["ans"] == r["previous_rev_answer_for_challenge"]:
                raise ValueError("answer mismatch")
    elif name == "ram1000":
        probes = [r for r in rows if r["checkpoint_probed"]]
        if len(probes) != 41 or any(r["heap"] != probes[0]["heap"] for r in probes):
            raise ValueError("heap drift")
        if any(r["k01_fail"] or r["k01_trials"] != 100 for r in rows):
            raise ValueError("K01 failure")
    elif any(r["arm"] != name or r["module_crc32"] != "0xD2B1EAB8" for r in rows):
        raise ValueError("A/B sample mismatch")
    values = [r[field] for r in rows]
    return statistics.median(values), statistics.quantiles(values, n=100, method="inclusive")[94], max(values)


def render(snapshot):
    jobs = json.loads((DATA / "reviews.json").read_text(encoding="utf8"))
    local = ROOT / ".agents"
    prefix = "" if snapshot else "../docs/"
    panel = ""
    if not snapshot:
        local.mkdir(exist_ok=True)
        status = "尚未派工"
        entries = []
        for f in sorted(local.glob("handoffs/*/state.json"), key=lambda p: p.parent.stat().st_ctime_ns, reverse=True):
            state = json.loads(f.read_text(encoding="utf8"))
            if state["simulated"]:
                continue
            if not entries:
                status = state["status"]
            links = " ".join(f'<a href="{p.relative_to(local).as_posix()}">{p.stem}</a>'
                             for p in sorted(f.parent.glob("*.md")) if p.stem in {"GOAL","REPORT","REVIEW"})
            entries.append(f"<li>{escape(state['status'])} · {f.parent.name[:8]} {links}</li>")
        if (local / "STOP").exists():
            status = "STOP"
        panel = f"<section>本机 · {datetime.now():%Y-%m-%d %H:%M:%S} · {escape(status)}<ul>{''.join(entries[:8])}</ul></section>"
    rows = ""
    for name, label, count, field in [
        ("save_exec","保存至正确应答",20,"save_to_verified_answer_ms"),
        ("adaptive","串口加载 · 自适应",20,"host_load_ms"),
        ("legacy","串口加载 · 原读法",20,"host_load_ms"),
        ("ram1000","RAM 加载、计算及卸载",1000,"round_total_ms"),
    ]:
        median, p95, maximum = samples(name, count, field, "cycle" if name == "save_exec" else "round")
        rows += (f'<tr><td><a href="{prefix}evidence/dual_agent/{name}.jsonl">{label}</a></td>'
                 f'<td>{count}</td><td>{median:.2f}</td><td>{p95:.2f}</td><td>{maximum:.2f}</td></tr>')
    labels = {"ACCEPTED":"已验收","REJECTED":"曾退修","REVIEW":"待复核"}
    history = "".join(f'<li><b>{labels[j["status"]]}</b> <code>{j["commit"][:7]}</code> {escape(j["title"])}</li>'
                      for j in reversed(jobs))
    refresh = '' if snapshot else '<meta http-equiv="refresh" content="60">'
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MDL 双 Agent 交付进度</title>
<style>body{{font:16px/1.65 system-ui;background:#eef4f5;color:#143044;max-width:960px;margin:4vh auto;padding:0 3vw}}
section{{background:white;border-radius:16px;padding:1.2rem;margin:1rem 0;overflow:auto}}a,b{{color:#006b61}}
table{{width:100%;font-variant-numeric:tabular-nums;text-align:right;border-collapse:collapse}}
th,td,li{{padding:8px;border-bottom:1px solid #dbe5ea}}td:first-child,th:first-child{{text-align:left}}
ul{{padding:0;list-style:none}}code{{color:#52637c}}h1,h2{{line-height:1.25}}</style>
<main><b>MDL / ESP32-S31 · Codex × Antigravity</b><h1>双 Agent 开发与验收</h1>{panel}
<p>归档至 2026-12-19 · 4d48d35 · 自动化已暂停。历史实测使用 SAFE_BOOT de28a8063aaf766a，页面不连接设备。</p>
<section><h2>端到端与加载耗时</h2><table><tr><th>样本明细</th><th>轮数</th><th>p50</th><th>p95</th><th>最大</th></tr>{rows}</table>
<p>单位为毫秒。临时源码自动保存后执行新逻辑，20 次均在 2 秒内正确应答。串口两组为同板 K01，921600 baud。千轮检查点的堆指标一致。</p></section>
<section><h2>验收边界</h2>通过了 RAM 热替换、初始化失败回滚、单路定时器与 RMT 中断、串行 RPC。第二路 GPTimer 在旧固件上注册失败。修复后主机回归 4/4，新 ELF 9a37dfb0c1300a38 未刷板，双消费者并发待复测。缺少 LuatOS / MicroPython 同平台实测，尚未证明硬件隔离或破坏性故障恢复。</section>
<a href="{prefix}GOAL.md">启动提示词</a> · <a href="{prefix}mdl_audit.md">审计记录</a> · <a href="../mdl/tools/harness/README.md">开发指南</a>
<section><h2>归档交接 · {len(jobs)} 轮</h2>每项保留当轮判定，返修后另列新提交。<ul>{history}</ul></section></main></html>"""
    dest = ROOT / "docs/dual-agent-progress.html" if snapshot else local / "dual-agent-progress.html"
    tmp = dest.with_suffix("." + uuid4().hex + ".tmp")
    tmp.write_text(page, encoding="utf8")
    tmp.replace(dest)
    print(dest)


if __name__ == "__main__":
    render("--snapshot" in sys.argv)
