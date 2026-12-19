# MDL 跨架构自描述字典与上位机 Harness SDK

面向 **RISC-V RV32（ESP32-S31）** 与 **ARMv7-M（AT32F435）** 的统一上位机工具链、日常连续保存热更新入口与 Agent 接入层。  
零额外第三方依赖（仅使用 Python 3 标准库；连接真机串口时按需使用 `pyserial`）。

> **安全默认原则**：日常开发与本指南中的所有命令默认均为 **RAM-only（`persist=False`）**，**绝不默认刷写固件、擦除 Flash、写入持久化区或卸载他人模块**；所有编辑均在独立临时副本中进行，绝不修改仓库源码。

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

### 步骤 2：在临时工作目录生成独立可编辑副本（避免覆盖文件）

```powershell
# 每次创建独立临时目录：源码目录与输出目录严格分离，绝不修改仓库文件
$WorkDir    = Join-Path $env:TEMP ("mdl_s31_dev_" + (Get-Date -Format "yyyyMMdd_HHmmss"))
$SrcDir     = Join-Path $WorkDir "src"
$OutDir     = Join-Path $WorkDir "out"
New-Item -ItemType Directory -Force -Path $SrcDir, $OutDir | Out-Null

$ModFile    = Join-Path $SrcDir "module.c"
$EventLog   = Join-Path $OutDir "watch_events.jsonl"
$SummaryOut = Join-Path $OutDir "watch_summary.json"
Copy-Item "mdl\tests\modules\live_exec_probe\module.c" $ModFile
```

> **防覆盖护栏**：`watch` 在开串口与写任何文件前会自动拒绝 `--out`、`--event-log`、`--mock-state` 与源码文件（含相对路径、大小写、符号链接、硬链接别名）或相互重合，并返回退出码 `2`。

### 步骤 3：离线快速验证（无串口、无 `--synthetic`，真实 `mock_host` + RV32 构建）

在连板前，可先在本地跑完真实 `mock_host` + RV32 编译打包 + 模拟 RAM 推送回读 + 失败诊断拦截：

```powershell
# 3.1 正向预检（真实 mock_host + 真实 riscv32-esp-elf-gcc 编译打包，期望 EXIT=0）
python -m mdl.tools.harness check $ModFile --target esp32s31 --mock-run
Write-Output "check_good_exit=$LASTEXITCODE"

# 3.2 离线模拟 watch 闭环（1 轮，无 --synthetic，期望输出 RUNNING (RAM) 与 CRC32，EXIT=0）
python -m mdl.tools.harness watch $ModFile --mock --max-cycles 1 `
  --event-log $EventLog --out $SummaryOut
Write-Output "watch_good_exit=$LASTEXITCODE"

# 3.3 明确失败诊断（独立坏副本追加 #error，验证 mock_host 拦截：check EXIT=3，watch 0 发包保上版）
$BadFile = Join-Path $SrcDir "bad_module.c"
Copy-Item $ModFile $BadFile
Add-Content -Path $BadFile -Value "`n#error K59P_DEMO_SYNTAX_FAIL`n"

python -m mdl.tools.harness check $BadFile --target esp32s31 --mock-run
Write-Output "check_bad_exit=$LASTEXITCODE"   # 期望 3 (mock_host_failed)

python -m mdl.tools.harness watch $BadFile --mock --max-cycles 1 `
  --event-log (Join-Path $OutDir "bad_events.jsonl") `
  --out (Join-Path $OutDir "bad_summary.json")
