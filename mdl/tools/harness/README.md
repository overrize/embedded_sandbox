# MDL 跨架构自描述字典与上位机 Harness SDK

面向 **RISC-V RV32（ESP32-S31）** 与 **ARMv7-M（AT32F435）** 的统一上位机工具链、日常连续保存热更新入口与 Agent 接入层。  
零额外第三方依赖（仅使用 Python 3 标准库；连接真机串口时按需使用 `pyserial`）。

> **安全默认原则**：日常开发与本指南中的所有命令默认均为 **RAM-only（`persist=False`）**，**绝不默认刷写固件、擦除 Flash、写入持久化区或卸载他人模块**；所有编辑均在每次新建的 GUID 独立临时副本中进行，冲突即停、绝不覆写已有文件，也不提供自动删除用户副本的破坏性命令。

---

## 0. ESP32-S31 RAM 热开发快速入门（一页上手）

以下命令均以仓库根目录（`C:\self_staff\embedded_sandbx`）的 Windows PowerShell 为基准，使用已实板验证的零外设模块 `mdl/tests/modules/live_exec_probe/module.c` 与真实 CLI `python -m mdl.tools.harness`。

### 步骤 1：依赖与工具链检查（零设备、只读）

```powershell
# 1) 检查 Python 与串口依赖（连接真机 COM 口时需要 pyserial）
python --version
python -c "import serial; print('pyserial:', serial.__version__)"

# 2) 探测本地交叉工具链（确认 esp32s31 的 riscv32-esp-elf-gcc runnable=true）
python -m mdl.tools.harness targets --probe --json

# 3) 校验字典与 C 头文件一致
python -m mdl.tools.harness dict info
python -m mdl.tools.harness dict gen-header --check
```

### 步骤 2：创建 GUID 独立临时工作区（冲突即停、离线与实机输出分离）

```powershell
# 使用 GUID 生成唯一目录（同秒重复执行也互不覆盖）；不使用 -Force，冲突即停
$WorkDir = Join-Path $env:TEMP ("mdl_s31_dev_" + [guid]::NewGuid().ToString("N"))
if (Test-Path -LiteralPath $WorkDir) { throw "工作目录已存在，拒绝覆盖: $WorkDir" }
New-Item -ItemType Directory -Path $WorkDir -ErrorAction Stop | Out-Null

$SrcDir     = Join-Path $WorkDir "src"
$OfflineOut = Join-Path $WorkDir "out_offline"
$HilOut     = Join-Path $WorkDir "out_hil"
New-Item -ItemType Directory -Path $SrcDir, $OfflineOut, $HilOut -ErrorAction Stop | Out-Null

$ModFile = Join-Path $SrcDir "module.c"
if (Test-Path -LiteralPath $ModFile) { throw "目标源码副本已存在，拒绝覆盖: $ModFile" }
Copy-Item -LiteralPath "mdl\tests\modules\live_exec_probe\module.c" -Destination $ModFile -ErrorAction Stop

# 离线验证与实机监听的输出文件严格分目录存放，绝不互相覆盖
$OfflineGoodLog = Join-Path $OfflineOut "offline_good_events.jsonl"
$OfflineGoodOut = Join-Path $OfflineOut "offline_good_summary.json"
$OfflineBadLog  = Join-Path $OfflineOut "offline_bad_events.jsonl"
$OfflineBadOut  = Join-Path $OfflineOut "offline_bad_summary.json"
$HilEventLog    = Join-Path $HilOut "hil_watch_events.jsonl"
$HilSummaryOut  = Join-Path $HilOut "hil_watch_summary.json"
Write-Output "WorkDir=$WorkDir"
```

> **防覆盖护栏**：`watch` 在开串口与写任何文件前会自动拒绝 `--out`、`--event-log`、`--mock-state` 与源码文件（含相对路径、大小写、符号链接、硬链接别名）或相互重合，并返回退出码 `2`。

### 步骤 3：离线快速验证（无串口、无 `--synthetic`，真实 `mock_host` + RV32 构建）

