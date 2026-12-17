# K1：ESP32-S31 RV32 硬件隔离能力实查与限制分析

> 依据 ESP-IDF v6.1 真实源码（`IDF_PATH = C:/self_staff/esp_demo/.tools/esp-idf`）与 ESP32-S31 硅片约束逐项核对，不假设其他 RISC-V MCU（如 CH32V307 / 裸机 FreeRTOS-MPU）方案可直接套用。

## 1. ESP32-S31 硬件与 ESP-IDF v6.1 实查事实

| 维度 | ESP-IDF v6.1 / 硅片源码依据 | 实查结论 |
|---|---|---|
| **PMP / PMA 硬件资源** | `components/esp_hw_support/port/esp32s31/cpu_region_protect.c:335-352`<br>`soc_caps.h`: `SOC_CPU_PMP_REGION_GRANULARITY=128`, `SOC_CPU_CORES_NUM=2` | ESP32-S31 提供 16 个 PMA 区域与 16 个 PMP 区域（写 `pmpaddr >= 16` 在 rev v0.0 硅片直接触发非法指令异常）；**硬件不支持重叠 PMP 区域**（重叠配置直接 fault）。 |
| **启动期 PMP 锁定 (`PMP_L`)** | `cpu_region_protect.c:127-330` (`esp_cpu_configure_valid_regions`) | 应用进入 `app_main()` **之前**，IDF 已用 `PMP_L`（Lock bit）锁定 CPU subsystem、Peripherals、ROM、HP TCM SRAM、Flash、PSRAM、LP SRAM 全部有效区域。RISC-V 规范规定 `PMP_L=1` 的表项在硬件复位前**不可修改**，且剩余未锁定表项不能与已锁定区间重叠来收窄权限。 |
| **权限级 (M-Mode / U-Mode) 与上下文切换** | `components/freertos/FreeRTOS-Kernel/portable/riscv/portasm.S:602-883`<br>`components/riscv/vectors.S:76-205, 408-417` | 默认 FreeRTOS 全部运行在 **M-Mode**（仅 `CONFIG_SECURE_ENABLE_TEE` 将整个 REE 放 U-Mode，不支持按 FreeRTOS 任务粒度切换 M/U-Mode）；`rtos_int_exit` 与 `_return_from_exception` **不保存/恢复 `mstatus.MPP`，也不按任务切换 PMP CSR**。 |
| **硬件栈越界保护** | `portasm.S:869-878`, `vectors_clic.S:13-17` (`CONFIG_ESP_SYSTEM_HW_STACK_GUARD`) | **已支持且可用**：ESP32-S31 的 ASSIST_DEBUG 硬件栈监视器在每次 FreeRTOS 任务切换时自动装载当前任务 `[pxStack, pxEndOfStack]` 边界，栈溢出立即触发硬件异常。 |
| **同步异常入口与可恢复机制** | `components/riscv/vectors_clic.S:47-52` (`_vector_table -> _panic_handler`)<br>`components/riscv/vectors.S:371-373, 408-417` | **可安全拦截恢复**：所有同步 CPU 异常统一走 `_vector_table -> _panic_handler -> call xt_unhandled_exception(frame)`；若 `xt_unhandled_exception` 返回，`_return_from_exception` 会从 `frame->mepc` 恢复 `mepc`、恢复通用寄存器并执行 `mret`。通过链接器 `-Wl,--wrap=xt_unhandled_exception` 可精准识别模块任务同步异常并重定向到恢复跳板，**无需系统复位**。 |
| **PMA 非法地址硬件拦截** | `cpu_region_protect.c:56-105` | `[0x0, SOC_CPU_SUBSYSTEM_LOW)` 及各地址空洞已被锁定为 `PMA_NONE`，模块空指针解引用（`0x0`）和非法空洞访存会确定性触发 Load/Store Access Fault（`mcause=5/7`），进入上述异常拦截路径。 |

## 2. K1 实际实现的隔离与生命周期能力（诚实边界）