Write-Output "watch_bad_exit=$LASTEXITCODE"   # 期望输出 [KEEP-PREV] ... (0 bytes sent)
```

### 步骤 4：只读核对 ESP32-S31 设备、SAFE_BOOT 与 ELF 身份

```powershell
# 只读查询：不推送、不擦写、不复位（确认 COM7 可达且处于只读 SAFE_BOOT）
$InspectJson = python -m mdl.tools.harness inspect --port COM7 --baud 921600 --json
$InspectJson
$Dev = ($InspectJson | ConvertFrom-Json).data.device
$ElfSha = $Dev.app_elf_sha256
Write-Output "chip=$($Dev.chip) elf=$ElfSha safe_boot=$($Dev.safe_boot) auto_restore=$($Dev.auto_restore) persist_write=$($Dev.persist_write)"
```

核对要点：
- `chip` 为 `ESP32-S31`、`arch.key` 为 `rv32`；
- `safe_boot=True`、`auto_restore=False`、`persist_write=False`（只读保护板上原有持久化应用）；
- `app_elf_sha256` 明确非空（如实板基线 `de28a8063aaf766a`），当前槽位未占用目标模块名 `live_exec_probe`。

### 步骤 5：启动安全连续 `watch`、观察“错误拦截 → 修复生效”与退出归属

```powershell
# 日常连续热开发（默认 target=esp32s31、baud=921600、mock_host 开启、RAM-only persist=False）
# 监听 $ModFile 直至 Ctrl+C；支持 Windows 默认 GBK 重定向输出，不会因诊断符号编码中止监听
python -m mdl.tools.harness watch $ModFile `
  --port COM7 --baud 921600 `
  --require-safe-boot --require-empty-target-slot `
  --expected-elf-sha256 $ElfSha `
  --unload-on-exit `
  --event-log $EventLog `
  --out $SummaryOut

# 如需脚本化限轮验证（例如 3 轮：正常 -> 故意出错 -> 修复后自动退出并卸载），加 --max-cycles 3
```

交互操作与预期现象：
1. **首次同步**：启动后自动执行 `mock_host` → RV32 编译打包 → RAM 推送 → 同名 CRC32 与 `RUNNING` 回读，输出 `[OK] cycle=1 live_exec_probe crc=0x... RUNNING (RAM)`。
2. **观察错误拦截**：用编辑器向 `$ModFile` 追加 `#error K59P_TEST` 并保存 → 本地 `mock_host` / 编译报错，输出 `[KEEP-PREV] ... (0 bytes sent; previous crc=... preserved; waiting for fix)`；**零字节发往串口**，板端旧版继续正常运行。
3. **修复并热替换**：删掉 `#error`、修改 `LIVE_EXEC_ADD` 等逻辑并保存 → 自动去重相同内容、合并构建中多次保存，重新构建并推送，输出新 CRC32 与 `RUNNING`。
4. **安全退出与资源归属**：
   - 正常按 `Ctrl+C`（或到达 `--max-cycles`）退出时：若加了 `--unload-on-exit`，退出前会先重新 `inspect` 复验设备身份、`SAFE_BOOT` 三标志、持久化存储、邻居模块与自身预期槽位/CRC，全部一致才只按名 RAM 卸载 `live_exec_probe`（绝不擦写 Flash、绝不卸载他人模块）；不加 `--unload-on-exit` 则保留当前 RAM 模块供串口继续交互。
   - 若发生串口结果不明（`outcome_unknown`/超时/断连）、身份或 `SAFE_BOOT` 漂移、意外复位、首次发送前空槽被抢占、槽位 CRC 外部变更、持久化区/邻居异动、改 `MDL_MODULE_NAME()` 或 `Ctrl+C` 中断在途传输，均立即 fail-closed **安全停止**且**拒绝自动卸载**。
5. **退出后只读复核与清理临时目录**：
   ```powershell
   python -m mdl.tools.harness inspect --port COM7 --baud 921600 --json
   Remove-Item -Recurse -Force $WorkDir
   ```

---

## 1. 当前验证边界与命令分类

### 1.1 状态总览（严格区分实测 / 仅离线 / 未覆盖）