在连板前，可先在本地跑完真实 `mock_host` + RV32 编译打包 + 模拟 RAM 推送回读 + 失败诊断拦截：

```powershell
# 3.1 正向预检（真实 mock_host + 真实 riscv32-esp-elf-gcc 编译打包，期望 EXIT=0）
python -m mdl.tools.harness check $ModFile --target esp32s31 --mock-run
Write-Output "check_good_exit=$LASTEXITCODE"

# 3.2 离线模拟 watch 正向闭环（1 轮，无 --synthetic，输出写入 $OfflineOut，期望 RUNNING (RAM) 与 CRC32，EXIT=0）
python -m mdl.tools.harness watch $ModFile --mock --max-cycles 1 `
  --event-log $OfflineGoodLog --out $OfflineGoodOut
Write-Output "watch_good_exit=$LASTEXITCODE"

# 3.3 明确失败诊断（独立坏副本追加 #error；冲突即停）
$BadFile = Join-Path $SrcDir "bad_module.c"
if (Test-Path -LiteralPath $BadFile) { throw "坏副本已存在，拒绝覆盖: $BadFile" }
Copy-Item -LiteralPath $ModFile -Destination $BadFile -ErrorAction Stop
Add-Content -LiteralPath $BadFile -Value "`n#error K59P_DEMO_SYNTAX_FAIL`n"

# 3.3a check 明确非零失败退出（期望 EXIT=3, mock_host_failed）
python -m mdl.tools.harness check $BadFile --target esp32s31 --mock-run
Write-Output "check_bad_exit=$LASTEXITCODE"

# 3.3b 独立首轮坏副本 watch：仅验证本地拦截与 0 发包，不代表已证明“保留上版”
python -m mdl.tools.harness watch $BadFile --mock --max-cycles 1 `
  --event-log $OfflineBadLog --out $OfflineBadOut
Write-Output "watch_bad_exit=$LASTEXITCODE"
```

> **限轮退出码与首轮坏副本说明**：
> - `check $BadFile` 对编译/`mock_host` 失败返回非零退出码 **`3`**（`mock_host_failed`）。
> - `watch --max-cycles 1` 在“编译/`mock_host` 可恢复失败”下不会触发 `safety_stop`（因为设计目标是继续等待开发者修复），当到达 `--max-cycles 1` 限轮上限时进程以 **`EXIT=0`** 正常结束（摘要中 `pushes_ok=0`、`build_or_mock_failures=1`、`device_send_attempted=False`）。
> - 3.3b 启动时模拟设备为空槽（`previous crc=none`），**仅证明坏代码本地拦截、0 发包**，**不能**单独宣称已证明“保留上版”；“好 → 坏（0 发包保留上版）→ 修复生效”需通过多轮编辑流程验证（见离线单测 `test_k5_9o_dev_watch.py::test_01` 与实板 K5.9-O1 3 轮记录）。

### 步骤 4：只读核对 ESP32-S31 设备、独立预期 ELF 与 SAFE_BOOT 三标志

```powershell
# 必须由开发者从本地构建或审计基线独立提供预期 ELF SHA256，绝不能把设备自报值当作预期值！
$ExpectedElfSha = "de28a8063aaf766a"   # 请按实际授权固件基线填写

$InspectRaw = python -m mdl.tools.harness inspect --port COM7 --baud 921600 --json
if ($LASTEXITCODE -ne 0) { throw "inspect 命令失败 (exit=$LASTEXITCODE)，禁止启动 watch" }

$InspectObj = $InspectRaw | ConvertFrom-Json
if (-not $InspectObj.ok) { throw "inspect 返回 ok=false: $($InspectObj.error.message)" }

$Dev = $InspectObj.data.device
if ($Dev.chip -ne "ESP32-S31" -or $Dev.arch.key -ne "rv32") {
    throw "目标芯片/架构不匹配: chip=$($Dev.chip) arch=$($Dev.arch.key)"
}
if ($Dev.app_elf_sha256 -ne $ExpectedElfSha) {
    throw "固件 ELF 身份不匹配: device=$($Dev.app_elf_sha256) expected=$ExpectedElfSha"
}
if ($Dev.safe_boot -ne $true -or $Dev.auto_restore -ne $false -or $Dev.persist_write -ne $false) {
    throw "SAFE_BOOT 三标志未满足只读门控: safe_boot=$($Dev.safe_boot) auto_restore=$($Dev.auto_restore) persist_write=$($Dev.persist_write)"
}
if ($InspectObj.data.modules | Where-Object { $_.name -eq "live_exec_probe" }) {
    throw "槽位中已存在 live_exec_probe，请先核查归属再决定是否启动 watch"
}
Write-Output "PRECHECK OK: chip=$($Dev.chip) arch=$($Dev.arch.key) elf=$($Dev.app_elf_sha256) SAFE_BOOT=True/False/False"
```

