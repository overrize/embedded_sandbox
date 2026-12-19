# MDL 框架符合性审计与 ESP32-S31 真机回归

2026-12-17 · 基线 `c72e4cf6ba021dc37adadc74e2e01347f0741db6` · 审计及测试，未修改产品实现

**结论**　ESP32-S31 的 SRAM 原生加载、指定模块卸载、初始化返回错误后的旧实例恢复，在本次 K01 测试中成立。硬件沙箱、任意故障恢复和跨架构原子替换不能按现有文档验收。设备拒绝操作时 SDK 可能返回成功，这次已在真机复现。本文评估声明与证据，不推断开发者动机。

依据为 [协作约定](../mdl/AGENTS.md)、[维护手册](../maintain.md)、[v2.1 设计](mdl_framework_design.md)、[Harness 契约](../mdl/tools/harness/README.md) 和 [测试模块说明](../mdl/tests/modules/README.md)。历史记录与本次结果分开列出。源文件行号以基线为准。

## 1. ESP32-S31 实测

COM7，921600 bps，ABI 10，arch 2，board 2，固件 `esp32s31-springboard-v2`。板端只报告 ELF 哈希前缀 `fd12acd7f`，与本地 ELF SHA256 `FD12ACD7F3C1E5D4A37ADE826F3DEB99780CC1B95384F8910D2AC7E366C4AEFE` 一致。未重新刷写或核验板端完整镜像。交叉编译器 riscv32-esp-elf-gcc 15.2.0。

| 检查 | 结果 | 判据与边界 |
|---|---|---|
| 临时模块 100 轮加载与具名卸载 | 通过 | 每轮校验回复 CRC，读回 RUNNING 与镜像 CRC，卸载后回读确认消失。原有三个模块的名称、状态、代码地址、CRC 均保持不变 |
| 同名初始化失败 | 通过 1 次 | K01 正常运行后加载 k01_fail_init，回复 ERROR 与 -42。旧实例地址和 CRC 相同，计数 runs 从 1 到 2，两次各 100 批 fail=0。未测试异常指令、死循环、写盘失败 |
| 2334 B 镜像 LOAD | p50 60.386 ms，p95 77.025 ms | PC 发帧至收到完整回复，100 次成功请求，p95 取第 95 个有序样本。排除编译、打包、独立回读和失败请求。历史 39.46 ms 本次未复现，测量口径与负载可能不同 |
| K01 计算 | 两次 p50 为 187440、187441 cycles | 没有同次静态基线，无法确认 100.02% 性能比 |
| 内存 | 101 个空闲检查点均一致 | 基线加每轮卸载，IRAM 空闲 199480 B、最大块 155648 B，DMA 199503 / 155648 B，PSRAM 15800992 / 15728640 B。仅限所报指标，不能替代 1000 轮或失败路径泄漏检查 |
| 连续性 | 观察期无复位迹象 | uptime 3839207 → 3878062 ms，心跳 3838995 → 3877850，累计 over_1100us 始终为 0，累计最大间隔末值 1079 µs。心跳不证明各业务持续可用 |
| 数据保护 | 通过 | app_handwrite、app_rgb_lab、smart_pad 保留，Bank 0、seq 3、持久化清单未变，Flash 可用 115048 B。未写 Flash、复位、切换界面或执行全量卸载 |
| 卸载不存在的 audit_absent | **SDK 判定失败** | 板端明确返回 error，SDK 返回 ok=true、unloaded=audit_absent。操作后原有模块仍在 |

### 原始证据与复跑

- [测试脚本](esp32s31_audit.py) 独立检查 MDLC 响应 CRC 与状态。脚本末尾报告内存与心跳差值，需单独核对这些指标。仅用于已识别的 S31 固件，串口需独占。
- [100 轮原始 JSONL](esp32s31_audit.jsonl) 含编译器、模块 SHA256、原始帧、命令输出和 202 次状态采样。文件 SHA256 为 `DDA379C8329F5539846BE98B4AFF4E76A7F30A42792ABF1A7CB6D247A7785152`。
- [真实 SDK 误报及前后状态](esp32s31_unload.json) 是独立用例。先确认设备型号和名称不存在，再对 SerialDeviceTransport 创建的 MdlHarness 调用 `unload("audit_absent")`。修复后应返回 ok=false，禁止在旧 ARM 固件上执行该具名卸载用例。

从仓库根目录复跑。输出采用新文件名，避免覆盖原证据。

```powershell
$gcc = 'C:/esp-tools/tools/riscv32-esp-elf/esp-15.2.0_20251204/riscv32-esp-elf/bin/riscv32-esp-elf-gcc.exe'
python -B docs/esp32s31_audit.py COM7 $gcc "docs/retest-$(Get-Date -Format yyyyMMdd-HHmmss).jsonl" 100
```

## 2. 设计与实现差异

以下为源码审查，除明确标注的实测项外，均未在硬件上触发。P0 优先处理宿主可靠性、权限、误操作以及自动化误判，P1 处理契约和回归，P2 处理基准与文档。

