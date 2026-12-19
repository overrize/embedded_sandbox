# MDL · MCU 原生动态模块

在 ESP32-S31 上保存 C 源码，经过本机检查、交叉编译和 RAM 热替换，在设备上执行新逻辑。当前 S31 只适合可信模块，硬件隔离仍未验证。

- [从这里开始 · ESP32-S31 热开发](mdl/tools/harness/README.md)
- [双 Agent 启动 Prompt 和每轮 Goal 模板](docs/GOAL.md)
- [下一位开发者直接复制的接手 Prompt](docs/GOAL.md#当前接力点)
- [控制器安装、信号量与工作流](tools/dual_agent/README.md)
- [HTML 进度快照](docs/dual-agent-progress.html) · [逐轮样本](docs/evidence/dual_agent/) · [审计记录](docs/mdl_audit.md)
- [设计目标](docs/mdl_framework_design.md) · [维护手册](maintain.md)

## 已验证到哪里

2026-12-19 的 SAFE_BOOT 真机样本中，临时源码连续修改 20 次，保存至新逻辑正确应答中位数约 637 ms，最慢 676 ms。K01 RAM 加载、执行、卸载 1000 轮零失败。串口加载时间和保存到应答时间是不同指标。

双消费者 RPC 在旧固件上因第二路 GPTimer 注册失败而中止。`4d48d35` 已通过离线回归，尚未刷入实板。自动化已暂停。尚无 LuatOS 和 MicroPython 同平台基线，不能据此声称已超越它们。设备相关操作先核对目标和授权。