### 步骤 5：启动安全连续 `watch`、观察“错误拦截 → 修复生效”与退出归属

仅在步骤 4 全部通过后执行：

```powershell
# 日常连续热开发（默认 target=esp32s31、baud=921600、mock_host 开启、RAM-only persist=False）
# 监听 $ModFile 直至 Ctrl+C；输出写入独立的 $HilOut，绝不覆盖步骤 3 的离线报告
python -m mdl.tools.harness watch $ModFile `
  --port COM7 --baud 921600 `
  --require-safe-boot --require-empty-target-slot `
  --expected-elf-sha256 $ExpectedElfSha `
  --unload-on-exit `
  --event-log $HilEventLog `
  --out $HilSummaryOut

# 如需脚本化限轮验证（例如 3 轮：正常 -> 故意出错 -> 修复后自动退出并卸载），追加 --max-cycles 3
```

交互操作与预期现象：
1. **首次同步**：启动后自动执行 `mock_host` → RV32 编译打包 → RAM 推送 → 同名 CRC32 与 `RUNNING` 回读，输出 `[OK] cycle=1 live_exec_probe crc=0x... RUNNING (RAM)`。
2. **观察错误拦截**：用编辑器向 `$ModFile` 追加 `#error K59P_TEST` 并保存 → 本地 `mock_host` / 编译报错，输出 `[KEEP-PREV] ... (0 bytes sent; previous crc=<上版CRC> preserved; waiting for fix)`；**零字节发往串口**，板端旧版继续正常运行。
3. **修复并热替换**：删掉 `#error`、修改 `LIVE_EXEC_ADD` 等逻辑并保存 → 自动去重相同内容、合并构建中多次保存，重新构建并推送，输出新 CRC32 与 `RUNNING`。
4. **安全退出与资源归属**：
   - 正常按 `Ctrl+C`（或到达 `--max-cycles`）退出时：若加了 `--unload-on-exit`，退出前会先重新 `inspect` 复验设备身份、`SAFE_BOOT` 三标志、持久化存储、邻居模块与自身预期槽位/CRC，全部一致才只按名 RAM 卸载 `live_exec_probe`（绝不擦写 Flash、绝不卸载他人模块）；不加 `--unload-on-exit` 则保留当前 RAM 模块供串口继续交互。
   - 若发生串口结果不明（`outcome_unknown`/超时/断连）、身份或 `SAFE_BOOT` 三标志漂移、意外复位、首次发送前空槽被抢占、槽位 CRC 外部变更、持久化区/邻居异动、改 `MDL_MODULE_NAME()` 或 `Ctrl+C` 中断在途传输，均立即 fail-closed **安全停止**且**拒绝自动卸载**。
5. **退出后只读复核与手工归档**：
   ```powershell
   python -m mdl.tools.harness inspect --port COM7 --baud 921600 --json
   ```
   临时工作区 `$WorkDir` 保留着你刚编辑的源码副本与全部事件/汇总日志，**本指南不提供自动删除命令**；请先确认已保存所需改动后再自行手工清理。

---

## 1. 当前验证边界与命令分类

### 1.1 状态总览（严格区分实测 / 仅离线 / 未覆盖）

