# MDL 跨架构自描述字典与上位机 Harness SDK

面向 **ARMv7-M（AT32F435）** 与 **RISC-V RV32（ESP32-S31）** 的统一上位机工具链与 Agent 接入层。  
零额外第三方依赖（仅使用 Python 3 标准库；连接真机串口时按需使用 `pyserial`）。

## 1. 目录结构与单一事实源

| 路径 | 职责 |
|---|---|
| `mdl/spec/dict_v1.json` | Append-only 版本化功能/资源/参数字典（含规范化 `dict_crc32`） |
| `mdl/spec/mdl_dict_v1.h` | 由 `dict_v1.json` 自动生成的架构无关 C99 头文件（ARM 与 RV32 共享 `#include`） |
| `mdl/tools/harness/dict_codec.py` | 字典加载、CRC 校验、紧凑二进制编解码（几十字节）、版本冲突告警、C 头文件生成 |
| `mdl/tools/harness/targets.py` | 跨架构 Target Profile（`at32f435` / `esp32s31`）与工具链探测 |
| `mdl/tools/harness/transport.py` | `DeviceTransport` 抽象、`MockDeviceTransport`（多槽位/分段内存/持久化/故障注入）、`SerialDeviceTransport` |
| `mdl/tools/harness/core.py` | 核心引擎 `MdlHarness`（确定性 JSON 返回、毫秒级分段耗时、面向 Agent 的 `next_action`） |
| `mdl/tools/harness/cli.py` / `__main__.py` | 统一命令行入口与规范退出码 |
| `mdl/tools/harness/mcp_adapter.py` | 极薄 MCP stdio JSON-RPC 2.0 适配层，1:1 委托 `MdlHarness` |
| `mdl/tools/harness/test_harness.py` | `unittest` 自动化测试套件 |

## 2. 退出码规范（适用于 dsh / Shell / Coding Agent）

| 退出码 | 含义 | 典型场景 |
|:---:|---|---|
| `0` | 成功 | 命令执行完成 |
| `2` | 参数/输入错误 | 缺少文件、非法参数值、未指定传输端 |
| `3` | 构建/预检/字典错误 | 编译失败、链接失败、pack 失败、元数据编码或字典校验失败 |
| `4` | 设备/传输/运行时错误 | 串口超时、OOM、ABI 不匹配、架构不匹配、模块未加载 |
| `5` | 冲突错误 | GPIO/外设引脚冲突、槽位已满、控制台命令名冲突 |

## 3. 命令行调用示例

支持以下两种等价调用方式：
- `python -m mdl.tools.harness <subcommand> [options]`
- `python mdl/tools/harness/cli.py <subcommand> [options]`

### 3.1 人类交互式查看

```powershell
# 查看内置跨架构 Target Profile 及本地工具链探测
python -m mdl.tools.harness targets --probe

# 零本地缓存查看设备全景（Mock ESP32-S31）
python -m mdl.tools.harness inspect --mock --mock-target esp32s31

# 查看字典版本与 CRC32，并验证 mdl_dict_v1.h 与 dict_v1.json 一致
python -m mdl.tools.harness dict info
python -m mdl.tools.harness dict gen-header --check
```

### 3.2 `dsh` / Shell 脚本 / Coding Agent（`--json` 确定性输出）

```powershell
# 1. 跨进程模拟设备状态：向 ESP32-S31 Mock 推送带字典元数据的 INT8 MLP 模块（持久化到 Flash）
python -m mdl.tools.harness push mdl/tests/modules/hello --mock --mock-target esp32s31 --mock-state ./mock_dev.json --synthetic --name mnist_mlp --persist --mem psram=65536 --json

# 2. 换一个全新进程（零本地缓存）重建设备全景
python -m mdl.tools.harness inspect --mock --mock-state ./mock_dev.json --json

# 3. 模拟断电重启（验证 RAM 模块消失、Flash 模块自动恢复）
python -m mdl.tools.harness mock-reboot --mock --mock-state ./mock_dev.json --json

# 4. 在线热更新运行参数并回读
python -m mdl.tools.harness param set mnist_mlp confidence_pct 85 --mock --mock-state ./mock_dev.json --json
python -m mdl.tools.harness param get mnist_mlp --mock --mock-state ./mock_dev.json --json

# 5. 卸载模块
python -m mdl.tools.harness unload mnist_mlp --mock --mock-state ./mock_dev.json --json
```

### 3.3 连接真实 AT32F435 M4 串口设备

```powershell
# 读取真机状态（复用现有 M4 `json` 控制台与 MDLC 帧协议）
python -m mdl.tools.harness inspect --port COM5 --json

# 离线编译与预检（不触碰真机）
python -m mdl.tools.harness check mdl/tests/modules/hello --target at32f435 --json

# 编译、打包、推送并验证
python -m mdl.tools.harness push mdl/tests/modules/hello --target at32f435 --port COM5 --json
```

## 4. Python SDK 调用示例

```python
from mdl.tools.harness import MdlHarness, MockDeviceTransport

dev = MockDeviceTransport(target="esp32s31")
harness = MdlHarness(transport=dev)

meta = {
    "category": "ai",
    "role": "ai_mlp_int8",
    "capabilities": ["ai_int8", "runtime_params", "psram_weights", "flash_persist"],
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
    persist=True,
    meta=meta,
    synthetic=True,
    extra_mem={"psram": 65536},
)
assert res["ok"]

# 跨主机零缓存重建全景
dev_copy = MockDeviceTransport.from_device_state(dev.export_device_state())
fresh_harness = MdlHarness(transport=dev_copy)
pano = fresh_harness.inspect()
print(pano["data"]["modules"][0]["summary"])  # "28x28->10 INT8 MLP [mnist]"
```

## 5. 薄 MCP Server 接入（stdio JSON-RPC 2.0）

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

## 6. 字典演进规则

1. `mdl/spec/dict_v1.json` 严格遵循 **append-only**：禁止修改或删除已有数字 ID 与能力位。
2. 追加新条目后运行：
   ```powershell
   python -m mdl.tools.harness dict stamp
   python -m mdl.tools.harness dict gen-header
   ```
3. 当设备上报更高版本 `dict_ver` 或未知 ID 时，`dict_codec.py` 会在返回结果中显式输出 `dict_warnings` 与 `unknown_ids`，保留原始数字 ID，绝不静默丢弃或猜测语义。

## 7. 运行测试

```powershell
python -m unittest mdl/tools/harness/test_harness.py -v
```