### 已实现（`IMPLEMENTED` + `BUILD_PASS` + `MOCK_PASS`）

1. **每模块独立执行上下文**：每个已加载槽位拥有独立 FreeRTOS worker task（独立任务栈 `4 KiB` + 独立请求队列，优先级低于宿主 UART/MDLC 加载通道与 Supervisor Watchdog）。
2. **锁外业务执行**：`module_init()`、`module_cmd()`、`module_event()` 均在模块自身 worker task 中执行，**全程不持有宿主管理锁 `s_rt_mtx`**；模块执行或阻塞时加载通道持续可响应。
3. **初始化有界超时**：`module_init()` 限时 `MDL_K1_INIT_TIMEOUT_MS = 2000 ms`，超时由宿主强杀该临时 worker task 并原子回滚旧模块与资源。
4. **同步异常隔离与无复位恢复**：`__wrap_xt_unhandled_exception` 检查当前运行任务是否属于某模块槽位（且不在 ISR 嵌套中）；若命中，记录 `(slot, mod_name, mcause, mepc, mtval, text_offset)`，改写 `frame->mepc = mdl_k1_fault_trampoline` 后安全返回 `mret`，标记该槽 `FAULTED` 并由 Supervisor 异步回收该槽内存、硬件资源、服务与中断；若命中宿主任务则原样转发 `__real_xt_unhandled_exception`。
5. **Supervisor Watchdog 死循环强杀**：独立高优先级 Supervisor 任务（每 100 ms 巡检），检测运行超时（`MDL_K1_EXEC_TIMEOUT_MS = 3000 ms` 且未通过 `watchdog_feed()` 续期、非合法 `delay_ms`/等待事件休眠状态），执行 `vTaskDelete()` 强杀失控模块并全量回收其内存、GPIO、服务（K2）与中断（K3）。
6. **ASSIST_DEBUG 硬件栈监视**：`sdkconfig.defaults` 开启 `CONFIG_ESP_SYSTEM_HW_STACK_GUARD=y`。

### 明确限制（不得宣称为硬件级内存写隔离沙箱）

- **无 U-Mode + 动态 PMP 内存写保护**：由于 ESP-IDF v6.1 在 `app_main()` 前已用 `PMP_L` 锁定了 SRAM/PSRAM 且 FreeRTOS port 不在上下文切换时切换 `MPP`/PMP，**运行在 M-Mode 下的模块代码在硬件上仍可读写同一芯片合法 SRAM/PSRAM 地址**。
- **诚实定性**：`esp32s31_kernel` 在 `json` 遥测中显式上报 `"isolation_model": "per-task+hw-stack-guard+trap-recovery+watchdog (non-PMP-sandbox)"`，**绝不将当前阶段宣称为硬件内存隔离沙箱**。

## 3. 后续升级到真正 U-Mode + 动态 PMP 硬件沙箱的替代/演进路线

若未来需要防御恶意模块任意改写宿主 SRAM/PSRAM，需对 ESP-IDF 底层实施以下 4 项定制改造（超出标准应用工程范围）：

1. 定制 `esp_cpu_configure_valid_regions()`：对内部 SRAM/PSRAM 区域**去掉 `PMP_L`**（改为仅对 U-Mode 生效的 unlocked PMP），并将宿主内存与模块可分配区划分为互不重叠的地址区间（满足 ESP32-S31 无重叠 PMP 约束）。
2. 为每个模块分配 128 字节对齐（满足 `SOC_CPU_PMP_REGION_GRANULARITY=128`）的独立 text/data/stack 块，并预留 4 个动态 PMP 表项。
3. 修改 `portasm.S` 与 `vectors.S`：在 TCB 中保存/恢复每任务的 `mstatus.MPP`（U-Mode = `0b00`）与 4 个动态 PMP 表项；`_return_from_exception` 恢复 `mstatus`。
4. 将 `host_api_t` 入口改为 U-Mode `ecall`（`mcause=8`）系统调用门，在 M-Mode trap 入口校验调用参数指针是否落入该模块自身内存区间。