| 状态 | 覆盖范围与关键事实 | 审计依据 |
|---|---|---|
| **真机已实测**（ESP32-S31 `SAFE_BOOT de28a8063aaf766a`） | L0（安全启动/内存/心跳/三应用只读基线）、L1（原生 K01 + WS2812/GT1151 驱动动态化热替换/失败回滚）、**L2 可逆硬件子集**（GPTimer / RMT 硬件中断、**串行** RPC 往返：K5.9-J 实测 20 轮串行 `touch_led`、40 次 RPC、`rpc_pool.hwm=1`，不构成并发证明）与资源回收、RAM 1000 轮加载卸载零失败；K01 自适应串口读 A/B（加载 `p50` `233.9 -> 30.0 ms`，板端 `load_us ~1.26 ms`）；K5.9-N 行为级保存热更 20 轮 `< 2s`（默认 `2000 ms`，保存至正确挑战应答 `p50=636.5 ms`、`max=676.4 ms`）；K5.9-O1 `watch` 限轮 3 轮真机实测（默认 Windows GBK 重定向不加 `-X utf8`，好 `E9AF7F5C` → `#error` 0 发包 → 修复 `4C5EA393` RUNNING → 按名卸载，空槽且三原应用 CRC 不变） | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §52–§63 |
| **仅离线已验证**（`BUILD_PASS` / `MOCK_PASS`） | `Ctrl+C` 空闲退出与在途推送保守拒卸、构建中并发快速多存合并、首次发送前空槽外部抢占、运行期/卸载前身份与 `SAFE_BOOT` 三标志漂移拒发/拒卸、输出路径与硬链接别名防覆盖、K5.9-N1 严格 `<2000 ms` 原始耗时边界（`1999.999/2000/2000.001`）与自定义预算隔离、K01 四端源码可比性机检与离线汇总、**K5.9-Q 服务总线双消费者有界重叠调用套件**（3 个纯计算零外设 RV32 模块编译打包 + 离线真实多线程重叠正反例通过） | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §55–§63 |
| **未覆盖 / 暂未执行** | **ESP32-S31 真机服务总线并发重叠实测**（K5.9-Q 已备齐复测命令，待真机执行）；**L2 未执行项**（watchdog hang/死循环强杀、外部硬件连线 GPIO 中断）与 **L3 破坏性异常注入**；同 SoC/主频实板 LuatOS 与 MicroPython K01 基线对比（未获刷机授权采集，不报跨运行时倍数）；生产级 `--persist` 写入与 Flash 擦除（当前 `SAFE_BOOT` 只读保护板上三原应用）；ESP32-S31 PMP 硬件写隔离（当前明确为 RV32 可信原生插件模式） | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §52–§63 |

### 1.2 日常工程命令 vs 试验 / 验收脚本

| 类别 | 入口 | 用途 |
|---|---|---|
| **日常工程命令** | `python -m mdl.tools.harness targets --probe` / `inspect` / `check` / `push` / `watch` / `unload` / `param` / `logs` / `dict` | ESP32-S31（及 AT32F435）日常开发、预检、连续保存 RAM 热更新与只读核查 |
| **日常工程命令（既有 ARM）** | `python mdl/tools/watch.py ...` | 既有 ARM AT32F435 独立监听入口（保持不动） |
| **试验 / 基准脚本** | `python -m mdl.tools.harness bench-offline`、`watch-e2e`（`save_to_effective.py`）、`mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py` | 离线构建基准、7 节点 CRC 延迟试验、K01 跨运行时离线证据汇总审计 |
| **HIL 验收脚本** | `mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_{l0,l1,l2,ram1000,k01_load_ab,watch_exec_e2e,svc_concurrency}.py` | 带前置证据链门控的 ESP32-S31 分级实板验收、行为级 `<2s` 验收与服务总线并发重叠验收 |

完整审计证据与维护记录见 [docs/mdl_audit.md](../../../docs/mdl_audit.md) 与 [maintain.md](../../../maintain.md)。

---

## 2. 目录结构与单一事实源

