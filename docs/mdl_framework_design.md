# MDL 跨架构动态固件加载框架功能设计（v2.1）

> 本文档固化当前已完成真机验证的 MDL 框架能力边界、跨架构（ARMv7-M + RISC-V RV32）设计、版本化字典自描述协议、Agent-Ready 上位机 Harness SDK、物理字节容量双 Bank Flash 持久化机制，以及下一阶段“极简微内核宿主瘦身 + 通用外设/两段式中断”演进路线。
>
> **当前权限与验证边界声明（依 `docs/mdl_audit.md` 审计基线严格标注）**：
> - **ESP32-S31（RV32）当前执行模型为「可信原生插件（Trusted Native Plugin）」**：`mdl/arch/rv32/arch_rv32.c` 的 PMP 隔离与非特权入口尚未在硬件上实装，模块在宿主上下文同步调用，尚不具备任意异常/死循环故障隔离与逐模块硬件看门狗强杀能力。硬件沙箱验收须在独立阶段二完成真机反向故障测试后方可成立。
> - **容量口径**：Flash 持久化受限于 `128 KiB/Bank` 物理字节上限；运行时注册表当前有 `32` 个槽位上限；并发模型当前为共享宿主任务/LVGL 线程，并非 32 个独立隔离执行环境。

---

## 1. 核心设计目标

对标 LuatOS / MicroPython 等脚本化嵌入式方案，解决传统嵌入式“改一行代码重烧整机、重启中断业务”的痛点，同时保留 **C/C++ 原生机器码性能、零 GC 停顿与硬件级沙箱隔离**：

1. **无重启、无整机复位热加载与原地热替换**：上位机将标准 C 模块编译为位置无关（PIC）的 `.mdl` 镜像，经串口/USB-CDC 下发，板端在可执行内部 SRAM 中完成重定位与缓存同步后直接原生运行；同名推送支持原子替换，初始化或写盘失败自动回滚到旧版本。
2. **跨架构可移植（不绑定单一指令集）**：同一套 `host_api.h` + `mdl_ui_api.h` 业务模块源码无需 `#ifdef` 即可交叉编译并打包给 **ARM Cortex-M4（AT32F435）** 与 **RISC-V RV32IMAFCB（ESP32-S31）**。
3. **跨主机零本地缓存自省（版本化字典）**：单片机插到任意一台新电脑上，Harness 仅靠一次 `inspect` 即可读回设备架构、分区剩余物理容量、已加载/已落盘模块清单、语义化功能摘要与实时参数，而板端仅存几十字节紧凑 ID 元数据（`.mdl_dict_meta`）。
4. **真实落盘与抗断电双 Bank 持久化**：容量按**实际物理 Flash 字节数**与**物理可执行 IRAM 字节数**管理（无人工数量墙），双 Bank 乒乓提交 + CRC32 校验，断电撕裂自动回退上一代完整 Bank。
5. **Agent-Ready 上位机 Harness**：提供统一 Python SDK、JSON CLI、MCP 适配器，直接接入 `dsh` 或任意 Coding Agent，输出结构化错误码、`next_action` 与 RAM/Flash 分叉告警。

---

## 2. 系统分层架构

```mermaid
flowchart TB
    subgraph PC["上位机层 (Agent / CLI / dsh / MCP)"]
        H["mdl/tools/harness<br/>inspect / check / push / unload / param / dict"]
        P["mdl/tools/packer.py<br/>ARMv7-M (R_ARM_RELATIVE) + RV32 (R_RISCV_RELATIVE) + .mdl_dict_meta"]
        D["mdl/spec/dict_v1.json<br/>dict_ver=1, CRC32=0xD29338BB"]
        H --> P
        H --> D
    end

    subgraph PROTO["传输协议层 (MDLC 二进制帧 + JSON 控制台)"]
        U["USB-CDC (AT32F435) / UART0 921600bps (ESP32-S31)<br/>CMD_LOAD / CMD_LOAD_PERSIST / CMD_UNLOAD / PARAM_GET / PARAM_SET / json"]
    end

    subgraph MCU["设备侧 MDL 运行时"]
        L["跨架构动态加载器<br/>reloc_arm / reloc_rv32 + cache_sync + fence.i"]
        S["双 Bank 原子 Flash 持久化<br/>mdl_store (2x128KiB, 按物理字节受限, CRC32 校验)"]
        R["按需分配模块注册表 + 资源仲裁 + 原子回滚"]
        A["ABI 能力边界<br/>host_api_t (v10) + mdl_ui_api_t (handle 隔离)"]
        M["动态原生 .mdl 组件<br/>算法 / AI 推理 / 交互 UI / 驱动组件"]
        L --> R
        S --> L
        R --> A
        A --> M
    end

    PC <--> PROTO
    PROTO <--> MCU
```

