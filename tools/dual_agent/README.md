# 双 Agent 自动交付控制器

Codex 拆分、复核、派工和执行已授权实测。Antigravity 在同一工作区离线实现。控制器只做文件交接与互斥，不安装定时任务、不连接串口、不推送 Git。

## 首次启动

在仓库根目录使用 Python 3.10+、Git 和已登录的 agy。已有本地控制器的工作区不要同时启动第二套调度。新克隆先做无设备自测，再把 [Goal 提示词](../../docs/GOAL.md) 交给 Codex。

```powershell
python -B -X utf8 tools/dual_agent/test_cycle.py
$ctl = "tools/dual_agent/cycle.py"
python -B $ctl poll
agy conversations list --limit 0
$env:MDL_AGY_SESSION = Read-Host "输入要复用的 idle 会话 UUID"
```

环境变量只在当前进程树有效。定时触发应在任务本地环境绑定同一 UUID，不写入版本库。agy 需支持 `--conversation`、`--print`、`--print-timeout`、`--disable-slash-commands`。无法确认会话空闲就不发送。首次 poll 创建 .agents 及本地看板。

**首次派工示例**。仅当 poll 为 NEW 且确有该缺口时运行。先确认工作树干净。

```powershell
$goal = "Goal · 离线核查 K5.9-Q 是否拒绝串行、历史高水位和错误响应归属。仅补缺失反例，不开设备，不推送。已有覆盖则回报证据。"
Set-Content .agents/next.md -Value $goal -Encoding utf8
python -B $ctl start
```

## 信号与交接

```text
Codex 写 next.md → start / send → GOAL.md → agy 原会话
   ↑                                         ↓ stdout
下一轮增量目标 ← REVIEW.md ← 独立复核 ← REPORT.md
```

| poll 信号 | Codex 动作 |
|---|---|
| NEW / START | 无历史任务。准备一份 next.md 后调用 start。 |
| WAIT / WAIT_SESSION | 正在执行或原会话未空闲，静默等待，不并发派工。 |
| REVIEW ID | read ID 读取增量回执，检查 state.json 的 base 和 end，独立复验。 |
| ACCEPTED / REJECTED | 已记录结论。有下一步时写 next.md，退修必须带反例。 |
| SEND ID | 仅使用此次 poll 返回的 ID 调用 send。 |
| BLOCKED | 检查进程、提交和残留 next.md。先归档残留目标，确认已停止后才能判 REJECTED。 |
| CHECK_LOCK | 超过 32 分钟或状态和锁不一致。核对进程、会话和文件，禁止自动删锁或重派。 |
| STOP | 人工接管。禁止新派工，不强杀已运行任务。 |

```powershell
python -B $ctl status
$job = Read-Host "输入 REVIEW 信号的任务 ID"
python -B $ctl read $job
$state = Get-Content ".agents/handoffs/$job/state.json" -Raw -Encoding utf8 | ConvertFrom-Json
git diff --stat $state.base $state.end
git diff $state.base $state.end
# 独立验证后写好 .agents/verdict.md，再二选一
# python -B $ctl decide $job ACCEPTED
# python -B $ctl decide $job REJECTED
# 写下一项 .agents/next.md，再 poll，只有 SEND 才运行下一行
# python -B $ctl send $job
```

- 任务按随机 ID 分目录。目标、报告与复核记录通过临时文件原子替换。SHA-256 用来发现文件变化，不能证明身份。角色分离依靠执行环境权限和独立复核。
- `.agents/cycle.lock` 串行化状态变更，`.agents/handoffs/worker.lock` 标记执行者。正常结束释放锁。传给 agy 的只有文件路径和短指令，不重复转发完整上下文。
- `New-Item -ItemType File -Path .agents/STOP` 暂停。人工检查后将 STOP 改名归档再恢复。HEAD 漂移或有未提交改动时停止发送，不重置或强推。
- 外层调度器每 5 分钟执行 [Goal 的每次触发段落](../../docs/GOAL.md)。脚本自身不是常驻服务。新机器不要复制旧锁、设备授权或会话标识。

## 看板和可复查数据

- `python -B tools/dual_agent/cycle.py poll` 刷新本机 `.agents/dual-agent-progress.html`。本地卡片来自交接目录，归档卡片来自历史样本。页面每分钟重读文件，未运行 poll 时不会产生新数据。
- [仓库快照](../../docs/dual-agent-progress.html) 可下载后用浏览器打开。执行 `python -B tools/dual_agent/progress.py --snapshot` 从[归档数据](../../docs/evidence/dual_agent/)重算。不会采集本机新记录。新增归档前独立审核和脱敏。
- reviews.json 保存截至 4ab696c 的 31 个非模拟交接及当轮裁决。JSONL 是重新序列化的逐轮数据，不含会话上下文，文件哈希与原始日志不同。p95 用线性插值。设备为 ESP32-S31 SAFE_BOOT，ELF 前缀 de28a8063aaf766a。
- ram1000 对应 K5.9-I。adaptive 和 legacy 对应 K5.9-L1 的 20+20 轮。save_exec 对应 K5.9-N 默认预算的 20 轮，N1 后续修复自定义预算统计。范围见[审计](../../docs/mdl_audit.md)。