| 路径 | 职责 |
|---|---|
| `mdl/spec/dict_v1.json` | Append-only 版本化功能/资源/参数字典（含规范化 `dict_crc32`） |
| `mdl/spec/mdl_dict_v1.h` | 由 `dict_v1.json` 自动生成的架构无关 C99 头文件（ARM 与 RV32 共享 `#include`） |
| `mdl/tools/harness/dict_codec.py` | 字典加载、CRC 校验、紧凑二进制编解码（几十字节）、版本冲突告警、C 头文件生成 |
| `mdl/tools/harness/targets.py` | 跨架构 Target Profile（`at32f435` / `esp32s31`）与工具链探测 |
| `mdl/tools/harness/transport.py` | `DeviceTransport` 抽象、`MockDeviceTransport`（多槽位/分段内存/持久化/故障注入）、`SerialDeviceTransport` |
| `mdl/tools/harness/core.py` | 核心引擎 `MdlHarness`（确定性 JSON 返回、毫秒级分段耗时、预发送门控钩子、面向 Agent 的 `next_action`） |
| `mdl/tools/harness/watch_dev.py` | ESP32-S31 日常连续开发 RAM-only `watch` 引擎（原子替换、去重、合并、GBK 安全输出、路径冲突拦截、全周期所有权复验） |
| `mdl/tools/harness/save_to_effective.py` | 7 节点保存至 CRC 回读生效度量试验（`watch-e2e`） |
| `mdl/tools/harness/offline_bench.py` | 离线编译/链接/打包/`mock_host` 基准（`bench-offline`） |
| `mdl/tools/harness/cli.py` / `__main__.py` | 统一命令行入口与规范退出码 |
| `mdl/tools/harness/mcp_adapter.py` | 极薄 MCP stdio JSON-RPC 2.0 适配层，1:1 委托 `MdlHarness` |
| `mdl/tools/harness/test_*.py` | `unittest` 自动化回归测试套件 |

## 3. 退出码规范（适用于 dsh / Shell / Coding Agent）

| 退出码 | 含义 | 典型场景 |
|:---:|---|---|
| `0` | 成功 | 命令执行完成（或 `watch` 正常 `Ctrl+C` / `--max-cycles` 退出） |
| `2` | 参数/输入错误 | 缺少文件、非法/非有限参数值、未指定传输端、输出路径与源码或相互冲突、`--synthetic` 混用 `--port` |
| `3` | 构建/预检/字典错误 | 编译失败、链接失败、pack 失败、`mock_host` 失败、工具链不可用、元数据编码或字典校验失败 |
| `4` | 设备/传输/运行时错误 | 串口超时、断连、`outcome_unknown`、身份/`SAFE_BOOT` 漂移、意外复位、OOM、ABI/架构不匹配 |
| `5` | 冲突错误 | GPIO/外设引脚冲突、槽位已满、空槽被抢占、槽位所有权丢失、与持久化应用同名冲突、控制台命令名冲突 |

## 4. 其他命令行调用示例

支持以下两种等价调用方式：
- `python -m mdl.tools.harness <subcommand> [options]`
- `python mdl/tools/harness/cli.py <subcommand> [options]`

### 4.1 离线 Mock 持久化与参数热更新示例（仅离线模拟，非真机默认做法）

> 以下示例使用 `--mock --synthetic --persist` 仅用于离线演示跨进程状态重建与参数热更新，**切勿对真机默认开启 `--persist`，且真机 `--port` 禁止 `--synthetic`**。状态文件采用 GUID 唯一路径且冲突即停，结束后由用户自行确认清理。