| 状态 | 覆盖范围与关键事实 | 审计依据 |
|---|---|---|
| **真机已实测**（ESP32-S31 `SAFE_BOOT de28a8063aaf766a`） | L0/L1/L2 内核与外设驱动动态化、RAM 1000 轮加载卸载零失败；K01 自适应串口读 A/B（加载 `p50` `233.9 -> 30.0 ms`，板端 `load_us ~1.26 ms`）；K5.9-N 行为级保存热更 20 轮 `< 2s`（默认 `2000 ms`，保存至正确挑战应答 `p50=636.5 ms`、`max=676.4 ms`）；K5.9-O1 `watch` 限轮 3 轮真机实测（默认 Windows GBK 重定向不加 `-X utf8`，好 `E9AF7F5C` → `#error` 0 发包 → 修复 `4C5EA393` RUNNING → 按名卸载，空槽且三原应用 CRC 不变） | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §52–§61 |
| **仅离线已验证**（`BUILD_PASS` / `MOCK_PASS`） | `Ctrl+C` 空闲退出与在途推送保守拒卸、构建中并发快速多存合并、首次发送前空槽外部抢占、运行期/卸载前身份与 `SAFE_BOOT` 三标志漂移拒发/拒卸、输出路径与硬链接别名防覆盖、K5.9-N1 严格 `<2000 ms` 原始耗时边界（`1999.999/2000/2000.001`）与自定义预算隔离、K01 四端源码可比性机检与离线汇总 | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §55–§61 |
| **未覆盖 / 暂未采集** | 同 SoC/主频实板 LuatOS 与 MicroPython K01 基线对比（未获刷机授权采集，不报跨运行时倍数）；生产级 `--persist` 写入、Flash 擦除与 L3 破坏性异常注入（当前 `SAFE_BOOT` 只读保护板上三原应用）；ESP32-S31 PMP 硬件写隔离（当前明确为 RV32 可信原生插件模式） | [docs/mdl_audit.md](../../../docs/mdl_audit.md) §55–§61 |

### 1.2 日常工程命令 vs 试验 / 验收脚本

| 类别 | 入口 | 用途 |
|---|---|---|
| **日常工程命令** | `python -m mdl.tools.harness targets --probe` / `inspect` / `check` / `push` / `watch` / `unload` / `param` / `logs` / `dict` | ESP32-S31（及 AT32F435）日常开发、预检、连续保存 RAM 热更新与只读核查 |
| **日常工程命令（既有 ARM）** | `python mdl/tools/watch.py ...` | 既有 ARM AT32F435 独立监听入口（保持不动） |
| **试验 / 基准脚本** | `python -m mdl.tools.harness bench-offline`、`watch-e2e`（`save_to_effective.py`）、`mdl/tests/bench/k01_cross_runtime/summarize_k01_evidence.py` | 离线构建基准、7 节点 CRC 延迟试验、K01 跨运行时离线证据汇总审计 |
| **HIL 验收脚本** | `mdl/tests/hil/esp32s31_kernel/hil_verify/run_hil_{l0,l1,l2,ram1000,k01_load_ab,watch_exec_e2e}.py` | 带前置证据链门控的 ESP32-S31 分级实板验收与行为级 `<2s` 临时副本验收 |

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

> 以下示例使用 `--mock --synthetic --persist` 仅用于离线演示跨进程状态重建与参数热更新，**切勿对真机默认开启 `--persist`，且真机 `--port` 禁止 `--synthetic`**。

```powershell
# 1. 跨进程模拟设备状态（将临时 mock 状态放在 $env:TEMP，避免污染仓库）
$MockState = Join-Path $env:TEMP "mdl_mock_demo_state.json"
python -m mdl.tools.harness push mdl/tests/modules/hello --mock --mock-target esp32s31 --mock-state $MockState --synthetic --name mnist_mlp --persist --mem psram=65536 --json

# 2. 换一个全新进程（零本地缓存）重建设备全景
python -m mdl.tools.harness inspect --mock --mock-state $MockState --json

# 3. 模拟断电重启（验证 RAM 模块消失、Flash 模块自动恢复）
python -m mdl.tools.harness mock-reboot --mock --mock-state $MockState --json

# 4. 在线热更新运行参数并回读
python -m mdl.tools.harness param set mnist_mlp confidence_pct 85 --mock --mock-state $MockState --json
python -m mdl.tools.harness param get mnist_mlp --mock --mock-state $MockState --json

# 5. 卸载模拟模块并清理状态文件
python -m mdl.tools.harness unload mnist_mlp --mock --mock-state $MockState --json
Remove-Item -Force $MockState -ErrorAction SilentlyContinue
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