| 编号 | 发现与后果 | 源码证据及建议 |
|---|---|---|
| P0-01 | S31 的 PMP 配置为空，非特权入口为占位循环，业务直接在宿主上下文调用。只能按可信插件评估 | [RV32 架构层 40–67](../mdl/arch/rv32/arch_rv32.c#L40)、[S31 runtime 631](../mdl/tests/hil/esp32s31_mdl/main/mdl_runtime_esp.c#L631)。独立验证权限和异常恢复前撤下硬件沙箱声明 |
| P0-02 | S31 记录喂狗时间，未见逐模块超时终止。初始化、命令在运行时锁内同步调用，卡住可能阻塞管理请求 | [runtime 217、683、786](../mdl/tests/hil/esp32s31_mdl/main/mdl_runtime_esp.c#L683)。分别验收正常返回、返回负值、超时和异常 |
| P0-03 | ARM 全局 region 3 允许非特权读写普通外设，普通 Flash 也向任务开放。API 白名单不能落实全部硬件限制 | [FreeRTOS port 699–745](../mdl/third_party/freertos_mpu_port/port.c#L699)、[反向测试假设](../mdl/tests/modules/fault_read_peripheral/module.c#L2)。在板上读回有效 MPU 区域并按任务权限验收 |
| P0-04 | ARM 镜像加载前没有完整校验 text、data、GOT、重定位表和各入口范围，长度计算缺少统一防溢出处理 | [loader 138–218、265–303](../mdl/core/loader.c#L138)。在特权代码形成来源指针前完成结构验证，并覆盖拒绝路径 |
| P0-05 | ARM console 忽略 unload 后面的名字，实际释放所有槽。Harness 仍可能声称只卸载一个 | [console 1093](../mdl/transport/console.c#L1093)、[supervisor 194](../mdl/core/supervisor.c#L194)。旧固件应拒绝具名请求，禁止降级为全卸载 |
| P0-06 | ARM 先删任务后解绑中断，ISR 保存的任务句柄可能失效 | [supervisor 113–150](../mdl/core/supervisor.c#L113)、[事件层 158、324](../mdl/host/host_events.c#L158)。先停止路由、同步在途通知，再删任务并释放资源 |
| P0-07 | Harness 具名卸载忽略设备错误，真机已复现。push 回读缺失仍可返回成功，上一轮模拟已复现 | [transport 1312](../mdl/tools/harness/transport.py#L1312)、[core 936–973](../mdl/tools/harness/core.py#L936)。分开报告设备拒绝、结果未知和验证通过，禁止盲重试 |
| P0-08 | watch.py 的 --once 编译失败退出码仍为 0，上一轮 ARM GCC 实测。预打包推送同样固定返回 0 | [watch 326–343](../mdl/tools/watch.py#L326)。传播每步错误到进程退出码 |
| P0-09 | 通用响应解析器提取了 CRC 所在帧但未比对 CRC。本次 K01 脚本额外独立验证了响应 | [mdl_proto 49–68](../mdl/tools/mdl_proto.py#L49)。主工具链应拒绝损坏回复并区分执行状态未知 |
| P1-01 | ARM 先拆旧再启动新，忽略初始化返回值。任务刚创建就标 RUNNING，外设初始化失败也可能继续报成功 | [supervisor 276、424–458](../mdl/core/supervisor.c#L424)、[module_task 210、410](../mdl/core/module_task.c#L210)。区分已接收、初始化完成和可服务，按架构说明回滚范围 |
| P1-02 | ARM 创建任务失败只置 EMPTY，已获得的 arena 块可能泄漏。开机恢复路径也要检查 | [supervisor 86、439](../mdl/core/supervisor.c#L439)、[arena 72](../mdl/core/arena.c#L72)。统一失败清理并测量每类失败的资源差值 |
| P1-03 | S31 的 unload --forget 先卸 RAM 再删 Flash，写盘失败可能留下持久化副本 | [app_main 266–274](../mdl/tests/hil/esp32s31_mdl/main/app_main.c#L266)。区分双 Bank 提交原子性和卸载操作整体原子性 |
| P1-04 | S31 运行时最多 32 个槽。八个 App 驻留也不能证明八个独立执行环境 | [runtime.h 9](../mdl/tests/hil/esp32s31_mdl/main/mdl_runtime_esp.h#L9)、[runtime 506](../mdl/tests/hil/esp32s31_mdl/main/mdl_runtime_esp.c#L506)。分别报告 Flash 字节上限、运行槽位和并发模型 |
| P1-05 | 2.0 要求 ADC 与 SPI 同时工作、抢引脚构建期拒绝。验收记录改用驻留、UART 回环和构建期或加载期拒绝 | [原标准](../maintain.md#L628)、[验收日志](../maintain.md#L861)、[packer 163](../mdl/tools/packer.py#L163)。动态占用需设备快照，最终由固件仲裁。补原场景 |
| P1-06 | QEMU 入口沿用旧布局，缺失 buddy 初始化。只看 EMPTY 判 PASS，不能确认目标故障。上一轮本机分配器测得初始化前后 fit 从 0 变 1 | [QEMU 66–113](../mdl/tests/qemu/cmsdk_m4/main.c#L66)、[初始化](../mdl/core/sandbox.c#L55)。按故障种类断言、验证邻居功能和复位计数。尚未完整复跑 |
| P1-07 | AT32 json 未完整提供架构、持久化清单和字典字段。SDK 用 profile 和空列表填补，串口 push 还丢弃独立传入的元数据与 extra_mem | [console 747](../mdl/transport/console.c#L747)、[transport 1261、1291](../mdl/tools/harness/transport.py#L1261)。区分未提供、推断值和设备回报 |
| P2-01 | 308 次采样最大值不能证明最坏实时上界。ISR 内盖戳遗漏外部边沿到 ISR 的时间 | [历史数据](../maintain.md#L1692)、[盖戳位置](../mdl/host/host_events.c#L153)。补负载分布和外部测量 |
| P2-02 | 0.48 秒依赖 --no-mock，历史 K01 对照静态代码。没有同条件 LuaTOS 或 MicroPython 数据 | [W1 记录](../maintain.md#L780)、[v2.1 指标](mdl_framework_design.md#L92)。按保存到业务生效、加载、执行分别计时 |
| P2-03 | MCP verification_status 直接解析 Markdown，看板状态没有绑定独立测试证据 | [server 290–375](../mdl/tools/mcp_server/server.py#L290)。分开记录人工声明、构建、模拟、硬件结果与原始日志 |

上一轮 Harness 18/18 单测通过，其中串口测试使用 [FakeSerialPort](../mdl/tools/harness/test_harness.py#L584)。这些结果与本次实际串口误报可以同时成立。本次没有改动产品代码，也没有复测 AT32、QEMU、破坏性断电、故障隔离或完整 1000 轮。

## 3. 可直接复制的 Goal

```text
在 C:\self_staff\embedded_sandbx 工作。先读 mdl/AGENTS.md、maintain.md、docs/mdl_framework_design.md 和 docs/mdl_audit.md。第一阶段只在 ESP32-S31 上完成可靠的部署与验收闭环，保留现有持久化应用。以本报告的原始日志为基线，独立核对当前 Git 提交和板端固件。

1. 先建立失败用例，覆盖设备返回 error、空回复、响应 CRC 不符、回读超时、目标缺失、同名旧 CRC、初始化失败、邻居意外消失、编译失败退出码。每项先复现再修，禁止把未知状态报告为成功。禁止自动重试有副作用的命令。
2. 修正 Harness SDK、CLI、MCP 和 watch 的判定与错误传播。具名卸载必须确认目标消失且邻居保持。设备能力不明时拒绝危险降级。对常驻模块核对名称、状态、镜像 CRC，对一次性模块使用完成凭据。
3. 优先复跑 S31 真机。先读 json 核对架构、ABI、固件、槽位、持久化清单、内存和心跳。只在空槽用 K01 RAM 模块，验证正常计算、-42 同名回滚、旧实例状态连续、具名卸载、无效卸载。先跑 100 轮，再完成 1000 轮。每轮检查空闲量、最大连续块、邻居、uptime 和心跳，保留原始响应与断言。严禁全量卸载、覆盖用户模块、改写 Flash 或主动复位。
4. 将 RV32 当前权限模型标为可信插件。单独设计并验收 PMP、独立执行上下文、异常与超时恢复。在有用户应用的板上不要运行可能导致宿主锁死或复位的故障模块。需要固件替换或破坏性测试时记录待验项，独立完成其他工作。
5. 每阶段单独提交。报告写明 commit、设备与固件标识、编译器、模块 SHA256、测试脚本、原始日志、p50/p95、失败数、内存差值、未覆盖场景。严格区分编译、模拟、真机通过和未验证。不得修改验收条件来消除失败。完成 S31 后再按审计表处理 AT32 与 QEMU。
```

---

## 4. 阶段一整改与真机验证记录（2026-12-17）

- **整改前基线**：`c72e4cf6ba021dc37adadc74e2e01347f0741db6`（含本文件原基线审计）
- **被测板与固件**：ESP32-S31-Korvo-1 V1.0 + SUB3 V1.3，`COM7 @ 921600 bps`，`arch=2, board=2, abi=10`，固件 `esp32s31-springboard-v2`，板端 ELF 哈希前缀 `fd12acd7f`（**未重刷固件、未写 Flash、未全量卸载、未复位**，板上 3 个持久化用户应用完整保留）
- **交叉编译器**：`riscv32-esp-elf-gcc.exe (crosstool-NG esp-15.2.0_20251204) 15.2.0`
- **动态测试模块 SHA256**：
  - `k01_bench.mdl`（2334 B，CRC `0xD2B1EAB8`）：`bf0e235bf1d518b47e254c54a701d87386c73bce8b422de03fe6c3596b49a491`
  - `k01_fail_init.mdl`（364 B，CRC `0x2EB0D898`）：`60395c068f491a08b766ea52cd44d39164fe9e44b41091db36875598cc62bb07`

### 4.1 P0 问题整改与验证分级矩阵

| 编号 | 整改内容 | 模拟/单测状态 | 真机状态（ESP32-S31） | 证据与未覆盖边界 |
|---|---|---|---|---|
| **P0-07** | `SerialDeviceTransport.unload()` 拒绝空回复与 `error:`；`MdlHarness.push()`/`unload()` 强制回读校验目标状态、CRC32、持久化清单、邻居完整性；支持 `one_shot` 完成凭据；顺带修复长会话 500 行日志环形截断导致 `console_command()` 返回空串的真机 Bug | **模拟通过**（`test_p0_reliability.py` test_03/04/06/07/08/09/12/13/15） | **真机通过**（`unload("audit_absent")` 返回 `ok=False, code=device_refused`；1000 轮 SDK `push`/`unload` 全量回读通过） | [s31_unload_retest_stage1.json](evidence/s31_unload_retest_stage1.json)（SHA256 `44DD46D5...`）；`one_shot` 仅模拟通过，真机未测 |
| **P0-08** | `watch.py` `push_module()`/`do_one_cycle()` 返回布尔值，预打包推送与 `--once` 编译/打包/推送失败均返回非 0 退出码，打开串口前预设 `DTR=False, RTS=False` | **模拟通过**（`test_p0_reliability.py` test_10/11） | **未验证**（`watch.py` 面向 ARM GCC / COM5，未在 AT32 真机实跑） | 暂缓 AT32，已通过子进程退出码单测 |
| **P0-09** | `mdl_proto.parse_frame()` 强制比对 4 字节 CRC32，失配抛出 `FrameCrcError`；`SerialDeviceTransport` 与 `mcp_server/device.py` 均捕获并回报 `corrupt_response` / 执行结果未知，禁止盲重试；`mcp_server/server.py` 补齐 `remove_feature`/`deploy_feature` 非空错误串 | **模拟通过**（`test_p0_reliability.py` test_01/02/14） | **真机通过（正常路径）**（1000 轮全部经主工具链 `mdl_proto.parse_frame()` 实时校验 CRC32）；**真机坏帧注入未验证** | 异常损坏响应帧仅在模拟串口注入通过 |
| **P0-05（上位机防线）** | `SerialDeviceTransport.unload(name)` 在设备未明确声明支持具名卸载时（如旧 ARM 固件）直接拒绝，禁止下发 `unload <name>` 降级为全量卸载 | **模拟通过**（`test_p0_reliability.py` test_05） | **未验证（AT32 固件侧暂缓）** | AT32 `console.c` 固件侧整改留待 S31 阶段二完成后统一处理 |
| **P0-01 / P1-04（文档诚实化）** | [mdl_framework_design.md](mdl_framework_design.md) 撤下 RV32 硬件沙箱声明，明确标注当前为「可信原生插件」，分别标明 128 KiB Flash 字节上限、32 槽注册表与共享宿主上下文模型 | 文档已更新 | **PMP/独立任务/故障恢复/看门狗：未实现、未验证** | 需修改并重刷 S31 宿主固件，待用户授权后进入阶段二 |
| **P0-02 / P0-03 / P0-04 / P0-06** | 阶段一未改动 S31/AT32 固件二进制 | — | **未验证** | P0-02 属 S31 阶段二；P0-03/04/06 属暂缓的 AT32 阶段 |

### 4.2 ESP32-S31 真机非破坏性 100 轮 + 1000 轮实测摘要

测试脚本：[esp32s31_stage1_verify.py](esp32s31_stage1_verify.py)（全程走修复后的真实 `MdlHarness` + `SerialDeviceTransport` + `mdl_proto` CRC 校验，含每轮内存/最大块/邻居/Flash/uptime/心跳检查与 5 次 `-42` 初始化失败回滚状态连续性验证）。

| 运行 | 原始证据文件 & SHA256 | 轮次 / 失败 | 延迟（含 Windows `sleep` 粒度） | K01 计算 p50 (cycles) | 内存差值（free / largest） | 1 kHz 心跳（诚实记录越界） | 数据保护 |
|---|---|---|---|---|---|---|---|
| 100 轮首跑（触发心跳断言停机） | [s31_stage1_100r.jsonl](evidence/s31_stage1_100r.jsonl)<br>`A633E36041A337E038140D39A5D2913774B541F5265D7F65F0A49608E5E75E75` | 中止于第 ~80 轮（`hb_over_1100us: 0->1`） | — | `187413..187441` | 0 B | **发现 1 次 `max_us=1101 µs`**（超出 1100 µs 阈值 1 µs，保留现场不掩盖） | 3 个用户 App 与 Bank 0 seq 3 完好 |
| 100 轮完整通过 | [s31_stage1_100r_clean.jsonl](evidence/s31_stage1_100r_clean.jsonl)<br>`2A999DC783EE5F7803C863C8EB1D7101A24FF39BDFBB89F09DB97DF8659ECF2F` | **100/100 通过**（5/5 回滚通过） | transfer p50 `63.0 ms` / p95 `125.0 ms`；push total p50 `250.0 ms` / p95 `313.0 ms` | `187397..187444`（10 次） | IRAM/DMA/PSRAM/Flash 全部 **`0 B / 0 B`** | `over_1100us` 增量 `0`（57,104 ticks 内 0 越界） | 3 个用户 App 与 Bank 0 seq 3 完好 |
| **1000 轮完整通过** | [s31_stage1_1000r.jsonl](evidence/s31_stage1_1000r.jsonl)<br>`F2E4B266D9D07F00A4DF1423ACB910440BB574D20975DACBDBCC338512A63B9E` | **1000/1000 通过**（5/5 回滚通过，5/5 无效卸载拒绝，耗时 9m19s） | transfer p50 `63.0 ms` / p95 `110.0 ms` / max `156.0 ms`；push total p50 `250.0 ms` / p95 `313.0 ms`；unload total p50 `235.0 ms` / p95 `282.0 ms` | `187418..187447`（10 次） | IRAM `199480 B / 155648 B`、DMA `199503 / 155648 B`、PSRAM `15800992 / 15728640 B`、Flash `115048 B`，全部 **`0 B / 0 B` 差值** | uptime `5185882 -> 5740637 ms`（554,755 ticks），**记录到 3 次 `>1100 µs` 抖动**（第 322 轮 `1104 µs`、第 517 轮 `1142 µs`、第 835 轮 `<=1142 µs`，发生率 0.00054%，作为阶段二实时性待查项如实保留） | `app_handwrite`、`app_rgb_lab`、`smart_pad` 与 Bank 0 seq 3 **零改动** |

### 4.3 阶段一未覆盖场景与下一阶段授权门禁

- **未覆盖场景**：
  1. `P0-01`（RV32 PMP + U-Mode 权限隔离、非法访存/非法指令异常捕获与故障恢复）；
  2. `P0-02`（模块独立 FreeRTOS 任务执行、死循环逐模块看门狗强杀、运行时锁外执行）；
  3. 1000 轮期间 3 次 `1104~1142 µs` 心跳抖动根因定位（疑似 `esp_cache_msync` 缓存同步窗口）；
  4. `P2-02` LuaTOS / MicroPython 同条件对照基准（需明确在 S31 或对照平台上刷写对照镜像的授权）；
  5. AT32F435（`P0-03/04/05/06`）与 QEMU（`P1-06`）整改（按当前优先级暂缓）。
- **需用户明确授权的操作**：阶段二（`P0-01` + `P0-02`）的真机验证需要**重新烧录 ESP32-S31 `factory` app 分区（不擦 `mdl_store`）并在板上运行故障注入模块（非法写宿主内存、死循环）**，未经授权不会对板端执行刷写或故障测试。

---

## 5. S1.1 剩余可靠性问题关闭与 1000 轮逐轮取证（2026-12-17）

- **状态分级**：`IMPLEMENTED` + `MOCK_PASS`（38/38 单元测试）+ `HIL_PASS`（ESP32-S31 非破坏性 1000 轮逐轮完整取证）
- **基线提交**：`eefd74a699fb85d72b44e908029e0991cf5512bc`（运行期未提交 diff SHA256：`ae2144dacb607253fb3a5c55d0a2f2815dc504c6a8f8af34928c770deb4139ce`）

### 5.1 修复项与验证矩阵

| 项 | 修复内容 | 验证级别 | 证据 / 断言 |
|---|---|---|---|
| **S1.1-1** `push()` CRC 缺失与身份不明假成功 | `mdl/tools/harness/core.py`：`reported_crc` 缺失、空白或非 `0xXXXXXXXX` 格式时禁止返回 `verified=True`，统一返回 `ok=False, code="outcome_unknown"`（`details.verified=False`）；`persist=True` / `forget_persist=True` 时若 `persisted_modules` 清单缺失或持久化记录缺 `crc32` 同样返回 `outcome_unknown`；`transport.py` 收紧 `named_unload_supported` 对未知/显式禁用能力的拒绝 | `MOCK_PASS` + `HIL_PASS`（正常路径） | `test_p0_reliability.py` `test_08/16/17/18/19` + `test_harness.py` 共 **38/38 OK** |
| **S1.1-2** Windows GBK `subprocess` 后台解码异常 | `watch.py`、`mock_host/run.py`、`test_p0_reliability.py`、`esp32s31_stage1_verify.py` 全部显式 `encoding="utf-8", errors="replace"`；单测挂钩 `threading.excepthook` 断言零后台线程异常 | `MOCK_PASS` | Windows 默认 GBK 环境运行 `test_20_subprocess_reader_zero_thread_exceptions_on_utf8_output` 等 38 项全通过，stderr 零异常 |
| **S1.1-3** 1000 轮逐轮完整指标与独立统计 | 升级 `docs/esp32s31_stage1_verify.py` 逐轮输出全部 16 字段（`round`, `timestamp`, `module_crc32`, `transfer_ms`, `push_total_ms`, `unload_total_ms`, `iram_free`, `iram_largest`, `dma_free`, `psram_free`, `psram_largest`, `heartbeat`, `uptime`, `persist_bank`, `neighbor_state`, `assertion_result`）+ `git_commit`/`dirty_diff_sha256`；新增独立分析脚本 `docs/analyze_s31_evidence.py` | `HIL_PASS` | [s31_s1_1_1000r.jsonl](evidence/s31_s1_1_1000r.jsonl)<br>SHA256：`df8afe1c478c06719d2433156f6561689debe0084c773905923395455c82595b` |

### 5.2 S1.1 独立原始日志统计结果（`analyze_s31_evidence.py`）

- **固件标识**：`esp32s31-springboard-v2`（`app_elf_sha256=fd12acd7f`，未重刷、未改 Flash、3 个用户 App `app_handwrite`/`app_rgb_lab`/`smart_pad` 与 Bank 0 seq 3 零改动）
- **逐轮校验**：`1000/1000` 轮字段齐全（16/16）、轮号连续 `1..1000`、全部 `assertion_result=="PASS"`、5/5 `-42` 回滚状态连续性验证通过
- **独立计算分位数（ms）**：
  - `transfer_ms`: min `31.0` / p50 `63.0` / p95 `110.0` / p99 `125.0` / max `141.0`
  - `push_total_ms`: min `203.0` / p50 `250.0` / p95 `313.0` / p99 `344.0` / max `375.0`
  - `unload_total_ms`: min `171.0` / p50 `250.0` / p95 `282.0` / p99 `313.0` / max `391.0`
- **内存与心跳**：IRAM/DMA/PSRAM/Flash 全部 `0 B` 漂移；uptime `7083218 -> 7638660 ms` 严格单调；1 kHz 心跳在 555,441 ticks 内观测到 8 次 `>1100 µs` 抖动（最大 `1180 µs`，如实记录于原始日志）。

---

## 6. K0 独立极简宿主建立与体积对比审计（2026-12-17）

- **状态分级**：
  - `IMPLEMENTED`：已建立完全独立的极简微内核工程 `mdl/tests/hil/esp32s31_kernel/`，保留原 `mdl/tests/hil/esp32s31_mdl/` 未修改作为参考与恢复固件；分区表 `partitions.csv` 与旧固件 100% 兼容（`mdl_store @ 0x190000`, 256 KiB 双 Bank）。
  - `BUILD_PASS`：ESP-IDF v6.1 (`esp32s31`, `riscv32-esp-elf-gcc 15.2.0`) 一次链接通过，生成 `esp32s31_kernel.{elf,map,bin}`。
  - `HIL_PASS`：**`BLOCKED`**（当前授权范围禁止重刷 `COM7` 的 `factory` 固件；板端启动后实时内存快照及最大连续可执行内存块需授权刷写后实测）。
- **静态对比与审计证据**：
  - 审计脚本：[audit_k0_size.py](audit_k0_size.py)
  - 汇总 JSON：[k0_size_comparison.json](evidence/k0_size_comparison.json)
  - 旧固件报告：[k0_esp32s31_mdl_summary.txt](evidence/k0_esp32s31_mdl_summary.txt) / [archives](evidence/k0_esp32s31_mdl_archives.txt) / [files](evidence/k0_esp32s31_mdl_files.txt)
  - 新极简宿主报告：[k0_esp32s31_kernel_summary.txt](evidence/k0_esp32s31_kernel_summary.txt) / [archives](evidence/k0_esp32s31_kernel_archives.txt) / [files](evidence/k0_esp32s31_kernel_files.txt)

### 6.1 新旧固件 Flash / IRAM / DRAM / BSS / PSRAM 对照

| 指标 | 旧参考宿主 `esp32s31_mdl` | 新极简宿主 `esp32s31_kernel` (K0) | 变化 |
|---|---|---|---|
| **BIN 文件大小（烧录镜像）** | `814,848 B` (`795.75 KiB`) | **`233,232 B` (`227.77 KiB`)** | **`-581,616 B (-71.38%)`**，满足 `<= 350 KiB` 初始目标 |
| **Flash 静态占用** | `736,022 B`（`.text` 470,586 / `.rodata` 264,876） | **`171,694 B`**（`.text` 116,590 / `.rodata` 54,544） | **`-564,328 B (-76.67%)`** |
| **DIRAM 静态占用**（总 503,744 B） | `227,536 B` (`45.17%`) | **`68,526 B` (`13.60%`)** | **`-159,010 B (-69.88%)`** |
| ├ IRAM `.text` | `67,254 B` | `50,716 B` | `-16,538 B` |
| ├ DRAM `.data` | `11,458 B` | `10,706 B` | `-752 B` |
| └ DRAM `.bss` | `148,824 B` | **`7,104 B`** | **`-141,720 B (-95.23%)`** |
| **DIRAM 链接后剩余空间** | `276,208 B` | **`435,218 B` (`425.02 KiB`)** | **`+159,010 B (+57.57%)`** |
| **LP SRAM** | `24 B` / `32,768 B` | `24 B` / `32,768 B` | 持平 |
| **PSRAM / 启动后最大连续可执行块** | 实测 `iram_largest=155,648 B`、`psram_free=15,800,992 B` | 宿主静态 PSRAM 占 `0 B`；已实现 `mem`/`json` 输出 `boot_memory.iram_exec_largest`，真机实测待刷机授权（`UNVERIFIED / BLOCKED`） | — |

### 6.2 禁止静态携带项 ELF 符号与字符串审计

对 `esp32s31_kernel.elf` 执行全量 `riscv32-esp-elf-nm` 符号扫描 + 原始二进制 ASCII 字符串扫描（14 项：`lv_obj_`, `lv_display_`, `lv_indev_`, `lv_font_montserrat`, `lvgl`, `springboard`, `gt1151`, `ws2812`, `st7262`, `es8389`, `app_handwrite`, `app_rgb_lab`, `smart_pad`, `esp_lcd_new_rgb_panel`），结果：**符号命中 0、字符串命中 0（`clean=true`）**。

---

## 7. K1 RV32 模块隔离与生命周期监督实现与硬件边界（2026-12-17）

- **状态分级**：
  - `IMPLEMENTED`：每模块独立 FreeRTOS worker task（4 KiB 栈 + 队列 + TLS 槽位识别）、锁外业务执行（`s_rt_mtx` 绝不在 `module_init/cmd/event` 期间持有）、有界初始化超时（`2000 ms` 自动回滚）、Supervisor Watchdog（`100 ms` 巡检、`3000 ms` 死循环强杀与全资源回收）、`--wrap=xt_unhandled_exception` 同步异常无复位拦截恢复、ASSIST_DEBUG 硬件栈越界保护；详见实查报告 [k1_rv32_isolation_analysis.md](k1_rv32_isolation_analysis.md)。
  - `BUILD_PASS`：`esp32s31_kernel.bin` 编译链接通过（`236,976 B = 231.42 KiB <= 350 KiB`，`__wrap_xt_unhandled_exception` 位于 IRAM `0x2f0022e8`）；4 个故障/挂起测试模块（`k1_fault_null` / `k1_fault_illegal` / `k1_hang_init` / `k1_hang_cmd`）全部 RV32 交叉编译打包通过。
  - `MOCK_PASS`：宿主机单元测试 `mdl/tests/hil/esp32s31_kernel/host_tests/test_k1_lifecycle.c`（超时、喂狗续期、合法休眠豁免、故障归属分类、单次回收、u32 滴答回绕）**4/4 PASS**。
  - `HIL_PASS`：**`BLOCKED`**（真机验证需要刷写 `esp32s31_kernel` 并运行故障/死循环模块，当前授权禁止刷写 `factory` 与执行可能复位的异常测试）。
- **硬件与 IDF 诚实限制声明**：
  - ESP-IDF v6.1 在进入 `app_main()` 前已使用 `PMP_L` 锁定全部 16 个 PMP 槽位且 ESP32-S31 硬件不支持重叠 PMP 区域；FreeRTOS RV32 端口默认全 M-Mode 且不在任务切换时切换 `mstatus.MPP`/PMP CSR。
  - 因此当前 K1 **不是 U-Mode + 动态 PMP 硬件写隔离沙箱**，`json` 字段诚实上报 `isolation_model: "per-task+hw-stack-guard+trap-recovery+watchdog (non-PMP-sandbox)"`，未将可信插件夸大为硬件写沙箱。

---

## 8. K2 动态服务注册表与安全模块间通信（2026-12-17）

- **状态分级**：
  - `IMPLEMENTED`：新增 [mdl_service_api.h](../mdl/host/mdl_service_api.h)、[mdl_kernel_ext.h](../mdl/host/mdl_kernel_ext.h) 与微内核代理 [mdl_service.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_service.c)；实现服务注册/独立升级、查询、带版本代次的不透明句柄获取与释放、定界值拷贝（`<=128 B`）跨任务超时 RPC、主题事件 pub/sub 与背压、依赖声明与 DFS 循环依赖拒绝、提供者卸载/崩溃自动失效与级联清理；**跨隔离域零裸函数指针与零任意内存指针暴露**。
  - `BUILD_PASS`：集成进 `esp32s31_kernel` 并导出 `services` 控制台命令与 JSON 字段，`esp32s31_kernel.bin` 编译链接通过（`241,312 B = 235.66 KiB <= 350 KiB`）。
  - `MOCK_PASS`：宿主机全边界单元测试 [test_k2_service.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k2_service.c) **7/7 PASS**（涵盖：注册/查询/值拷贝隔离验证、版本不匹配与依赖缺失、提供者卸载 `PROVIDER_GONE` 与崩溃 `PROVIDER_CRASHED`、独立升级导致旧句柄 `STALE_HANDLE`、2 跳与 3 跳循环依赖 DFS 拒绝 `CYCLE`、超时 `TIMEOUT` 与超长载荷拦截、pub/sub 背压与退订清理）。
  - `HIL_PASS`：**`BLOCKED`**（等待授权刷写 `esp32s31_kernel` 后上板验证）。

---

## 9. K3 通用两段式动态中断路由器（2026-12-17）

- **状态分级**：
  - `IMPLEMENTED`：新增 [mdl_irq_api.h](../mdl/host/mdl_irq_api.h)、便携路由核心 [mdl_irq_router.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_router.c) 与 ESP32-S31 IRAM Top-Half 硬件绑定 [mdl_irq_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_esp.c)。宿主独占 GPIO IRQ、Hardware Timer（独立 `gptimer` 池）与 DMA completion 中断入口，IRAM Top-Half 仅记录微秒时间戳、清中断状态、按 `COALESCE` / `DROP_OLDEST` / `DROP_NEWEST` 策略写入环形缓冲并 `xTaskNotifyFromISR` 唤醒 Bottom-Half 派发器投递至模块自身 K1 worker task 执行 `module_event()`，**严禁在宿主 ISR 执行任何模块代码**；模块卸载或崩溃时经 K1 reclaim hook 自动停表、摘除 GPIO ISR 并回收路由表。
  - `BUILD_PASS`：集成进 `esp32s31_kernel` 并导出 `irqs` 控制台命令，`esp32s31_kernel.bin` 编译链接通过（`249,392 B = 243.55 KiB <= 350 KiB`）。
  - `MOCK_PASS`：宿主机单元测试 [test_k3_irq_router.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k3_irq_router.c) **4/4 PASS**（GPIO IRQ 两段路由与冲突拒绝、Hardware Timer 最小周期护栏与 5 连发 `COALESCE` 合并计数、DMA `DROP_OLDEST` vs `DROP_NEWEST` 背压、模块退出/崩溃自动全硬件回收且不影响相邻槽）。
  - `HIL_PASS`：**`BLOCKED`**（等待授权刷写 `esp32s31_kernel` 后上板验证）。

---

## 10. K4 驱动动态化验证（WS2812 + GT1151）与上板刷写授权提案（2026-12-17）

- **状态分级**：
  - `IMPLEMENTED`：
    - 宿主仅保留器件无关的总线原语：[mdl_bus_api.h](../mdl/host/mdl_bus_api.h) 与 [mdl_bus_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_esp.c)（仅提供通用 RMT 原始脉冲发射 `pulse_tx` 与既有通用 I2C 主机事务；按 `MDL_RES_GPIO`/`MDL_RES_I2C` 仲裁并随 K1 reclaim hook 自动释放硬件通道）。
    - 标准化服务契约 [mdl_std_services.h](../mdl/host/mdl_std_services.h)（`led.rgb` v1.x、`input.touch` v1.x + `input.touch.evt`；宿主永不 include）。
    - 真正动态化的器件驱动与消费应用：
      - `ws2812_drv.mdl`（[ws2812_drv/module.c](../mdl/tests/modules/ws2812_drv/module.c)）：全部 GRB 字节序、300/900 ns 脉冲时序、320 µs 复位锁存与 `led.rgb` v1.0 服务归属驱动模块；
      - `ws2812_rgb_order_drv.mdl`（[ws2812_rgb_order_drv/module.c](../mdl/tests/modules/ws2812_rgb_order_drv/module.c)）：RGB 字节序 / SK6812 时序热替换变体（`led.rgb` v1.1），证明不重编宿主即可切换器件协议；
      - `gt1151_touch.mdl`（[gt1151_touch/module.c](../mdl/tests/modules/gt1151_touch/module.c)）：全部 `0x14` 地址、`0x8140`/`0x814E`/`0x8150` 寄存器协议与 K3 50 Hz 定时两段式驱动归属驱动模块，导出 `input.touch` v1.0 与 `input.touch.evt`；
      - `app_touch_led_demo.mdl`（[app_touch_led_demo/module.c](../mdl/tests/modules/app_touch_led_demo/module.c)）：零硬件声明，仅通过 K2 标准化服务句柄消费 `input.touch` 与 `led.rgb`，并在驱动热替换后透明重获新代次句柄。
  - `BUILD_PASS`：
    - 完整 K0+K1+K2+K3+K4 极简宿主 `esp32s31_kernel.bin` 编译通过：**`273,872 B (267.45 KiB) <= 350 KiB`**（SHA256 `543f421b4f0575994670c2591061b1174c380734c4cfd746c922fe20d442481e`；Flash `206,424 B`，DIRAM 静态 `170,924 B` 含 K2 订阅队列 `.bss 103,584 B`，剩余 DIRAM `332,820 B`），证据：[k4_kernel_audit.json](evidence/k4_kernel_audit.json) / [k4_esp32s31_kernel_summary.txt](evidence/k4_esp32s31_kernel_summary.txt)。
    - `esp32s31_kernel.elf` 14 项禁止模式（含 `ws2812`, `gt1151`, `lvgl`, `springboard`, `st7262`, `es8389`）静态审计：**符号命中 0、字符串命中 0（`forbidden_clean=true`）**。
    - 全部 4 个 K4 RV32 模块交叉编译打包通过：`ws2812_drv.mdl`（`1268 B`, `0xB34E82A0`）、`ws2812_rgb_order_drv.mdl`（`1088 B`, `0xA92D3FD8`）、`gt1151_touch.mdl`（`1466 B`, `0x7EA8CD08`）、`app_touch_led_demo.mdl`（`1348 B`, `0xEC5F4F26`）。
  - `MOCK_PASS`：
    - K4 端到端动态驱动测试 [test_k4_dynamic_drivers.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k4_dynamic_drivers.c) **ALL PASS**（安装自动注册服务、GRB 脉冲输出校验、热替换 RGB/SK6812 协议不影响 `gt1151_touch` 且消费应用自动重获句柄、K3 定时器触发 GT1151 读点清状态并驱动 LED、卸载驱动后服务与定时器资源完全回收）。
    - 全量 Python Harness 单测回归 **38/38 OK**。
  - `HIL_PASS`：**`BLOCKED`**（当前授权禁止重刷 `COM7` `factory` 分区；等待用户确认下述刷写方案后即可上板实测）。

### 10.1 后续外设控制器（I2C / SPI / UART / ADC / RMT）动态安装边界评估

- **应留在极简宿主（器件无关总线/DMA/时钟/仲裁原语）**：时钟树与电源域管理、引脚矩阵与排他资源仲裁、硬件 ISR 顶半部入口、DMA 通道与缓存一致性管理、通用总线事务原语（I2C master xfer、SPI full-duplex xfer、UART stream、ADC channel sample、RMT raw pulse tx）。
- **应完全下沉为动态 `.mdl` 驱动**：所有外接芯片寄存器映射、I2C/SPI 从机地址与时序编码（WS2812/SK6812/GT1151/ES8389/ST7262/IMU/传感器）、初始化序列、滤波/校准状态机、标准化 K2 服务暴露与事件发布。
- **边界结论**：只有需要直接操作特权 SoC 时钟/中断矩阵/DMA 描述符的**总线控制器本身**由极简宿主托管；其上一切外接器件协议、系统服务、UI 引擎、桌面与业务应用均可 100% 动态安装与热替换。

### 10.2 上板验证刷写范围、兼容性、恢复方案与风险报告（待授权）

- **刷写范围（仅刷新 `factory` app 分区，零擦除 Flash，零触碰 `mdl_store`）**：
  - 仅写入 `0x10000`：`mdl/tests/hil/esp32s31_kernel/build/esp32s31_kernel.bin`（`273,872 B`，占 `factory 0x180000` 的 17%）。
  - **不动** `0x2000` bootloader、`0x8000` 分区表、`0x9000` NVS、以及 **`0x190000`（256 KiB）`mdl_store`**！
- **与现有 `mdl_store` 兼容性说明**：
  - `esp32s31_kernel` 采用完全相同的 `partitions.csv` 与 `MDB1` 双 Bank 格式，开机时不会破坏 `mdl_store` 中现有 3 个持久化 App（`app_handwrite`, `app_rgb_lab`, `smart_pad`）。
  - **重要兼容提示**：现有 3 个持久化 App 依赖旧 `esp32s31_mdl` 的静态 LVGL SpringBoard 扩展指针（`MDL_HOST_EXT_MAGIC = 0x4D554931`），在无 LVGL 的 `esp32s31_kernel` 上开机恢复时会在 `module_init()` 返回负值并被安全跳过（打印 `[kernel] skipped persisted MDL`），**不会修改或删除 Flash 中的 `mdl_store` 数据**。
- **一键恢复原固件方案**：
  - 仅向 `0x10000` 回刷未改动的参考固件 `mdl/tests/hil/esp32s31_mdl/build/esp32s31_mdl.bin`（`814,848 B`）：
    `python -m esptool --chip esp32s31 -p COM7 -b 460800 --before default-reset --after hard-reset --no-stub write-flash 0x10000 mdl/tests/hil/esp32s31_mdl/build/esp32s31_mdl.bin`
  - 恢复后，原有 LVGL SpringBoard 与 `mdl_store` 中保留的 3 个用户应用将自动恢复显示与运行。
- **风险与缓解**：
  1. K1 真机故障注入测试（`k1_fault_null`, `k1_fault_illegal`, `k1_hang_init`, `k1_hang_cmd`）首次在真机运行 `__wrap_xt_unhandled_exception`，若遇到未预见的 ESP-IDF 异常栈帧差异，最坏情况触发单次芯片复位（不会损毁 `mdl_store`）；
  2. 刷写期间建议只加载 RAM-only 测试模块（`persist=False`），确保 `mdl_store` 始终保持只读完好，验收完毕后随时可一键回刷 `esp32s31_mdl.bin`。

---

## 11. K5.1 模块实例身份（slot_id + generation）与事务式热替换（2026-12-18）

- **问题复现与根因**：
  - 独立复核复现了 K4 热替换后的服务消失缺陷：旧实现中服务/IRQ/总线/Trap 仅以裸 `slot_idx` 标识所有者；V2 在同槽初始化注册 `led.rgb` 后，真实加载器对旧实例调用 `mdl_svc_broker_on_slot_unload(0)` 会把刚注册的 V2 服务一并删除，导致再查 `led.rgb` 返回 `-2 NOT_FOUND`。
- **修复实现**：
  - **统一实例身份**：新增 [mdl_instance.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_instance.h)，定义 `mdl_inst_id_t { int16_t slot_id; uint32_t generation; }`（`generation` 单调递增，永不复用），覆盖全部核心子系统：Task（TLS 直接指向 `kernel_slot_t*`）、Trap binding（[mdl_k1_trap.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_k1_trap.c) 扩表至 64 项按 `(slot_id, generation)` 精确绑定/解绑）、Service provider / handle / dependency / event subscription（[mdl_service.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_service.c)）、IRQ route / Timer / DMA（[mdl_irq_router.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_router.c) / [mdl_irq_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_esp.c)）、Bus resource & GPIO handoff（[mdl_bus_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_esp.c) / [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c)）、Allocations 与 Pending RPC（K5.2 进一步补全池化）。
  - **5 阶段事务式热替换**：`PREPARE -> INITIALIZE (s_staging_slots + SVC_STATE_STAGING) -> COMMIT (原子切换服务所有者并递增 service generation) -> RETIRE_OLD (仅回收 old_inst) / ROLLBACK (仅回滚 new_inst)`。初始化、任务创建、资源申请或持久化任一阶段失败时，旧实例服务和业务能力完好无损。
  - 新增真实初始化失败测试驱动 [ws2812_fail_v3/module.c](../mdl/tests/modules/ws2812_fail_v3/module.c)（注册暂态 `led.rgb` v1.2 后返回 `-42`）。
- **验证分级（严格区分）**：
  - **源码检查**：确认全链路（`mdl_kernel_rt.c`, `mdl_service.c`, `mdl_irq_router.c`, `mdl_irq_esp.c`, `mdl_bus_esp.c`, `mdl_k1_trap.c`）均已改用 `mdl_inst_id_t`，无任何按裸 `slot_idx` 误删同槽新实例的路径。
  - **主机模拟（`MOCK_PASS`）**：
    - [test_k5_1_tx_hotswap.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_1_tx_hotswap.c) **ALL PASS**：完整覆盖 `驱动 V1 安装 → 消费者调用 V1 → 驱动 V2 在 staging 初始化（期间 V1 仍可用）→ COMMIT + 真实回收 old_inst(V1) → 旧句柄返回 STALE → 消费者重获句柄调用 V2 成功 → 故意安装初始化失败的 V3（ROLLBACK）→ V2 仍可用 → 模拟持久化失败（ROLLBACK）→ V2 仍可用 → 卸载全部测试实例 → 服务/句柄/依赖/订阅/IRQ 全部归零基线`。
    - 既有回归套件 `test_k1_lifecycle` (4/4)、`test_k2_service` (7/7)、`test_k3_irq_router` (4/4)、`test_k4_dynamic_drivers` (已补入真实 `mdl_svc_broker_on_inst_unload(ws_v1)` 验证) **ALL PASS**。
  - **实际固件编译（`BUILD_PASS`）**：
    - `esp32s31_kernel.bin` 编译通过：`275,936 B (269.47 KiB <= 350 KiB)`。
    - `ws2812_fail_v3.mdl` RV32 交叉编译与打包通过：`456 B`, `CRC32=0x61D35E81`。
  - **真机验证（`BLOCKED`）**：尚未授权刷写 `COM7`，将在 K5.5 完成后统一申请授权上板实测。

---

## 12. K5.2 跨任务 RPC 超时与宿主托管有界请求池（2026-12-18）

- **源码审查发现的缺陷**：
  - 原 `mdl_kernel_rt.c:k2_dispatch_to_provider()` 将 `svc_call_pkt_t pkt` 分配在调用方任务栈上、每次 RPC 动态创建 `SemaphoreHandle_t rsem`，并在 `xSemaphoreTake()` 超时返回后直接调用 `vSemaphoreDelete(rsem)` 并退出栈帧。若服务提供者此时仍在队列中或正在执行 `handler()`，将发生**跨任务栈 UAF（Use-After-Free）与已删除信号量 `xSemaphoreGive` 踩踏**。
- **修复实现**：
  - 新增宿主托管有界请求池 [mdl_rpc_pool.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_rpc_pool.h) / [mdl_rpc_pool.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_rpc_pool.c)（固定容量 `MDL_RPC_POOL_CAP = 16`，静态驻留宿主 `.bss`，零 per-RPC 动态堆分配）。
  - 彻底删除 `svc_call_pkt_t` 与跨任务栈指针；`work_msg_t` 仅携带单调唯一 `uint32_t rpc_req_id`；`s_rpc_wait_sems[16]` 在 `mdl_kernel_init()` 一次性预分配并复用，永不 per-RPC 删除。
  - 严格执行双端所有权回收不变量（`caller_done && provider_done` 同时为真时才回收槽位）：调用方超时或被卸载后，槽位保持锁定，保护宿主缓冲直到提供者执行完毕（丢弃迟到响应并计入 `late_responses`）或提供者被停止/回收。
  - 在 `stop_worker_task()`、`reclaim_slot_resources()` 与 `k1_fault_trampoline()` 中接入 `mdl_rpc_pool_cancel_caller()` / `mdl_rpc_pool_cancel_provider()`，并向 `json` 输出 `rpc_pool` 实时诊断计数器。
- **验证分级（严格区分）**：
  - **源码检查**：确认 `mdl_kernel_rt.c` 中已完全消除栈上 RPC packet 指针与 per-RPC `vSemaphoreDelete` 路径。
  - **主机模拟（`MOCK_PASS`）**：
    - [test_k5_2_rpc_pool.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_2_rpc_pool.c) **10/10 场景 ALL PASS**：(1) 正常 RPC、(2) 请求排队超时（入队失败 + 排队期超时跳过 handler）、(3) 服务执行超时、(4) 超时后迟到响应（验证已污染的调用方旧栈毫发无损、绝不复用未排空槽位）、(5) 调用方卸载、(6) 提供者卸载、(7) 提供者热替换（与 `mdl_service.c` 联合集成，退役 V1 不影响 V2 并发 RPC）、(8) 提供者异常唤醒 `PROVIDER_CRASHED`、(9) 请求池耗尽返回 `BUSY` 与排空恢复、(10) 连续 10,000 次混合 RPC 零泄漏（`in_use == 0`, `awaiting_provider_drain == 0`）。
  - **实际固件编译（`BUILD_PASS`）**：
    - `esp32s31_kernel.bin` 编译链接通过：`278,208 B (271.69 KiB <= 350 KiB)`。
  - **真机验证（`BLOCKED`）**：等待 K5.5 完成后申请 `COM7` 刷写授权。

---

## 13. K5.3 实例级 Trap 绑定与 4 分类故障判定策略（2026-12-18）

- **修复内容**：
  - **实例级精确绑定与解绑**：在 [mdl_k1_lifecycle.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_k1_lifecycle.h) / [mdl_k1_lifecycle.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_k1_lifecycle.c) 与 [mdl_k1_trap.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_k1_trap.c) 中实现可移植 `mdl_k1_trap_table_t`（64 项），解绑同时校验 `(slot_id, generation)` 与 `task_handle`，旧实例退出绝不解除同槽新实例的 Trap 绑定。
  - **4 分类异常判定器 `mdl_k1_classify_trap()`**：综合当前任务身份、实时实例 `generation` 交叉校验（`k1_current_task_gen_iram`）、故障 `mepc` 与 `[text_lo, text_hi)` 边界、执行阶段（`IDLE / MODULE_CODE / HOST_SYSCALL / KERNEL_CRITICAL`）、宿主关键锁深度（`host_critical_depth`）及 `mcause` 同步故障码，严格区分：
    1. `MDL_TRAP_MODULE_CODE`：**唯一**允许跳转 `fault_trampoline_entry` 恢复的类别；
    2. `MDL_TRAP_HOST_SERVICE`（位于宿主 syscall 阶段、持有宿主锁或 PC 落在模块 `.text` 外）：严禁静默杀任务，必须走 `__real_xt_unhandled_exception` 升级 panic；
    3. `MDL_TRAP_SYSTEM`（ISR 上下文、非模块宿主任务或异步中断 `mcause`）：升级 panic；
    4. `MDL_TRAP_UNKNOWN`（`generation` 不一致、`IDLE` 阶段或非可恢复异常码）：保守升级 panic。
  - **宿主边界埋点**：在 `mdl_kernel_rt.c` 的 `module_worker_task()`、`host_*` 原语、`svc_lock/unlock`、`rpc_os_lock/unlock` 中精确维护阶段与关键锁深度。
  - **安全模型明确声明**：`json` 中 `isolation_model` 明确标记为 `trusted-native-plugin: per-task+hw-stack-guard+4way-trap-classify+watchdog (NO PMP write-isolation)`，**不宣称具有 PMP 硬件写隔离**。
- **验证分级（严格区分）**：
  - **源码检查**：确认 `__wrap_xt_unhandled_exception` 仅对 `dec.can_recover_by_trampoline && dec.trap_class == MDL_TRAP_MODULE_CODE` 改写 `mepc`，其余一律透传 `__real_xt_unhandled_exception`。
  - **主机模拟（`MOCK_PASS`）**：
    - [test_k5_3_trap_classify.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_3_trap_classify.c) **3/3 套件 ALL PASS**（热替换旧实例解绑不影响新实例、全部 4 类故障及临界边界严格判定、`test_k1_lifecycle` 4/4 回归 PASS）。
  - **实际固件编译（`BUILD_PASS`）**：
    - `esp32s31_kernel.bin` 编译通过：`279,840 B (273.28 KiB <= 350 KiB)`。
  - **真机验证（`BLOCKED`）**：等待 K5.5 完成后统一申请 `COM7` 刷写授权。

---

## 14. K5.4 IRQ 与 DMA 真实能力核查及在途中断生命周期（2026-12-18）

- **源码审查与能力定性**：
  - **已修复缺陷**：原 `mdl_bus_esp.c:167` 在 `rmt_tx_wait_all_done()` 返回后从**任务上下文**调用 `mdl_irq_esp_notify_dma_done_isr()`，进而触发 `portENTER_CRITICAL_ISR` + `xTaskNotifyFromISR` + `portYIELD_FROM_ISR`，且错误混记为硬件 DMA 中断。同时原 `timer_top_half_isr()` 在 IDF `bool` 回调内直接调用 `portYIELD_FROM_ISR()` 而返回 `false`。
  - **严格三源分离**：在 [mdl_irq_api.h](../mdl/host/mdl_irq_api.h) 与 [mdl_irq_router.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_router.c) 引入 `mdl_irq_origin_t` 与独立分账计数器（`hw_isr_fired` / `task_notify_fired` / `sim_fired` / `last_origin`），并在 `irqs` 控制台输出中明确拆分：
    1. **硬件 ISR Top-Half（`MDL_IRQ_ORIGIN_HW_ISR`）**：`mdl_irq_router_top_half_isr()`（仅限真硬件 ISR，`IRQ_LOCK_ISR` + `wake_bottom_half_isr`）。接入 ESP-IDF RMT 真硬件发射完成 ISR 回调 `rmt_tx_register_event_callbacks(.on_trans_done = rmt_hw_tx_done_isr)`（`IRAM_ATTR`）并加 `xPortInIsrContext()` 运行期硬屏障。**诚实定性**：当前 RMT 通道未启用独立 GDMA（`with_dma=0`），`rmt_hw_tx_done_isr` 属于**外设硬件 TX-done ISR**，待上板实测验证；绝不再将任何任务上下文通知宣称为已验证的硬件 DMA IRQ。
    2. **任务上下文完成通知（`MDL_IRQ_ORIGIN_TASK_NOTIFY`）**：`mdl_irq_router_notify_from_task()` / `mdl_irq_esp_notify_task_done()`，使用非 ISR 临界区与 `xTaskNotify()`，**零 `*FromISR` 调用**，永不计入 `hw_isr_fired`。
    3. **模拟事件注入（`MDL_IRQ_ORIGIN_SIMULATED`）**：`mdl_irq_router_inject_simulated()`，供宿主机模拟测试使用。
  - **全量 `*FromISR` 调用点审查表**（`mdl/tests/hil/esp32s31_kernel/main/`）：
    | 调用点 | API | 调用链与上下文 | 结论 |
    | --- | --- | --- | --- |
    | `mdl_irq_esp.c:38` | `xTaskNotifyFromISR` | `wake_bh_from_isr` ← `mdl_irq_router_top_half_isr` ← `gpio_top_half_isr` / `timer_top_half_isr` / `rmt_hw_tx_done_isr`（硬件 ISR，带 `xPortInIsrContext()` 校验） | 合法 ISR 上下文 |
    | `mdl_irq_esp.c:67` | `portYIELD_FROM_ISR` | 仅在 `gpio_top_half_isr`（`void` 签名）中按 `hpw` 条件调用；`gptimer` 与 `rmt` 回调规范返回 `bool hpw` | 合法 ISR 上下文 |
    | `mdl_irq_router.c:10-11` | `portENTER/EXIT_CRITICAL_ISR` | 仅由 `mdl_irq_router_top_half_isr` 调用；所有任务态路径均改用 `portENTER/EXIT_CRITICAL` | 合法 ISR 上下文 |
    | `mdl_bus_esp.c` | （已删除旧误用） | 任务上下文仅调用 `rmt_transmit` / `rmt_tx_wait_all_done`；无任何 `*FromISR` 调用 | 缺陷已关闭 |
- **验证分级（严格区分）**：
  - **源码检查**：全量 grep 确认无任务上下文误调 `*FromISR` / `*_ISR` 路径。
  - **主机模拟（`MOCK_PASS`）**：
    - [test_k5_4_irq_lifecycle.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_4_irq_lifecycle.c) **3/3 套件 ALL PASS**（三源独立计数与 ISR/Task 唤醒钩子隔离、在途中断与模块卸载/故障并发清空防串投、在途中断与同槽热替换及 `route_id` 复用零串代投递）。
    - 既有回归 `test_k3_irq_router` (4/4)、`test_k4_dynamic_drivers`、`test_k5_1_tx_hotswap` **ALL PASS**。
  - **实际固件编译（`BUILD_PASS`）**：
    - `esp32s31_kernel.bin` 编译链接通过：`280,304 B (273.73 KiB <= 350 KiB)`。
  - **真机验证（`BLOCKED`）**：硬件 GPIO / GPTimer / RMT `on_trans_done` ISR 实测待 K5.5 完成后申请 `COM7` 刷写授权。

---

## 15. K5.5 首次上板安全模式与待审刷写/备份/恢复包（2026-12-18）

- **独立安全启动配置**：
  - 新增 [Kconfig.projbuild](../mdl/tests/hil/esp32s31_kernel/main/Kconfig.projbuild) 与安全启动叠加配置 [sdkconfig.safe_boot](../mdl/tests/hil/esp32s31_kernel/sdkconfig.safe_boot)（`CONFIG_MDL_SAFE_BOOT=y`, `CONFIG_MDL_AUTO_RESTORE=n`, `CONFIG_MDL_PERSIST_WRITE=n`）。
  - **双层只读防护**：
    1. 应用层（`mdl_kernel_rt.c`）：禁用开机自动执行 `mdl_store` 旧模块（仅只读枚举并打印），拒绝所有 `CMD_LOAD_PERSIST` / `forget` / `unload --forget` 写请求，保留 UART0 最小管理通道与 RAM-only 动态加载，并在 `json` 输出 `safe_boot` / `auto_restore` / `persist_write` 标志；
    2. 驱动层（`mdl_persist_esp.c`）：`MDL_PERSIST_READ_ONLY=1` 时在编译期剔除全部 `esp_partition_write` / `esp_partition_erase_range` 代码路径（实测 `build_safe_boot/.../mdl_persist_esp.c.obj` **0 处**引用 Flash 写/擦除符号），永不自动擦除 NVS 或 `mdl_store`。
- **7 项交付物与二进制核查**（完整机读证据：[k5_5_safe_boot_audit.json](evidence/k5_5_safe_boot_audit.json)）：
  1. **新旧固件完整 SHA256**：
     - 旧参考固件 `esp32s31_mdl.bin`：`814,848 B (795.75 KiB)`，`8debf0d157749ea41df1b95325cf750e6f00c5d106cdee924c49b97e0b74ad92`
     - 新极简内核（标准模式 `build/esp32s31_kernel.bin`）：`280,384 B (273.81 KiB)`，`3a19c05b6c7dbd61af5ccd1566480995c355ac15c301b43ee16bc502e129e0eb`
     - 新极简内核（安全启动模式 `build_safe_boot/esp32s31_kernel.bin`）：`276,736 B (270.25 KiB)`，`1bfcdd02d1382cfcbbbb0577d997ab6466a80ba0e279a8d583f06aa6a98d7692`
  2. **分区表二进制对比**：`esp32s31_mdl`、`esp32s31_kernel`（标准）、`esp32s31_kernel`（安全启动）三者 `partition-table.bin`（`3,072 B`）**逐字节 100% 相同**，SHA256 均为 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`。
  3. **Flash 备份与校验脚本（只读）**：[backup_flash.ps1](safe_boot/backup_flash.ps1)（Dry-Run 验证通过）。
  4. **限定 `factory` 刷写脚本**：[flash_kernel_factory.ps1](safe_boot/flash_kernel_factory.ps1)（默认 Dry-Run，需显式 `-ConfirmFlash`，硬锁 `0x10000` 并校验擦除终点 `< 0x190000` + `verify-flash`）。
  5. **原固件恢复脚本**：[restore_reference_factory.ps1](safe_boot/restore_reference_factory.ps1)（默认 Dry-Run，需显式 `-ConfirmRestore`，仅恢复 `0x10000` + `verify-flash`）。
  6. **实际刷写与 4 KiB 扇区擦除地址范围**：
     - 刷写安全启动内核：写 `0x00010000..0x00053900`（`276,736 B`），擦 `0x00010000..0x00054000`（`68 × 4 KiB`），距 `mdl_store (0x00190000)` 隔离间隙 **`1,294,336 B (1.23 MiB)`**；
     - 恢复参考固件：写 `0x00010000..0x000D6F00`（`814,848 B`），擦 `0x00010000..0x000D7000`（`199 × 4 KiB`），距 `mdl_store (0x00190000)` 隔离间隙 **`757,760 B (740 KiB)`**；
     - 受保护不动区域：`bootloader (0x2000..0x8000)`、`partition-table (0x8000..0x9000)`、`nvs (0x9000..0xF000)`、`phy_init (0xF000..0x10000)`、`mdl_store (0x190000..0x1D0000)`。
  7. **真机测试风险分级（L0–L3）**：
     - `L0`（零写入）：`backup_flash.ps1` + 串口 `json/mem/slots/services/irqs/hb` + 确认 `mdl_store` 只读列出；
     - `L1`（低风险 RAM-only）：`ws2812_drv.mdl` / `ws2812_rgb_order_drv.mdl` 热替换 / `ws2812_fail_v3.mdl` 回滚 / `gt1151_touch.mdl` + `app_touch_led_demo.mdl` / K5.2 RPC 压测；
     - `L2`（中风险硬件中断与看门狗）：GPTimer/GPIO/RMT `on_trans_done` 真硬件 ISR 实测 + `k1_hang_init/cmd` 看门狗强杀；
     - `L3`（高风险首次真机异常注入）：`k1_fault_null` / `k1_fault_illegal` 与 4 分类异常升级验证（必须在 L0 备份完成后执行，最坏情况单次复位且 `mdl_store` 编译期只读）。
- **验证分级（严格区分）**：
  - **源码检查**：确认安全启动构建在 `mdl_persist_esp.c.obj` 层面完全消除 Flash 写/擦除调用；3 份 PowerShell 脚本 Dry-Run 审查通过，未执行任何 `COM7` 刷写。
  - **主机模拟（`MOCK_PASS`）**：全量 8 套 C 主机测试（K1/K2/K3/K4/K5.1/K5.2/K5.3/K5.4）+ 38/38 项 Python Harness 单测全部通过。
  - **实际固件编译（`BUILD_PASS`）**：标准模式（`273.81 KiB`）与安全启动模式（`270.25 KiB`）双配置编译通过，14 项禁止模式 ELF 扫描 0 命中。
  - **真机验证（`BLOCKED`）**：尚未执行任何 `COM7` 刷写（`com7_flashed=false`），已完备提交授权申请条件，等待用户审批后按 `backup -> flash safe_boot -> L0/L1/L2/L3 -> restore` 执行。

---

## 16. K5.6-A RPC 与 Provider 队列生命周期及强杀锁安全（2026-12-18）

- **缺陷定位**：原 `mdl_kernel_rt.c` 在 `k2_dispatch_to_provider()`、`mdl_kernel_post_event()`、`mdl_kernel_run_command()` 中释放锁后向 `prov->work_q` 发送消息，与并发卸载路径的 `vQueueDelete()` + `free(slot)` 存在队列 UAF 竞态；且强制 `vTaskDelete()` 未校验该 worker 是否正持有宿主互斥锁。
- **修复实现**：
  - 新增便携队列门控与强杀锁守卫 [mdl_wq_lifecycle.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_wq_lifecycle.h) / [mdl_wq_lifecycle.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_wq_lifecycle.c)（状态机 `OPEN -> CLOSING -> DESTROYED`）。
  - 在 `mdl_kernel_rt.c` 中以单把叶子临界区 `s_wq_mux` 原子保护 `s_slots/s_staging_slots` 查表与 `in_flight_senders++`（`find_and_acquire_inst_wq`）以及摘除与 `CLOSING`（`detach_slot_and_close_gate`）。
  - 所有跨任务队列发送改为 10ms 短片可取消循环：一旦 provider 进入 `CLOSING`，在途发送者立即中止并释放引用，新发送者立即被拒。
  - `stop_worker_task()` 严格按 `CLOSING -> wait_senders_drained -> 优雅停机 -> wait_host_locks_released(host_lock_depth == 0) -> vTaskDelete -> mdl_wq_try_destroy -> vQueueDelete` 顺序执行；若极端情况等待窗口后 `host_lock_depth > 0`，拒绝盲目 `vTaskDelete` 制造永久死锁，记录 `host_lock_held_at_kill` 并暂缓释放对象。
  - 全部宿主锁入口（`svc_lock`, `rpc_os_lock`, `s_bus_mtx`, `s_tx_mtx`）统一接入 `mdl_kernel_host_lock_enter/exit()`。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：真实多线程 OS 并发测试 [test_k5_6a_wq_concurrency.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_6a_wq_concurrency.c) **4/4 套件 ALL PASS**（队列销毁魔数哨兵防 UAF、双线程阻塞发送遭并发卸载及时中止、双线程持锁等待与卡锁拒杀、4 线程 60 轮热替换/卸载/重建交错并发压测：`rpc_ok=92`, `rpc_gone=57`, `timeout_or_busy=34`, `pool_in_use=0`）。
  - **实际固件编译（`BUILD_PASS`）**：`esp32s31_kernel.bin` `281,680 B (275.08 KiB <= 350 KiB)`。
  - **真机验证（`BLOCKED`）**：未刷写 `COM7`。

---

## 17. K5.6-B 硬件资源事务回滚（PREPARE / COMMIT / ROLLBACK）（2026-12-18）

- **缺陷定位**：原 `mdl_bus_esp.c:get_or_create_chan()` 允许同槽新实例在 `COMMIT` 之前直接 `release_chan()` 释放旧实例 V1 的 RMT 通道并改写归属权，若 V2 随后初始化失败回滚，将破坏 V1 正在使用的通道或遗留错误的硬件配置。
- **修复实现**：
  - 新增便携硬件总线事务管理器 [mdl_bus_tx.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_tx.h) / [mdl_bus_tx.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_tx.c)，接入 [mdl_bus_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_esp.c) 与 `mdl_kernel_rt.c` 的 `COMMIT`/`ROLLBACK` 钩子。
  - **严格 PREPARE / COMMIT / ROLLBACK 边界**：
    - `is_staging == true`（`PREPARE/INITIALIZE` 期间）：保留旧实例 `owner_inst` 不变，仅登记 `staging_inst` 与 `staging_resolution_hz`；若与旧实例同频则零关闭无损复用；若改频则标记 `needs_restore_on_rollback`。
    - `ROLLBACK`：自动执行 `hw_close + hw_open(committed_resolution_hz)` 恢复旧实例 V1 的硬件配置，绝不释放 V1 所有权；若是全新槽位失败则直接关闭并归零。
    - `COMMIT`：原子将通道所有权从 `old_inst` 过户至 `new_inst`，随后 `RETIRE_OLD(old_inst)` 绝不关闭已过户给 `new_inst` 的硬件通道。
  - **不可逆物理硬件操作约束（明确标注）**：宿主事务回滚仅恢复 SoC 侧外设通道归属、回调绑定与控制器配置（如 RMT `resolution_hz`、GPIO 归属）；**已经发往物理总线的电脉冲或写入外部从芯片的寄存器状态（如 WS2812 锁存像素、外部传感器/EEPROM 写操作）属于物理世界不可逆副作用**，动态驱动应在 `module_init()` 避免破坏性外部写操作或确保服务调用具备幂等重刷能力。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：有状态 HAL 集成测试 [test_k5_6b_bus_tx_rollback.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_6b_bus_tx_rollback.c) **ALL PASS**（V1 在 `10 MHz` 正常输出 → V2 staging 改 `20 MHz` 后初始化失败 → 回滚自动恢复 `10 MHz`（`config_restores=1`）→ V1 服务与硬件调用继续成功 → V2 成功 COMMIT 后旧实例回收零关闭新通道 → 跨槽抢占被拒 → 全部卸载 `opens=4 == closes=4` 零泄漏）。
  - **实际固件编译（`BUILD_PASS`）**：`esp32s31_kernel.bin` `283,040 B (276.41 KiB <= 350 KiB)`。
  - **真机验证（`BLOCKED`）**：未刷写 `COM7`。

---

## 18. K5.6-C 中断类型分离与 RMT 总线可靠性修复（2026-12-18）

- **源码审查与修复**：
  1. **RMT TX-Done 与 GDMA 严格分开定义和统计**：
     - 在 [mdl_irq_api.h](../mdl/host/mdl_irq_api.h) 中明确区分 `MDL_IRQ_SRC_RMT_TX_DONE` (`MDL_EVT_SRC_RMT_TX_DONE=6`) 与 `MDL_IRQ_SRC_GDMA` (`MDL_EVT_SRC_GDMA_DONE=5`)，新增 `attach_rmt_tx_done()` 与 `mdl_irq_esp_notify_rmt_tx_done_isr()`；[mdl_bus_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_bus_esp.c) 显式配置 `.flags.with_dma = 0`，其 `rmt_hw_tx_done_isr()` **仅投递至 `MDL_IRQ_SRC_RMT_TX_DONE`**，永不触发或计入 GDMA；`irqs` 控制台明确分开打印 `RMT_TX` 与 `GDMA`（当前 GDMA 保持 `UNVERIFIED`）。
  2. **修正 `rmt_tx_wait_all_done()` 超时单位**：
     - ESP-IDF v6.1 `rmt_tx.h:124` 声明参数为 `int timeout_ms`（毫秒），修正旧代码误用 `pdMS_TO_TICKS(50)` 的隐患，改为显式毫秒常量 `MDL_RMT_TX_TIMEOUT_MS = 50`。
  3. **消除超时后栈上缓冲 UAF**：
     - 删除 `esp_hal_transmit()` 栈上的 `rmt_symbol_word_t syms[MDL_PULSE_MAX_ITEMS]`，移至通道静态持久 DRAM 缓冲 `esp_rmt_hw_slot_t.tx_syms[]`，杜绝超时退出后外设异步访问已销毁栈帧。
  4. **超时硬中止与强杀锁/通道回收保证**：
     - `rmt_tx_wait_all_done()` 超时返回 `MDL_BUS_ERR_TX_TIMEOUT` 时，`mdl_bus_tx.c` 立刻调用 `esp_hal_abort()`（在仍持有 `s_bus_mtx` 保护下清除 `pending_rmt_irq_ch` 并执行 `rmt_disable()` + `rmt_enable()` 强行静止硬件）。
     - 结合 K5.6-A `host_lock_depth` 守卫（等待上限 `250 ms` > 单次 RMT 最大阻塞 `50 ms`），模块强杀绝不会遗留锁死的 `s_bus_mtx` 或未完成的硬件发射，随后的 `on_inst_reclaim_bus` 完整关闭并删除通道。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：[test_k5_6c_irq_bus_reliability.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_6c_irq_bus_reliability.c) **ALL PASS**（验证非 DMA RMT 完成仅计入 `RMT_TX_DONE` 而不触发 `GDMA`、超时立即触发 `hw_abort` 静止硬件且后续发射恢复正常、卸载回收 `opens == closes` 且路由归 0）。
  - **实际固件编译（`BUILD_PASS`）**：标准版 `283,664 B (277.02 KiB)`、安全启动版 `280,016 B (273.45 KiB)` 双配置编译通过。
  - **真机验证（`BLOCKED`）**：未刷写 `COM7`。

---

## 19. K5.6-D 刷写前安全检查与 MDB1 双 Bank 校验强化（2026-12-18）

- **交付物与安全门控**：
  1. **MDB1 双 Bank 解析校验器** [mdb1_verify.py](safe_boot/mdb1_verify.py)：按 `mdl_format.h` 精确 96 字节 `mdl_header_t` 布局解析 `mdl_store` 256 KiB 双 Bank（`0x00000` / `0x20000`），校验 `MDB1` 魔数、有效长度、Bank CRC32、`seq` 选优、逐条 `MDL0` 魔数与载荷 CRC32，并强制确认 `app_handwrite` / `app_rgb_lab` / `smart_pad` 三个持久化应用齐全；任一失败返回非零退出码。
  2. **强化只读备份脚本** [backup_flash.ps1](safe_boot/backup_flash.ps1)：先执行 `esptool read-mac` 核对芯片确为 `ESP32-S31` 并采集 MAC 写入 manifest；备份 5 分区后逐份核对字节数、SHA256 与分区表逐字节一致性；调用 `mdb1_verify.py` 校验 3 个持久化应用；显式告知 ROM 下载复位与业务中断影响。
  3. **强化 `factory` 刷写脚本** [flash_kernel_factory.ps1](safe_boot/flash_kernel_factory.ps1)：默认 Dry-Run；实刷强制同时要求 `-ConfirmFlash` 与有效 `-BackupManifestPath`，核对全部 5 份备份文件 SHA256、`mdb1_verified=true`、目标设备 MAC 与备份 MAC 一致、安全启动版 `sdkconfig` 三标志（`SAFE_BOOT=y`, `AUTO_RESTORE=n`, `PERSIST_WRITE=n`）与最新安全启动固件 SHA256（`79f54f6cf4e0e06eba310393d90165d1af09cdc7890dff648e5262f756cc4d19`），限制仅写 `0x10000`（69 扇区 `0x00010000..0x00055000`，距 `mdl_store` 留 `1,290,240 B` 隔离带），刷后强制 `verify-flash`。
  4. **强化恢复脚本** [restore_reference_factory.ps1](safe_boot/restore_reference_factory.ps1)：同时支持直接用备份 manifest 中的实机 `factory_0x10000.bin` 或本地参考 `esp32s31_mdl.bin` 恢复，并支持 `-VerifyPostRestore` 在恢复后只读校验 `firmware identity` 与 3 个持久化用户应用状态。
  5. **最新双固件二进制核查证据**：[k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)（分区表 3 份逐字节一致 `55aa485f09df...`，安全启动版 `mdl_persist_esp.c.obj` 0 处 Flash 写/擦引用，ELF 14 项禁止模式 0 命中，`com7_flashed=false`）。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：离线单元测试 [test_k5_6_safe_boot_tools.py](../mdl/tools/harness/test_k5_6_safe_boot_tools.py) **5/5 PASS**（双 Bank 选优、坏 Bank 自动回退、缺应用非零退出、内部 MDL CRC 篡改拒绝、以及 PowerShell 全部 fail-closed 拦截，全程零触碰 `COM7`）。
  - **真机验证（`BLOCKED`）**：未执行任何 `COM7` 复位或刷写。

---

## 20. K5.6-E 独立分阶段 HIL 验收脚本与 L0 上板准入评估（2026-12-18）

- **交付物（全部位于 `mdl/tests/hil/esp32s31_kernel/hil_verify/`）**：
  - 共享传输、前置门控与原始证据记录：[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)（强门控 `require_prior_stage`，缺失或前一级失败立即中止；每阶段自动校验 `mdl_store` 3 个持久化应用零变化并落盘完整原始 JSON 证据）。
  - **L0 只读安全启动验收**：[run_hil_l0.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l0.py)（内核标识、`safe_boot/auto_restore/persist_write` 三标志、UART 控制台、3 个持久化应用可读未执行、空槽、1 kHz 心跳、内存基线、拒绝持久化写入）。
  - **L1 RAM-only 原生模块与动态驱动热替换验收**：[run_hil_l1.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l1.py)（前置 `L0=PASS`；`k01_bench` → `ws2812_drv` V1 + `gt1151_touch` + `app_touch_led` → V2 热替换与句柄刷新 → V3 初始化失败回滚 → 全部卸载归零与 `mdl_store` 零变化）。
  - **L2 硬件中断、RPC 压力与看门狗验收**：[run_hil_l2.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2.py)（前置 `L1=PASS`；GPTimer / RMT TX-Done `hw_isr > 0` 且 GDMA 严格独立不串账、连续 RPC 压力与 `rpc_pool.in_use == 0`、`k1_hang_init` / `k1_hang_cmd` 看门狗强杀与全资源回收）。
  - **L3 同步异常恢复验收**：[run_hil_l3.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l3.py)（双门控：前置 `L2=PASS` **且**显式 `--authorize-l3-fault-injection`；`k1_fault_null` (`k1_null`) 与 `k1_fault_illegal` (`k1_ill`) 记录 `uptime_ms` 复位检测、`mcause`/`mepc`/`mtval`/`text_offset`/模块身份与免复位恢复结果）。
  - **分阶段总编排器**：[run_hil_suite.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_suite.py)（默认 `--max-stage L0`，前一级失败立即停机，绝不自动推进）。
- **验证分级（严格区分）**：
  - **主机模拟（`MOCK_PASS`）**：
    - 全量 **11 套 C 主机测试套件**（K1, K2, K3, K4, K5.1, K5.2, K5.3, K5.4, K5.6-A 真实 4 线程并发, K5.6-B 有状态 HAL 事务回滚, K5.6-C RMT/GDMA 分离与超时硬中止）`-std=c11 -Wall -Wextra -Werror` **11/11 ALL PASS**。
    - 全量 **47/47 项 Python 单元测试**（Harness 18 + P0 可靠性 20 + K5.6-D 安全门控 5 + [test_k5_6e_hil_scripts.py](../mdl/tools/harness/test_k5_6e_hil_scripts.py) 4）**ALL PASS**。
  - **实际固件编译（`BUILD_PASS`）**：
    - 标准版 `esp32s31_kernel.bin`：`283,664 B (277.02 KiB <= 350 KiB)`，SHA256 `3ca4e89dacffce7aea417259270f737bfb01d6c8b4269a1d913add4047a7e0af`。
    - 安全启动版 `build_safe_boot/esp32s31_kernel.bin`：`280,016 B (273.45 KiB <= 350 KiB)`，SHA256 `79f54f6cf4e0e06eba310393d90165d1af09cdc7890dff648e5262f756cc4d19`（`mdl_persist_esp.c.obj` 编译期 0 处 Flash 写/擦引用，ELF 14 项禁止模式 0 命中，分区表 3 份逐字节一致）。
  - **真机验证（`BLOCKED`）**：尚未执行任何 `COM7` 备份、复位或刷写。
- **准入结论**：**已具备“仅执行全分区只读备份 + 刷写安全启动版 `factory` + 执行 L0 只读验收（随后按需恢复原固件）”的全部前置条件**；L1 / L2 / L3 将严格等待 L0 真机证据落盘及用户逐级放行后再执行。

---

## 21. K5.7-A MDLC 协议统一复用与真实字节流帧测试（2026-12-18）

- **缺陷根因**：`hil_common.py` 原先重复手写了 `MDL_RESP_OK=0x80 / ERROR=0x81 / STATUS=0x82`，与固件 [protocol.h](../mdl/transport/protocol.h) 及 [mdl_proto.py](../mdl/tools/mdl_proto.py) 定义（`RESP_OK=0x81 / RESP_ERROR=0x82 / RESP_STATUS=0x83`）错位 1，导致真机返回 `0x81` 时 `mdlc_load()` 误判失败。
- **修复实现**：
  - 彻底删除 `hil_common.py` 中所有重复协议常量与手写帧编解码，统一导入 `mdl/tools/mdl_proto.py`（`build_frame`, `parse_frame`, `FrameCrcError`, `decode_status`, `CMD_*`, `RESP_*`）。
  - 抽象 `ByteStreamKernelSession`，持久缓冲 `_rx_buf` 正确处理粘包、分包、文本日志与二进制帧混合、CRC 校验失败与未知响应码拒收；`SerialKernelSession` 在 `open()` 前显式置 `dtr=False, rts=False` 防止打开串口触发板级复位。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：[test_k5_7a_mdlc_wire.py](../mdl/tools/harness/test_k5_7a_mdlc_wire.py) **9/9 PASS**（直接比对 `protocol.h` 常量、正常 LOAD/UNLOAD `0x81`、ERROR `0x82`、STATUS `0x83`、CRC 错抛 `FrameCrcError`、2B 分包、连续粘包、日志混二进制帧、未知响应码 `0x80/0x99/0x00` 抛 `ProtocolError`）。
  - **真机验证**：`HIL_NOT_RUN`（本阶段禁止触碰 `COM7`）。

---

## 22. K5.7-B 消除 HIL 假成功与严格证据链验证（2026-12-18）

- **已关闭的 4 项假成功漏洞**：
  1. `validate_console_command_output()` 为 `mem`/`slots`/`services`/`irqs`/`hb` 建立具体语义正则与错误关键字拦截（`unknown command`、`not supported`、`error:`、空响应、缺 `>` 截断响应全部判 FAIL）；
  2. `validate_kernel_json_schema()` 强制校验全部关键 JSON 字段存在与精确类型，绝不使用空默认值代替缺失的 `slots` / `app_elf_sha256` / `services` / `persisted_modules`；
  3. L0 强制比对实际 `app_elf_sha256` 与授权构建身份、对照备份 manifest 核对 `persisted_modules`（名称/CRC32/数量）与 `persist_bank`（`active_bank`/`seq`/`count`），并移除持久化写拒绝测试（迁至 L1），使 L0 成为 100% 纯查询；
  4. `require_prior_stage()` 强制校验 7 维证据链（`mode`、`stage`、`passed`、`checks`、`run_id`、`device_mac`、`firmware.app_elf_sha256`），**严拒 `MOCK` 报告混入 `HIL` 执行链**，并保留 L3 独立显式授权机制。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：[test_k5_7b_hil_anti_false_pass.py](../mdl/tools/harness/test_k5_7b_hil_anti_false_pass.py) **6/6 PASS** + [test_k5_6e_hil_scripts.py](../mdl/tools/harness/test_k5_6e_hil_scripts.py) **4/4 PASS**。
  - **真机验证**：`HIL_NOT_RUN`（禁止触碰 `COM7`）。

---

## 23. K5.7-C 统一延迟资源回收 `DEFERRED_RECLAIM`（2026-12-18）

- **P0 内存安全缺陷根因**：此前 [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c) 中 7 处调用点在 `stop_worker_task()` 返回 `false`（worker 仍持有宿主锁或工作队列在途发送者未排空）时，仍无条件调用 `reclaim_slot_resources()` 释放 `exec_block`、`allocs[]` 等活跃资源，造成存活任务代码/堆 UAF。
- **修复实现**：
  - 新增宿主托管延迟回收管理器 [mdl_reclaim_mgr.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.h) / [mdl_reclaim_mgr.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.c)，实现 `MDL_RECLAIM_DONE_NOW` / `MDL_RECLAIM_DEFERRED_PENDING` / `MDL_RECLAIM_TABLE_FULL` 状态机与 Supervisor 周期重试 `mdl_reclaim_supervisor_tick()`。
  - 统一改造 `mdl_kernel_rt.c` 全部 7 处运行期回收路径（watchdog 强杀、fault 回收、`init_fail` 回滚、`persist_fail` 回滚、热替换 `RETIRE_OLD`、全量卸载、具名卸载）全部经由 `retire_slot_unified()`：
    - `stop_worker_task()` 返回 `false` 时保留 trap 绑定、`exec_block`、`allocs[]`、栈、`work_q`、`done_sem` 与活跃 RPC，绝不提前释放；
    - `mdl_kernel_unload()` 遇到任何延迟回收实例时**严禁提前报成功**，写入明确诊断并返回 `false`；
    - Supervisor 每个 tick 调用 `mdl_reclaim_supervisor_tick()`，待锁释放且在途发送者排空后一次性安全销毁队列、回收资源并释放槽位对象；
    - `json` 与 `slots` 命令显式暴露 `deferred_reclaim` 统计与挂起项，表满时递增 `overflows` 绝不静默遗忘。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：[test_k5_7c_deferred_reclaim.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_7c_deferred_reclaim.c)（`-std=c11 -Wall -Wextra -Werror`，真实多线程）**4/4 PASS**（覆盖宿主锁持有 >250ms 7 步真实调用序、Watchdog→热替换 `free_obj` 所有权升级、在途发送者未排空延迟、诊断快照与表满可见性，最终内存基线 100% 归零）。
  - **实际固件编译（`BUILD_PASS`）**：标准版 `esp32s31_kernel.bin`（`285,696 B / 279.00 KiB <= 350 KiB`）与 SAFE_BOOT 版 `build_safe_boot/esp32s31_kernel.bin`（`282,000 B / 275.39 KiB <= 350 KiB`）均在 ESP-IDF v6.1 下 0 错误通过。
  - **真机验证**：`HIL_NOT_RUN`（禁止触碰 `COM7`）。

---

## 24. K5.7-D 刷写保护强化与跨环境测试（2026-12-18）

- **已关闭的门控漏洞**：
  1. **强制期望哈希 (`ERR_MISSING_EXPECTED_SHA256`)**：[flash_kernel_factory.ps1](safe_boot/flash_kernel_factory.ps1)（安全启动刷写）与 [restore_reference_factory.ps1](safe_boot/restore_reference_factory.ps1)（传统/恢复刷写）在 `-ExpectedSha256` 缺失且无法从审计报告或备份 manifest 读取有效 64 位 SHA256 时，一律 fail-closed 拒绝刷写；
  2. **强制可信参考分区表 (`ERR_MISSING_REF_PART_TABLE`)**：[backup_flash.ps1](safe_boot/backup_flash.ps1) 缺失可信参考 `partition-table.bin` 时拒绝通过 Dry-Run 或生成 verified manifest，并在成功校验后写入 `partition_table_verified=true`；
  3. **固定授权布局逐项对照 (`ERR_BACKUP_LAYOUT_MISMATCH`)**：`flash_kernel_factory.ps1` 与 `restore_reference_factory.ps1` 严格对照 5 分区名称、偏移、长度、结束地址与纯 .NET SHA256（`bootloader 0x2000/0x6000`、`partition_table 0x8000/0x1000`、`nvs 0x9000/0x6000`、`factory 0x10000/0x180000`、`mdl_store 0x190000/0x40000`）；
  4. **稳定错误码（免折行抖动）**：3 个脚本统一使用 `[Console]::Error.WriteLine("ERR_CODE=<CODE> | <detail>")`，彻底消除 `Write-Error` 80 列折行导致的测试断言脆弱性；
  5. **纯 .NET SHA256（零 `Get-FileHash` 模块依赖）**：全部移除 `Get-FileHash`，改用 `[System.Security.Cryptography.SHA256]::Create()`，经实测即使在 `PSModulePath=""` 的最小默认 Windows 环境下也稳定通过；
  6. **全脚本默认只读 Dry-Run + 串口 `DTR=False/RTS=False`**：`backup_flash.ps1` 改为默认 Dry-Run（实机需 `-ConfirmBackup`），3 个脚本无参均零设备写入/复位；`SerialKernelSession` 与 `restore_reference_factory.ps1` 后置探测均在 `open()` 之前显式设置 `dtr=False, rts=False`。
- **验证分级**：
  - **主机模拟（`MOCK_PASS`）**：[test_k5_6_safe_boot_tools.py](../mdl/tools/harness/test_k5_6_safe_boot_tools.py) **5/5 PASS** + [test_k5_7d_flash_guards.py](../mdl/tools/harness/test_k5_7d_flash_guards.py) **7/7 PASS**（含空 `PSModulePath` 与 mock `serial.Serial` `DTR/RTS` 顺序断言）。
  - **真机验证**：`HIL_NOT_RUN`（禁止触碰 `COM7`）。

---

## 25. K5.7-E 首次真机上板前最终全量验收与统一预检报告（2026-12-18）

- **统一预检证据文件**：[docs/evidence/preflight_report.json](evidence/preflight_report.json)（同步更新 [docs/evidence/k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)）。
- **两项独立就绪门控状态**：
  - `READY_FOR_BACKUP`: **`true`**（全量模拟、双模式固件编译、3 份分区表一致性、纯 .NET SHA256 与 3 份脚本无参 Dry-Run 全部通过，且无任何未关闭阻断项）。
  - `READY_FOR_FLASH`: **`false`**（预检产物已全部就绪，但严格受“须先在用户授权下执行 COM7 实机只读备份生成 `backup_sha256_manifest.json`，再另行获得刷写授权”两项实机前提约束）。
- **严格分层验证结论**：
  - **`MOCK_PASS`（主机模拟 & 协议帧测试）**：
    - 全量 **12/12 组 C 主机测试**（`-std=c11 -Wall -Wextra -Werror`）：K1、K2、K3、K4、K5.1、K5.2、K5.3、K5.4、K5.6-A、K5.6-B、K5.6-C、K5.7-C **ALL PASS**。
    - 全量 **70/70 项 Python 单元测试**：`test_harness` (18) + `test_p0_reliability` (20) + `test_k5_6_safe_boot_tools` (5) + `test_k5_6e_hil_scripts` (4) + `test_k5_7a_mdlc_wire` (9) + `test_k5_7b_hil_anti_false_pass` (6) + `test_k5_7d_flash_guards` (7) + [test_k5_7e_hil_bytestream_sim.py](../mdl/tools/harness/test_k5_7e_hil_bytestream_sim.py) (1，真实 `ByteStreamKernelSession` 19B 分片+混合异步日志+`mdl_proto` 二进制帧跑通 L0→L1→L2→L3) **ALL PASS**。
    - 全部 3 份 PowerShell 脚本无参 Dry-Run（`backup_flash.ps1`、`flash_kernel_factory.ps1`、`restore_reference_factory.ps1`）`exit_code=0`、`[DRY-RUN PASS]`。
  - **`BUILD_PASS`（ESP-IDF v6.1 双模式干净构建，嵌入版本 `bf24693`）**：
    - 标准版 `esp32s31_kernel.bin`：`285,696 B`（`279.00 KiB <= 350 KiB`），BIN SHA256 `deb94bc4ca399cc563471c47ff3520372fba319cd1d0c8ea09dad09c1ccc758b`，ELF prefix16 `41d9443d58e8b37a`，14 项禁止静态模式 0 命中。
    - SAFE_BOOT 版 `build_safe_boot/esp32s31_kernel.bin`：`282,000 B`（`275.39 KiB <= 350 KiB`），BIN SHA256 `b093f4080402e326dbf17c5f652c22ee2175f107d74eef62600d44fd66006540`，ELF prefix16 `6475da8f71134fd4`，`mdl_persist_esp.c.obj` 编译期 0 处 Flash 写/擦符号引用，14 项禁止静态模式 0 命中。
    - 原参考固件 `esp32s31_mdl.bin`：`814,848 B`（`795.75 KiB`），BIN SHA256 `8debf0d157749ea41df1b95325cf750e6f00c5d106cdee924c49b97e0b74ad92`，ELF prefix16 `fd12acd7f3c1e5d4`。
    - 3 份分区表二进制（`reference` / `kernel_normal` / `kernel_safe_boot`）逐字节一致，SHA256 均为 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`。
  - **`HIL_NOT_RUN`（真机状态）**：未执行任何 `COM7` 串口打开、备份、复位、刷写或故障注入操作，板上原应用与 `mdl_store` 100% 保持未触碰。

---

## 26. K5.8-A 延迟回收表满所有权与卸载状态修复（2026-12-18）

- **前轮复核阻断项闭环（仅处理 `d6f10507b70145deac33c06d29b98dee` REVIEW 第 1 项；第 2 项留待后续单独阶段）**：
  1. **延迟回收表预留票据与唯一所有权保障**（[mdl_reclaim_mgr.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.h) / [mdl_reclaim_mgr.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.c)）：
     - 引入 `mdl_reclaim_reserve()` / `mdl_reclaim_cancel_reserve()` / `mdl_reclaim_retire_with_ticket()` 原子预留机制（`RESERVED` 表项受保护，绝不被无预留调用抢占）；
     - 新增生产级槽位所有权协调器 `mdl_reclaim_detach_and_retire_slot()`、`mdl_reclaim_unload_named()`、`mdl_reclaim_unload_all()` 与 `mdl_reclaim_supervisor_retry_in_slot()`，固化以下不变量：
       - **不可逆切换前拒绝**：`mdl_kernel_load_image()` 在分配可执行内存与创建 worker 之前必须成功预留 1 张票据，表满时直接拒绝加载/热替换，旧实例 100% 保持运行且不触碰 Flash/bus/service；
       - **持票退场零丢指针**：`init_fail`、`persist_fail` 与热替换 `COMMIT + RETIRE_OLD` 均使用同一张已预留票据调用 `retire_slot_with_ticket()`（并在 `rt_unlock()` 后重校验 `cur_backup`），数学保证退场只产生 `DONE_NOW` 或 `DEFERRED_PENDING`，不会在脱离槽表后遇到 `TABLE_FULL`；
       - **表满卸载在位保留与监督重试**：具名卸载与全卸载先检查是否已在表（若是则零新槽升级 `free_obj=true`）或预留票据；若表满则**严禁先脱离 `s_slots[]`**，仅关闭 `wq_gate` 并尝试即时停止——无锁模块仍可安全 `DONE_NOW` 释放，持锁模块则保留在 `s_slots[i]` 并置 `retire_pending=true`，由 Supervisor 每 tick 先回收 `DEFERRED_RECLAIM` 再调用 `mdl_reclaim_supervisor_retry_in_slot()` 持续重试直至资源恰好释放一次；
       - **消除 `TABLE_FULL` 误报排队**：`mdl_kernel_rt.c` 在 `init_fail`、`persist_fail`、`RETIRE_OLD`、Watchdog、Fault 与具名卸载全部严格区分 `DONE_NOW` / `DEFERRED_PENDING` / `TABLE_FULL`；
       - **消除 pending 时二次全卸载误报成功**：`mdl_reclaim_unload_all()` 仅在全局 `total_pending == 0` 且所有 `s_slots[]` 清空（`total_retained == 0`）时才返回 `true`；具名卸载针对已脱离但仍在延迟表中的模块返回 `MDL_UNLOAD_ALREADY_DEFERRED`；[app_main.c](../mdl/tests/hil/esp32s31_kernel/main/app_main.c) 中 `unload <name> --forget` 仅在 RAM 报 `no loaded module` 时允许 Flash forget 覆盖为成功，且修复重叠 `snprintf` 截断问题。
     - `json` 与 `slots` 诊断增量暴露 `retire_pending`、`cap`、`reserved`、`in_slot_retiring`。
- **验证分级与缺口**：
  - **主机模拟（`MOCK_PASS`）**：
    - 新增低容量 PC 集成测试 [test_k5_8a_reclaim_ownership.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_8a_reclaim_ownership.c)（`-std=c11 -Wall -Wextra -Werror`，覆盖 10 项真实调用方决策与多线程监督重试，逐转换断言唯一所有者与精确单次回收/释放），在 `-DMDL_DEFERRED_RECLAIM_CAP=2`（**10/10 PASS**）与 `-DMDL_DEFERRED_RECLAIM_CAP=1`（**10/10 PASS**）下均 100% 通过；
    - 全量 **14/14 组 C 主机测试**（含原 12 组 + K5.8-A `CAP=2` / `CAP=1`）**ALL PASS**；
    - 全量 **70/70 项 Python 单元测试**（8 套件）**ALL PASS**。
  - **主机桩头编译检查（`STUB_COMPILE_PASS`）**：基于仓库内既有 `build/config/sdkconfig.h`（标准）与 `build_safe_boot/config/sdkconfig.h`（SAFE_BOOT）配合临时桩头，使用 `gcc -std=c11 -Wall -Wextra -Werror -c` 编译 `mdl_reclaim_mgr.c`、`mdl_kernel_rt.c`、`app_main.c`（**6/6 OK**）。
  - **实际固件编译（`BUILD_PASS`，ESP-IDF v6.1 离线双模式构建）**：
    - 标准版 `build/esp32s31_kernel.bin`：`288,224 B`（`281.47 KiB <= 350 KiB`，82% 分区空闲），BIN SHA256 `b46ecec3fa3728a7f6bee00145e7b0bc2677464da9bffebd116054bc1dfafbaa`，ELF prefix16 `3e10e5a921b5738e`；
    - SAFE_BOOT 版 `build_safe_boot/esp32s31_kernel.bin`：`284,448 B`（`277.78 KiB <= 350 KiB`，82% 分区空闲），BIN SHA256 `c92733f62471554a27c99d677beb6e055acb22807474e54405bf82bb8e720491`，ELF prefix16 `5a22e78baea18f7e`；`riscv32-esp-elf-nm -u mdl_persist_esp.c.obj` 过滤 `write|erase` 0 命中；
    - 3 份分区表（`reference` / `kernel_normal` / `kernel_safe_boot`）逐字节一致，SHA256 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`；
    - **缺口说明**：本次双模式构建于提交前完成（嵌入版本号为 `1c6938d-dirty`），且 `docs/evidence/preflight_report.json` 与 `docs/evidence/k5_6_safe_boot_audit.json` 仍保留前轮 `bf24693` 记录，待后续完成 REVIEW 第 2 项并统一进入最终预检时再执行干净重建与哈希刷新。
  - **真机验证**：`HIL_NOT_RUN`（禁止触碰串口/板卡，不得据此上板）。

---

## 27. K5.8-B Windows 备份清单与 HIL L0 证据链修复（2026-12-18）

- **前轮复核阻断项闭环（`d6f10507b70145deac33c06d29b98dee` REVIEW 第 2 项）**：
  1. **UTF-8 BOM 与无 BOM 兼容**（[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)）：
     - 新增 `load_json_file()`（统一 `encoding="utf-8-sig"`），兼容 Windows `powershell.exe Set-Content -Encoding UTF8` 写出的 `EF BB BF` UTF-8 BOM 与无 BOM UTF-8，覆盖 `backup_sha256_manifest.json`、`mdb1_verification.json` 以及 `require_prior_stage()` 读取的阶段报告。
  2. **按真实生产格式强制校验完整备份证据链**（`validate_and_load_backup_evidence()` / [run_hil_l0.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l0.py)）：
     - 校验 `device_identity`（`chip == "ESP32-S31"`、合法 6 字节 MAC、非空 `port` 及与显式 `--device-mac` 一致）；
     - 校验 `partition_table_verified == true`、`ref_partition_table_sha256`（64-hex）以及 5 个固定授权分区（`bootloader`、`partition_table`、`nvs`、`factory`、`mdl_store`）无缺失、无重复、无越权，逐项校验 `offset`/`size`/`end`、磁盘文件存在、字节长度与 SHA256；
     - 强制要求同目录 `mdb1_verification.json` 存在且 `ok == true`、`errors == []`、`size_bytes == 262144`、`file` 与 `mdl_store` 分区匹配，彻底关闭缺校验文件时 `module_crcs == {}` 跳过循环校验的漏洞；
     - 三方交叉核对 `backup_sha256_manifest.json`、`mdb1_verification.json`（含 `banks[]`）与磁盘 256 KiB `mdl_store` 二进制的 `active_bank` / `active_seq` / `active_count`、每个模块名称与 `crc32`；
     - 在 `run_l0()` 设备回读阶段对 `persisted_modules` 执行查重、必需应用检查以及与备份证据的双向全量名称/CRC32/`stored_bytes` 与 `persist_bank`（`active_bank`/`seq`/`count`）逐项核对；
     - 保留 `MOCK` 独立模式（`mode="MOCK"` 允许 `backup_manifest=None`，但 `MOCK` 报告在 `HIL` 证据链中仍被严格拒收）。
  3. **禁止在缺证据时开串口**：
     - [run_hil_l0.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l0.py)、[run_hil_suite.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_suite.py)、[run_hil_l1.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l1.py)、[run_hil_l2.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2.py)、[run_hil_l3.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l3.py) 的 CLI `main()` 全部改为在实例化 `SerialKernelSession` **之前**完成离线前置证据校验（`validate_l0_preconditions` / `require_prior_stage` / L3 授权检查）；失败即写失败报告并退出码 1，绝不打开 `COM7`。
- **验证分级与未验证项**：
  - **主机模拟与离线回归（`MOCK_PASS`）**：
    - 新增 [test_k5_8b_backup_evidence_chain.py](../mdl/tools/harness/test_k5_8b_backup_evidence_chain.py)（**6/6 PASS**），直接调用 Windows `powershell.exe Set-Content -Encoding UTF8`（断言文件前缀 `EF BB BF`）与 `docs/safe_boot/mdb1_verify.py` 构造真实生产格式夹具及无 BOM 夹具，覆盖正例、MOCK 独立模式、30+ 项缺失/重复/不一致/篡改反例，以及 5 个 CLI 入口缺证据时 `SerialKernelSession` 调用次数严格为 0；
    - 升级 [test_k5_6e_hil_scripts.py](../mdl/tools/harness/test_k5_6e_hil_scripts.py) 测试夹具为完整 5 分区 + 真实 MDB1 生产格式；
    - 全量 **76/76 项 Python 离线回归测试**（9 套件）**ALL PASS**。
  - **未验证项**：
    - `HIL_NOT_RUN`：未实连 `COM7`、未执行真机只读备份、未刷写、未在真机执行 L0–L3；
    - 本轮仅修改离线 Python 验证工具、测试与文档，未触碰固件 C 代码，故未重新执行 ESP-IDF 固件构建与 C 主机测试；`docs/evidence/preflight_report.json` 与 `docs/evidence/k5_6_safe_boot_audit.json` 仍保留 `1c6938d` 时的固件哈希记录，待统一最终预检阶段再做干净重建与刷新。

---

## 28. K5.8-B1 分区表参考哈希三方绑定修复（2026-12-18）

- **前轮复核阻断项闭环（`44535caa1c3e4949b84e3600330d0cec` REVIEW 反例）**：
  - 根因：[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py) 此前仅校验 `manifest.ref_partition_table_sha256` 为 64 位 hex，未绑定外部可信 3072B 参考分区表与备份 4096B 分区表的前 3072B；[flash_kernel_factory.ps1](safe_boot/flash_kernel_factory.ps1) 与 [restore_reference_factory.ps1](safe_boot/restore_reference_factory.ps1) 亦存在同样缺口。
- **修复实现**：
  1. **HIL 离线门控三方绑定**（[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)、[run_hil_l0.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l0.py)、[run_hil_suite.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_suite.py)）：
     - 引入独立外部可信源 `DEFAULT_REF_PART_TABLE`（`mdl/tests/hil/esp32s31_mdl/build/partition_table/partition-table.bin`）及可选 CLI 参数 `--ref-partition-table`，**绝不允许待验 manifest 自选信任源**；
     - 开串口前在 `validate_and_load_backup_evidence()` 中强制核验三方一致：外部可信 3072B 参考二进制（缺失或长度 `!= 3072B` 即拒绝）↔ `manifest.ref_partition_table_sha256` ↔ 备份 4096B `partition_table_0x8000.bin[:3072]` 逐字节与 SHA256 一致，同时保留完整 4096B 分区全区域 SHA256 校验。
  2. **Flash / Restore 离线门控统一约束**（[flash_kernel_factory.ps1](safe_boot/flash_kernel_factory.ps1)、[restore_reference_factory.ps1](safe_boot/restore_reference_factory.ps1)）：
     - 新增 `-RefPartitionTablePath`（默认仓库固定参考路径），在校验 `-BackupManifestPath` 时执行相同三方绑定并保留 4096B 全区域 SHA256 校验；缺失、长度错误或任一方不匹配分别以稳定错误码 `ERR_MISSING_REF_PART_TABLE` / `ERR_INVALID_REF_PART_TABLE` / `ERR_PART_TABLE_REF_MISMATCH` / `ERR_BACKUP_SHA256_MISMATCH` 拒绝。
- **验证分级与未验证项**：
  - **主机离线回归（`MOCK_PASS`）**：
    - [test_k5_8b_backup_evidence_chain.py](../mdl/tools/harness/test_k5_8b_backup_evidence_chain.py)（**7/7 PASS**）：使用完全隔离临时夹具覆盖前轮 64 个 `0` 反例、篡改 `partition_table[:3072]` 并重算全区域/参考自报哈希及尝试注入自选信任源路径反例、仅篡改后 1024B 填充验证保留全区域哈希、缺参考/截断参考反例、正常 BOM 与无 BOM 夹具，以及 HIL（零开串口）+ `flash_kernel_factory.ps1` + `restore_reference_factory.ps1` 全部门控；
    - 全量 **77/77 项 Python 离线回归测试**（9 套件）**ALL PASS**。
  - **未验证项**：
    - `HIL_NOT_RUN`：未实连 `COM7`、未执行实机备份/刷写/恢复/L0–L3；
    - 未修改固件 C 代码，未重编 ESP-IDF 固件、未重跑 C 主机测试；`docs/evidence/preflight_report.json` 与 `docs/evidence/k5_6_safe_boot_audit.json` 保持既有快照待后续统一预检刷新。

---

## 29. K5.8-C 干净基线 `02b79cb` 首次上板前离线预检（2026-12-18）

- **执行边界**：保持全部产品实现不变，未触碰 `COM7`，仅在独立新目录执行从零干净构建、离线回归、Dry-Run 与静态核对，并刷新 [docs/evidence/preflight_report.json](evidence/preflight_report.json)（同步兼容 [docs/evidence/k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)）。
- **独立新目录干净构建（`BUILD_PASS`，ESP-IDF v6.1，嵌入干净版本 `02b79cb`）**：
  - **标准版**（独立新目录 `scratch/k58c_build_normal`）：`288,224 B`（`281.47 KiB <= 350 KiB`，82% 分区空闲），BIN SHA256 `78b1bc89bf26f329af62351c26aa381e2a3023c1837c500578d3201cf59df203`，ELF prefix16 `fa72673f3cb05f9a`，14 项静态器件依赖 0 命中。
  - **SAFE_BOOT 版**（独立新目录 `Temp/k58c_sb`；避开 Windows 260 字符 `MAX_PATH`）：`284,448 B`（`277.78 KiB <= 350 KiB`，82% 分区空闲），BIN SHA256 `bb7c19710be187c916dac10ca8a8ddc27a3c78865432ea92fae42e4325c80796`，ELF prefix16 `a2cbdc80320e47ae`；`mdl_persist_esp.c.obj` 经 `riscv32-esp-elf-nm -u`（`WRITE_ERASE_HITS=0`）与 ELF32 符号表双重核验 0 处 Flash 写/擦符号引用，14 项静态器件依赖 0 命中。
  - **旧版参考固件**（`esp32s31_mdl.bin`，保持未触碰）：`814,848 B`（`795.75 KiB`），BIN SHA256 `8debf0d157749ea41df1b95325cf750e6f00c5d106cdee924c49b97e0b74ad92`，ELF prefix16 `fd12acd7f3c1e5d4`。
  - **分区表一致性**：旧版参考、独立新目录标准/SAFE_BOOT、默认目录标准/SAFE_BOOT 共 5 份 `partition-table.bin`（`3,072 B`）逐字节一致，SHA256 均为 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`。
- **离线回归与工具兼容核对（`MOCK_PASS`）**：
  - 全量 **14/14 组 C 主机测试**（`-std=c11 -Wall -Wextra -Werror`，含 K5.8-A `CAP=2`/`CAP=1`）**ALL PASS**；
  - 全量 **77/77 项 Python 离线回归测试**（9 套件）**ALL PASS**；
  - **本机 `esptool v5.4.0` 离线参数兼容**：`read-mac`、`read-flash`、`write-flash`、`verify-flash` CLI 参数全部离线解析通过，`ESP32S31ROM` 支持 `--no-stub` 下的 `READ_FLASH_SLOW` 与 `flash_md5sum`，`read_mac` 输出匹配正则 `MAC:\s*([0-9a-fA-F:]{17})`；运维注意：`ESP32S31StubLoader` 在 v5.4.0 无 `STUB_CODE`，`--no-stub` 按 64B 块读取 ~1.85 MiB 较慢，且 `read-flash` 未显式指定 `--flash-size`（依赖 ROM 自动探测）。
- **实测检出的 2 项上板前阻断（`READY_FOR_BACKUP=true`、`READY_FOR_FLASH=false`、`READY_FOR_L0_HIL=false`）**：
  1. **`BLOCKER_L0_SLOTS_REGEX_DRIFT`**：真实固件 [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c#L2380-L2382) `slots` 输出为 `0 active modules | deferred_reclaim=0/32 (in_slot_retiring=0) | Flash: ...`，被 [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py) `validate_console_command_output("slots")` 旧正则拒判（`json` 及 `mem`/`services`/`irqs`/`hb` 全部兼容），真机 L0 将在 `uart_cmd_slots_semantic_ok` 必败。
  2. **`BLOCKER_DEFAULT_BUILD_DIR_STALE`**：默认脚本引用的 `mdl/tests/hil/esp32s31_kernel/build_safe_boot/esp32s31_kernel.bin` 仍为前轮 `1c6938d-dirty` 构建（`c92733f6...`），无参 Dry-Run `flash_kernel_factory.ps1` 报 `exit 6 / ERR_CODE=ERR_FW_SHA256_MISMATCH`；显式指定独立新目录 `-FirmwarePath`/`-SdkconfigPath` 的 Dry-Run 及 `backup_flash.ps1`、`restore_reference_factory.ps1` 无参 Dry-Run 均 `exit 0 / [DRY-RUN PASS]`。
- **未验证项**：`HIL_NOT_RUN`（未实连 `COM7`、未执行真机备份/刷写/恢复/L0–L3）。

---

## 30. K5.8-D 关闭两项离线阻塞与默认目录干净重建预检（2026-12-18）

- **代码与测试独立提交（`767688b`，关闭 `BLOCKER_L0_SLOTS_REGEX_DRIFT`）**：
  - [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)：按真实固件 [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c#L2358-L2382) 输出精确更新 `SLOTS_SUMMARY_RE` / `SLOTS_ENTRY_RE` 与 `parse_slots_summary()`，严检 `deferred_cap > 0`、`deferred_pending <= deferred_cap`、`flash_total > 0`、`flash_used <= flash_total`、`slot[i]` 明细行数 `== active`（不放宽任何既有错误/截断拦截），并在 `validate_kernel_json_schema()` 中强制校验 `deferred_reclaim` 计数合法性。
  - [run_hil_l0.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l0.py)：L0 在 `empty_slots_no_auto_exec` 中同时校验控制台 `slots`（`active == 0`、`deferred_pending == 0`、`in_slot_retiring == 0`、`persisted == len(persisted_modules)`）与 JSON `deferred_reclaim`（`pending == reserved == in_slot_retiring == overflows == 0`、`items == []`），严拒 L0 非空或回收未净。
  - 同步对齐 [test_k5_6e_hil_scripts.py](../mdl/tools/harness/test_k5_6e_hil_scripts.py) 模拟器，新增 [test_k5_8d_slots_validation.py](../mdl/tools/harness/test_k5_8d_slots_validation.py)（4 组 25+ 子用例覆盖真实行、旧格式、截断、错误拦截、非法计数与 L0 非空/回收未净反例）。
- **干净源码 `767688b` 默认目录从零重建（`BUILD_PASS`，关闭 `BLOCKER_DEFAULT_BUILD_DIR_STALE`）**：
  - 标准版 `mdl/tests/hil/esp32s31_kernel/build/esp32s31_kernel.bin`（嵌入版本 `767688b`）：`288,224 B`（`281.47 KiB <= 350 KiB`），BIN SHA256 `1f1babafecbe562e01f0e979ce1775834cdd5a17f66890acde0c60169b0292a9`，ELF prefix16 `65bf63d22be838a2`，14 项静态器件依赖 0 命中。
  - SAFE_BOOT 版 `mdl/tests/hil/esp32s31_kernel/build_safe_boot/esp32s31_kernel.bin`（嵌入版本 `767688b`）：`284,448 B`（`277.78 KiB <= 350 KiB`），BIN SHA256 `0dae35b99f44ca72e88984e1415006cede724ae717393408f779920364d314a4`，ELF prefix16 `05cd16e3f4b52386`；`mdl_persist_esp.c.obj` 经 `riscv32-esp-elf-nm -u`（`WRITE_ERASE_HITS=0`）与 ELF 符号表双重确认 0 处 Flash 写/擦引用，14 项静态器件依赖 0 命中。
  - 3 份分区表（`reference` / `build` / `build_safe_boot`）逐字节一致，SHA256 均为 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`。
- **全量离线验证与门控状态（`MOCK_PASS` + `BUILD_PASS` + `HIL_NOT_RUN`）**：
  - C 主机测试：**14/14 PASS**（`-std=c11 -Wall -Wextra -Werror`）；Python 离线回归：**81/81 PASS**（10 套件）；
  - 无参 3 脚本纯 Dry-Run（`backup_flash.ps1`、`flash_kernel_factory.ps1`、`restore_reference_factory.ps1`）全部 `exit 0 / [DRY-RUN PASS]`；
  - 刷新 [docs/evidence/preflight_report.json](evidence/preflight_report.json)（同步 [k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)）：`offline_blockers=[]`、`READY_FOR_BACKUP=true`、`READY_FOR_FLASH=false`、`READY_FOR_L0_HIL=false`（实机备份、刷写与 L0 仍保持未授权、未运行）。

---

## 31. P1 ESP32-S31 离线性能基准工具与真实 PC 计时（2026-12-18）

- **执行边界与去重核查**：
  - 严格离线执行：**未打开任何串口**、未触碰 `COM7`、未修改任何固件 C 代码、未修改 `docs/evidence/preflight_report.json` / `docs/evidence/k5_6_safe_boot_audit.json` 或 `.agents/`。
  - 核查仓库已有同类工具：`MdlHarness.bench_summary()` 仅统计实时 `inspect()` 或外部样本均值；`docs/analyze_s31_evidence.py` 仅离线分析 1000 轮真机 JSONL；`docs/esp32s31_stage1_verify.py` 为真机串口压测脚本——均不含离线 PC 编译/打包/mock 基准。
  - 直接复用 [core.py](../mdl/tools/harness/core.py)（`MdlHarness.check()`、`_percentile()`）、[targets.py](../mdl/tools/harness/targets.py)（`probe_toolchain()`）、[packer.py](../mdl/tools/packer.py) 与 [mock_host/run.py](../mdl/tools/mock_host/run.py)，新增 [offline_bench.py](../mdl/tools/harness/offline_bench.py) 并在 [cli.py](../mdl/tools/harness/cli.py) 接入 `bench-offline` 子命令（拒绝 `--port`，不创建任何传输层）。
  - 顺带修复两处实测发现的既有复用链路问题：(1) `core.py` 将耗时测量从 Windows 15.625 ms 粒度的 `time.monotonic()` 升级为亚毫秒级 `time.perf_counter()`，并单列 `toolchain_probe` 耗时；(2) `mock_host/run.py` 补齐 `-I mdl/spec`，使包含 `mdl_dict_v1.h` 的 `k01_bench` 可正常执行原生 mock 检查。
- **可重复执行命令**：
  ```powershell
  python -m mdl.tools.harness bench-offline --target esp32s31 --warm-runs 10 --out docs/evidence/p1_esp32s31_offline_bench.json
  ```
- **实测环境与证据文件**：
  - 证据文件：[docs/evidence/p1_esp32s31_offline_bench.json](evidence/p1_esp32s31_offline_bench.json)（SHA256 `7145d642b011f84d939ed93f8e5954c905c838cdcc3df5dc78cc0aedc849e3f5`，采集基线 commit `7b23052`，`offline_only=true`、`serial_port_opened=false`）。
  - 主机环境：Windows 11 (`10.0.26300`, AMD64, 16 logical CPUs)，Python `3.12.10`，交叉编译器 `riscv32-esp-elf-gcc 15.2.0` (`esp-15.2.0_20251204`)，宿主编译器 MinGW-W64 `gcc 16.1.0`。
  - 口径说明：每模块第 0 轮记为 `cold`（本进程首次独立临时目录构建，用户态不清理 OS 页缓存）；后续 10 轮记为 `warm`（每轮独立全新临时目录从源码重编 `.o`/`.so`/`.mdl`，不复用中间产物）；分位数采用线性插值 `idx = pct/100 * (n - 1)`。`mock_host` 在 Windows MinGW 下会先尝试 `-fsanitize=address,undefined` 失败后回退无 sanitizer 重编再运行（故单次约 `707–761 ms`）。
- **真实 PC 测量结果（5 个可编译 ESP32-S31 样例 × 1 冷 + 10 热 = 55/55 PASS，0 失败，5/5 产物 SHA256 跨 11 轮 100% 确定性一致）**：

  | 模块 | `.mdl` 大小 / CRC32 / SHA256 前 12 位 | 冷编 `compile` / `build+pack` / `total` (ms) | 热 `compile` p50/p95 (ms) | 热 `link` p50/p95 (ms) | 热 `pack` p50/p95 (ms) | 热 `mock_host` p50/p95 (ms) | 热 `build+pack` p50/p95 (ms) | 热 `total` p50/p95 (ms) |
  | --- | --- | --- | --- | --- | --- | --- | --- | --- |
  | `hello` | `428 B` / `0x10A94AFF` / `449a82b8f21d` | `129.048` / `207.414` / `982.980` | `128.191` / `141.650` | `68.489` / `77.379` | `6.321` / `7.757` | `707.343` / `729.091` | `205.323` / `220.149` | `949.502` / `961.293` |
  | `k01_bench` | `2334 B` / `0xD2B1EAB8` / `bf0e235bf1d5` | `184.786` / `276.663` / `1044.269` | `187.145` / `200.184` | `67.431` / `92.916` | `6.450` / `7.704` | `740.544` / `756.091` | `263.034` / `294.607` | `1032.256` / `1060.544` |
  | `ws2812_drv` | `1268 B` / `0xB34E82A0` / `62f0e56e8015` | `158.616` / `234.044` / `1062.956` | `147.072` / `162.162` | `65.775` / `75.468` | `5.874` / `6.970` | `738.550` / `781.324` | `220.307` / `238.246` | `986.289` / `1029.414` |
  | `gt1151_touch` | `1466 B` / `0x7EA8CD08` / `3ac96976ee4e` | `151.053` / `221.391` / `986.723` | `153.630` / `169.031` | `69.836` / `74.293` | `5.891` / `7.185` | `760.851` / `829.690` | `230.154` / `245.223` | `1023.568` / `1102.015` |
  | `heap` | `1748 B` / `0x9C525DF1` / `951136d9a731` | `183.240` / `255.862` / `1048.071` | `169.681` / `196.014` | `66.157` / `77.638` | `6.344` / `7.685` | `761.029` / `787.335` | `244.149` / `271.354` | `1023.828` / `1080.031` |

  - 注：纯交叉编译+链接+打包（`build+pack`，不含 `toolchain_probe` ~25 ms 与 `mock_host` ~707–761 ms）热态 p50 为 `205.3–263.0 ms`（p95 `220.1–294.6 ms`）；含 `mock_host` 与工具链探测的 `total` 热态 p50 为 `949.5–1032.3 ms`（p95 `961.3–1102.0 ms`）。
- **“保存到生效 `< 2s`”缺口诚实声明（`UNVERIFIED_OFFLINE_ONLY`）**：
  - 本次 P1 仅测量 PC 离线侧耗时，**尚未验证**端到端“保存到生效 `< 2s`”，且**严禁使用模拟串口/设备耗时替代实机数据**。
  - 端到端 `< 2s` 尚缺以下实机阶段：(1) 文件监听/编辑器保存防抖（如经 `watch.py`）；(2) PC 至 ESP32-S31 的 USB/UART 串口分帧与载荷传输；(3) 设备端 MDLC 接收、CRC32 校验、IRAM/DRAM 分配、`R_RISCV_RELATIVE` 重定位与 `esp_cache_msync`/`fence.i`；(4) 可选 Flash 持久化写入（`mdl_store` MDB1）；(5) `module_init()` 执行、`RESP_OK` 回包与上位机回读确认（`inspect`/`slots`）。
- **后续跨运行时可比口径（全部 `NOT_MEASURED_YET`，零虚构数据）**：
  - **基准负载统一锚点**：`mdl/tests/modules/k01_bench/module.c` 中的 `bench_run(seed, 4096)` 整型控制/DSP 环路，4 组固定种子 `{0, 1, 17, 8191}` 与精确摘要校验 `{59650, 18762, 47994, 21952}`，10 轮预热 + 100 轮硬件周期/微秒计时。
  - **LuatOS（同负载吞吐）**：`NOT_MEASURED_YET`；同 SoC 时钟（若芯片不同须显式标注芯片与主频差异）运行等价 `k01_bench` 环路并校验 4 组摘要一致，报告单批 `min/p50/p95/max` (µs)、吞吐（batches/s）、堆增量与脚本推送生效耗时。
  - **MicroPython（导入与部署耗时）**：`NOT_MEASURED_YET`；以 `.py` 与 `mpy-cross` 预编译 `.mpy` 双形态实现同 `k01_bench`，分项记录：(1) PC 侧 `mpy-cross` 耗时；(2) 串口写入 VFS/RAM 耗时；(3) `time.ticks_us()` 冷 `import` 耗时；(4) 驱逐 `sys.modules` + `gc.collect()` 后的热重导入耗时；(5) 100 轮稳态吞吐与 `gc.mem_alloc()` 堆增量。
  - **静态 C（ESP-IDF 传统固件基线）**：`NOT_MEASURED_YET`；同版本 `riscv32-esp-elf-gcc` 与 `-O2` 将 `k01_bench` 静编入 ESP-IDF App，对比双维度：(1) 迭代生效耗时——修改单 `.c` 文件后的增量 `idf.py build` + `esptool write-flash` + 芯片复位就绪，对比 MDL PC 构建打包 + 无复位热加载；(2) 计算开销比——静态 C `bench_run` 周期数（1.00× 基线）对比 MDL RV32 PIC 动态模块周期数。
- **验证分级与未验证项**：
  - **单元测试（`MOCK_PASS`）**：新增 [test_p1_offline_bench.py](../mdl/tools/harness/test_p1_offline_bench.py)（15 项用例覆盖空/单值/乱序线性插值分位数与越界异常、冷热分离、独立目录、产物哈希确定性检测、缺失文件/编译错/链接错/工具链不可用/mock 失败/部分失败剔除统计/非法参数/`--port` 拒判与零开串口校验）；全量 Python 离线回归 **96/96 PASS**。
  - **PC 离线真测（`PC_BENCH_PASS`）**：上述 55/55 真实 `riscv32-esp-elf-gcc` + `packer.py` + `mock_host/run.py` 样本全过并落盘证据 JSON；沙箱下无交叉编译器权限实测失败关闭（`0/55`, `toolchain_unavailable`, 非 0 退出码）。
  - **未验证项**：`HIL_NOT_RUN`（端到端 `< 2s` 含 USB/串口与 ESP32-S31 设备确认耗时未实测；LuatOS、MicroPython、静态 C 实机对照全部 `NOT_MEASURED_YET`）。

---

## 32. P2 PC `mock_host` 热路径剖析与缓存优化（2026-12-18）

- **耗时构成定位（优化前，Win11 + MinGW-W64 GCC 16.1.0，`k01_bench` 5 轮 p50）**：
  1. **重复失败的 3 文件 `-fsanitize=address,undefined` 探测**：`405.7 ms`（每次调用先完整编译链接 `module.c + mock_api.c + main.c` 后才在链接期因 MinGW 无 `libasan/libubsan` 失败并丢弃重试）；
  2. **重复编译固定宿主源码（`mock_api.c` + `main.c`）**：`181.0 ms`（3 文件无 sanitizer 编译链接 `369.9 ms` vs 单文件 `module.c` + 预编宿主 `.o` `188.9 ms`）；
  3. **每次 `Harness.check()` 启动 Python 子进程执行 `mock_host/run.py`**：`33.2 ms`；
  4. **Windows 临时汇编文件落盘 I/O**：加 `-pipe` 可将单文件+预编 `.o` 编译链接从 `188.9 ms` 进一步降至 `158.6 ms`（`-30.3 ms`）；
  5. **真实运行 `mock_host.exe`**：`7.7 ms`。
- **优化实现与安全不变量**：
  - [mdl/tools/mock_host/run.py](../mdl/tools/mock_host/run.py)：
    - 新增进程内 API `run_mock_host()`，原 CLI `python mdl/tools/mock_host/run.py <module.c> [--cc ...] [--keep-exe]` 及退出码/输出格式完全保留（另增 `--no-cache` 与 `MDL_MOCK_HOST_NO_CACHE=1` 旁路开关）。
    - **工具链能力探测缓存**：仅对 1 行 C 探针做一次 `-fsanitize=address,undefined`（含运行校验）与 `-pipe` 探测；缓存键绑定编译器 `realpath`、`size`、`mtime_ns`、相关环境变量（`CPATH`/`C_INCLUDE_PATH`/`LIBRARY_PATH`/`COMPILER_PATH`/`GCC_EXEC_PREFIX`）及 `base_cflags`，内存+磁盘（`build/cache/tc_<key>.json`，原子 `os.replace`）双层复用。
    - **固定宿主对象缓存（仅 `mock_api.o`、`main.o`）**：首次缺失时用 GCC `-MMD -MF` 采集完整源码与头文件依赖并计算每项精确 SHA256，内容寻址落盘至 `build/cache/obj_<full_key>/`；每次命中均校验所有依赖文件 SHA256 及 `.o` 文件 SHA256，任意头文件/源码/参数/环境变量/编译器变更或文件损坏均自动失效重建。
    - **零作弊与并发隔离**：`module.c` 每次均从源码真实编译链接至每次独立的 `TemporaryDirectory` 可执行文件并真实运行（不再竞争固定路径 `build/mock_host.exe`），完整保留编译报错、运行时崩溃与常驻模块超时传播。
  - [mdl/tools/harness/core.py](../mdl/tools/harness/core.py)：在进程内加载 `mdl/tools/mock_host/run.py` 直接调用 `run_mock_host()`（同既有 `packer.py` 复用模式），消除每次 `check()` 的 Python 子进程启动开销。
- **P1 同 5 样例同口径优化前后对比（`--target esp32s31 --warm-runs 10`，优化前预先清空 `build/cache`，55/55 PASS，5/5 `.mdl` SHA256 与 P1 逐字节一致）**：
  - 基线（P1）：[p1_esp32s31_offline_bench.json](evidence/p1_esp32s31_offline_bench.json)（SHA256 `7145d642b011f84d939ed93f8e5954c905c838cdcc3df5dc78cc0aedc849e3f5`）
  - 优化后（P2）：[p2_esp32s31_offline_bench.json](evidence/p2_esp32s31_offline_bench.json)（SHA256 `3a9a5dc64205c8ff40e90b5a812650bb3f8b70f698137f30063217c7195855af`）

  | 模块 | 冷 `mock_host` 前→后 (ms) | 热 `mock_host` p50 前→后 (ms / 降幅) | 热 `mock_host` p95 前→后 (ms / 降幅) | 热 `total` p50 前→后 (ms / 降幅) | 热 `total` p95 前→后 (ms / 降幅) |
  | --- | --- | --- | --- | --- | --- |
  | `hello` | `748.567` → `570.507` | `707.343` → `180.014` (`-74.6%`, `3.93×`) | `729.091` → `186.950` (`-74.4%`) | `949.502` → `410.613` (`-56.8%`) | `961.293` → `421.876` (`-56.1%`) |
  | `k01_bench` | `741.291` → `188.941` | `740.544` → `183.007` (`-75.3%`, `4.05×`) | `756.091` → `193.178` (`-74.5%`) | `1032.256` → `470.913` (`-54.4%`) | `1060.544` → `489.295` (`-53.9%`) |
  | `ws2812_drv` | `796.910` → `188.140` | `738.550` → `183.757` (`-75.1%`, `4.02×`) | `781.324` → `200.986` (`-74.3%`) | `986.289` → `439.959` (`-55.4%`) | `1029.414` → `454.675` (`-55.8%`) |
  | `gt1151_touch` | `740.999` → `184.970` | `760.851` → `189.474` (`-75.1%`, `4.02×`) | `829.690` → `210.514` (`-74.6%`) | `1023.568` → `437.418` (`-57.3%`) | `1102.015` → `482.378` (`-56.2%`) |
  | `heap` | `762.997` → `188.800` | `761.029` → `182.370` (`-76.0%`, `4.17×`) | `787.335` → `226.525` (`-71.2%`) | `1023.828` → `444.231` (`-56.6%`) | `1080.031` → `493.433` (`-54.3%`) |
  | **50 轮聚合** | — | **`741.014` → `183.430` (`-75.2%`, `4.04×`)** | **`798.827` → `203.408` (`-74.5%`, `3.93×`)** | **`1014.026` → `440.901` (`-56.5%`, `2.30×`)** | **`1072.126` → `489.295` (`-54.4%`, `2.19×`)** |

  - 注：全套 55 轮基准运行总墙钟从 `56 s` 降至 `26 s`；首个 `hello` 冷缓存样本（空缓存执行 1 行探针 + 编宿主 `.o` + 编跑 `hello`）亦从 `748.567 ms` 降至 `570.507 ms`。
- **验证分级与未验证项**：
  - **离线回归（`MOCK_PASS`）**：新增 [test_p2_mock_hotpath.py](../mdl/tools/harness/test_p2_mock_hotpath.py)（6 组测试覆盖模块变更真实重编执行、缺文件/语法错/运行时 `abort`/常驻超时/`Harness.check` 失败传播、传递头文件/宿主源码/编译参数/环境变量/编译器 stat/损坏 `.o`/`--no-cache` 缓存失效、6 线程并发无污染与原 CLI 兼容）；全量 Harness Python 回归 **102/102 PASS**。
  - **真实 PC 对比（`PC_BENCH_PASS`）**：上述 55/55 样本全过，5/5 `.mdl` SHA256 与 P1 完全一致。
  - **未验证项**：`HIL_NOT_RUN`（端到端 `< 2s` 仍缺 USB/串口与设备确认实机耗时）；Linux/Clang 支持 ASan 的工具链路径仅走通用探针逻辑、未在非 Windows 宿主机实测。

---

## 33. P3 ESP32-S31 “存盘到生效 `< 2 秒`”端到端测量路径与模拟回归（2026-12-18）

- **既有入口核查与补缺策略（零平行实现、不改既有默认策略）**：
  - [mdl/tools/watch.py](../mdl/tools/watch.py) 仍保留原有 AT32 ARMv7-M 监听默认行为不动；
  - 复用既有 [MdlHarness.push()](../mdl/tools/harness/core.py)（含 P2 进程内 `mock_host`、`riscv32-esp-elf-gcc` 编译链接、`packer.py` 打包、MDLC `CMD_LOAD` 下发与 `inspect()` 回读校验）与 [transport.py](../mdl/tools/harness/transport.py)，仅补齐 4 处缺口：
    1. [transport.py](../mdl/tools/harness/transport.py)：在 `SerialDeviceTransport.request_frame()`/`push()` 与 `MockDeviceTransport.push()` 中分离记录 `send_ms`（MDLC 帧写出+flush）与 `device_ack_ms`（等待 `RESP_OK 0x81`），并显式标注 `ack_code`、`ack_received` 与 `simulated`（含 `serial_factory` 内存桩同样标 `simulated=True`）；
    2. [core.py](../mdl/tools/harness/core.py)：在 `MdlHarness.push()` 显式指定 `target` 时先执行本地 `check()`（`mock_host` 失败立即返回 `mock_host_failed` 且 **0 字节发往设备**），并在成功/失败路径完整保留 `pre_inspect`/`mock_host`/`compile`/`link`/`pack`/`compile_pack`/`send`/`device_ack`/`verify` 耗时及 `readback_verified`（`name` + `crc32` + `state=running`）；默认 `persist=False`（仅 RAM 热加载，不刷写 Flash）策略保持不变；
    3. 新增 [save_to_effective.py](../mdl/tools/harness/save_to_effective.py) 并在 [cli.py](../mdl/tools/harness/cli.py) 接入统一子命令 `watch-e2e`（支持 `--mock` 或 `--port` 二选一强校验），串联 7 个可区分节点：`save` → `detect` → `mock` → `compile_pack` → `send` → `device_ack` → `readback_verify`（`name` + 新 `CRC32` + `RUNNING`）；
    4. 严格门控：缺任一节点（如 `--no-mock`、缺保存/检测、缺 ACK 或读回）即判 `incomplete_nodes` 不得报端到端通过；明确区分 `mock_failed`、`compile_pack_failed`、`timeout`、`stale_crc`、`outcome_unknown`、`readback_failed`、`device_rejected` 与 `simulated_all_nodes_ok`（`hardware_e2e_verified=false`、`real_2s_claim_allowed=false`）。
- **最小复现命令**：
  - **离线模拟回归（P3 实测，不开串口）**：
    ```powershell
    python -m mdl.tools.harness watch-e2e mdl/tests/modules/k01_bench/module.c --target esp32s31 --mock --mock-run --simulate-saves --cycles 5 --poll-ms 20 --out docs/evidence/p3_esp32s31_e2e_mock.json
    ```
  - **真机实测命令（待授权后执行）**：
    ```powershell
    python -m mdl.tools.harness watch-e2e mdl/tests/modules/k01_bench/module.c --target esp32s31 --port COM7 --baud 921600 --mock-run --cycles 5 --poll-ms 20 --out docs/evidence/esp32s31_e2e_hil.json
    ```
- **真机实测前提**：
  1. 获得用户对 `COM7` 的明确连板授权（严禁未经授权擦除 Flash/重刷/复位）；
  2. ESP32-S31-Korvo-1 V1.0 经 CP210x UART0（921600 bps）或 USB HS OTG 连接，固件 `json` 命令可回读每槽位 `name`、`crc32`、`state=RUNNING`；
  3. 保持默认 `--persist` 关闭（RAM 热加载），在空闲 RAM 槽位验证以保护既有持久化用户应用；
  4. 本机 `riscv32-esp-elf-gcc` 与宿主 `gcc`（含 P2 热缓存）就绪，且不传 `--mock` / `--synthetic` 并开启 `--mock-run`，确保全部 7 个节点在真实串口线上完成测量。
- **离线模拟端到端实测结果（`SIMULATED_E2E_ALL_NODES_OK_NOT_HIL`，5/5 轮，不开串口）**：
  - 证据文件：[docs/evidence/p3_esp32s31_e2e_mock.json](evidence/p3_esp32s31_e2e_mock.json)（SHA256 `278e896ab4b9546e071d07ffba71e22831aefcef97d957f51ecf5bf77d1e7291`，`hardware_e2e_verified=false`、`real_2s_claim_allowed=false`、`serial_port_opened=false`）；
  - 5 轮真实文件改写均经 `riscv32-esp-elf-gcc`（`__attribute__((used, retain))`）产出互异真实 RV32 `.mdl` CRC32：`0xD9ACC3E6` → `0x4C04F60E` → `0x89B3E769` → `0xBC259B9F` → `0x79928AF8`（第 2–5 轮均确认 `crc_changed_from_previous=true`、`state=running`）；
  - 阶段耗时（`p50` / `p95`，ms）：`detect` `18.559 / 19.076`、`mock` `196.877 / 218.965`、`compile_pack` `273.807 / 281.310`（其中 `compile` `193.500`、`link` `67.415`、`pack` `10.695`）；模拟传输段 `send` `0.008`、`device_ack` `0.030`、`verify` `0.041`；模拟总耗时 `end_to_end` `p50=516.057 ms`、`p95=548.127 ms`、`max=553.800 ms`（**仅代表 PC+模拟传输，不代表真实串口/板端 `< 2s` 通过**）。
- **验证分级与未验证项**：
  - **离线回归（`MOCK_PASS`）**：新增 [test_p3_save_to_effective.py](../mdl/tools/harness/test_p3_save_to_effective.py)（6 组测试覆盖内存串口字节流 MDLC 7 节点闭环与默认 `CMD_LOAD` 非持久化、缺 `mock`/缺 `save`/`detect`/缺 `device_ack`/缺 `readback` 拒报通过、`mock` 失败 0 字节发往串口、ACK 超时/存盘等待超时/旧 CRC `0xDEADBEEF`/缺 CRC `outcome_unknown` 区分、真机 `< 2s` vs 超预算判定及 CLI `--mock`/`--port` 护栏）；全量 Harness Python 离线回归 **108/108 PASS**。
  - **未验证项**：`HIL_NOT_RUN`（未连接 `COM7`；真实 USB/UART 线上传输、`CMD_LOAD` 设备 ACK 与真机 `inspect()` 回读耗时未实测，真实“存盘到生效 `< 2 秒`”保持未验证）。

---

## 34. P3.1 模拟与真实串口传输边界加固（2026-12-18）

- **关闭前轮 `52ed04c` REVIEW 问题**：
  1. **全入口禁止 `synthetic` + 物理串口/未知传输组合（构造前拒绝）**：
     - [cli.py](../mdl/tools/harness/cli.py) `watch-e2e` 与 `push` 子命令、以及 [save_to_effective.py](../mdl/tools/harness/save_to_effective.py) 独立 CLI `main()` 均在构造 `SerialDeviceTransport` 之前拒绝 `--port` + `--synthetic`（返回 `EXIT_ARG_ERROR`、`code=synthetic_forbidden_on_serial`，0 次构造串口对象）；
     - [save_to_effective.py](../mdl/tools/harness/save_to_effective.py) `run_save_to_effective()` 与 [core.py](../mdl/tools/harness/core.py) `MdlHarness.push()` 均通过 [transport.py](../mdl/tools/harness/transport.py) 统一判别 `is_synthetic_allowed_transport(dev)`，仅允许 `mock` 与 `simulated_serial`（带 `serial_factory` 的内存串口），对 `physical_serial` 与 `unknown` 传输立即拒绝（`run_save_to_effective` 抛 `ValueError`、`MdlHarness.push` 返 `synthetic_forbidden_on_serial`，零开口、零发送），完整保留离线 `--mock --synthetic` 模拟能力。
  2. **串口开口状态来自实际运行事件，禁止未知传输误计 HIL 或离线**：
     - [transport.py](../mdl/tools/harness/transport.py) 新增 `classify_transport()`（严格四分：`mock` / `simulated_serial` / `physical_serial` / `unknown`）与 `transport_open_telemetry()`，并在 `SerialDeviceTransport._open()` 实际成功打开后记录 `_serial_opened`、`_physical_serial_opened`（仅 `serial_factory is None` 且 `ser.open()` 成功为 `True`）与 `_serial_open_count`；
     - [save_to_effective.py](../mdl/tools/harness/save_to_effective.py) 修复原 `offline_only = transport_is_simulated or synthetic` 误算逻辑，改为在执行结束后按实际事件写入 `transport_class`/`offline_only`/`serial_port_opened`/`transport_opened`/`serial_open_count`：`unknown` 传输一律输出 `UNKNOWN_TRANSPORT`、`offline_only=null`、`serial_port_opened=null`、`ok=false`、`hardware_e2e_verified=false`、`verdict=UNVERIFIED_UNKNOWN_TRANSPORT`；`physical_serial` 未观测到真实物理开口（`serial_port_opened is not True`）时拒报 `hil_pass_under_2s`（`unverified_serial_open_state`）。
- **离线回归与刷新证据**：
  - [test_p3_save_to_effective.py](../mdl/tools/harness/test_p3_save_to_effective.py) 保留既有 6 项用例并新增 4 组边界反例（**10/10 PASS**）：patch `SerialDeviceTransport`/`run_save_to_effective` 验证两套 `watch-e2e` CLI 与普通 `push` CLI 拒绝 `--port NO_DEVICE --synthetic` 且零构造；Python API（`run_save_to_effective` + `MdlHarness.push`）拒绝物理串口 `synthetic` 且零 `_open`/零发送；自定义未知传输拒收 `synthetic` 且不得宣称 HIL 或离线；物理串口 `mock_failed` 零开口/零发送且 `offline_only=false`、内存串口超时真实记录 `transport_opened=true`/`serial_port_opened=false`/`outcome_category=timeout`；未开口物理串口拒报 HIL 通过。
  - 全量 Harness Python 离线回归：**112/112 PASS**（`MOCK_PASS`）。
  - 刷新离线模拟证据 [docs/evidence/p3_esp32s31_e2e_mock.json](evidence/p3_esp32s31_e2e_mock.json)（SHA256 `8633fec434c3a69159e5dc7d2035696fd8bbca0f9c7bbfb29050ccc1fe05ae63`，5/5 `simulated_all_nodes_ok`，`transport_class=mock`、`offline_only=true`、`serial_port_opened=false`、`transport_opened=false`、`serial_open_count=0`，`e2e p50=525.888 ms / p95=556.103 ms`，`hardware_e2e_verified=false`）。
- **未验证项**：`HIL_NOT_RUN`（未连接 `COM7` 或任何物理设备，真实串口硬件 `< 2s` 保持未验证）。

---

## 35. P4 K01 同负载跨运行时对照样例与离线正确性校验（2026-12-18）

- **复用原则与统一同负载口径**：
  - 直接复用既有规范核 [k01_bench/module.c](../mdl/tests/modules/k01_bench/module.c) 与 [esp32s31_probe/main/workload.c](../mdl/tests/hil/esp32s31_probe/main/workload.c)（未改动固件源码），在 `mdl/tests/bench/k01_cross_runtime/` 补齐可执行对照样例与离线校验器：
    - **静态 C 驱动**：[k01_static_c_driver.c](../mdl/tests/bench/k01_cross_runtime/k01_static_c_driver.c)（直接链接 `esp32s31_probe/main/workload.c`，零复制核代码）；
    - **LuatOS Lua 5.3+**：[k01_workload.lua](../mdl/tests/bench/k01_cross_runtime/luatos/k01_workload.lua) 与 [k01_bench_luatos.lua](../mdl/tests/bench/k01_cross_runtime/luatos/k01_bench_luatos.lua)（整数 `//` 运算，单列冷 `require`、热重载、`collectgarbage("count")` 堆增量与 100 批稳态吞吐，区分 `BOARD_LUATOS_MCU` 与 `DESKTOP_LUA_INTERPRETER`）；
    - **MicroPython**：[k01_workload.py](../mdl/tests/bench/k01_cross_runtime/micropython/k01_workload.py) 与 [k01_bench_mpy.py](../mdl/tests/bench/k01_cross_runtime/micropython/k01_bench_mpy.py)（纯整数无浮点，单列冷 `import`、热重导入、`gc.mem_alloc()` 堆增量与 100 批稳态吞吐，区分 `BOARD_MICROPYTHON_MCU`、`DESKTOP_MICROPYTHON_UNIX` 与 `DESKTOP_CPYTHON_INTERPRETER`）；
    - **离线校验器**：[verify_k01_cross_runtime.py](../mdl/tests/bench/k01_cross_runtime/verify_k01_cross_runtime.py)（不下载依赖、不开串口）。
  - **运算位宽、溢出与计时口径证明**：
    - 有效批量 `n = 4096`，固定 4 种子 `[0, 1, 17, 8191]`，精确摘要 `[59650, 18762, 47994, 21952]`，10 轮预热 + 100 轮稳态计时（计时窗口内零日志输出），导入/加载与稳态单列；
    - 穷举全部 `4 × 4096` 步中间值范围实证：`[-96743, 2090655]`（`seed*109+89 ∈ [89, 892908]`、`x ∈ [-4096, 4094]`、`e ∈ [-17544, 17524]`、`sum_pre_clip ∈ [-50311, 50007]`、`y_pre_clip ∈ [-96743, 96539]`、`h_pre_mod ∈ [0, 2090655]`），零 32 位有符号溢出、全部 `/` 与 `%` 被除数非负（C99/C11、Lua 5.3 `LUA_32BITS`、MicroPython 30-bit small-int 逐位等价）。
- **本机可用运行时实跑结果（严格区分宿主/桌面解释器/编译校验/缺失运行时，禁止以 PC 速度冒充板端）**：
  - 证据文件：[docs/evidence/p4_k01_cross_runtime_offline.json](evidence/p4_k01_cross_runtime_offline.json)（SHA256 `639d7a40b710f60755ccef8f68fbced701015b05f6aa795729aa4a79a1b5a5fe`，`offline_only=true`、`serial_port_opened=false`、`board_mcu_measured=false`、`pc_speed_substituted_for_board=false`）。
  - **宿主原生静态 C（`HOST_NATIVE_STATIC_C`，`is_board_mcu=false`）**：MinGW `gcc -std=c11 -O2 -Wall -Wextra -Werror` 链接 `workload.c` 实跑 `EXECUTED_HOST_NATIVE_OK`，4/4 摘要 `[59650, 18762, 47994, 21952]` 全过（`fail=0`；PC 参考值 `p50=12.200 µs / p95=15.510 µs`，不代表 MCU）；
  - **宿主 MDL `mock_host`（`HOST_NATIVE_MDL_MOCK`，`is_board_mcu=false`）**：`EXECUTED_HOST_MOCK_OK`（`k01_bench v1 ready`，seed=0 摘要 `59650` 通过）；
  - **ESP32-S31 RV32 静态 C 仅编译（`RV32_BUILD_ONLY_NO_BOARD`，`board_executed=false`）**：`riscv32-esp-elf-gcc 15.2.0 -O2 -c workload.c` 通过（`workload.o` `1352 B`，SHA256 `fb130c562c18...`）；
  - **桌面 CPython 运行 MicroPython 样例（`DESKTOP_CPYTHON_INTERPRETER`，`is_board_mcu=false`）**：`EXECUTED_DESKTOP_CPYTHON_OK`，4/4 摘要 `[59650, 18762, 47994, 21952]` 全过（`fail=0`；PC 桌面 CPython 仅作算法与结构校验，冷导入 `1032.5 µs` / 热重载 `540.3 µs` / 稳态 `p50=1058.250 µs`，严禁冒充 MicroPython 或 MCU）；
  - **MicroPython（`micropython` / `mpy-cross`）**：本机未安装 → 如实记录 `MISSING_LOCAL_RUNTIME`（未下载、未虚构）；
  - **LuatOS / 桌面 Lua（`luatos` / `lua` / `lua53` / `lua54` / `luac` / `luajit`）**：本机未安装 → 如实记录 `MISSING_LOCAL_RUNTIME`（仅通过静态公式/无计时日志/导入稳态分离契约检查，`executed_in_lua_vm=false`）。
- **后续板端实测最小步骤**：
  - **静态 C（ESP-IDF）**：获刷写授权后复用 `mdl/tests/hil/esp32s31_probe`（`-O2` 链接 `workload.c`），分别记录改单文件增量 `idf.py build + esptool write-flash + reset` 耗时及串口 `K01_SUMMARY`，与 `k01_bench.mdl` `k01 100` 1:1 对照；
  - **LuatOS MCU**：将 `luatos/k01_workload.lua` + `k01_bench_luatos.lua` 部署至已授权 LuatOS 目标板（如非 ESP32-S31 须显式记录芯片与主频），单列推送生效耗时及板端输出的 `cold_import_us`/`warm_reload_us`/`heap_delta_bytes`/`steady_state_batch_us` 并校验 `execution_env == "BOARD_LUATOS_MCU"` 与 4 摘要；
  - **MicroPython MCU**：将 `micropython/k01_workload.py`（及可选 `mpy-cross` `.mpy`）+ `k01_bench_mpy.py` 部署至已授权 MicroPython 目标板，单列 PC `mpy-cross`、串口上传与板端 `cold_import_us`/`warm_reload_us`/`heap_delta_bytes`/`steady_state_batch_us` 并校验 `execution_env == "BOARD_MICROPYTHON_MCU"` 与 4 摘要。
- **验证分级与未验证项**：
  - **离线单元测试（`MOCK_PASS`）**：新增 [test_p4_k01_cross_runtime.py](../mdl/tools/harness/test_p4_k01_cross_runtime.py)（6/6 PASS，含静态 C 与 Python 摘要篡改失败关闭反例、缺失运行时诚实报告与非板端标注校验）；全量 Harness Python 离线回归 **118/118 PASS**。
  - **未验证项**：`HIL_NOT_RUN` / `NOT_MEASURED_ON_BOARD`（未操作设备；本机缺 `lua`/`luatos`/`micropython`/`mpy-cross`，Lua 样例未在 Lua VM 执行，三类运行时板端实机性能均未测）。

---

## 36. K5.9-A 修复 `app_main.c` 卸载失败/延迟退场后意外删除持久化应用（2026-12-18）

- **问题根因（K5.8-A 复核遗留缺陷）**：
  - [app_main.c](../mdl/tests/hil/esp32s31_kernel/main/app_main.c) 原 `unload <name> --forget` 分支存在两处耦合缺陷：
    1. 在 `mdl_kernel_unload(target, ...)` 因 `DEFERRED_PENDING` / `RETAINED_TABLE_FULL` / `ALREADY_DEFERRED` / `ALL_INCOMPLETE` 失败后仍无条件调用 `mdl_kernel_forget(target)`，导致口头报卸载失败却把 Flash 中持久化应用删掉；
    2. 依赖 `strncmp(err, "no loaded module", 16) == 0` 脆弱字符串匹配分支，且在 `target` 于 RAM、延迟退场表和 Flash 均不存在时因 `mdl_persist_remove()` 返回 `true` 而误报 `unload+forget ok`。
- **生产代码修复（类型化统一策略，消除错误文本匹配）**：
  - [mdl_persist_esp.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_persist_esp.h) / [mdl_persist_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_persist_esp.c)：新增只读查询 `mdl_persist_has_name(const char *name)`（仅读 `mdl_persist_count()` + `mdl_persist_read_info()`，零 Flash 写/擦调用，`SAFE_BOOT` 安全）。
  - [mdl_reclaim_mgr.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.h) / [mdl_reclaim_mgr.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.c)：新增 `mdl_persist_ops_t`、10 态类型化状态码 `mdl_unload_forget_status_t`、`mdl_unload_forget_report_t` 及生产决策函数 `mdl_reclaim_unload_and_forget()`：
    - `SAFE_BOOT`（`!persist_write_allowed`）遇 `forget_flag=true` 立即拒止（`MDL_UF_ERR_SAFE_BOOT_READ_ONLY`），零 Flash 写擦、零 RAM 变更；
    - 具名卸载若遇 `DEFERRED_PENDING` / `RETAINED_TABLE_FULL` / `ALREADY_DEFERRED`，严格禁止执行持久化删除，保留 Flash 副本并返回对应类型化错误码；
    - 具名卸载若 RAM 成功：仅在 `forget_flag && has_persisted_named(name)` 时调用 `remove_named` + `clear_persisted_flags`（纯 RAM 模块零写擦；Flash 擦除失败返回 `MDL_UF_ERR_PERSIST_ERASE_FAILED`）；
    - 具名卸载若 RAM 与延迟表均未找到（`MDL_UNLOAD_NOT_FOUND`）：仅在 `forget_flag && has_persisted_named(name)` 时执行仅持久化删除（`MDL_UF_OK_PERSIST_ONLY_FORGOTTEN`），三处皆无时返回 `MDL_UF_ERR_NOT_FOUND` 且零 Flash 写擦（关闭 `unload ghost --forget` 假成功）；
    - 全量卸载（`name == NULL || name[0] == '\0'`）：若 `total_pending > 0 || total_retained > 0` 返回 `MDL_UF_ERR_RAM_ALL_INCOMPLETE` 且零 Flash 写擦；仅在全量清理完成时才允许执行 `forget_all` + `clear_persisted_flags`（失败如实返回 `MDL_UF_ERR_PERSIST_ERASE_FAILED`）。
  - [mdl_kernel_rt.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.h) / [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c)：新增 `mdl_kernel_unload_ex(name, forget_flag, out_report, err_buf, err_cap)`，在 `rt_lock()` 内原子执行 `mdl_reclaim_unload_and_forget()`（`SAFE_BOOT` 编译期置 `.persist_write_allowed = false` 且写回调为 `NULL`）；`mdl_kernel_unload()` 统一委托给 `mdl_kernel_unload_ex(..., false, ...)`。
  - [app_main.c](../mdl/tests/hil/esp32s31_kernel/main/app_main.c)：`unload` 控制台处理移除无条件 `mdl_kernel_forget()` 与 `strncmp(err, "no loaded module", 16)`，统一经 `mdl_kernel_unload_ex()` 决策并输出 `unload+forget ok` / `unload ok` 或 `error: <err>`。
- **离线验证结果**：
  - **PC 宿主 C 单元测试（`MOCK_PASS`）**：新增 [test_k5_9a_unload_forget.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_9a_unload_forget.c) 直接链接生产 `mdl_reclaim_mgr.c` 与带写/擦调用计数器的模拟存储，覆盖具名/全量/仅持久化/纯 RAM/全局不存在/`SAFE_BOOT`/延迟退场/滞留表满/重复延迟/全量未清零/Flash 擦除失败组合，断言所有禁写路径写/擦调用计数恒为 `0`。`-std=c11 -O2 -Wall -Wextra -Werror` 下 `CAP=32` 与 `CAP=1` 均 PASS；联动回归 `test_k5_8a_reclaim_ownership.c`（`CAP=2` 与 `CAP=1`）及 `test_k5_7c_deferred_reclaim.c` 共 **5/5 PASS**。
  - **上位机响应兼容与全量 Python 回归（`MOCK_PASS`）**：新增 [test_k5_9a_unload_forget_host.py](../mdl/tools/harness/test_k5_9a_unload_forget_host.py) 验证真实 `SerialDeviceTransport.unload()` + `MdlHarness.unload()` 对 K5.9-A 全部控制台/MDLC 响应的兼容处理（**3/3 PASS**）；全量 Harness Python 离线回归 **121/121 PASS**。
  - **RV32 目标对象独立编译检查（`OBJ_COMPILE_PASS`）**：按 `build/compile_commands.json` 与 `build_safe_boot/compile_commands.json` 的精确 ESP-IDF 编译参数，在临时目录独立编译全部 4 个改动 C 文件（`mdl_persist_esp.c`、`mdl_reclaim_mgr.c`、`mdl_kernel_rt.c`、`app_main.c`），`normal` 与 `safe_boot` 双配置 **8/8 PASS**（未改动工作区既有 `build/`、`build_safe_boot/` 与 `preflight_report.json`），且 `riscv32-esp-elf-nm -u` 确认 `safe_boot/mdl_persist_esp.c.obj` 的 Flash 写/擦符号引用为 **0**。
- **未验证项与预检固件口径声明**：
  - **整包预检固件待刷新（`PREFLIGHT_REBUILD_PENDING`）**：本轮修改了 `esp32s31_kernel/main/` 固件源码，**尚未重新执行完整 ESP-IDF 双配置链接构建（`build/`、`build_safe_boot/`）与 `docs/evidence/preflight_report.json` / `k5_6_safe_boot_audit.json` 刷新**；旧 `767688b` 预检固件哈希已过时，**严禁沿用旧哈希代表 K5.9-A 修改后的固件身份**。
  - **`HIL_NOT_RUN`**：未连接或操作 `COM7` 及任何物理设备，板端实机行为未验证。

---

## 37. K5.9-A1 修复双代同名组合卸载误删持久化副本反例（2026-12-18）

- **问题根因（前轮 `b0ae232` REVIEW 退回项）**：
  - [mdl_reclaim_mgr.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.c) 原 `mdl_reclaim_unload_named()` 在扫描到第一个同名活动槽位并成功停止后立即返回 `MDL_UNLOAD_OK`，跳过后续同名槽位及 `DEFERRED_RECLAIM` 表中尚未回收的旧代同名实例（例如同名热替换后旧代挂起在延迟回收表、或 watchdog 关联旧代未退场同时存在同名新代），导致组合卸载 `mdl_reclaim_unload_and_forget(..., forget=true)` 误报 `ok=true` 并提前删除 Flash 持久化副本。
- **生产代码修复**：
  - [mdl_reclaim_mgr.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.h)：在 `mdl_slot_table_ops_t` 增加可选回调 `has_staging_name(name, ctx)`，覆盖在途 `s_staging_slots[]` 同名实例窗口。
  - [mdl_reclaim_mgr.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_reclaim_mgr.c)：
    - `mdl_reclaim_unload_named()` 改为完整扫描全部槽位（不再遇首槽提前返回），对每一同名槽执行 `mdl_reclaim_detach_and_retire_slot()`，并按严格优先级 `RETAINED_TABLE_FULL > DEFERRED_PENDING > ALREADY_DEFERRED(mgr pending 或仍有同名活动/staging 实例) > OK > NOT_FOUND` 汇总返回；异名邻居完全不受阻塞；
    - `mdl_reclaim_unload_all()` 同步计入活动 `staging` 槽，避免在途加载窗口误清空持久化；
    - `mdl_reclaim_unload_and_forget()` 在 `MDL_UNLOAD_OK` 与 `MDL_UNLOAD_NOT_FOUND` 写前入口增加纵深防御检查（只要同名在 `DEFERRED_RECLAIM`、活动槽或 `staging` 仍有未回收实例，一律拒报成功并禁止触发 `remove_named`）。
  - [mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c)：在 `s_slot_table_ops` 接入 `slot_tbl_has_staging_name()` 查询 `s_staging_slots[]`。
- **离线验证结果**：
  - **PC 宿主 C 单元测试（`MOCK_PASS`）**：扩展 [test_k5_9a_unload_forget.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_9a_unload_forget.c) 新增 `T06`–`T08`（直接链接生产 `mdl_reclaim_mgr.c` + 带计数器假存储）：
    - `T06`：完整复现 REVIEW 反例（`busy_app` 旧代在 `DEFERRED_RECLAIM` + `slot[1]` 新代可停 -> 新代干净释放，仍返回 `MDL_UF_ERR_RAM_ALREADY_DEFERRED`、`ok=false`、`remove_calls=0`、Flash 保留）、同槽真实热替换（`reserve` + `retire_with_ticket` 旧代挂起 + 新代在槽）、异名邻居 `"neighbor"` 正常卸载遗忘不阻塞、监督回收完成后重试仅删除一次（再重试 `NOT_FOUND` 且 0 次额外写）；
    - `T07`：watchdog 关联槽（`free_obj=false, keep_fault_state=true`）直卸、watchdog 后热替换新代、监督先回收到 `FAULTED` 再卸载、以及 `TABLE_FULL` 满表滞留 + 异名可停邻居不被阻塞 + `supervisor_retry_in_slot` 恢复后重试仅删一次；
    - `T08`：同槽表双同名槽与在途 `staging` 同名保护及异名邻居不阻塞。
    - 在 `-std=c11 -O2 -Wall -Wextra -Werror` 下以 `CAP=1`、`CAP=2`、`CAP=32` 全部 PASS，联动回归 `test_k5_8a_reclaim_ownership.c`（`CAP=2`/`CAP=1`）与 `test_k5_7c_deferred_reclaim.c` 共 **6/6 C 二进制 PASS**。
  - **全量 Harness Python 离线回归（`MOCK_PASS`）**：**121/121 PASS**。
  - **RV32 目标对象独立编译检查（`OBJ_COMPILE_PASS`）**：`normal` / `safe_boot` 双配置独立编译全部 4 个内核 C 文件 **8/8 PASS**，`safe_boot/mdl_persist_esp.c.obj` `nm -u` Flash 写/擦引用为 **0**（未触碰 `build/`、`build_safe_boot/` 与预检报告）。
- **未验证项**：
  - **`PREFLIGHT_REBUILD_PENDING`**：本轮按约束未刷新整包预检固件与 `docs/evidence/preflight_report.json` / `k5_6_safe_boot_audit.json` 哈希，旧 `767688b` 哈希不代表 K5.9-A1 修改后的固件。
  - **`HIL_NOT_RUN`**：严格离线执行，未接触串口或物理板卡。

---

## 38. K5.9-B 干净 `da2329a` 默认目录双配置重建与上板前最终离线复验（2026-12-18）

- **构建基线与边界**：
  - 在干净工作树 `da2329a`（`da2329a8f55b826c903e39aab20a166a07466d3d`，零产品源码改动、零触碰 `.agents/`、零触碰 `COM7`）复用 K5.8-D 流程，于默认目录 `mdl/tests/hil/esp32s31_kernel/build/` 与 `build_safe_boot/` 完成标准版与 `SAFE_BOOT` 从零干净重建；既有参考固件 `mdl/tests/hil/esp32s31_mdl/build/` 完整保留未改动。
- **双配置固件、符号链接与安全门控复查（`BUILD_PASS`）**：
  - **标准版** `mdl/tests/hil/esp32s31_kernel/build/esp32s31_kernel.bin`（嵌入 `app_desc.version = "da2329a"`）：`289,392 B`（`282.61 KiB <= 350 KiB`），BIN SHA256 `48986b2f6085361f8f35be3d3b86178cde7e9b353dc1ea8d063edf94bc7230cf`，ELF SHA256 `62922e6a93c0cb58...`（与嵌入式 `app_desc` 逐字节一致），擦写范围 `0x00010000..0x00057000`（71 扇区，距 `mdl_store` 保留 `1,282,048 B`），14 项静态器件/UI 依赖 0 命中。
  - **SAFE_BOOT 版** `mdl/tests/hil/esp32s31_kernel/build_safe_boot/esp32s31_kernel.bin`（嵌入 `app_desc.version = "da2329a"`）：`285,504 B`（`278.81 KiB <= 350 KiB`），BIN SHA256 `2e11e0461a336d957af24e516e0d2d959ae14fc1b1df345078f6edceef21d2e5`，ELF SHA256 `d02c6890f2e2857b...`（与嵌入式 `app_desc` 逐字节一致），擦写范围 `0x00010000..0x00056000`（70 扇区，距 `mdl_store` 保留 `1,286,144 B`），14 项静态器件/UI 依赖 0 命中。
  - **新增 C 符号双版可链接核验**：`riscv32-esp-elf-nm` 确认 `mdl_persist_has_name`、`mdl_reclaim_unload_and_forget`、`mdl_kernel_unload_ex`、`slot_tbl_has_staging_name` 均已在标准版与 `SAFE_BOOT` 两版 ELF 中编译并链接。
  - **SAFE_BOOT 禁用写擦核验**：`build_safe_boot/sdkconfig` 确认 `CONFIG_MDL_SAFE_BOOT=y`、`# CONFIG_MDL_AUTO_RESTORE is not set`、`# CONFIG_MDL_PERSIST_WRITE is not set`；`riscv32-esp-elf-nm -u` 确认 `build_safe_boot/.../mdl_persist_esp.c.obj` 对 Flash 写/擦符号引用为 **0**，且 `mdl_kernel_rt.c.obj` 对 `mdl_persist_save`/`remove`/`forget` 及写/擦符号引用为 **0**。
  - **三方分区表与旧参考固件一致**：`reference` / `kernel_normal` / `kernel_safe_boot` 三份 `partition-table.bin`（`3,072 B`）逐字节一致，SHA256 均为 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`；旧参考固件 `esp32s31_mdl.bin`（`814,848 B`，BIN SHA256 `8debf0d157749ea41df1b95325cf750e6f00c5d106cdee924c49b97e0b74ad92`，ELF prefix16 `fd12acd7f3c1e5d4`）原样保留。
- **全量主机回归、无参三脚本 Dry-Run 与预检证据刷新（`MOCK_PASS` + `BUILD_PASS` + `HIL_NOT_RUN`）**：
  - **C 主机回归**：全部 **17/17 PASS**（`-std=c11 -O2 -Wall -Wextra -Werror`，含 K1–K5.8 全部 14 组 + `test_k5_9a_unload_forget` `CAP=32`/`2`/`1`）。
  - **Python 离线回归**：全部 **121/121 PASS**（15 套件，基于刷新后的预检证据全量通过）。
  - **三脚本无参纯 Dry-Run**：`docs/safe_boot/backup_flash.ps1`、`docs/safe_boot/flash_kernel_factory.ps1`（自动校验新 `da2329a` SAFE_BOOT SHA256 `2e11e046...` 与三项安全开关）、`docs/safe_boot/restore_reference_factory.ps1`（自动校验旧参考固件 SHA256 `8debf0d1...`）全部 `exit 0 / [DRY-RUN PASS]`、零 stderr、零串口访问。
  - **预检证据刷新（保持看板兼容）**：同步更新 [docs/evidence/preflight_report.json](evidence/preflight_report.json) 与 [docs/evidence/k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)（双文件一致 SHA256 `4a78f917ff90940f45ff9115f6160135b6ab1e71f7cc6c9311df5e33f52951d9`，`offline_blockers=[]`、`READY_FOR_BACKUP=true`、`READY_FOR_FLASH=false`、`READY_FOR_L0_HIL=false`、`com7_flashed=false`）。
- **未验证项与旧应用保护边界**：
  - **`HIL_NOT_RUN`**：未连接或操作 `COM7`、未复位板卡、未执行真机备份/刷写/恢复/L0–L3；板端实机行为仍保持未验证，既有 3 个持久化用户应用（`app_handwrite`、`app_rgb_lab`、`smart_pad`）保护边界未变更。

---

## 39. K5.9-C 离线修复 `backup_flash.ps1` 跨进程 `--no-stub`/`--before no-reset` ROM 波特率可靠性（2026-12-18）

- **实物现场证据与边界（来源于现场记录，本轮未读取实机备份、未干预 Codex 监护中的运行进程、未触碰 `COM7`）**：
  - 现场原脚本默认 `-Baud 460800` 执行 Step 1（`read-mac --before default-reset --after no-reset --no-stub`）成功读取 MAC，但随后跨进程 Step 2 首区（`read-flash --before no-reset --no-stub`）同步失败报 `No serial data received`。
  - 根因：ESP32-S31 无 stub（`--no-stub`）走 ROM bootloader，Step 1 请求 `-b 460800` 会向 ROM 下发 `CHANGE_BAUDRATE` 将 ROM UART 切至 `460800` bps 并以 `--after no-reset` 退出；Step 2 新进程以 `--before no-reset` 连接时 `esptool` 始终先按 ROM 初始波特率 `115200` 发送 SYNC 探针，导致波特率失配无应答。
  - 现场改以显式 `-Baud 115200` 运行旧脚本时，已连续读完前三段（`bootloader`、`partition_table`、`nvs`），正在读取 `factory`（由 Codex 监护，本轮零干预、零读取其输出目录）。
- **离线脚本修复**：
  - [docs/safe_boot/backup_flash.ps1](safe_boot/backup_flash.ps1)：
    - 将默认 `-Baud` 从 `460800` 调整为 ESP32-S31 ROM 初始波特率 `115200`（`$RomInitialBaud = 115200`）；
    - 在串口与创建 `$OutDir` 之前增加前置参数门控：非 `115200` 波特率一律拒绝并输出稳定错误码 `ERR_CODE=ERR_UNSAFE_NO_RESET_BAUD`（exit 9）与清晰根因/修复提示；非正波特率、空端口、`MinModuleCount < 1` 分别以 `ERR_INVALID_BAUD`、`ERR_INVALID_PORT`、`ERR_INVALID_MIN_MODULES`（exit 9）前置阻断；
    - Step 1（`read-mac`）与 Step 2（5 次跨进程 `--before no-reset --no-stub read-flash`）全程锁定 `-b $RomInitialBaud`（`115200`），严禁跨进程 `no-reset` 路径切换到非初始波特率；
    - 完整保留默认 Dry-Run、`-ConfirmBackup` 用户确认、纯 .NET SHA256（零 `Get-FileHash`）、5 分区定长/哈希校验、分区表逐字节校验与 `mdb1_verify.py` 三应用校验及原 `k5.7-d-v1` manifest 格式。
- **离线验证结果（`MOCK_PASS`，零 `COM7` 访问、零固件与预检文件改动）**：
  - 新增 [test_k5_9c_backup_rom_baud.py](../mdl/tools/harness/test_k5_9c_backup_rom_baud.py)（**4/4 PASS**）：覆盖默认 Dry-Run 锁定 `115200`、非法/非初始波特率（`460800`/`921600`/`230400`/`57600`/`0`/`-115200`）与空端口/`MinModuleCount=0` 在创建目录与调用 Python/串口前阻断、基于跨进程假 `esptool` ROM 状态机复现 `460800` 现场失步并端到端跑通 `backup_flash.ps1 -ConfirmBackup` + 真实 `mdb1_verify.py`（6 次调用全 `115200`/`--no-stub`、`PSModulePath=""`、5 区哈希与 manifest 校验通过），以及分区表失配/MDB1 缺应用门控回归。
  - 无参 `docs/safe_boot/backup_flash.ps1` 纯 Dry-Run：`exit 0 / [DRY-RUN PASS]`（`115200 bps`，零串口访问）。
  - 全量 Harness Python 离线回归：**125/125 PASS**（16 套件）。
- **未验证项**：
  - **`HIL_NOT_RUN`**：新版 `backup_flash.ps1` 尚未在真实 `COM7` 设备上执行实机全量备份与实机 `factory`/`mdl_store` 读取收尾验证（现场运行中的旧脚本由 Codex 监护，其最终结果不在本离线提交中采集或声明）；固件与 `docs/evidence/preflight_report.json` / `k5_6_safe_boot_audit.json` 按约束保持未改动。

## 40. K5.9-D ESP32-S31 原宿主实机备份与复位回读（2026-12-18）

- 使用 6adde91 中的备份脚本。460800 读取 MAC 成功，第一段读取无响应。显式 115200 后读完 bootloader、partition_table、nvs、factory、mdl_store，共 1844 KiB。读取耗时合计 1445.5 秒，不含连接和校验。操作中应用暂停，结束后硬复位。这不是无复位热更新测试。后续 b7cc391 已将默认波特率改为 115200。
- 分区表前 3072 字节与参考一致，factory 前 814848 字节与参考 SpringBoard BIN 一致。HIL 证据加载器复核设备身份、文件长度和哈希、分区表与 MDB1 通过。备份仅存于本机 .agents/backups/s31_20261218_194113/rom115200，包含 NVS，不入 Git。
- 复位前后各 3 次 json 查询，旧宿主 ELF 前缀 fd12acd7f，Bank 0、seq 3。app_handwrite C7CE2CE1、app_rgb_lab 9E50EB8B、smart_pad F9C058DA 的运行状态均为 RUNNING，CRC 与备份一致，复位后心跳从 100757 增至 101954。未验证触屏等业务行为。
- 用实际清单执行 factory 刷写与恢复脚本的 Dry-Run 均退出 0。未执行写入、擦除或真实恢复。新内核 HIL_NOT_RUN，端到端性能目标仍未验证。

## 41. K5.9-E 首次 SAFE_BOOT 实机刷写及 L0（2026-12-18）

- 授权后先比对现场 3 个应用及备份，COM7 115200 仅刷 factory，0x10000 写入 285504 B，擦除范围 [0x10000,0x56000)，verify-flash 摘要一致。使用 da2329a 构建的 SAFE_BOOT，BIN SHA256 2e11e0461a336d957af24e516e0d2d959ae14fc1b1df345078f6edceef21d2e5。
- HIL L0 **FAIL**，运行 hil-20261218T125305Z-9be55c22。备份验证通过，第二项 json_schema_strict_valid 失败。实机报 d02c6890f，预期 d02c6890f2e2857b。ESP-IDF 配置 CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9 限制 esp_app_get_elf_sha256 的返回长度。不得降低 HIL 校验标准。
- 另行只读诊断，非 L0 通过。esp32s31-kernel-v1 报 safe_boot=true、auto_restore=false、persist_write=false，五个指令 mem/slots/services/irqs/hb 均通过语义检查。0 个运行实例，Bank 0 seq 3 三个应用名称、大小及 CRC 与刷前一致。心跳 38669 → 39984，未执行 L1–L3、未加载应用。日志保存在本机 .agents/hil/k59_20261218_205154/。

---

## 42. K5.9-F 离线修复 `app_elf_sha256` 9 位截断与 `28cef87` 双配置预检重建（2026-12-18）

- **代码与回归测试独立提交（`28cef87`，保留 §41 首次上板 L0 FAIL 原始证据不改写）**：
  - **根因**：ESP-IDF 默认 `CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9`，[mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c) 原调用 `esp_app_get_elf_sha256(sha_hex, 17)` 在设备侧仍被截断为 9 位（K5.9-E 实机报 `d02c6890f` 而非 `d02c6890f2e2857b`）。
  - **生产修复**：新增 [mdl_app_id.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_app_id.h) / [mdl_app_id.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_app_id.c)（注册入 [CMakeLists.txt](../mdl/tests/hil/esp32s31_kernel/main/CMakeLists.txt)）实现 `mdl_format_elf_sha256_prefix16()`：经 `const volatile uint8_t *` 读取 `esp_app_get_description()->app_elf_sha256` 前 8 字节（防 `-O2`/`-Os` 对 `.rodata_desc` 编译期零值常量折叠），按小写 `0-9a-f` 查表保留前导零编码为严格 16 位十六进制 + NUL；遇空指针、短输入（`<8B`）或短缓冲（`<17B`）一律失败关闭写入 `""` 返回 `false`（不补零、不截短、不伪造）。[mdl_kernel_rt.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_kernel_rt.c) 移除 `esp_app_get_elf_sha256()` 调用，改为直接读取 `esp_app_get_description()->app_elf_sha256` 经生产编码器输出；HIL L0 严格 16 位一致性校验零放宽。
  - **离线回归**：新增 [test_k5_9f_app_elf_sha256.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_9f_app_elf_sha256.c)（链接生产 `mdl_app_id.c`，覆盖 K5.9-E 实机摘要 `d02c6890f2e2857b`、前导零 `00050a00010f0009`、`-O2`/`-Os` 易变读取、失败关闭与越界守卫）及 [test_k5_9f_l0_elf_sha256.py](../mdl/tools/harness/test_k5_9f_l0_elf_sha256.py)（验证生产路径已去除 `esp_app_get_elf_sha256`、L0 严格拒收 9 位截断/补零/空串并通过前导零 16 位匹配）。
- **干净源码 `28cef87` 默认目录双配置重建与预检复核（`BUILD_PASS` + `MOCK_PASS`）**：
  - **标准版** `mdl/tests/hil/esp32s31_kernel/build/esp32s31_kernel.bin`（`app_desc.version = "28cef87"`）：`289,456 B`（`282.67 KiB <= 350 KiB`），BIN SHA256 `48cbd8e7d6de15866c9352ab8e591ad857d42f95a6be8c905b67db81e1c6eeb4`，ELF prefix16 `88b69adadb011533`（与嵌入 `app_desc` 32B 摘要逐字节一致）。
  - **SAFE_BOOT 版** `mdl/tests/hil/esp32s31_kernel/build_safe_boot/esp32s31_kernel.bin`（`app_desc.version = "28cef87"`）：`285,568 B`（`278.88 KiB <= 350 KiB`），BIN SHA256 `b00b114c8f69c847a83117c23bc413fc5fc34919bae28ba7bcbbb61a96edf7b0`，ELF prefix16 `de28a8063aaf766a`（与嵌入 `app_desc` 32B 摘要逐字节一致）。
  - **符号/反汇编与安全门控**：两版 ELF 均链接 `mdl_format_elf_sha256_prefix16` 且经 `riscv32-esp-elf-objdump -d` 确认生成真实 `lbu` 运行期加载指令；两版 `mdl_kernel_rt.c.obj` 对 `esp_app_get_elf_sha256` 引用均为 0；14 项静态器件依赖 0 命中；`SAFE_BOOT` `mdl_persist_esp.c.obj` 与 `mdl_kernel_rt.c.obj` 写/擦引用均为 0；三方分区表（`reference` / `build` / `build_safe_boot`）逐字节一致（SHA256 `55aa485f09df5a8a2ff26ff318f32246dfd993ae3cd2d7f004344b37d0517d39`），旧参考固件 `esp32s31_mdl.bin` 原样保留。
  - **全量主机回归与无参三脚本 Dry-Run**：C 主机测试 **19/19 PASS**（含 `test_k5_9f_app_elf_sha256` `-O2` 与 `-Os`）；Python 离线回归 **128/128 PASS**（17 套件）；`backup_flash.ps1`、`flash_kernel_factory.ps1`（自动验过新 `28cef87` SAFE_BOOT SHA256 `b00b114c...`）、`restore_reference_factory.ps1` 无参 Dry-Run 全部 `exit 0 / [DRY-RUN PASS]`。
  - **预检证据刷新**：同步更新 [docs/evidence/preflight_report.json](evidence/preflight_report.json) 与 [docs/evidence/k5_6_safe_boot_audit.json](evidence/k5_6_safe_boot_audit.json)（SHA256 `854331b1ebdf76e219e169df66d2072f0bcb0225b05eca55900ac3b692b6b6c9`，`READY_FOR_BACKUP=true`、`READY_FOR_FLASH=false`、`READY_FOR_L0_HIL=false`）。
- **未验证项**：
  - **`HIL_NOT_RUN_FOR_NEW_BUILD`**：新构建的 `28cef87` 镜像**尚未刷写上板，未在实机 `COM7` 执行 L0–L3 验证**；旧板 K5.9-E（`da2329a`）首次上板 L0 失败证据完整保留于 §41，本轮未接触设备、未读备份、未再次刷写。

## 43. K5.9-G 修正版 SAFE_BOOT 真机 L0 与 RAM 局部验收（2026-12-19）

- COM7 的 factory 刷入 28cef87 的 285568 B 镜像，verify-flash 一致。板端返回 de28a8063aaf766a，L0 17 项通过。三个原应用保留且未运行，Bank 0 seq 3。原始记录在本机 .agents/hil/k59f_20261219_010243/，脱敏摘要见 [实测数据](evidence/k59g_s31_hil_summary.json)。
- 真实 RV32 K01 的 SHA256 与 P2 一致，单次加载后运行 k01 100，fail=0。具名卸载后，watch-e2e 以临时源码自动保存、真实 mock 和物理串口连续 5 次仅加载 RAM。5 个不同 CRC 均读回 RUNNING，耗时 p50 651.577 ms、p95 769.041 ms（线性插值）、最大 793.472 ms。仅此样例与本机，不推及其他业务或平台。
- 最后一次 k01 100 仍 fail=0，卸载后空槽、无待回收项，应用清单、大小和 CRC 不变。未执行完整 L1–L3。L1 中 k01 误要求 cmd_ret=0，真实成功值为正的 p50 周期数，需修改测试判据。

---

## 44. K5.9-H 离线修正 L1 `k01`/`touch_led` 严格判据、失败具名清理与 L1 RV32 模块离线构建（2026-12-19）

- **问题根因（依据 §43 与 [k59g_s31_hil_summary.json](evidence/k59g_s31_hil_summary.json)）**：
  - 真实 `k01_bench/module.c` 在 `fail==0` 时返回正的 `p50` 周期数（如实板输出 `K01_DYN: trials=100 fail=0 cyc(min=184374 p50=185565 p95=185612 max=185616) runs=1` 与 `cmd_ret=185565`），而 `run_hil_l1.py` 原误要求 `cmd_ret=0`；
  - 同步排查 L1 其余指令与模块兼容：原 `touch_led` 仅子串查 `cmd_ret=0` 未校验 `app_touch_led_demo` 正向日志与单行唯一性，`ws2812_fail_v3` 未校验 `-42` / `rolled back`，`baseline_clean_after_l1` 未核查 `deferred_reclaim` 为零，且 `run_l1()` 中途失败时缺少具名 RAM 清理路径导致测试模块残留。
- **离线脚本与工具更新（零固件改动、零 L0/存储边界放松）**：
  - [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)：新增 `validate_k01_command_output()`（严格单行匹配 `K01_DYN:` 与 `cmd_ret=`、校验顺序、`trials == expected_trials`、`fail == 0`、`runs >= 1`、`0 < min <= p50 <= p95 <= max`、`0 < cmd_ret <= 0x7FFFFFFF` 且 `cmd_ret == p50`，拒绝伪成功 `cmd_ret=0`、负值、重复/截断行与 `K01_DYN_ERR:`）及 `validate_touch_led_command_output()`（校验唯一 `[app_touch_led] synced touch -> led.rgb ok` 先于唯一 `cmd_ret=0` 并拒绝 `led.rgb call failed`），接入 `validate_console_command_output()`。
  - [run_hil_l1.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l1.py)：`k01` 与 3 处 `touch_led` 改用严格校验器；`ws2812_fail_v3` 校验 `-42` 且 `rolled back`；结束基线增检 `deferred_reclaim.pending == 0` 且 `in_slot_retiring == 0`；新增异常路径具名 RAM-only 清理 `_named_cleanup_on_failure()`（仅按逆依赖序 `app_touch_led -> gt1151_touch -> ws2812_drv -> k01_bench` 调用 `mdlc_unload`，严禁空名全卸与 `--forget`，清理结果与 `mdl_store` 不变状态记入 `raw_logs["cleanup_on_failure"]`，清理失败与主失败一并暴露不静默吞没）。
  - 新增可复现离线构建器 [build_l1_rv32_modules.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/build_l1_rv32_modules.py)：离线调用 `MdlHarness.check(..., target="esp32s31", run_mock=False)` 编译打包全部 6 个 L1 RV32 `.mdl` 并逐一校验 `MDL0` 魔数、`ABI=10`、`arch=2 (RV32)`、载荷 CRC32、内嵌 `MDL_MODULE_NAME` 与 `MDL_MODULE_COMMAND`，输出 `l1_modules_manifest.json`。
  - 对齐 [test_k5_6e_hil_scripts.py](../mdl/tools/harness/test_k5_6e_hil_scripts.py) 行为孪生体输出至真实模块格式，新增 [test_k5_9h_l1_k01_and_cleanup.py](../mdl/tools/harness/test_k5_9h_l1_k01_and_cleanup.py)（6 组反例与清理回归）。
- **离线验证结果（`MOCK_PASS` + `RV32_MODULES_BUILD_PASS`）**：
  - 实跑 `build_l1_rv32_modules.py` 至临时目录，全部 **6/6 L1 RV32 模块编译打包校验 PASS**：`k01_bench.mdl`（`2334B`, `0xD2B1EAB8`, `bf0e235bf1d5`，与 P1/P2/K5.9-G 一致）、`ws2812_drv.mdl`（`1268B`, `0xB34E82A0`）、`gt1151_touch.mdl`（`1466B`, `0x7EA8CD08`）、`app_touch_led_demo.mdl`（`1348B`, `0xEC5F4F26`, `name=app_touch_led`）、`ws2812_rgb_order_drv.mdl`（`1088B`, `0xA92D3FD8`, `name=ws2812_drv`）、`ws2812_fail_v3.mdl`（`456B`, `0x61D35E81`, `name=ws2812_drv`）。
  - 新增 [test_k5_9h_l1_k01_and_cleanup.py](../mdl/tools/harness/test_k5_9h_l1_k01_and_cleanup.py) **6/6 PASS**（覆盖 K5.9-G 实板 `before`/`after` 原串通过、19 类 K01 反例拒收、7 类 `touch_led` 反例拒收、L1 `k01` 与驱动链失败后具名逆序清理与错误暴露、6 模块源码宏与二进制头反例）。
  - 全量 Harness Python 离线回归：**134/134 PASS**（18 套件，含 `test_k5_6e_hil_scripts` 与 `test_k5_7e_hil_bytestream_sim` 全链 L0–L3 模拟通过）。
- **未验证项**：
  - **`HIL_L1_NOT_RUN_ON_BOARD`**：本轮严格离线，未连接设备、未刷写、未在实板 `COM7` 执行修正后的完整 L1–L3（§43 仅验证过 `28cef87` 的 L0 与 `k01_bench` 局部加载，完整 L1 驱动热替换与失败回滚仍待授权实板运行）。

---

## 45. K5.9-H 实板 L0/L1 独立复核结果与限制补录（2026-12-19，据 Codex 复核记录）

- **实板验收记录（`dc16bdb`、`COM7`、`SAFE_BOOT` `de28a8063aaf766a`，`run_id=hil-20261218T172122Z-8c5c0f5f`）**：
  - 独立复核 `dc16bdb` 离线单测 6/6 及 6 个 RV32 L1 模块离线构建通过后，Codex 在实板 `COM7` 执行 L0 与完整 L1，结果 **L0 17/17 PASS、L1 25/25 PASS**。
  - **关键实板事实**：`k01 100` `fail=0`；`led.rgb` 完成动态驱动热替换 `1.0 gen3 → 1.1 gen7`；`input.touch 1.0` 注册成功；`app_touch_led` 三次服务调用（V1、V2 句柄刷新、V3 `-42` 初始化失败回滚后）全部成功；具名卸载后 `slots`/`services` 为空、`rpc_pool.in_use=0`、`deferred_reclaim.pending=0`、`Bank 0 seq 3` 三个既有持久化用户应用 CRC 不变、`uptime` 连续。
  - **原始实板证据位置**：本机 `.agents/hil/k59h_01`（不入 Git，本轮未读取）。
- **明确限制与未验证范围**：
  - 本次 L1 通过**未验证**物理 WS2812 灯珠肉眼色彩、GT1151 触摸坐标精度、千轮长稳（RAM 1000 轮）及硬件隔离/异常恢复（L2/L3）。

---

## 46. K5.9-I 独立非破坏性 RAM 1000 轮验收入口与离线正反回归（2026-12-19）

- **架构边界与 L2 隔离**：
  - 现有 [run_hil_l2.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2.py) 含 `k1_hang_init`/`k1_hang_cmd` 看门狗故障注入，本轮**不运行、不修改、不降低其任何门槛**。
  - 新增完全独立的非破坏性长稳验收入口 [run_hil_ram1000.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_ram1000.py)，复用 [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py) 证据链校验（`require_prior_stage(..., "L1")`）与严格 `validate_k01_command_output()`，并复用 [build_l1_rv32_modules.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/build_l1_rv32_modules.py) 校验 `k01_bench.mdl` 二进制头与载荷 CRC32。
- **门控、执行与防假通过设计**：
  - **前置门控（HIL 模式下串口打开前失败关闭）**：必须提供同设备 `MAC`、同固件 `app_elf_sha256`、同 `run_id` 且 `mode="HIL"` 的通过态 `hil_l1_report.json`（严格拒收 `MOCK` 证据）；默认 `--rounds 1000`，`--rounds < 1000` 未显式加 `--allow-short-run` 直接退出码 `2` 拒跑；首轮前核验实机 `safe_boot=true`/`auto_restore=false`/`persist_write=false`、空槽、零服务/零 `rpc_pool.in_use`/零 `deferred_reclaim.pending` 及 `persist_bank`/`persisted_modules` CRC 与 L1 逐项一致。
  - **每轮闭环与断点证据**：每轮仅执行 RAM-only `mdlc_load(k01_bench, persist=False)` → `k01` 严格校验（`trials`、`fail=0`、单调正周期、`cmd_ret == p50 > 0`）→ 具名 RAM 卸载 `mdlc_unload("k01_bench")`（禁止空名全卸与 `--forget`）；逐轮流式落盘 `ram1000_rounds.jsonl`（供独立重算 `min/p50/p95/p99/max`），定期原子写入进度断点 `ram1000_checkpoint.json` 并探测 `uptime_ms` 单调性、槽位/资源零残留、堆水位与 `mdl_store` CRC 一致性。
  - **首错即停与单轮具名清理**：任意轮失败立即终止（不进入下一轮），若本轮已加载则仅按名卸载 `k01_bench`，记录 `cleanup_on_failure` 并校验残余槽位与 `mdl_store` 不变；缺失指标一律显式标 `"UNVERIFIED"` 并判失败。
  - **严格验收口径**：`hil_1000_accepted` 仅在 `mode == "HIL"`、`completed_rounds >= 1000`、`failed_rounds == 0` 且全项核查通过时为 `true`（`acceptance_verdict="HIL_1000_PASS"`）；短跑永不计作 1000 轮（`HIL_SHORT_RUN_NOT_1000`），模拟永不冒充 HIL（`MOCK_1000_NOT_HIL` / `MOCK_SHORT_RUN_NOT_HIL`）。
- **获授权后可复现真机命令（本轮严禁执行）**：
  ```powershell
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_ram1000.py `
    --port COM7 --baud 921600 --rounds 1000 --k01-trials 100 --checkpoint-every 50 `
    --run-id <L1_RUN_ID> --device-mac <DEVICE_MAC> --expected-elf-sha256 de28a8063aaf766a `
    --modules-dir <BUILT_L1_RV32_DIR> --evidence-dir <L1_EVIDENCE_DIR>
  ```
- **离线验证结果（`MOCK_PASS`）**：
  - 新增 [test_k5_9i_ram1000.py](../mdl/tools/harness/test_k5_9i_ram1000.py) **6/6 PASS**：覆盖串口前门控（缺 L1、MOCK 冒充 HIL、身份失配、短跑无确认）、轮前设备门控（非 `SAFE_BOOT`/非空槽/存储 CRC 漂移/未净延迟回收）、完整 1000 轮离线模拟（1000 行 JSONL 独立重算分位数、`MOCK_1000_NOT_HIL` 绝不冒充 HIL）、HIL 短跑绝不计 1000 轮（`HIL_SHORT_RUN_NOT_1000`）、第 3 轮 K01 失败与第 2 轮加载失败首错即停与单轮具名清理、以及板卡复位/堆泄漏/缺指标标 `UNVERIFIED`/中途存储篡改反例。
  - 全量 Harness Python 离线回归：**140/140 PASS**（19 套件）。
- **未验证项**：
  - **`HIL_RAM1000_NOT_RUN_ON_BOARD`**：本轮严格离线，未连接或操作 `COM7`、未执行真机 RAM 1000 轮长稳、未触碰固件、旧应用、L2 或 `.agents/`。

---

## 47. K5.9-I 实板 RAM 1000 轮独立复核结果与局限补录（2026-12-19，据 Codex 复核记录）

- **实板验收记录（`60b2965`、`COM7`、`SAFE_BOOT` `de28a8063aaf766a`，沿用 L1 `hil-20261218T172122Z-8c5c0f5f`）**：
  - 独立复核 `60b2965` 离线单测 **6/6 PASS** 后，Codex 于 `2026-12-18 17:33:57–17:45:01 UTC` 在实板 `COM7`（`921600 baud`）完成 1000 轮 RAM `k01_bench`（每轮 `100 trials`）热加载/计算/卸载：**1000/1000 PASS、失败 0、12/12 检查通过**。
  - **独立重算 JSONL 延迟分位**：上位机加载 `p50/p95 = 232.986 / 278.851 ms`，整轮 `p50/p95 = 653.214 / 698.525 ms`，最大 `716.679 ms`。
  - **资源与持久化一致性**：首轮及每 25 轮共 41 个检查点 `uptime_ms` 与心跳单调递增；7 项堆指标与首尾完全一致（显式 `--max-heap-drift-bytes 0`）；资源全部回归基线；三个既有持久化用户应用 CRC 不变。
  - **本机原始证据**：`.agents/hil/k59h_01/ram1000_rounds.jsonl`（SHA256 `16831c634b9ecb241b3be42468291487dcbec97a3d91e617bf40d9797858a445`，不入 Git，本轮未读取）。
- **明确局限**：
  - 本次实板千轮结果**仅代表 RAM `k01_bench` 单工作负载**，**不代表 L2（IRQ/RPC/看门狗）、物理外设驱动精度或跨运行时（LuaTOS/MicroPython）基准**。

---

## 48. K5.9-J 独立可逆 L2 IRQ/RPC 验收入口与离线正反回归（2026-12-19）

- **架构边界与原 L2 隔离**：
  - 现有 [run_hil_l2.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2.py) 混合了 `k1_hang_init`/`k1_hang_cmd` 看门狗注入且原判据仅做 `TIMER > 0` 与 `cmd_ret` 子串匹配；本轮**原样保留 `run_hil_l2.py` 及其门槛不做修改**。
  - 新增独立可逆 L2 IRQ/RPC 验收入口 [run_hil_l2_irq_rpc.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2_irq_rpc.py)，复用 [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py) 证据链门控与严格 `validate_touch_led_command_output()`，以及 [build_l1_rv32_modules.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/build_l1_rv32_modules.py) RV32 头与载荷 CRC32 校验。
- **门控、诚实证据口径与防伪判设计**：
  - **串口前失败关闭门控**：强制校验同设备 MAC、同固件 `app_elf_sha256`、同 `run_id` 且 `mode="HIL"` 的 L1 报告（拒收 `MOCK` 证据）、L1 持久化快照、3 个 RV32 `.mdl` 二进制头，以及有界参数（`--rpc-rounds` `1..200`、`--irq-wait-s` `0.05..10.0`）。
  - **加载前实机门控**：要求只读 `SAFE_BOOT`（`safe_boot=true`、`auto_restore=false`、`persist_write=false`）、空槽/零服务/零 `rpc_pool.in_use`/零 `deferred_reclaim`/零活跃 IRQ 路由（`0 active IRQ routes`），且 `mdl_store` 与 L1 逐项一致。
  - **严格白名单与非破坏性执行**：仅允许以 RAM-only（`persist=False`）加载 `ws2812_drv`、`gt1151_touch`、`app_touch_led_demo` 三模块（**绝不加载 `k1_hang_*`、`k1_fault_*` 或任何持久化模块**），执行有限次 `touch_led` 并逐次严格解析输出。
  - **真实 IRQ / 下半部 / RPC / GDMA 证据（缺失标 `UNVERIFIED`、不伪判）**：
    - `irqs` 严格按固件 `mdl_irq_esp_print()` 实机格式解析（含 `deliv=`/`merged=`/`drop=` 及 `hw_isr`/`task`/`sim` 来源拆分），截断或缺字段一律标 `UNVERIFIED` 并失败。
    - **`TIMER` IRQ（必须实证）**：要求 `gt1151_touch` 50 Hz GPTimer 路由（`param=20000`）`hw_isr` 增量 `> 0`、`task == 0`、`sim == 0`，路由 `deliv` 增量 `> 0` 且 `slots[gt1151_touch].events.delivered` 增量 `> 0`（同时证实顶半部与 `module_event()` 下半部）。
    - **`RMT_TX` IRQ（按实记录、绝不伪判）**：若挂载 `RMT_TX` 路由则严格核查 `hw_isr` 增量、来源及下半部；对未改动的 `ws2812_drv.mdl`（调用同步 `pulse_tx(..., rmt_irq_ch=-1)`、未调 `attach_rmt_tx`，实机无 `RMT_TX` 路由），显式标 `UNVERIFIED_NO_RMT_TX_ROUTE_ATTACHED` 并记入 `unverified_items`。
    - **`GDMA` IRQ（防误增 + 显式未验证）**：核查非 DMA RMT 路径（`flags.with_dma=0`）下 `GDMA` 计数为 0（`not_falsely_incremented=true`），并显式标 `UNVERIFIED_NON_DMA_PATH`。
    - **`RPC`（必须实证）**：核查 `rpc_pool.total` 增量 `>= 2 * rpc_rounds`（每次 `touch_led` 调 `input.touch` + `led.rgb`）、`in_use == 0`、`late`/`exhausted` 增量为 0。
  - **首错即停与逆序按名清理**：任意步出错立即终止，仅按逆依赖序 `app_touch_led -> gt1151_touch -> ws2812_drv` 具名卸载本次已加载模块（严禁空名全卸与 `--forget`），复核 `0 active IRQ routes`、空槽/零服务/零延迟回收、`uptime_ms` 单调、堆水位与 `mdl_store` CRC 不变；`MOCK` 产出 `MOCK_L2_IRQ_RPC_NOT_HIL` 绝不冒充 HIL。
- **实板引脚与外设风险说明（ESP32-S31-Korvo-1_V1.0）**：
  - `ws2812_drv`：申请 `MDL_RES_GPIO(0)` = **GPIO37**（RMT TX 10 MHz 非 DMA 发出 24-bit WS2812B GRB 脉冲，初始化及每次 `touch_led` 均翻转 GPIO37 / 驱动板载 RGB LED，卸载调用 `gpio_reset_pin` 复位）。
  - `gt1151_touch`：申请 `MDL_RES_I2C(0)` = **I2C0（SDA=GPIO0, SCL=GPIO1）** 探测/轮询地址 `0x14`，并注册 50 Hz GPTimer 硬件中断（20 ms 周期，下半部触发 I2C0 事务；未接触摸屏时 NACK 非致命，但加载期间 I2C0 存在周期总线活动，卸载后停表并释放）。
  - `app_touch_led_demo`：无硬件引脚声明（纯 K2 RPC 消费者）。UART0（GPIO58/59 硬占用）、Flash/PSRAM 与只读 `mdl_store` 不受修改。
- **获授权后可复现真机命令（本轮严禁执行）**：
  ```powershell
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2_irq_rpc.py `
    --port COM7 --baud 921600 --rpc-rounds 20 --irq-wait-s 0.35 `
    --run-id <L1_RUN_ID> --device-mac <DEVICE_MAC> --expected-elf-sha256 de28a8063aaf766a `
    --modules-dir <BUILT_L1_RV32_DIR> --evidence-dir <L1_EVIDENCE_DIR>
  ```
- **离线验证结果（`MOCK_PASS`）**：
  - 新增 [test_k5_9j_l2_irq_rpc.py](../mdl/tools/harness/test_k5_9j_l2_irq_rpc.py) **7/7 PASS**：覆盖串口前门控（越界参数、缺/MOCK/身份失配 L1、坏头 `.mdl` 零串口打开）、加载前实机门控（非 `SAFE_BOOT`/残留槽或 IRQ/存储漂移）、贴合实机 L1 三模块的离线正例（`TIMER` 顶+下半部与 RPC 通过、`RMT_TX`/`GDMA` 诚实标未验证、`MOCK_L2_IRQ_RPC_NOT_HIL`）、带 `RMT_TX` 路由正反例、11 类防伪判反例（停滞 `hw_isr`、`task`/`sim` 假中断、零下半部、缺 `events` 标 `UNVERIFIED`、截断 `irqs`、误增 `GDMA`、RPC 增量不足/耗尽、卸载后 IRQ 泄漏）、第 3 次 `touch_led` 与第 2 个模块加载失败的首错即停与逆序按名清理，以及 AST 静态安全边界与原 `run_hil_l2.py` 完好性检查。
  - 全量 Harness Python 离线回归：**147/147 PASS**（20 套件）。
- **未验证项**：
  - **`HIL_L2_IRQ_RPC_NOT_RUN_ON_BOARD`**：本轮严格离线，未连接或操作 `COM7`、未在实板执行可逆 L2 IRQ/RPC，亦未触碰固件、旧应用、原 `run_hil_l2.py` 或 `.agents/`。
  - **结构性未验证边界**：`rmt_tx_hw_irq_route`（当前未改动的 `ws2812_drv.mdl` 走同步 `rmt_irq_ch=-1` 未挂 `attach_rmt_tx`）、`gdma_hw_irq_completion`（RMT 非 DMA 模式）、`gpio_hw_irq_route`、物理 RGB 色彩与触摸精度、L2 看门狗 hang 注入恢复及 L3 故障隔离恢复。

---

## 49. K5.9-J 离线复核与 COM7 实板阻塞记录补录（2026-12-19，据 Codex 复核记录）

- **离线复核通过（`77ce0d0`）**：独立单测 **7/7 PASS**，复核 L1 门控、三模块白名单、`persist=False`、`touch_led` 严格判据与逆序具名卸载；确认原 `ws2812_drv` 未挂 `RMT_TX` 路由，不计为 RMT 完成中断验证。
- **COM7 实板受阻（无真机通过结论）**：Codex 于 `10:52` 读取 `COM7`，CP210x 序列号匹配，但主机待机恢复后三次 `json` 查询均返回空，无法确认实时运行固件，未执行模块加载、未触发复位；**K5.9-J 尚无真机通过结论**。

---

## 50. K5.9-K 独立动态 RMT TX 完成中断验证模块与可逆入口（2026-12-19）

- **现有 `SAFE_BOOT` ABI 可达性核查（零宿主改动）**：
  - 核查已构建并刷入的 `28cef87` `SAFE_BOOT` 符号表 [esp32s31_kernel.map](../mdl/tests/hil/esp32s31_kernel/build_safe_boot/esp32s31_kernel.map) 与宿主源码：`mdl_irq_api_t.attach_rmt_tx_done`（`.text.api_attach_rmt_tx_done`、`mdl_irq_router_attach_rmt_tx @ 0x40011e2c`）、`mdl_irq_esp_notify_rmt_tx_done_isr @ 0x2f0025e2`（IRAM）、`mdl_bus_api_t.pulse_tx(..., rmt_irq_ch=0)` 与 `module_event()` 分发链路均已存在于现役 `SAFE_BOOT` ABI 中，100% 可达，无需改动宿主固件、原 `ws2812_drv` 或 L1/L2/J 脚本。
- **独立最小 RV32 测试模块**：
  - 新增 [mdl/tests/modules/rmt_irq_probe/module.c](../mdl/tests/modules/rmt_irq_probe/module.c)（`MDL_MODULE_NAME("rmt_irq_probe")`、`MDL_MODULE_COMMAND("rmt_probe")`、`MDL_MODULE_RESOURCES(MDL_RES_GPIO(0))`、`MDL_MODULE_EVENTS(8, 50)`）：
    - `module_init()` 仅调用 `attach_rmt_tx_done(0, MDL_IRQ_BP_DROP_NEWEST, 8)`，**零波形发送**，提供加载后 `t0` 零触发基线。
    - **仅在显式命令** `rmt_probe tx [1..8]` 时经 `pulse_tx` 发送有限 24-symbol 全零 WS2812B 熄灯波形（`R=0, G=0, B=0`，10 MHz 300ns/900ns + 320us 低电平锁存，`rmt_irq_ch=0`）。
    - `module_event()` 仅对 `evt->source == MDL_EVT_SRC_RMT_TX_DONE && evt->id == 0` 递增模块下半部计数 `bh` 并记录 `syms`，其余事件记入 `bh_other`；只读命令 `rmt_probe stat` 输出 `route`/`tx_ok`/`tx_err`/`bh`/`bh_other`/`syms`/`isr`/`task`/`sim`/`deliv`/`drop`。
- **独立可逆验证入口（零改动原驱动/宿主/L1/L2/J）**：
  - 新增 [run_hil_l2_rmt_irq.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2_rmt_irq.py)（支持 `--build-only` 离线编译打包）：
    - 沿用 J 的串口前失败关闭门控（同设备 MAC、同固件 `app_elf_sha256`、同 `run_id` 的 `mode="HIL"` L1 报告、L1 持久化快照、有界 `--tx-rounds` `1..32` 与 `verify_probe_mdl_binary` 强校验 `evt_off > 0`/`evt_queue_depth > 0`/`res_count >= 1`）及加载前只读 `SAFE_BOOT`/空槽/零 IRQ/`mdl_store` 门控。
    - 仅允许 RAM-only（`persist=False`）加载 `rmt_irq_probe`；核验 `t0` 零触发基线后执行有界 `rmt_probe tx 1` 循环（首错即停），再跨 `irqs`、`rmt_probe stat` 与 `json` 严格互证：同一 `(route_id, slot, gen, param=0)` 下 `hw_isr_delta == fired_delta == router_deliv_delta == slot_events_delivered_delta == module_bh_delta == tx_rounds`、`task == 0`、`sim == 0`、`bh_other == 0`、`syms > 0`、零误报 `GDMA`（显式标 `UNVERIFIED_NON_DMA_PATH`）。
    - 具名卸载 `rmt_irq_probe`（严禁空名全卸与 `--forget`），复核 `0 active IRQ routes`、空槽/服务/延迟回收、`uptime_ms` 单调、堆水位与 `mdl_store` CRC 不变；`MOCK` 产出 `MOCK_L2_RMT_IRQ_NOT_HIL` 绝不冒充 HIL。
- **实板引脚与外设风险说明（ESP32-S31-Korvo-1_V1.0）**：
  - 仅申请 `MDL_RES_GPIO(0)` = **GPIO37**（RMT TX 10 MHz 非 DMA），且仅在显式 `rmt_probe tx` 命令时发送 24-bit 全零熄灯波形（驱动板载 RGB LED 熄灭，无高电流点亮，无 I2C/SPI/UART/GDMA 活动）；卸载后关闭 RMT 通道、解绑 ISR 与路由并释放 GPIO37；UART0（GPIO58/59）、Flash/PSRAM 与只读 `mdl_store` 不受修改。
- **获授权后可复现离线构建与真机命令（本轮严禁执行真机命令）**：
  ```powershell
  # 1. 离线构建并校验 RV32 模块（零串口）
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2_rmt_irq.py `
    --build-only --modules-dir <RV32_MODULES_DIR>

  # 2. 获授权且 COM7 恢复响应后执行可逆真机验收
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_l2_rmt_irq.py `
    --port COM7 --baud 921600 --tx-rounds 8 --irq-wait-s 0.15 `
    --run-id <L1_RUN_ID> --device-mac <DEVICE_MAC> --expected-elf-sha256 de28a8063aaf766a `
    --modules-dir <RV32_MODULES_DIR> --evidence-dir <L1_EVIDENCE_DIR>
  ```
- **离线构建与测试结果（`RV32_MODULE_BUILD_PASS` + `MOCK_PASS`）**：
  - 真实 `riscv32-esp-elf-gcc`（esp-15.2.0）离线编译打包 `rmt_irq_probe.mdl` 通过：`3210 B`、载荷 CRC32 `0x72E71067`、SHA256 前缀 `5f95e5a2099d`、`evt_off=392`、`res_count=1`、`ABI=10`、`arch=2 (RV32)`。
  - 新增 [test_k5_9k_rmt_tx_irq.py](../mdl/tools/harness/test_k5_9k_rmt_tx_irq.py) **7/7 PASS**（源码零 init 发波契约与二进制头校验、串口前门控、加载前门控、离线端到端正例、14 类防伪判反例、第 3 次 `tx` 首错即停与具名清理、AST 静态安全与原 `ws2812_drv` 完好性检查）。
  - 全量 Harness Python 离线回归：**154/154 PASS**（21 套件）。
- **未验证项**：
  - **`HIL_L2_RMT_IRQ_NOT_RUN_ON_BOARD`**：本轮严格离线，未连接或操作 `COM7`、未在实板执行 `rmt_irq_probe`；且 §49 记录 `COM7` 待机恢复后无响应，K5.9-J 与 K5.9-K 均尚无真机通过结论。
  - **结构性未验证范围**：`gdma_hw_irq_completion`（RMT 非 DMA 模式）、`gpio_hw_irq_route`、物理灯珠光学确认、L2 看门狗 hang 注入与 L3 故障隔离恢复。

---

## 51. K5.9-J / K5.9-K 实板验收证据与限制补录（2026-12-19，据 Codex 复核记录）

- **复核与实板前置（`783d749`、`COM7`、`SAFE_BOOT de28a8063aaf766a`，`run_id=hil-20261219T031213Z-ae4fa6d0`）**：
  - 独立单测 **7/7 PASS**，RV32 `rmt_irq_probe.mdl` `3210 B`（SHA256 `5f95e5a2099d…`、`evt_off=392`）。
  - `COM7` 恢复且 `uptime` 已变化，Codex 重新执行 **L0 17/17 PASS**、**L1 25/25 PASS**。
- **K5.9-J 实板通过**：`20/20 touch_led`，`RPC +40` 且零 `late/exhausted`；`TIMER` 同路由 ISR/投递/槽位各 `+246` 无丢失。
- **K5.9-K 实板通过**：独立熄灯探针 `10/10`，`RMT_TX` 同一路由 ISR、投递、槽位、模块 `bh` 各 `+10`，`task/sim/drop=0`。
- **一致性与证据路径**：两项首尾堆一致，卸载后 `0` 路由、空槽空服务，三个既有用户应用 CRC 不变；本机原始证据 `.agents/hil/k59jk_01`（不入 Git，本轮未读取）。
- **明确限制**：本次通过**未证明 GDMA、GPIO IRQ、物理灯色/触摸效果、故障恢复或完整 L2**。

---

## 52. K5.9-L 串口短回复固定等待根因消除与同板 K01 RAM A/B 测速框架（2026-12-19）

- **根因核实**：
  - [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py) 原 `SerialKernelSession` 配置 `ser.timeout = 0.2`（`200 ms`），且 `console_cmd()` 与 `_read_next_mdlc_frame()` 均直接调用 `read(4096)`；由于 MDLC `RESP_OK`（`13–40 B`）及文本控制台短回复均 `< 4096 B`，`pyserial` 每次读都等满 `200 ms` 才返回，致使 K01 千轮上位机加载 `p50=233 ms`、单轮 3 次交换（`load`/`k01`/`unload`）平白多出约 `600 ms` 固定等待。
- **自适应读路径改造与原路径保留（零固件/原应用改动）**：
  - [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)：`ByteStreamKernelSession` 与 `SerialKernelSession` 新增 `read_mode={"adaptive","legacy"}`（默认 `"adaptive"`，保留 `"legacy"` 原 `read(4096)` + `ser.timeout=0.2` 供同板 A/B）：
    - `adaptive` 模式下，当 `in_waiting > 0` 时立即 `read(min(in_waiting, 4096))` 排空；当 `in_waiting == 0` 时以 `min(0.01s, remaining)` 有界阻塞 `read(1)` 休眠等待首字节到达后立即排空余量，消除 `200 ms` 固定等待、保护绝对超时且杜绝 CPU 忙等（对非阻塞假流亦保底短睡）。
    - 文本提示符检测升级为字节级行首严格匹配 `_ends_with_console_prompt()`（仅认 `b"> "` 或 `b"\n> "` 结尾），杜绝增量读中被行中 `->`/`-> `/`a > `、拆包 `\r\n>` 或日志内 `\n> text\r\n` 伪匹配截断，并避免多字节 UTF-8 跨块损坏。
    - 完整保留分片、混合异步日志、粘包尾帧、短读、CRC32 异常（`FrameCrcError`）与 `open()` 前 `DTR=False`/`RTS=False`；记录 `last_mdlc_timing` / `last_console_timing`（含 `tx_write_flush_ms`/`rx_wait_ms`/`read_calls`）。
  - [run_hil_ram1000.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_ram1000.py)：向后兼容新增 `--read-mode {adaptive,legacy}` 与可选隔离输出 `--out-dir`。
  - 新增独立同板 K01 RAM A/B 测速脚本 [run_hil_k01_load_ab.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_k01_load_ab.py)：只读校验 `--evidence-dir` 内 L1 证据，每次运行自动创建唯一隔离目录 `--out-dir/ab_<UTC>_<id>/{legacy,adaptive}/rounds.jsonl` 与 `k01_load_ab_report.json`；严格区分三类耗时：
    1. **传输与上位机加载往返**（`host_load_ms = host_tx_write_flush_ms + host_rx_wait_ms`，并附理论最小线传 `theoretical_min_wire_ms`）；
    2. **板端重定位+初始化**（`board_load_us` / `board_load_ms`，直读实机 `slots[k01_bench].load_us`，缺失标 `UNVERIFIED`）；
    3. **保存到生效**（显式标 `NOT_MEASURED_IN_RAM_LOAD_AB`，严禁与 RAM 加载混为一谈）。
- **供 Codex 复现的同板 K01 RAM A/B 真机命令（每次隔离输出、不覆盖原 L1/千轮证据，本轮严禁执行）**：
  ```powershell
  # 1. 同板 A/B（legacy vs adaptive，每臂 20 轮，隔离输出至新子目录）
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_k01_load_ab.py `
    --port COM7 --baud 921600 --rounds 20 --k01-trials 100 `
    --run-id hil-20261219T031213Z-ae4fa6d0 --device-mac <DEVICE_MAC> --expected-elf-sha256 de28a8063aaf766a `
    --modules-dir <BUILT_L1_RV32_DIR> --evidence-dir <L1_EVIDENCE_DIR> `
    --out-dir <ISOLATED_AB_OUT_DIR>

  # 2. 可选：以 adaptive 模式在独立目录复跑 RAM 1000 轮长稳
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_ram1000.py `
    --port COM7 --baud 921600 --rounds 1000 --k01-trials 100 --checkpoint-every 50 `
    --read-mode adaptive --run-id hil-20261219T031213Z-ae4fa6d0 `
    --device-mac <DEVICE_MAC> --expected-elf-sha256 de28a8063aaf766a `
    --modules-dir <BUILT_L1_RV32_DIR> --evidence-dir <L1_EVIDENCE_DIR> `
    --out-dir <ISOLATED_RAM1000_ADAPTIVE_DIR>
  ```
- **离线验证结果（`MOCK_PASS`）**：
  - 新增 [test_k5_9l_serial_read_speed.py](../mdl/tools/harness/test_k5_9l_serial_read_speed.py) **8/8 PASS**：覆盖仿真 `pyserial` 阻塞平铺短回复（复现 `legacy` `>=180ms` 固定等待与 `adaptive` `<90ms` 提速及零忙等）、逐字节延迟流（含 `->` 与多字节 UTF-8 拆包）、绝对超时不超到 200ms 与阻塞/非阻塞防忙等、混合日志+粘包尾帧+短读+CRC32 损坏抛 `FrameCrcError`、提示符伪匹配反例、双模式 `DTR/RTS=False` 先于 `open()`、A/B 隔离目录与三口径分离，以及 CLI 串口前失败关闭门控。
  - 全量 Harness Python 离线回归：**162/162 PASS**（22 套件）。
- **未验证项**：
  - **`HIL_K01_LOAD_AB_NOT_RUN_ON_BOARD`**：本轮严格离线，未在 `COM7` 实板执行 `legacy` vs `adaptive` 同板 A/B 测速，亦未测量 `watch-e2e` 端到端保存到生效延迟。

---

## 53. K5.9-L 实板 A/B 测速数据补录与 K5.9-L1 自适应文本提示符误截断返修（2026-12-19）

- **K5.9-L 实板同板 A/B 数据与限制补录（`8b4eb2b`，据 Codex 复核记录）**：
  - `8b4eb2b` 离线单测 **8/8 PASS**。
  - Codex 在实板 `COM7`（`SAFE_BOOT de28a8063aaf766a`，`921600 baud`，`K01` CRC `0xD2B1EAB8`）完成 `legacy` / `adaptive` 各 **50 轮**隔离 A/B 实测（全部 50/50 + 50/50 成功；卸载、存储 CRC、`uptime` 均正常；本机证据 `.agents/hil/k59l/ab_20261219T032554Z_4348d3a9`，不入 Git，本轮未读取）。
  - **独立重算原始 JSONL 串口主机加载耗时**：
    - `legacy`：`p50 = 232.8065 ms`，`p95 = 279.3313 ms`；
    - `adaptive`：`p50 = 30.2075 ms`，`p95 = 71.01825 ms`（消除 `200 ms` 固定等待，主机串口加载 p50 缩短约 `202.6 ms`）。
  - **明确限制**：该提速**仅为上位机串口读等待消除**，**非保存生效（`watch-e2e`）或 MCU 板端加载提速**。
- **K5.9-L1 退修根因与精准修复（仅修自适应文本提示符误截断，保留 `legacy` A/B 与 MDLC）**：
  - **退修复现问题**：原 `adaptive` 路径在 `console_cmd()` 中一旦 `raw_buf` 结尾命中 `b"\n> "` 即立即 `break`；当流逐字节弹出或恰好在伪提示符空格后短暂停顿时（如 `b"line\r\n> fake log\r\ncmd_ret=0\r\n> "`），在读完 `b"line\r\n> "` 后提前退出，截断并残留后续真实响应。
  - **两级消歧修复**（[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)）：
    1. **零延迟排空**：只要 `in_waiting > 0`（后续字节已到达）绝不提前退出，直接继续消费。
    2. **Tier-1 命令完成语义优先**：新增 `_console_reply_semantically_complete(cmd, raw_buf)`，按 `esp32s31_kernel/main/app_main.c` 真实协议逐命令校验完成语义（如 `json` 需合法 JSON dict、`slots`/`mem`/`services`/`irqs`/`hb` 需各自汇总行、`k01`/`touch_led`/`rmt_probe` 及通用模块命令需各自标记与 `cmd_ret=<int>` 或 `unknown command: <verb>`）；命中即零额外等待立即返回，保持 `adaptive` 低延迟。
    3. **Tier-2 有界短静默确认**：对未能由 Tier-1 消歧的提示符（伪提示符在日志中、裸提示 `""`、非标准错误回复 `not supported\r\n> `）启动有界短静默窗口 `prompt_quiet_s`（默认 `20 ms`，钳制于绝对 `deadline` 内，严禁重引入 `200 ms` 整包等待），窗口内只要收到任意后续字节即取消静默并继续消费至完成，确认静默后才返回且零字节残留。
  - **明确协议极限**：因文本 UART 控制台与任意 `host->log()` 共用非成帧字节流并以裸 `> ` 结尾，若模块打印行首 `> ` 后静默超过 `prompt_quiet_s`（默认 `20 ms`）再继续输出，或恶意伪造某命令完整终止特征加 `\r\n> ` 并保持静默，非成帧文本读端无法在不拖慢所有响应的前提下进一步区分；严格抗伪造边界归属二进制成帧协议 MDLC（`MDLC` + 长度 + CRC32）。
- **离线正反回归验证结果（`MOCK_PASS`）**：
  - [test_k5_9l_serial_read_speed.py](../mdl/tools/harness/test_k5_9l_serial_read_speed.py) 扩展至 **10/10 PASS**：新增 T09/T10 完整复现 Codex 逐字节 `in_waiting=1` 与无 `in_waiting` 逐字节场景、空格后 10 ms 短暂停顿、伪提示符嵌入 `json`/`k01`/`touch_led` 合法日志、裸提示 `""`（含静默与迟到尾行）、非标准错误回复与无提示超时、协议极限边界，并逐项断言流内零残留字节，同时保留全部 `legacy` A/B 与 MDLC 回归。
  - 全量 Harness Python 离线回归：**164/164 PASS**（22 套件）。
- **未验证项**：
  - **`HIL_K5_9L1_NOT_RETESTED_ON_BOARD`**：K5.9-L1 返修补丁严格离线验证，尚未在实板 `COM7` 复跑；K5.9-L 实板 A/B 数据系基于 `8b4eb2b` 测得（其 `legacy` A/B 与 MDLC 路径未变动）。

---

## 54. K5.9-L1 实板复测补录（2026-12-19，据 Codex 复核记录）

- **离线复核与实板复测通过（`249b112`、`COM7`）**：
  - 独立单测 **10/10 PASS**，独立逐字节复现原例、带日志例、裸提示均完整且无残留（确认语义不明提示仍存在 `20 ms` 静默窗口协议歧义）。
  - Codex 在同设备固件复测 `legacy`/`adaptive` 各 **20/20** 全通过（本机证据 `.agents/hil/k59l1/ab_20261219T033711Z_e53279ed`，不入 Git，本轮未读取）：
    - 串口主机加载 `p50`：`legacy = 233.885 ms` → `adaptive = 30.017 ms`；
    - **板端 `load_us` 中位数**：`legacy = 1261.5 us`，`adaptive = 1260 us`（约 `1.26 ms`）。
  - 零堆漂移阈值通过，空槽，三个既有用户应用 CRC 未变。

---

## 55. K5.9-M K01 同负载可比性审计与离线实测证据汇总入口（2026-12-19）

- **四端源码逐项可比性复核（静态 C / LuatOS / MicroPython / 动态 MDL）**：
  - **严格一致项**：`BATCH_N = 4096`、`SEEDS = [0, 1, 17, 8191]`、`EXPECTED = [59650, 18762, 47994, 21952]`、全过程 32 位有符号整数无溢出（`[-161783, 2091120]`）、全非负 `/`/`%` 被除数，且四端计时括号 `[t0, t1]` 均严格排除日志打印与摘要校验。
  - **实证差异清单（7 项，已固化为机检审计）**：
    1. `DIFF_CLIP_INLINING`：`micropython/k01_workload.py` 在 `bench_run` 内联 `clip()`，而 `luatos/k01_workload.lua` 每迭代调 2 次 `local clip()`（对 MDL 偏保守）。
    2. `DIFF_MDL_INDIRECT_CALL`：`k01_bench/module.c` 经可变函数指针 `g_kernel` 调用（每 4096 点 1 次间接调用）。
    3. `DIFF_TIMING_CLOCK_UNITS`：`k01_bench` 计 `esp_cpu_get_cycle_count()` 原始 CPU 周期（ESP32-S31 `SAFE_BOOT` `sdkconfig.json` 实测 `ESP_DEFAULT_CPU_FREQ_MHZ=320`，折算 `us` 必须显式核对 `cpu_mhz`）；LuatOS 用 `mcu.ticks2(1)`（桌面回退 `os.clock()`）；MicroPython 用 `time.ticks_us()`（桌面回退 `perf_counter_ns()`）。
    4. `DIFF_MODULE_INIT_SELF_TEST`：`k01_bench:module_init()` 内执行 1 轮 seed-0 4096 点校验（320 MHz 下约 `0.58 ms`），已计入 ESP32-S31 `board_load_us`（`~1.26 ms`），而 Lua `require` / MicroPython `import` 不跑 `bench_run`（对 MDL 板端加载更保守）。
    5. `DIFF_PRETIMED_WARMUP_AND_FAIL_COUNT`：静态 C / LuatOS / MicroPython 计时前跑 4 种子检查 + 10 暖机 = 14 轮；`k01_bench` 跑 `init` 1 轮 + 10 暖机 = 11 轮；失败计数口径略有差异（LuatOS `verify_digests` 失败折叠为 1 后抛 `error()`）。
    6. `DIFF_PERCENTILE_METHOD`：`k01_bench` 用上取整近邻秩（`cyc[50]`/`cyc[95]`，对 MDL 略偏保守），P4 三端与上位机 JSONL 重算用线性插值（`sorted[49.5]`/`sorted[94.05]`）。
    7. `DIFF_IMPORT_CACHE_AND_LOAD_SCOPES`：严格区分 5 类耗时（板端 `board_load_us`、串口加载往返 `serial_host_load_ms`、保存到生效 `save_to_effective_ms`、解释器 Flash FS `cold_import_us`/`warm_reload_us` 及 `.pyc`/`.mpy`/`.luac`/页缓存影响、稳态执行 `steady_state_exec_us`）。
- **离线实测证据汇总与不可比拒报入口**：
  - 新增 [summarize_k01_evidence.py](../mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py)（严格离线、零串口、绝不自动读 `.agents/`）：
    - 支持离线导入真实 `k01_load_ab_report.json` + 臂级 `rounds.jsonl`（校验 `mode=HIL`/`hil_verified`、JSONL SHA256、逐行连续性与 `p50` 独立重算）以及 LuatOS / MicroPython 原始日志或 JSON；缺失基线显式标 `NOT_MEASURED`。
    - 强制核验摘要、样本量（`warmup>=10`、`timed>=100`）、单调性、SoC/主频/版本/时钟源；桌面解释器一律判 `DESKTOP_NON_MCU_NOT_COMPARABLE`（伪造 `is_board_mcu=true` 配桌面平台直接判 `INVALID_EVIDENCE` 并返回非零退出码）；任意一方缺失、非 MCU、跨 SoC、跨主频或缺元数据均输出 `comparable=false`、`speedup_ratio_other_over_mdl=null`、`target_verdict="NOT_EVALUATED_*"`，**严禁输出倍数或达标**。
- **供 Codex 使用的离线汇总命令与真机基线采集方式（本轮未执行采集，未读 `.agents/`）**：
  ```powershell
  # 1. 仅离线导入已有 ESP32-S31 K01 A/B 实板证据（缺失 LuatOS/MPY 显式标 NOT_MEASURED，不报倍数）
  python mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py `
    --mdl-ab-report <AB_DIR>\k01_load_ab_report.json `
    --mdl-soc ESP32-S31 --mdl-cpu-mhz 320 `
    --out <ISOLATED_OUT_DIR>\k01_evidence_summary.json

  # 2. 获授权采集同 SoC/同主频实板 LuatOS / MicroPython 原始日志后并入汇总
  python mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py `
    --mdl-ab-report <AB_DIR>\k01_load_ab_report.json `
    --mdl-soc ESP32-S31 --mdl-cpu-mhz 320 `
    --luatos-json <LUATOS_MCU_LOG> --luatos-soc ESP32-S31 --luatos-cpu-mhz 320 --luatos-script-format lua `
    --micropython-json <MPY_MCU_LOG> --mpy-soc ESP32-S31 --mpy-cpu-mhz 320 --mpy-version <MPY_VER> --mpy-script-format mpy `
    --out <ISOLATED_OUT_DIR>\k01_cross_runtime_summary.json
  ```
  - **真机基线采集规范**：未获显式刷机授权与完整备份核验前，严禁覆盖当前 ESP32-S31 `SAFE_BOOT` `factory` 或 `mdl_store`；在授权目标板部署 `luatos/k01_workload.lua` + `k01_bench_luatos.lua` 与 `micropython/k01_workload.py`（及可选 `mpy-cross` 预编译 `.mpy`）+ `k01_bench_mpy.py`，保存含 `execution_env == "BOARD_*_MCU"`、`observed_digests == [59650,18762,47994,21952]`、`fail_count == 0` 的原始串口输出，并如实记录 SoC、CPU MHz、解释器版本、时钟源、文件格式（`.lua/.luac/.py/.mpy`），上位机下载耗时与板端 `cold_import_us` 分开记录。
- **离线验证结果（`MOCK_PASS`）**：
  - 新增 [test_k5_9m_k01_comparability.py](../mdl/tools/harness/test_k5_9m_k01_comparability.py) **7/7 PASS**（覆盖四端源码实时审计、缺基线标 `NOT_MEASURED` 不报倍数、桌面不可冒充 MCU 与伪造 `is_board_mcu` 拒收、同 SoC/同主频五口径分离比值、跨 SoC/跨主频/缺元数据拒报比值、JSONL/SHA256/摘要/样本量/单调性篡改失败关闭，以及 CLI 退出码与零 `.agents/`/`serial` 静态检查）。
  - 全量 Harness Python 离线回归：**171/171 PASS**（23 套件）。
- **未验证项**：
  - **`LUATOS_MCU_NOT_MEASURED` / `MICROPYTHON_MCU_NOT_MEASURED` / `CROSS_RUNTIME_RATIO_NOT_EVALUATED`**：本轮严格离线，未读 `.agents/`、未开设备、未刷写 LuatOS / MicroPython，尚无实板双解释器基线，不输出跨运行时倍数或达标结论。

---

## 56. K5.9-M1 离线证据汇总四类退修反例与完整性加固（2026-12-19）

- **前轮复核补记（`9d7af51`，据 Codex 复核记录）**：
  - 单测 7/7 通过，导入两组实板 A/B 数据均通过；`SAFE_BOOT de28a8063aaf766a` 对应 `sdkconfig.h` 默认 `320 MHz`，自适应臂 `185597` 周期折算 `579.991 us`（明确为配置主频折算，非独立硬件测频）；两外部基线缺失时正确未输出倍数。
  - **独立复现 4 类漏检退修**：① 删除 `arms.adaptive.rounds_jsonl_sha256`；② `adaptive` 每行 `module_crc32` 改为 `0x12345678` 与 `legacy` 不同（同步重算 SHA）；③ `adaptive` 每行 `arm` 改为 `legacy`（同步重算 SHA）；④ `adaptive` 每行 `module_name` 改为 `not_k01`（同步重算 SHA）。原实现四例均误报 `VERIFIED_BOARD_MCU`。
- **精准修复（[summarize_k01_evidence.py](../mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py)）**：
  1. **各臂强制 SHA256**：要求 `legacy` 与 `adaptive` 双臂齐全且 `rounds_jsonl_sha256` 必须为有效 64 位十六进制并严格匹配实际文件 SHA256，缺失/空串/格式错即失败关闭。
  2. **逐行身份与双臂 CRC 一致性**：强制逐行校验 `arm == arm_name`、`module_name == "k01_bench"`、`module_crc32` 为合法 `0xXXXXXXXX`、单臂内唯一且 `legacy` 与 `adaptive` 两臂 CRC 一致（若报告含 `ab_k01_mdl_verified.header_crc32` 亦同步互证；**严禁硬编码任何实测 CRC 作为通用条件**）。
  3. **样本数与全量关键统计一致**：强制核对 `read_mode == arm_name`、`rounds_completed == rounds_per_arm == len(rows)`、逐行 `board_load_ms` 与 `round_core_ms` 数值一致性，并逐项校验 `host_load_ms`、`board_load_ms`、`cmd_ms`、`unload_ms`、`round_core_ms`（及存在时的 `host_tx_write_flush_ms`/`host_rx_wait_ms`、`comparison` 差值）的 `count`/`min`/`p50`/`p95`/`p99`/`max` 均与 JSONL 重算一致，兼容原两批由 `run_hil_k01_load_ab.py` 生成的完整数据。
  4. **拒绝非有限值与坏输入不出倍数**：新增 `_loads_strict_json` 拒绝 JSON/JSONL 中 `NaN`/`Infinity`/`-Infinity`，`_is_num` 增加 `math.isfinite`，API 入参非有限或非正 `cpu_mhz` 失败关闭；坏输入一律判无效且 `comparable=false`、`speedup_ratio_other_over_mdl=null`。
- **离线验证结果（`MOCK_PASS`）**：
  - [test_k5_9m_k01_comparability.py](../mdl/tools/harness/test_k5_9m_k01_comparability.py) 扩展至 **9/9 PASS**：新增 `test_08`（直接调用真实 `run_hil_k01_load_ab.run_k01_load_ab()` 生成非硬编码 CRC 产物并逐一复现 Codex 4 例退修反例，均拒绝且不出倍数）与 `test_09`（覆盖缺臂、缺统计块、错 `rounds_completed`、关键统计失配、非法 CRC 格式、行缺字段及 JSONL/报告/解释器/参数 `NaN`/`Infinity`）。
  - 全量 Harness Python 离线回归：**173/173 PASS**（23 套件）。
- **未验证项**：
  - **`REAL_AGENTS_AB_REIMPORT_DEFERRED_TO_CODEX` / `LUATOS_MCU_NOT_MEASURED` / `MICROPYTHON_MCU_NOT_MEASURED`**：本轮严格离线未读 `.agents/`、未开设备；既有两批实板 A/B 数据复导待 Codex 离线复核，实板 LuatOS / MicroPython 基线仍未采集。

---

## 57. K5.9-N 行为级保存热更生效验证与 K5.9-M1 复核补录（2026-12-19）

- **前轮 K5.9-M1 复核补录（`0081c27`，据 Codex 验收结论）**：
  - 独立单测 **9/9 PASS**；既有 K59L（50+50）与 L1（20+20）两组实板 A/B 证据均离线复导成功；缺 SHA256、跨组 CRC、错误 `arm`、错误模块名与 `NaN` 5 个临时副本全部拒绝；两种解释器实板基线仍缺失，正确未输出跨运行时倍数；未接触设备。
- **K5.9-N 目标与架构边界**：
  - 现有 `watch-e2e`（[save_to_effective.py](../mdl/tools/harness/save_to_effective.py)）及其既有 7 节点 CRC32 回读口径保持完全不变；在其之外新增可选独立**行为级保存热更验收链路**，证明“修改模块 C 源码并保存 → 编译与 `mock_host` 预检 → RAM-only 热更推送 → **新代码真正在板端执行并算出唯一新鲜挑战答案**”，明确 `crc_is_not_execution_proof: true`，**绝不用 CRC32 + RUNNING 冒充行为执行**。
- **核心改动清单**：
  1. **零外设专用 RV32 探测模块**（[mdl/tests/modules/live_exec_probe/module.c](../mdl/tests/modules/live_exec_probe/module.c)）：声明 `live_exec_probe` 与控制台命令 `exec_probe`，零 `MDL_MODULE_RESOURCES`（不触碰 GPIO/I2C/RMT/Timer/DMA/Flash）；`module_init()` 含 `mock_host` 自检，`module_cmd()` 对输入正整数 `<challenge>` 执行 `LIVE_EXEC_LOGIC_BEGIN/END` 区间内的真实计算逻辑，输出 `LIVE_EXEC_OK: rev=<R> ch=<C> ans=<A> calls=<N>` 并以 `cmd_ret=<A>` 返回正 31 位结果。
  2. **K5.9-L1 自适应控制台新增 `exec_probe` Tier-1 语义完结判定**（[hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)）：仅当输出包含 `LIVE_EXEC_OK:` 或 `LIVE_EXEC_ERR:` 且紧接 `cmd_ret=<int>` 与行首 `> ` 时才判语义完结，继续防日志内假提示符 `> ` 截断。
  3. **行为级保存热更入口**（[run_hil_watch_exec_e2e.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_watch_exec_e2e.py)）：
     - 仅在隔离临时目录副本内按轮次改写 4 种真实代数计算分支（线性移位、模平方、双级仿射、奇偶分支）与参数，**绝不修改仓库源码**（结束后校验源码 SHA256 不变）；
     - 复用真实 `wait_for_file_save()` 轮询监听、真实 `MdlHarness.push(..., target="esp32s31", persist=False, run_mock=True, synthetic=False)`（经真实 `mock_host` + RV32 编译打包 + RAM-only 推送 + CRC32 回读），并通过 `SerialTransportConsoleBridge` 复用同一已打开串口句柄执行 K5.9-L1 自适应控制台读（零二次开串口、零 DTR/RTS 复位、保护并恢复 `ser.timeout`）；
     - 每轮生成未使用的新鲜挑战且保证新旧两版对同一挑战答案严格不同，强校验单条 `LIVE_EXEC_OK` + `cmd_ret == expected_ans > 0` + `calls == 1`，拒收旧版逻辑结果、缓存旧答案、未替换实例（`calls != 1`）、假提示符截断、`LIVE_EXEC_ERR`、重复/乱序与超时；
     - 独立报告 `save_to_crc_verify_ms_legacy_metric` 与 `save_to_verified_answer_ms`（`p50`/`p95`/`max`、`cycles_failed`、逐轮 `< 2000 ms` 判定、`exec_cmd_ms`）；
     - 开串口前与推送前双重失败关闭门控（同设备/同固件 HIL L1、`SAFE_BOOT` 只读、空槽/零活跃 IRQ/`mdl_store` CRC 一致），正常或失败退出均只按名 RAM 卸载 `live_exec_probe` 并复核空槽、零 IRQ、运行时间单调、堆基线及 `mdl_store` 未变。
- **供 Codex 实板验收使用的命令（本轮未执行，未碰 COM7）**：
  ```powershell
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_watch_exec_e2e.py `
    --port COM7 --baud 921600 --cycles 5 --budget-ms 2000 `
    --evidence-dir <EXISTING_PASSING_L1_DIR> `
    --out-dir <NEW_ISOLATED_WATCH_EXEC_DIR>
  ```
- **离线验证结果（`BUILD_PASS` / `MOCK_PASS`）**：
  - **真实 RV32 交叉编译 + `mock_host` 离线构建验证（`BUILD_PASS`）**：对 4 轮变异后的临时 `live_exec_probe/module.c` 全部通过 `MdlHarness.check(..., target="esp32s31", run_mock=True)`，零警告零错误，产出 4 个不同 CRC32 的合法 RV32 `.mdl`：
    - Cycle 1 (mode 0): `0x7743A0A6` (`1128 B`, `474.6 ms`)
    - Cycle 2 (mode 1): `0xDB46224C` (`1128 B`, `480.2 ms`)
    - Cycle 3 (mode 2): `0xE5BF548D` (`1192 B`, `448.7 ms`)
    - Cycle 4 (mode 3): `0x899305F1` (`1128 B`, `471.4 ms`)
  - **主机 C 与 Python 预言机逐位一致验证 + 专项离线回归（`MOCK_PASS`）**：新增 [test_k5_9n_watch_exec_e2e.py](../mdl/tools/harness/test_k5_9n_watch_exec_e2e.py) **7/7 PASS**（含主机 GCC `-std=c11 -Wall -Wextra -Werror` 编译 8 轮变异 C 代码并执行 40 次挑战全匹配 Python 预言机、完整模拟串口/MDLC 帧正向 4 轮含假提示符消歧与命名卸载、4 类“CRC 过但行为错”反假成功测试、同 CRC 拒收、超 2s 预算拒收、开串口前/推送前安全门控及旧 `save_to_effective.py` 未改动校验）。
  - 全量 Harness Python 离线回归：**180/180 PASS**（24 套件）。
- **未验证项**：
  - **`HIL_WATCH_EXEC_E2E_NOT_RUN_ON_BOARD`**：本轮严格离线，未打开 `COM7`、未执行真机热更与 `< 2000 ms` 实板行为验收，留待 Codex 使用上述命令在 ESP32-S31 `SAFE_BOOT` 上实测。

---

## 58. K5.9-N1 固定 2s 原始耗时门槛加固与前轮真机有效结果补录（2026-12-19）

- **前轮 K5.9-N 复核与真机默认预算有效结果补录（`31de97e`，据 Codex 复核记录）**：
  - 独立单测 **7/7 PASS**；实板 ESP32-S31 `SAFE_BOOT`（`de28a8063aaf766a`，证据目录 `.agents/hil/k59n/watch_exec_20261219T041714Z_b9032998`），默认 `2000 ms` 预算，临时源码自动保存 20 次、覆盖 4 种计算逻辑、真实 `mock_host` / RV32 构建 / RAM 推送 / 行为校验，独立重算 20 个不同挑战的答案、`cmd_ret`、CRC 及旧版差异均正确；**保存至正确应答实测 `p50 = 636.5285 ms`、`p95 = 663.86325 ms`、`max = 676.408 ms`**，20/20 全过，零堆漂移、空槽、三个原应用 CRC 未变。
  - **复现退修边界缺陷**：原实现用 `budget_ms` 判定 `within_2s_budget` 与 `cycles_under_2s`/`all_cycles_under_2s`/HIL 结论，复现 `InMemoryKernelUART(exec_delay_s=2.1)` + `cycles=1` + `budget_ms=5000` 实测 `2108.293 ms` 却误报 `cycles_under_2s=1`、`all_cycles_under_2s=True`；同时旧 `10 ms` 自定义预算也会污染 2s 命名指标。
- **K5.9-N1 精准修复（[run_hil_watch_exec_e2e.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_watch_exec_e2e.py)）**：
  1. **固定 `< 2000 ms` 原始耗时门槛**：新增 `FIXED_2S_BUDGET_MS = 2000.0` 与 `evaluate_round_latency_gates(raw_elapsed_ms, custom_budget_ms)`，记录未四舍五入的原始耗时 `save_to_verified_answer_raw_ms`；所有 2s 命名字段（逐轮 `within_2s_budget`、汇总 `cycles_under_2s`/`all_cycles_under_2s`）及 HIL 验收结论（`hil_watch_exec_under_2s_accepted`、`acceptance_verdict`、CLI 退出码）**强制使用原始耗时严格 `< 2000.0 ms`**。
  2. **自定义预算完全分离且不可放宽固定验收**：另列 `custom_budget_ms`、`within_custom_budget`、`cycles_within_custom_budget`、`all_cycles_within_custom_budget` 与 `custom_budget_cannot_relax_2s_acceptance: true`；自定义预算（如 `10 ms` 或 `5000 ms`）绝不替代 2s 指标，也绝不可放宽固定 `< 2000 ms` HIL 验收。
  3. **非有限值与非正数门控**：新增 `_require_positive_finite()`，在 API 与 CLI 开串口前拒绝 `NaN`/`Infinity`/`-Infinity`/`0`/负数/布尔值（CLI 返回退出码 `2` 且零串口打开）。
- **离线验证结果（`MOCK_PASS`）**：
  - [test_k5_9n_watch_exec_e2e.py](../mdl/tools/harness/test_k5_9n_watch_exec_e2e.py) 扩展至 **9/9 PASS**：覆盖 `10 ms`（`~45 ms` 时 `under_2s=2/2` 且 `within_custom=0/2`）与 `5000 ms`（`exec_delay_s=2.1` 时 `under_2s=0/1`、`all_cycles_under_2s=False` 且 `within_custom=1/1`）、`1999.999 / 1999.9996 / 2000.0 / 2000.0004 / 2000.001 ms` 精确边界与 HIL 结论离线模拟、API/CLI 非有限与非正参数拒收及退出码断言。
  - 全量 Harness Python 离线回归：**182/182 PASS**（24 套件）。
- **未验证项**：
  - **`K59N1_POST_FIX_NOT_RERUN_ON_BOARD`**：本轮严格离线未打开设备、未对修改后的 `run_hil_watch_exec_e2e.py` 重新执行真机复测；上述实板 20 轮有效结果对应前轮 `31de97e` 默认 `2000 ms` 运行，且外部双解释器实板基线仍未采集。

---

## 59. K5.9-O 面向开发者的 ESP32-S31 日常连续保存热更新命令（2026-12-19）

- **前轮 K5.9-N1 复核补录（`506b751`）**：Codex 复核 **ACCEPTED**。
- **K5.9-O 目标与范围边界**：
  - 既有 ARM `mdl/tools/watch.py` 与 `save_to_effective.py` / `run_hil_watch_exec_e2e.py` 保持完全不动；不修改任何固件。
  - 基于现有 Harness（`MdlHarness.push()` / `SerialDeviceTransport` / `DictCodec`），为 ESP32-S31 新增一条面向日常开发的连续保存热更新命令：`python -m mdl.tools.harness watch <module.c> --port COM7`。
- **核心改动清单**：
  1. **Harness 设备态字段透传与预发送门控钩子**（[transport.py](../mdl/tools/harness/transport.py)、[core.py](../mdl/tools/harness/core.py)）：`SerialDeviceTransport.inspect()` 补充透传 `safe_boot`/`auto_restore`/`persist_write`；`MdlHarness.inspect()` 透传 `app_elf_sha256`/`safe_boot`/`persist_write`/`named_unload_supported`；`MdlHarness.push()` 新增向后兼容可选 `pre_transfer_hook`（严格位于本地 `check()` 之后、发送任何 MDLC 字节之前）并附带回读 `device`/`persisted_modules`，零二次编译、零多余串口往返。
  2. **连续开发 watch 引擎**（[watch_dev.py](../mdl/tools/harness/watch_dev.py)）与 **CLI 入口**（[cli.py](../mdl/tools/harness/cli.py)）：
     - **监听真实用户 `module.c` 至 `Ctrl+C`（亦保留 `--max-cycles N` 限轮测试入口）**：默认 `target=esp32s31`、`baud=921600`、`run_mock=True`、`persist=False`（RAM-only），绝不修改用户源码；全会话复用单一串口句柄并在 `finally` 释放。
     - **原子替换、去重与构建中防漏**：容忍编辑器 `tmp -> os.replace` 瞬态读写与去抖；对相同 SHA256 的重复保存输出 `skipped_duplicate` 且零编译零串口；构建/推送期间若发生多次保存，自动合并中间版本并立即触发最新版本的跟进构建，不漏最后一版。
     - **可恢复 vs 致命安全停止分层**：语法错 / 编译链接打包错 / `mock_host` 失败发送 0 字节、输出 `build_or_mock_failed`、保留板端上一有效版本并继续等待修复；一旦出现串口 `outcome_unknown` / 超时 / 断连 / CRC 不一致、目标身份漂移（`arch`/`abi`/`firmware_build`/`app_elf_sha256`）、意外复位（`uptime_ms` 回退）、持久化 `mdl_store` 或邻居模块异动、槽位所有权丢失、与持久化应用同名冲突、或监听中修改 `MDL_MODULE_NAME()`，立即 fail-closed **安全停止**（非零退出码，禁止盲目重试、禁止擦写 Flash、禁止复位、禁止卸载他人模块）；支持 `--unload-on-exit` 在正常 `Ctrl+C` 退出时仅按名 RAM 卸载自身模块；支持 `--event-log <jsonl>` 与 `--json` 结构化诊断输出。
- **供 Codex 实板验收使用的命令（本轮未执行，未碰 COM7）**：
  ```powershell
  # 日常连续保存热更新（Ctrl+C 退出；可选 --unload-on-exit 仅按名卸载自身 RAM 模块）
  python -m mdl.tools.harness watch <path\to\dev_module.c> --port COM7 --baud 921600 `
    --require-safe-boot --expected-elf-sha256 de28a8063aaf766a `
    --event-log <ISOLATED_OUT_DIR>\watch_events.jsonl

  # 限轮实板验收模式（例如完成 好 -> 坏 -> 修复 共 3 轮后自动退出并仅按名卸载自身）
  python -m mdl.tools.harness watch <path\to\temp_module.c> --port COM7 --baud 921600 `
    --require-safe-boot --expected-elf-sha256 de28a8063aaf766a `
    --max-cycles 3 --unload-on-exit --out <ISOLATED_OUT_DIR>\watch_summary.json
  ```
- **离线验证结果（`BUILD_PASS` / `MOCK_PASS`）**：
  - **真实 CLI + `mock_host` + RV32 交叉编译打包离线验证（`BUILD_PASS`）**：`python -m mdl.tools.harness watch mdl/tests/modules/live_exec_probe/module.c --mock --max-cycles 1` 通过（`crc=0xE9AF7F5C RUNNING (RAM)`，`total=495.347 ms`，其中 `mock_host=197.245 ms`、`compile_pack=253.504 ms`）。
  - **专项离线回归（`MOCK_PASS`）**：新增 [test_k5_9o_dev_watch.py](../mdl/tools/harness/test_k5_9o_dev_watch.py) **6/6 PASS**（覆盖真实临时 `module.c` + 模拟 ESP32-S31 单串口 MDLC 帧下的“好 → 重复保存去重 → 语法错 0 字节保留上版 → `mock_host` 失败 0 字节保留上版 → 原子替换修复”、构建中快速多存不漏最新版、`Ctrl+C` 干净退出与可选仅按名卸载自身、9 类串口不明/身份/复位/所有权/持久化冲突安全停止、CLI 默认 921600 门控与 `--mock` 实跑、以及零 `persist=True`/`--forget` 与旧 ARM `watch.py` 未改动检查）。
  - 全量 Harness Python 离线回归：**188/188 PASS**（25 套件）。
- **未验证项**：
  - **`HIL_DEV_WATCH_NOT_RUN_ON_BOARD`**：本轮严格离线未打开 `COM7`，尚未在真实 ESP32-S31 `SAFE_BOOT` 板上实测 `python -m mdl.tools.harness watch` 连续热更新与 `Ctrl+C` 流程，待 Codex 使用上述命令上板验收。

---

## 60. K5.9-O1 连续 watch 编码安全、路径冲突门控与全周期所有权复验（2026-12-19）

- **前轮 K5.9-O 实板复核结果与暴露阻塞（`3ea5507`，据 Codex 复核记录）**：
  - **`k59o_01`（默认 Windows 重定向 stdout）**：首轮 `push_ok` 成功后向临时源码追加 `#error K59O_INVALID`，`build_or_mock_failed` 未发包且板端旧版继续正常运行（`exec_probe 123 -> rev1 21501`），但输出 `mock_host` 错误中的 `U+2717`（`✗`）触发 GBK `UnicodeEncodeError`，被 `cli.py` 按 `ValueError` 误报 `invalid_arguments` 并中止监听。
  - **`k59o_02`（`-X utf8` 重测）**：实板跑通“好 → 坏 → 修复”3 轮（2 次 `push_ok`、中间坏轮 0 发送、修复版 `rev2` 返回 `21143`），逐次核对 CRC 后具名卸载成功，3 个原持久化应用 CRC 未变。
  - **其余阻塞**：`--out`/`--event-log` 指向被监听 `module.c` 时覆盖/追加源码；首次发送前未复检启动时空槽是否已被抢占；`SAFE_BOOT` 三标志仅启动检查部分字段；退出卸载前未重新校验设备身份、三标志、存储与预期槽位/CRC 所有权。
- **K5.9-O1 精准修复（[watch_dev.py](../mdl/tools/harness/watch_dev.py)、[cli.py](../mdl/tools/harness/cli.py)）**：
  1. **GBK 重定向输出安全**：新增 `encode_safe_for_stream()`、`safe_write_text()`、`safe_dump_json_for_stream()`；文本事件对当前流不可编码字符自动 `backslashreplace`（`--json` 在受限编码下自动切换 `ensure_ascii=True` 保证有效 JSON），并在 `watch_dev.py` 内隔离回调 `UnicodeEncodeError`，绝不因诊断编码失败中止监听。
  2. **输出路径与别名冲突拦截**：新增 `validate_watch_output_paths()`，在开串口及写任何文件前（CLI 与 API 双层）拒绝 `--out`/`--event-log`/`--mock-state` 与源码、源码目录或相互重合（覆盖相对/上级路径、Windows 大小写、符号链接/目录连接与 `os.path.samefile` 硬链接别名）。
  3. **全周期身份、`SAFE_BOOT` 三标志、存储与预期槽位/CRC 复验**：启动、首次发送前（防空槽抢占 `slot_preempted`）、每轮发送前、推送后及退出卸载前均复验 `arch`/`abi`/`firmware_build`/`app_elf_sha256`、`SAFE_BOOT` 全部三标志（`safe_boot=True`/`auto_restore=False`/`persist_write=False` 且不可漂移或缺失）、单调 `uptime_ms`、`persisted_modules`、邻居模块及预期槽位/CRC；任意未知或漂移均拒绝发送/卸载并安全停止；`Ctrl+C` 中断在途传输按保守 `outcome_unknown` 停止并拒绝自动卸载。
- **离线验证结果（`MOCK_PASS`）**：
  - [test_k5_9o_dev_watch.py](../mdl/tools/harness/test_k5_9o_dev_watch.py) 扩展至 **9/9 PASS**（`1.254 s`）：新增严格 GBK `TextIOWrapper` 含 `U+2717` 诊断与 `--json` 解析断言、真实 `mock_host` `#error K59O_INVALID` + `PYTHONIOENCODING=gbk:strict` 重定向文件子进程验证、`--out`/`--event-log`/`--mock-state` 全组合冲突与相对/大小写/硬链接别名拒收、首次发送前空槽抢占、`SAFE_BOOT` 三标志启动/发送前/卸载前漂移、退出卸载前 6 类漂移拒卸及 `Ctrl+C` 中断在途推送保守拒卸。
  - 全量 Harness Python 离线回归：**191/191 PASS**（25 套件）。
- **未验证项与限制**：
  - **`K59O1_POST_FIX_NOT_RERUN_ON_BOARD`**：本轮严格离线未打开 `COM7`，上述真机结果来自前轮 `3ea5507`（`k59o_01`/`k59o_02`）；修复后在默认 Windows GBK 重定向下不加 `-X utf8` 的真机连续“好 → 坏 → 修复”、首次空槽抢占与卸载前复验尚未在真实 ESP32-S31 上重测。

---

## 61. K5.9-P ESP32-S31 RAM 热开发一页快速入门与 K5.9-O1 实板复核补录（2026-12-19）

- **前轮 K5.9-O1 实板验收补录（`ade18ca`，据 Codex 复核记录）**：
  - 独立离线单测 **9/9 PASS**；`--out`、`--mock-state`、`--event-log` 分别指向临时源码与硬链接 6 例均拒绝且源码不变。
  - Codex 实板验收（`.agents/hil/k59o1_01`，默认 Windows 重定向不加 `-X utf8`，ESP32-S31 `SAFE_BOOT de28a8063aaf766a`）：`watch --require-safe-boot --require-empty-target-slot --max-cycles 3 --unload-on-exit`，首轮 `live_exec_probe` `0xE9AF7F5C` RUNNING，`#error` 坏轮未发包且无 GBK 编码异常，修复版 `0x4C5EA393` RUNNING，退出按名卸载成功，空槽，Bank 0 seq 3 三个原应用 CRC 不变。限轮正常退出已实板验证；`Ctrl+C` 与并发抢占仅离线验证（未在板上故意制造并发）。
- **K5.9-P 快速入门文档交付（[mdl/tools/harness/README.md](../mdl/tools/harness/README.md)）**：
  - 新增中文一页 **ESP32-S31 RAM 热开发快速入门**，以真实 CLI（`python -m mdl.tools.harness`）与已验证零外设模块 `mdl/tests/modules/live_exec_probe/module.c` 为准，提供可直接复制的 Windows PowerShell 流程：依赖与工具链检查、独立临时工作目录副本与防覆盖路径隔离、离线快速验证（无串口/无 `--synthetic`、真实 `mock_host` + RV32 构建与明确失败诊断）、只读核对设备 `SAFE_BOOT` 三标志与 ELF 身份、默认 `mock_host` + 安全门控连续 `watch`、观察错误拦截（0 发包保留上版）后修复、安全退出与资源归属复核；不默认刷写/擦除/持久化，并将既有模拟持久化示例明确标注为离线演示。
  - 简列**已实测 / 仅离线 / 未覆盖**三态诚实边界，明确区分**日常工程命令**与**试验/基准/HIL 验收脚本**，并链接至本审计文档与 `maintain.md`。
- **离线快速验证实跑结果（`BUILD_PASS` / `MOCK_PASS`，零串口、零 `--synthetic`）**：
  - `targets --probe`：`esp32s31` `runnable=True`（`C:\esp-tools\tools\riscv32-esp-elf\esp-15.2.0_20251204\riscv32-esp-elf\bin\riscv32-esp-elf-gcc.exe`），`EXIT=0`。
  - 正向 `check $ModFile --target esp32s31 --mock-run`：`[OK] check (476.251 ms) checked 'live_exec_probe' target=esp32s31 mode=real_toolchain`，`EXIT=0`。
  - 正向 `watch $ModFile --mock --max-cycles 1`：`[OK] cycle=1 live_exec_probe crc=0xE9AF7F5C RUNNING (RAM) total=472.348ms mock=201.793ms build=234.791ms`，`EXIT=0`。
  - 负向 `check $BadFile --target esp32s31 --mock-run`（追加 `#error K59P_DEMO_SYNTAX_FAIL`）：明确输出 `[ERROR] (mock_host_failed, exit=3): ... #error K59P_DEMO_SYNTAX_FAIL`，`EXIT=3`。
  - 负向 `watch $BadFile --mock --max-cycles 1`：明确输出 `[KEEP-PREV] cycle=1 mock_host_failed: ... (0 bytes sent; previous crc=none preserved; waiting for fix)`，`pushes_ok=0 build_fails=1`，`EXIT=0`。
  - `test_k5_9o_dev_watch.py`：**9/9 PASS**（快速复验无回归）。
- **未验证项**：
  - **`QUICKSTART_DOC_NOT_WALKED_ON_LIVE_COM7`**：本轮严格离线未打开 `COM7`，快速入门中的真机步进命令以已验收的 `ade18ca` 实板能力与 CLI 实现为准，未在本轮重新执行串口交互；`Ctrl+C` 与并发抢占仍仅离线验证，LuatOS / MicroPython 实板基线仍未采集。

---

## 62. K5.9-P1 快速入门文件保护、独立预期校验与边界措辞收尾（2026-12-19）

- **前轮 K5.9-P 复核退修要点（`a2e4686`，据 Codex 复核记录）**：
  - 独立复核确认真实 `mock_host`/RV32 `check` 0、离线 `watch` `RUNNING CRC 0xE9AF7F5C`、坏副本 `check` 3、独立坏 `watch` 0 发送且限轮退出码 0；COM7 只读 `inspect` 核对 `ESP32-S31 rv32 de28a8063aaf766a` 三标志 `True/False/False`。
  - **退修 5 项**：① 秒级时间戳 `$WorkDir` + `-Force` 同秒重复执行会复用并覆盖编辑，固定 `TEMP/mdl_mock_demo_state.json` 亦可能覆盖/删除已有状态；② 末尾 `Remove-Item -Recurse -Force $WorkDir` 会误删用户刚编辑的唯一副本；③ 离线与实机共用输出会相互覆盖；④ 需校验 `inspect` 退出码、独立输入的 `$ExpectedElfSha`（不能把设备自报值当预期）、芯片/架构与三标志后再 `watch`；⑤ 须明确限轮退出码、首轮坏副本无上版（不能单独宣称已证“保上版”）及 L2 仅实测可逆子集（不含未跑的 watchdog hang/GPIO 触发等）。
- **K5.9-P1 文档精准收尾（[mdl/tools/harness/README.md](../mdl/tools/harness/README.md)）**：
  1. **GUID 独立工作区与 `$MockState`**：工作目录与 Mock 状态文件均改用 `[guid]::NewGuid().ToString("N")`，去掉 `-Force`，`Test-Path` 冲突立即 `throw` 停止；离线输出（`out_offline`）与实机输出（`out_hil`）严格分目录；移除所有自动 `Remove-Item` 删除工作副本或状态文件的命令，改为提示用户归档后手工清理。
  2. **真机 `watch` 前严格只读门控**：要求独立输入 `$ExpectedElfSha`（不从设备自报回填），逐项校验 `$LASTEXITCODE -eq 0`、`ok=true`、`chip=="ESP32-S31"`、`arch.key=="rv32"`、`app_elf_sha256==$ExpectedElfSha`、`safe_boot/auto_restore/persist_write==True/False/False` 及目标槽位未占用，任意失败立即 `throw` 阻止启动 `watch`。
  3. **准确边界措辞**：明确解释 `watch --max-cycles 1` 遇可恢复错误返回 `EXIT=0` 与首轮空槽坏副本仅证明“本地拦截、0 发包”（不代表“保上版”，后者由多轮好→坏→修证明）；§1.1 明确区分 **L2 可逆硬件子集**（GPTimer/RMT IRQ、RPC 压力与资源回收）与未执行的 **L2 watchdog hang / 外部 GPIO 触发 / L3 破坏性注入**。
- **离线实跑验证结果（`BUILD_PASS` / `MOCK_PASS`，零串口）**：
  - **两次连续建目录互不覆盖 + 冲突即停**：`A_GUID_TWO_DIRS_DISTINCT_AND_CONFLICT_STOP=PASS`（同秒生成两个独立 GUID 工作区互不污染，冲突触发 `throw`）。
  - **模拟 `inspect` 异常停止**：`B_INSPECT_ANOMALY_STOPS=PASS (7/7 stopped)`（覆盖非零退出码、`ok=false`、独立 ELF 失配、芯片/架构失配、`auto_restore=true`、`persist_write=true`、目标槽位已占用）。
  - **正常离线示例（真实 `mock_host` + RV32 构建，无 `--synthetic`）**：`check_good_exit=0`（`465.725 ms`）、`watch_good_exit=0`（`crc=0xE9AF7F5C RUNNING (RAM)`，`462.503 ms`）、`check_bad_exit=3`（`mock_host_failed`）、`watch_bad_exit=0`（`[KEEP-PREV]` 0 发包、`previous crc=none`）、`offline_files=4` 与 `hil_files=0` 严格隔离；GUID `$MockState` 示例 `push/inspect/unload` 均 `0`。
- **未验证项**：
  - **`K59P1_README_NOT_WALKED_ON_LIVE_COM7`**：本轮仅改文档与离线验证，未触碰设备，真机交互步进以既有验收基线为准；L2 watchdog hang/外部 GPIO、L3 破坏性注入与实板 LuatOS / MicroPython K01 基线仍未执行。

---

## 63. K5.9-Q 核实服务总线并发：纠偏文档措辞与可逆 RAM 双消费者重叠验证套件（2026-12-19）

- **前轮 K5.9-P1 验收补录与文档纠偏（`e238653`）**：
  - 独立复核验收通过 K5.9-P1（文件保护、两次同秒 GUID 工作区隔离、7 类 `inspect` 异常拦截与真实 `mock_host`/RV32 离线回读 `0xE9AF7F5C`），同时指出 `mdl/tools/harness/README.md` §1.1 将既有 L2 实测称为“RPC 并发压力”措辞过界（K5.9-J 实际仅执行 20 轮串行 `touch_led`、40 次 RPC、`rpc_pool.hwm=1`，不能构成并发证明）。
  - 本轮率先修正 [mdl/tools/harness/README.md](../mdl/tools/harness/README.md) §1.1/§1.2：明确标注 K5.9-J 仅为**串行** RPC 往返（`hwm=1`），将 K5.9-Q 离线套件列入“仅离线已验证”，并将 ESP32-S31 真机服务总线并发重叠实测单列为“未覆盖 / 暂未执行”。
- **不改宿主固件的可逆 RAM 双消费者并发重叠方案（未修改任何 ESP32-S31 `SAFE_BOOT` ABI v10 宿主代码）**：
  - 新增 3 个零外设、无忙等、无故障注入、纯计算可逆 RAM RV32 模块：
    1. [svc_conc_prov/module.c](../mdl/tests/modules/svc_conc_prov/module.c)（命令 `conc_p`）：注册 K2 服务 `"bench.conc_calc"` v1.0，在处理器内调用 `host->delay_ms(yield_ms)`（底层为 FreeRTOS `vTaskDelay` + K1 guard park，零忙等、不触发看门狗）制造有界在途重叠窗口，回传 `client_id/seq/arg/ans/t_svc_enter_ms/t_svc_exit_ms/prov_seq`；实编 RV32 镜像 `CRC32=0x9EABD1A1`，`1680 B`。
    2. [svc_conc_a/module.c](../mdl/tests/modules/svc_conc_a/module.c)（命令 `conc_a`，`cid=1`）与 [svc_conc_b/module.c](../mdl/tests/modules/svc_conc_b/module.c)（命令 `conc_b`，`cid=2`）：各自运行于独立槽位与独立 FreeRTOS worker 任务，仅使用片内 SoC GPTimer（`ext->irq->attach_timer(..., MDL_IRQ_BP_COALESCE, 4)`，不声明任何外部 GPIO/I2C/RMT/SPI/UART/Flash 资源，达到有界 `target` 后自动 `detach` 并在卸载时由内核回收），在 `module_event()` 内各自发起有界 RPC 调用并记录单调 `uptime_ms` 区间 `[ts, te]` 与服务端区间 `[se, sx]`；实编 RV32 镜像分别为 `CRC32=0xBAFFC7C6`（`4334 B`）与 `CRC32=0xF4FE7C8C`（`4334 B`）。
  - 新增 [run_hil_svc_concurrency.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_svc_concurrency.py) 与 [hil_common.py](../mdl/tests/hil/esp32s31_kernel/hil_verify/hil_common.py)（补齐 `conc_p`/`conc_a`/`conc_b` Tier-1 完成语义）：
    - 单一串口句柄复用（`SerialKernelSession(..., read_mode="adaptive")`），沿用 K5.9-J 全部安全门控：开串口前校验真实 `HIL` L1 证据与 3 份 RV32 `.mdl`、开串口后核对 `SAFE_BOOT` 三标志（`safe_boot=True`/`auto_restore=False`/`persist_write=False`）、固件 ELF 身份、3 个目标空槽与 `mdl_store` 初始快照；仅使用 `CMD_LOAD`（绝不发 `CMD_LOAD_PERSIST`）；无论成败均按逆序（`svc_conc_b` → `svc_conc_a` → `svc_conc_prov`）具名卸载并校验槽位/服务/中断路由/`rpc_pool.in_use`/`deferred_reclaim`/堆漂移/`mdl_store` 全部归零恢复。
    - **本次运行同时在途硬判据（绝不采信历史 `rpc_pool.hwm` 或孤立 `rpc_pool.total`）**：报告显式标记 `historical_hwm_not_used_as_proof=true`、`total_count_not_used_as_proof=true`，强制校验全部 `2*N` 次调用归属（`rcid`/`rseq`/`arg`/`ans` 确定性预言机一致、`rc==0`、`prov_seq` 双射 `1..2N`）、跨消费者切换 `recomputed_switches >= 2`、调用区间重叠 `interval_overlap_pairs >= 2`、以及严格在途排队重叠 `strict_in_flight_queue_overlaps >= 1`（`se_other <= ts_this < sx_other <= se_this`，数学证明另一消费者已在服务执行中时本消费者已发起 RPC 入队等待），同时核对 `rpc_pool` 增量 `total_delta == 2*N`、`late_delta == 0`、`exhausted_delta == 0`、`end_in_use == 0` 并同步采样运行中 `services` 快照 `in_use`。
- **离线验证结果（`BUILD_PASS` / `MOCK_PASS`，未开串口）**：
  - 真实 RV32 工具链 `--build-only` 构建通过：`svc_conc_prov=0x9EABD1A1(1680B)`、`svc_conc_a=0xBAFFC7C6(4334B)`、`svc_conc_b=0xF4FE7C8C(4334B)`。
  - [test_k5_9q_svc_concurrency.py](../mdl/tools/harness/test_k5_9q_svc_concurrency.py)：**6/6 PASS**（源码零外设 + C 公式校验；真实多线程并发重叠正向模拟与逆序具名清理；反假通过：历史高 `hwm=8` 串行伪装、无重叠交替、响应串号/超时/丢单/迟到/池耗尽/`in_use` 泄漏全部拒收；开串口前 L1/ELF/二进制/参数门控与开串口后非空槽/`auto_restore=true` 门控拒收；README 纠偏与宿主固件未改动静态检查）。
  - 全量 Python Harness 离线回归：**197/197 PASS**（26 套件）。
- **可复现真机验证命令（待实板执行）**：
  ```powershell
  python mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_svc_concurrency.py `
    --port COM7 --baud 921600 --build-modules `
    --mdl-dir <TEMP_K59Q_MDL_DIR> `
    --evidence-dir <EXISTING_PASSING_L1_DIR> `
    --out-dir <NEW_ISOLATED_K59Q_OUT_DIR>
  ```
- **未验证项**：
  - **`HIL_SVC_CONCURRENCY_NOT_RUN_ON_BOARD`**：本轮严格离线未打开 `COM7`，3 个 RV32 模块在真实 ESP32-S31 `SAFE_BOOT`（`de28a8063aaf766a`）上的并发重叠排队、真实 GPTimer 触发与逆序清理归零尚未实板运行；L2 watchdog hang / 外部 GPIO、L3 破坏性注入与实板 LuatOS / MicroPython K01 基线仍未执行。

---

## 64. K5.9-Q1 实板多路 GPTimer 回调上下文缺陷修复与隔离 SAFE_BOOT 离线验证（2026-12-19）

- **前轮 K5.9-Q 实板复核暴露的真机缺陷（`4ab696c`，`.agents/hil/k59q/svc_conc_20261219T054409Z_dcedf733`）**：
  - 实板 `ESP32-S31 SAFE_BOOT`（`de28a8063aaf766a`，COM7）执行 `run_hil_svc_concurrency.py --calls 8`（默认 `yield_ms=30`、`period_ms=35`）：Consumer A（`route_id=0`）`arm` 成功，Consumer B（`route_id=1`）`arm` 失败并报 `gptimer_register_event_callbacks(276): user context not in internal RAM`、`attach_timer failed`、`cmd_ret=-2`，**无并发通过结论**；随后 3 个测试模块均具名卸载成功，实查空槽、空服务、`rpc_pool.in_use=0`、无延迟回收、3 个原持久化应用 CRC 未变。
  - **根因**：[mdl_irq_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_esp.c) 旧实现将整数 `route_id` 强转为指针 `(void *)(intptr_t)route_id` 传给 `gptimer_register_event_callbacks()`（且 GPIO 同理）。在 `CONFIG_GPTIMER_ISR_CACHE_SAFE=y` 下，ESP-IDF `esp_driver_gptimer/src/gptimer.c:275-277` 对非空 `user_data` 强制校验 `esp_ptr_internal(user_data)`：`route_id=0` 强转为 `NULL` 侥幸跳过校验，而 `route_id=1` 强转为 `(void *)0x1` 非内部 RAM 立即被 IDF 拒绝。同时旧 `hw_arm_timer()` 在 `gptimer_enable()` 成功后若 `gptimer_start()` 失败直接 `gptimer_del_timer()`（违反 IDF `GPTIMER_FSM_INIT` 删定时器约束）会造成硬件定时器泄漏；旧 [mdl_irq_router.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_router.c) 在 `detach`/`on_inst_reclaim` 拆机窗口将 `active=false` 后立即解锁，缺少 `disarming` 占位保护。
- **K5.9-Q1 离线内核修复（不关闭 `CONFIG_GPTIMER_ISR_CACHE_SAFE`、不绕过 IDF 校验、保留双消费者验收强度）**：
  1. 新增 [mdl_irq_timer.h](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_timer.h) 与 [mdl_irq_timer.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_timer.c)（纳入 [CMakeLists.txt](../mdl/tests/hil/esp32s31_kernel/main/CMakeLists.txt)）：实现每路独立上下文管理（`mdl_irq_timer_ctx_t`：`magic=0x4D544358`、`route_id`、`generation`、`volatile bool active`）、IRAM-safe 上下文校验与 `route_id` 读取（`mdl_irq_timer_isr_extract_route()`）、以及严格按 IDF GPTimer FSM 逆序回滚（`stop -> disable -> unregister_cb -> del_timer`）的部分启动失败清理与注销生命周期。
  2. 更新 [mdl_irq_esp.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_esp.c)：使用显式非零初始化的 `DRAM_ATTR` 静态内部 DRAM 数组 `s_timer_ctxs[MDL_IRQ_MAX_ROUTES]` 与 `s_gpio_ctxs[MDL_IRQ_MAX_ROUTES]`，彻底移除全部 `(void *)(intptr_t)route_id` 强转；所有路由（含 `route_id=0`）均传入稳定独立的非空内部 DRAM 指针，GPTimer 与 GPIO Top-Half ISR 均通过 `mdl_irq_timer_isr_extract_route()` 安全校验后读取真实 `route_id`。
  3. 更新 [mdl_irq_router.c](../mdl/tests/hil/esp32s31_kernel/main/mdl_irq_router.c)：为 `irq_route_t` 增加 `disarming` 状态位，`detach`/`on_inst_reclaim` 拆机期间立即置 `active=false`（停收 ISR）并置 `disarming=true`（阻止 `alloc_route_slot()`/`route_conflict()` 在硬件未拆完前抢占复用到同一槽位/引脚），拆机清零后才允许复用。
- **离线验证结果（`BUILD_PASS` / `MOCK_PASS`，未碰设备）**：
  - **新增主机 C 回归（[test_k5_9q1_gptimer_ctx.c](../mdl/tests/hil/esp32s31_kernel/host_tests/test_k5_9q1_gptimer_ctx.c)）**：`-Wall -Wextra -Werror -std=c11` 编译运行 **4/4 suites ALL PASS**（模拟 IDF `esp_ptr_internal` + 非空强检拒收 `NULL`/`0x1`/栈指针；两路与三路独立并发回调零串扰；`new`/`register_cb`/`set_alarm`/`enable`/`start` 全部 5 阶段注入失败并强制断言 `del_timer` 仅在 `FSM_INIT` 调用与零泄漏；卸载后迟到 ISR 拒收、`stop` 中重入 `attach_timer` 触发 `disarming` 防抢占、卸载后 `route 0` 递增 `generation` 干净复用）。
  - **既有 IRQ 主机 C 回归**：`test_k3_irq_router.c`（4/4 PASS）、`test_k5_4_irq_lifecycle.c`（3/3 PASS）、`test_k5_6c_irq_bus_reliability.c`（ALL PASS）。
  - **K5.9 Python 回归**：`test_k5_9*.py` **79/79 PASS**（`38.241s`，含 `test_k5_9q_svc_concurrency.py` **6/6 PASS**，双消费者验收脚本强度未削弱）。
  - **隔离目录 `SAFE_BOOT` 离线构建与 `.map`/ELF 符号核查（`BUILD_PASS`）**：
    - 隔离构建目录：`C:\Users\51771\AppData\Local\Temp\esp32s31_kernel_safe_boot_k59q1`（带 `-D SDKCONFIG=<isolated>/sdkconfig`）。
    - 配置核对：`CONFIG_GPTIMER_ISR_CACHE_SAFE=y`、`CONFIG_MDL_SAFE_BOOT=y`、`# CONFIG_MDL_AUTO_RESTORE is not set`、`# CONFIG_MDL_PERSIST_WRITE is not set`。
    - 固件体积与哈希：`esp32s31_kernel.bin` = `286,816 B`（`0x46060`，`280.09 KiB`，SHA256 `910a243ad994c47afca77f561ab3d67b005b23096910865d2be848b471005cab`）；`esp32s31_kernel.elf` = `6,685,752 B`（SHA256 `9a37dfb0c1300a38860f73fccfb23b182c82c686a787545ebc4015dddd1f8407`，前 16 位 `9a37dfb0c1300a38`）。
    - `.map` / ELF 内部 SRAM 区间核查（`sram_seg: 0x2f000000..0x2f07afc0`）：
      - `s_timer_ctxs`: `0x2f00eab8`（`0x100` B，`.dram0.data` / `.dram1.0`，内部 DRAM）
      - `s_gpio_ctxs`: `0x2f00e9b8`（`0x100` B，`.dram0.data` / `.dram1.1`，内部 DRAM）
      - `timer_top_half_isr`: `0x2f00257c`（`0x2a` B，`.iram0.text` / `.iram1.4`，内部 IRAM）
      - `gpio_top_half_isr`: `0x2f0025a6`（`0x48` B，`.iram0.text` / `.iram1.3`，内部 IRAM）
      - `mdl_irq_timer_isr_extract_route`: `0x2f002822`（`0x38` B，`.iram0.text` / `.iram1.0`，内部 IRAM）
      - `mdl_irq_router_top_half_isr`: `0x2f002788`（`0x9a` B，`.iram0.text` / `.iram1.1`，内部 IRAM）
      - `wake_bh_from_isr`: `0x2f00253c`（`0x40` B，`.iram0.text` / `.iram1.2`，内部 IRAM）
    - **既有已刷写固件与配置零破坏确认**：`build_safe_boot/esp32s31_kernel.bin`（`b00b114c8f69c847a83117c23bc413fc5fc34919bae28ba7bcbbb61a96edf7b0`）、`build_safe_boot/esp32s31_kernel.elf`（`de28a8063aaf766a61d9071fc923747ad350a404e4e037fa0bdfad7bc377daa0`）与 `mdl/tests/hil/esp32s31_kernel/sdkconfig`（`4af08a42fe5a42793c3db710da6e5b184d39c1905750f85fe72c1c76ace9488b`）前后 SHA256 完全一致。
- **未验证项**：
  - **`HIL_K59Q1_FIRMWARE_NOT_FLASHED_AND_NOT_RUN_ON_BOARD`**：本轮严格离线未连接 `COM7`、未刷写新固件，板端仍运行旧 `SAFE_BOOT`（`de28a8063aaf766a`）；修复后的多路 GPTimer 与 K5.9-Q 双消费者服务总线并发重叠需在获得刷写授权、刷入新 `SAFE_BOOT`（或正式重编产出）后上板实测验证。L2 watchdog hang / 外部 GPIO、L3 破坏性注入与实板 LuatOS / MicroPython K01 基线仍未执行。