```powershell
# 1. 创建 GUID 独立 Mock 状态文件路径（绝不覆写已有状态文件）
$MockState = Join-Path $env:TEMP ("mdl_mock_demo_" + [guid]::NewGuid().ToString("N") + ".json")
if (Test-Path -LiteralPath $MockState) { throw "Mock 状态文件已存在，拒绝覆盖: $MockState" }
Write-Output "MockState=$MockState"

# 2. 模拟推送并持久化到 Mock Flash
python -m mdl.tools.harness push mdl/tests/modules/hello --mock --mock-target esp32s31 --mock-state $MockState --synthetic --name mnist_mlp --persist --mem psram=65536 --json

# 3. 换一个全新进程（零本地缓存）重建设备全景
python -m mdl.tools.harness inspect --mock --mock-state $MockState --json

# 4. 模拟断电重启（验证 RAM 模块消失、Flash 模块自动恢复）
python -m mdl.tools.harness mock-reboot --mock --mock-state $MockState --json

# 5. 在线热更新运行参数并回读
python -m mdl.tools.harness param set mnist_mlp confidence_pct 85 --mock --mock-state $MockState --json
python -m mdl.tools.harness param get mnist_mlp --mock --mock-state $MockState --json

# 6. 卸载模拟模块（$MockState 保留供检查，不需要时请手工删除）
python -m mdl.tools.harness unload mnist_mlp --mock --mock-state $MockState --json
```

### 4.2 连接真实 AT32F435 M4 串口设备（既有 ARM 路径）

```powershell
# 读取真机状态（复用现有 M4 `json` 控制台与 MDLC 帧协议）
python -m mdl.tools.harness inspect --port COM5 --json

# 离线编译与预检（不触碰真机）
python -m mdl.tools.harness check mdl/tests/modules/hello --target at32f435 --json

# 编译、打包、推送并验证（默认 RAM-only）
python -m mdl.tools.harness push mdl/tests/modules/hello --target at32f435 --port COM5 --json
```

## 5. Python SDK 调用示例

```python
from mdl.tools.harness import MdlHarness, MockDeviceTransport

dev = MockDeviceTransport(target="esp32s31")
harness = MdlHarness(transport=dev)

meta = {
    "category": "ai",
    "role": "ai_mlp_int8",
    "capabilities": ["ai_int8", "runtime_params", "psram_weights"],
    "tpl_args": [28, 28, 10],
    "param_defs": [
        {"key": "confidence_pct", "default": 75, "min": 0, "max": 100},
    ],
    "custom_tag": "mnist",
    "module_ver": "1.2",
}

res = harness.push(
    "mdl/tests/modules/hello",
    target="esp32s31",
    name="mnist_mlp",
    persist=False,  # 默认 RAM-only
    meta=meta,
    synthetic=True,  # 仅允许离线 MockDeviceTransport
    extra_mem={"psram": 65536},
)
assert res["ok"]

# 跨主机零缓存重建全景
dev_copy = MockDeviceTransport.from_device_state(dev.export_device_state())
fresh_harness = MdlHarness(transport=dev_copy)
pano = fresh_harness.inspect()
print(pano["data"]["modules"][0]["summary"])
```

## 6. 薄 MCP Server 接入（stdio JSON-RPC 2.0）

MCP 适配层直接 1:1 转发到 `MdlHarness`，不维护第二套逻辑：

```json
{
  "mcpServers": {
    "mdl-harness": {
      "command": "python",
      "args": [
        "mdl/tools/harness/mcp_adapter.py",
        "--mock",
        "--mock-target",
        "esp32s31"
      ]
    }
  }
}
```

暴露工具：`mdl_inspect`、`mdl_check`、`mdl_push`、`mdl_unload`、`mdl_param_get`、`mdl_param_set`、`mdl_logs`、`mdl_bench_summary`、`mdl_targets`。

## 7. 字典演进规则

1. `mdl/spec/dict_v1.json` 严格遵循 **append-only**：禁止修改或删除已有数字 ID 与能力位。
2. 追加新条目后运行：
   ```powershell
   python -m mdl.tools.harness dict stamp
   python -m mdl.tools.harness dict gen-header
   ```
3. 当设备上报更高版本 `dict_ver` 或未知 ID 时，`dict_codec.py` 会在返回结果中显式输出 `dict_warnings` 与 `unknown_ids`，保留原始数字 ID，绝不静默丢弃或猜测语义。

## 8. 运行离线测试套件

```powershell
# 日常 watch 专项离线回归
python -m unittest discover -s mdl\tools\harness -p "test_k5_9o_dev_watch.py" -v

# 全量 Harness 离线回归
python -m unittest discover -s mdl\tools\harness -p "test_*.py" -v
```