---

## 3. 关键模块与契约设计

### 3.1 跨架构 PIC 镜像格式与重定位（ARMv7-M + RV32）

- **统一线格式**：[mdl_format.h](file:///C:/self_staff/embedded_sandbx/mdl/core/mdl_format.h) 96 字节 `mdl_header_t` + `[.text][.data][.got][relocs][resources][.mdl_dict_meta]`，带全负载 CRC32 与 `abi_ver` / `arch` 强校验。
- **ARMv7-M（`arch=1`）**：`-fPIC -msingle-pic-base -mpic-register=r9`，`R_ARM_RELATIVE (23)` 重定位，MPU 区域隔离 + SVC 提权门。
- **RISC-V RV32（`arch=2`）**：[mdl/arch/rv32/](file:///C:/self_staff/embedded_sandbx/mdl/arch/rv32/reloc_rv32.c)，`-march=rv32imafcb_zicsr_zifencei -fPIC -mno-relax`，`R_RISCV_RELATIVE (3)` 重定位，加载后执行 `esp_cache_msync()` D-Cache 写回 / I-Cache 失效 + `fence.i` 指令同步。**（当前为可信原生插件模式；PMP 硬件隔离、独立任务执行、异常恢复与逐模块看门狗待阶段二实现并真机验收。）**
- **统一打包器**：[packer.py](file:///C:/self_staff/embedded_sandbx/mdl/tools/packer.py) 同时支持 ARMv7-M 与 RV32 ELF32 `.so`，自动提取资源声明与 `.mdl_dict_meta` 并做构建期白名单检查。

### 3.2 版本化字典自描述（零缓存跨主机）

- **字典源文件**：[dict_v1.json](file:///C:/self_staff/embedded_sandbx/mdl/spec/dict_v1.json)（`dict_ver=1`，`dict_crc32=0xD29338BB`），自动生成同步的 C 头文件 [mdl_dict_v1.h](file:///C:/self_staff/embedded_sandbx/mdl/spec/mdl_dict_v1.h)。
- **MCU 侧开销**：模块通过 `.mdl_dict_meta` 段仅携带 30~70 字节紧凑二进制（`category_id`、`role_id`、`cap_bits`、`tpl_args[]`、`param_defs[]`），不存长英文/中文描述字符串。
- **上位机展开**：[dict_codec.py](file:///C:/self_staff/embedded_sandbx/mdl/tools/harness/dict_codec.py) 在任意新主机上按 `dict_ver` + `dict_crc32` 展开为完整人类/Agent 可读摘要与参数约束；遇未知高版本 ID 降级保留原始数值并发出版本告警。

### 3.3 物理字节容量与双 Bank 原子持久化

- **物理字节治理**：[mdl_persist_esp.c](file:///C:/self_staff/embedded_sandbx/mdl/tests/hil/esp32s31_mdl/main/mdl_persist_esp.c) 取消固定数量上限，持久化分区 `mdl_store`（`256 KiB = 2 × 128 KiB` 双 Bank）严格按物理字节数判断容量；运行时槽位采用按需分配指针表，空槽零开销。
- **断电原子提交协议**：
  1. 预检 `mdl_persist_can_fit()`，容量不足直接拒绝，不触碰 RAM/UI；
  2. 先在非活动 Bank 按 4 KiB 扇区擦除 `[0 .. align4k(data_pos))`（立即失效旧头，活动 Bank 完好无损）；
  3. 写入全部 payload；
  4. 最后写入含 `BANK_MAGIC` + 单调递增 `seq` + 全负载 `CRC32` 的 `bank_hdr_t` 完成原子翻转；
  5. Flash 提交成功后再提交 UI 并回收旧版本，杜绝 RAM/Flash 脑裂。
- **单模块独立卸载与影子检测**：支持 `unload <name> --forget` 原子移除单个持久化模块；`inspect` 透传 `persisted_modules` 清单并自动告警 `WARN[flash_unloaded_shadow]` 与 `WARN[ram_flash_diverged]`。

### 3.4 跨架构句柄隔离 UI 服务 ABI

- **头文件**：[mdl_ui_api.h](file:///C:/self_staff/embedded_sandbx/mdl/host/mdl_ui_api.h) 通过向后兼容的 `mdl_host_api_ext_t` 包装 `host_api_t`（不破坏 ABI v10），向动态模块屏蔽具体图形库指针（零 LVGL/ESP32 头文件泄露），所有控件通过整型 `mdl_ui_obj_t` 句柄隔离，并在模块卸载或热替换时自动摘除回调并回收全部对象与画布内存。
- **同一份业务源码**（如 `app_rgb_lab`、`app_panel_v1`、`app_panel_v2`）已验证零 `#ifdef` 同时交叉编译打包为 RV32 与 ARMv7-M `.mdl`。

### 3.5 Agent-Ready Harness SDK

- 目录：[mdl/tools/harness/](file:///C:/self_staff/embedded_sandbx/mdl/tools/harness/README.md)
- 命令：`inspect` / `check` / `push [--persist]` / `unload [--forget]` / `param get|set` / `logs` / `bench` / `targets` / `dict info|gen-header|decode`
- 特性：连接真实串口自动由 `arch_id` 识别目标板（`at32f435` / `esp32s31`），打开串口前预设 `DTR=False, RTS=False` 防止意外复位；支持离线 `MockDeviceTransport` 全流程仿真与故障注入（18/18 单测通过）。

---

## 4. 真机已验证核心指标（ESP32-S31-Korvo-1 V1.0 + SUB3 V1.3）

| 验证维度 | 真机实测结果 | 备注 |
|---|---|---|
| 动态原生计算性能（K01 DSP 基准） | **100.02% ~ 100.04%** 静态 RTOS 基线（7.04 M pts/s） | RV32 320 MHz 内部可执行 SRAM |
| 参数热更新延迟（921600 bps，100 轮） | `p50 = 3.07 ms`，`p95 = 5.53 ms`（目标 `<= 10 ms`） | 零重启、零闪存擦写 |
| 2.3 KB 模块热加载 / 全链路 Edit-to-Run | 下发加载 `p50 = 39.46 ms`；编译+打包+加载 `p50 = 228.1 ms` | 100 轮加载/卸载 `0 B` 泄漏 |
| 手写数字神经网络热替换（FP32 → INT8） | 识别率 `10/10`，体积缩小 `3.43×`，推理耗时 `~155 µs` | 同名原地无感替换 |
| 严格反状态机动态 LVGL 桌面（T7.1 ~ T7.7） | 宿主 ELF `0/10` 业务串/`0/4` 符号；随机 `NONCE` 运行期盲编译注入 200 ms 验证通过；15 轮循环 `lv_objs` / `IRAM` / `PSRAM` 全部 `0` 泄漏 | 1 kHz 硬件定时器全程 `over_1100us = 0` |
| 物理字节容量与断电撕裂对抗测试（P1 ~ P8） | **8 个并发 App** 跨硬复位恢复；第 3 个 46 KB 模块超出 128 KiB 物理上限预检拦截 0 脑裂；真机损坏活动 Bank CRC32 后硬复位自动回退上一代 Bank；组件 `module_init()` 冷启动自动触发 WS2812 | 含 8 次真实硬件 RTS 复位验证 |
| 跨平台回归（AT32F435 + Harness） | `build.ps1 all` **6/6 BUILD OK**；`test_harness.py` **18/18 OK** | 不破坏原 ARMv7-M 目标 |

---

## 5. 下一阶段架构演进路线（微内核宿主瘦身）

当前 ESP32-S31 原型为快速打通桌面闭环，将 `LVGL (462 KB)`、`GT1151`、`WS2812` 与 `SpringBoard` 壳静态编译在宿主内（总固件 795 KB），尚偏重型。下一阶段将严格回归**极简微内核宿主**定位：

1. **阶段 A（剥离具体器件驱动 + 补齐两段式中断）**：
   - 宿主移除 `GT1151`、`WS2812` 等具体器件驱动，仅保留器件无关的总线原语（GPIO / I2C / SPI / UART / ADC / RMT 原始脉冲 / Timer）；
   - 将 AT32F435 已验证的**两段式中断路由**（宿主极简特权 ISR 捕事件 → 投递至目标槽位 `module_event()` 沙箱执行）移植到 ESP32-S31；
   - `gt1151_drv.mdl`、`ws2812_drv.mdl`、`es8389_drv.mdl` 全部改为可热替换、可落盘的动态驱动组件。
2. **阶段 B（模块间服务总线 + 剥离静态 LVGL）**：
   - 宿主移除静态链接的 `LVGL` 与桌面壳，仅保留裸 Framebuffer / RGB DMA 送显原语，将宿主瘦身回 ~200 KB 级微内核；
   - 引入轻量 **MDL Service Registry**，允许 `ui_lvgl.mdl`、`drv_touch.mdl`、`lua_repl.mdl` 作为可选服务型 MDL 动态加载并向其他 App 导出接口——不加载 UI/解释器时宿主零额外开销。
