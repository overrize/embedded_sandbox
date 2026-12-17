"""
Cross-architecture Target Profile abstractions for the MDL Harness SDK.

Encapsulates architecture constants, compiler/linker flags, toolchain discovery
(PATH + env override + known Windows fallback locations), segmented memory
budgets, and peripheral/resource descriptions for:
  - at32f435 (ARM Cortex-M4F, MDL_ARCH_ARMV7M = 1)
  - esp32s31 (RISC-V RV32,    MDL_ARCH_RV32   = 2)
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MDL_ROOT = HERE.parent.parent

MDL_ARCH_ARMV7M = 1
MDL_ARCH_RV32 = 2


def parse_host_abi_version(host_api_h: Path | None = None) -> int:
    path = host_api_h or (MDL_ROOT / "host" / "host_api.h")
    try:
        text = path.read_text(encoding="utf-8")
        m = re.search(r"#define\s+HOST_API_ABI_VERSION\s+(\d+)", text)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return 10


@dataclass(frozen=True)
class MemoryRegionSpec:
    key: str
    label: str
    total_bytes: int
    executable: bool = False
    dma_capable: bool = False
    persistent: bool = False
    alignment_rule: str = "4-byte"
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolchainSpec:
    prefix: str
    gcc_name: str
    env_var: str
    fallback_globs: tuple[str, ...]
    cflags: tuple[str, ...]
    ldflags: tuple[str, ...]
    reloc_type: str
    pic_model: str

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["fallback_globs"] = list(self.fallback_globs)
        d["cflags"] = list(self.cflags)
        d["ldflags"] = list(self.ldflags)
        return d


@dataclass(frozen=True)
class TargetProfile:
    name: str
    aliases: tuple[str, ...]
    arch_id: int
    arch_name: str
    board_id: int
    chip: str
    board: str
    isa: str
    clock_mhz: int
    abi_ver: int
    max_slots: int
    text_region_size: int
    data_region_size: int
    isolation: str
    toolchain: ToolchainSpec
    memory_regions: tuple[MemoryRegionSpec, ...]
    resources: dict[str, Any] = field(default_factory=dict)
    board_pins_def: str | None = None
    host_api_h: str | None = None
    native_packer_supported: bool = True

    def memory_map(self) -> dict[str, MemoryRegionSpec]:
        return {r.key: r for r in self.memory_regions}

    def to_dict(self, *, include_toolchain_probe: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "aliases": list(self.aliases),
            "arch_id": self.arch_id,
            "arch_name": self.arch_name,
            "board_id": self.board_id,
            "chip": self.chip,
            "board": self.board,
            "isa": self.isa,
            "clock_mhz": self.clock_mhz,
            "abi_ver": self.abi_ver,
            "max_slots": self.max_slots,
            "slot_limits": {
                "text_region_size": self.text_region_size,
                "data_region_size": self.data_region_size,
            },
            "isolation": self.isolation,
            "toolchain": self.toolchain.to_dict(),
            "memory_regions": [r.to_dict() for r in self.memory_regions],
            "resources": self.resources,
            "board_pins_def": self.board_pins_def,
            "native_packer_supported": self.native_packer_supported,
        }
        if include_toolchain_probe:
            out["toolchain_probe"] = probe_toolchain(self)
        return out


def _build_default_targets() -> dict[str, TargetProfile]:
    abi_ver = parse_host_abi_version()
    host_api_path = str(MDL_ROOT / "host" / "host_api.h")
    board_pins_path = str(MDL_ROOT / "host" / "board_pins.def")

    at32f435 = TargetProfile(
        name="at32f435",
        aliases=("arm", "armv7m", "cortex-m4", "at32", "at32f435vct7"),
        arch_id=MDL_ARCH_ARMV7M,
        arch_name="armv7m",
        board_id=1,
        chip="AT32F435VCT7",
        board="UYUP-RPI-A-2.4",
        isa="ARMv7E-M (Cortex-M4F, Thumb-2)",
        clock_mhz=288,
        abi_ver=abi_ver,
        max_slots=4,
        text_region_size=16 * 1024,
        data_region_size=8 * 1024,
        isolation="ARMv7-M MPU (8 regions, power-of-2 natural alignment, unprivileged module tasks)",
        toolchain=ToolchainSpec(
            prefix="arm-none-eabi-",
            gcc_name="arm-none-eabi-gcc",
            env_var="MDL_ARM_GCC",
            fallback_globs=(
                r"C:\Program Files (x86)\Arm GNU Toolchain arm-none-eabi\*\bin\arm-none-eabi-gcc.exe",
                r"C:\Program Files\Arm GNU Toolchain arm-none-eabi\*\bin\arm-none-eabi-gcc.exe",
                r"C:\arm-gnu-toolchain\*\bin\arm-none-eabi-gcc.exe",
            ),
            cflags=(
                "-mcpu=cortex-m4",
                "-mthumb",
                "-mfloat-abi=hard",
                "-mfpu=fpv4-sp-d16",
                "-fPIC",
                "-msingle-pic-base",
                "-mpic-register=r9",
                "-mno-pic-data-is-text-relative",
                "-ffunction-sections",
                "-fdata-sections",
                "-nostdlib",
                "-nostartfiles",
                "-O1",
                "-g",
                "-Wall",
                "-Wextra",
            ),
            ldflags=(
                "-mcpu=cortex-m4",
                "-mthumb",
                "-mfloat-abi=hard",
                "-mfpu=fpv4-sp-d16",
                "-nostdlib",
                "-shared",
                "-Wl,-Bsymbolic",
                "-Wl,--no-undefined",
                "-Wl,--gc-sections",
                "-static-libgcc",
            ),
            reloc_type="R_ARM_RELATIVE (23)",
            pic_model="single-pic-base(r9) + GOT",
        ),
        memory_regions=(
            MemoryRegionSpec(
                key="sram_arena",
                label="SRAM Buddy Arena (Text + Data + Heap/Stack)",
                total_bytes=128 * 1024,
                executable=True,
                dma_capable=False,
                persistent=False,
                alignment_rule="power-of-2 natural (MPU)",
                notes="128KB buddy-managed arena carved out of 384KB on-chip SRAM; per-slot text<=16KB, data<=8KB.",
            ),
            MemoryRegionSpec(
                key="dram",
                label="Host System SRAM (FreeRTOS + Drivers)",
                total_bytes=256 * 1024,
                executable=False,
                dma_capable=True,
                persistent=False,
                alignment_rule="4-byte",
                notes="Host-private SRAM outside module MPU window.",
            ),
            MemoryRegionSpec(
                key="flash_persist",
                label="Flash Persist Store (Dual-Bank)",
                total_bytes=16 * 1024,
                executable=False,
                dma_capable=False,
                persistent=True,
                alignment_rule="2KB flash sector",
                notes="Last 16KB of 256KB internal Flash; restores persisted .mdl set on boot.",
            ),
        ),
        resources={
            "gpio_whitelist": [
                {"id": 0, "pin": "PD10", "label": "LEDB (LED3 blue)", "owner": "YIELDS:host_alive_led"},
                {"id": 1, "pin": "PE15", "label": "LEDG (LED4 green)", "owner": "YIELDS:host_usb_led"},
                {"id": 2, "pin": "PA3", "label": "BTN0 (SW3)", "owner": "FREE"},
                {"id": 3, "pin": "PE2", "label": "BTN1 (SW4)", "owner": "FREE"},
                {"id": 4, "pin": "PA9", "label": "U1TX (DAP debug UART)", "owner": "HARD:dap_debug_uart"},
                {"id": 5, "pin": "PE3", "label": "FLASH_NCS (W25Q32 CS)", "owner": "FREE"},
            ],
            "hard_owned_pins": ["PA9", "PA10", "PA11", "PA12"],
            "peripherals": {
                "I2C": [1],
                "UART": [1, 2, 3, 4],
                "TIMER": [3],
                "SPI": [3],
                "ADC": [0, 1, 4, 5, 10, 11, 12, 13, 14, 15],
            },
            "transport": "USB CDC (VID_2E3C/PID_5740, MDLC binary frames + text console)",
        },
        board_pins_def=board_pins_path,
        host_api_h=host_api_path,
        native_packer_supported=True,
    )

    esp32s31 = TargetProfile(
        name="esp32s31",
        aliases=("rv32", "riscv", "riscv32", "esp32-s31", "esp32_s31"),
        arch_id=MDL_ARCH_RV32,
        arch_name="rv32",
        board_id=2,
        chip="ESP32-S31",
        board="ESP32-S31-Korvo-1 V1.0 + SUB3 V1.3",
        isa="RISC-V RV32IMAFCB (ESP32-S31, ilp32f)",
        clock_mhz=320,
        abi_ver=abi_ver,
        max_slots=32,
        text_region_size=64 * 1024,
        data_region_size=16 * 1024,
        isolation="RISC-V PMP + internal SRAM arena + D/I-cache sync (esp_cache_msync + fence.i)",
        toolchain=ToolchainSpec(
            prefix="riscv32-esp-elf-",
            gcc_name="riscv32-esp-elf-gcc",
            env_var="MDL_RV32_GCC",
            fallback_globs=(
                r"C:\esp-tools\tools\riscv32-esp-elf\*\riscv32-esp-elf\bin\riscv32-esp-elf-gcc.exe",
                r"C:\esp-tools\tools\riscv32-esp-elf\*\bin\riscv32-esp-elf-gcc.exe",
                r"C:\Users\*\.espressif\tools\riscv32-esp-elf\*\riscv32-esp-elf\bin\riscv32-esp-elf-gcc.exe",
            ),
            cflags=(
                "-march=rv32imafcb_zicsr_zifencei",
                "-mabi=ilp32f",
                "-fPIC",
                "-mno-relax",
                "-ffunction-sections",
                "-fdata-sections",
                "-nostdlib",
                "-nostartfiles",
                "-O2",
                "-g",
                "-Wall",
                "-Wextra",
            ),
            ldflags=(
                "-march=rv32imafcb_zicsr_zifencei",
                "-mabi=ilp32f",
                "-nostdlib",
                "-shared",
                "-Wl,-Bsymbolic",
                "-Wl,--no-undefined",
                "-Wl,--gc-sections",
                "-Wl,--no-relax",
                "-Wl,-z,max-page-size=0x40",
                "-static-libgcc",
            ),
            reloc_type="R_RISCV_RELATIVE (3)",
            pic_model="-fPIC -mno-relax (PC-relative + R_RISCV_RELATIVE)",
        ),
        memory_regions=(
            MemoryRegionSpec(
                key="iram",
                label="IRAM (Executable Module Code)",
                total_bytes=128 * 1024,
                executable=True,
                dma_capable=False,
                persistent=False,
                alignment_rule="power-of-2 NAPOT (PMP) + icache sync",
                notes="Instruction RAM arena for RV32 PIC .text/.rodata blobs.",
            ),
            MemoryRegionSpec(
                key="dram",
                label="DRAM (Module GOT/Data/BSS/Stack/Heap)",
                total_bytes=256 * 1024,
                executable=False,
                dma_capable=False,
                persistent=False,
                alignment_rule="power-of-2 NAPOT (PMP)",
                notes="Internal data RAM for module writable state and stacks.",
            ),
            MemoryRegionSpec(
                key="dma",
                label="DMA-Capable Internal RAM",
                total_bytes=64 * 1024,
                executable=False,
                dma_capable=True,
                persistent=False,
                alignment_rule="32-byte cache-line",
                notes="Reserved for SPI/LCD/I2S/camera DMA descriptors and bounce buffers.",
            ),
            MemoryRegionSpec(
                key="psram",
                label="External Octal PSRAM @ 200MHz (AI Weights & UI Framebuffers)",
                total_bytes=16 * 1024 * 1024,
                executable=False,
                dma_capable=True,
                persistent=False,
                alignment_rule="64-byte cache-line",
                notes="16MB Octal PSRAM (measured 104 MB/s wr, 91 MB/s rd) for 800x480 RGB565 FB & MLP weights.",
            ),
            MemoryRegionSpec(
                key="flash_persist",
                label="Flash Partition (Persistent MDL Store)",
                total_bytes=256 * 1024,
                executable=False,
                dma_capable=False,
                persistent=True,
                alignment_rule="4KB flash sector",
                notes="Dedicated flash partition inside 16MB SPI Flash for persistent modules & compact dict metadata.",
            ),
        ),
        resources={
            "gpio_whitelist": [
                {"id": 0, "pin": "GPIO37", "label": "WS2812_RGB_LED (GPIO37)", "owner": "YIELDS:host_status_led"},
                {"id": 1, "pin": "GPIO46", "label": "FREE_CAM_D0 (GPIO46)", "owner": "FREE"},
                {"id": 2, "pin": "GPIO47", "label": "FREE_CAM_D1 (GPIO47)", "owner": "FREE"},
                {"id": 3, "pin": "GPIO0", "label": "I2C0_SDA (GPIO0, ES8389+GT1151)", "owner": "FREE"},
                {"id": 4, "pin": "GPIO1", "label": "I2C0_SCL (GPIO1, ES8389+GT1151)", "owner": "FREE"},
                {"id": 5, "pin": "GPIO58", "label": "U0TXD (GPIO58, CP210x Console)", "owner": "HARD:console_uart0"},
                {"id": 6, "pin": "GPIO59", "label": "U0RXD (GPIO59, CP210x Console)", "owner": "HARD:console_uart0"},
            ],
            "hard_owned_pins": ["GPIO58", "GPIO59"],
            "peripherals": {
                "I2C": [0],
                "UART": [0, 1],
                "TIMER": [0, 1, 2, 3],
                "LCD_RGB": ["SUB3 800x480 ST7262"],
                "TOUCH": ["GT1151@0x14"],
            },
            "transport": "CP210x UART0 (COM7) or USB 2.0 HS OTG (MDLC binary frames + JSON console)",
        },
        board_pins_def=None,
        host_api_h=host_api_path,
        native_packer_supported=True,
    )

    return {
        at32f435.name: at32f435,
        esp32s31.name: esp32s31,
    }


TARGETS: dict[str, TargetProfile] = _build_default_targets()


def get_target(name_or_arch: str | int) -> TargetProfile:
    """Resolve a TargetProfile by canonical name, alias, or numeric mdl_arch_t."""
    if isinstance(name_or_arch, int):
        for profile in TARGETS.values():
            if profile.arch_id == name_or_arch:
                return profile
        raise KeyError(f"Unknown arch_id {name_or_arch}. Known targets: {sorted(TARGETS.keys())}")

    key = str(name_or_arch).strip().lower()
    if key in TARGETS:
        return TARGETS[key]
    for profile in TARGETS.values():
        if key in profile.aliases or key == profile.arch_name:
            return profile
    raise KeyError(
        f"Unknown target '{name_or_arch}'. Available targets: {', '.join(sorted(TARGETS.keys()))}"
    )


def list_targets(*, probe: bool = False) -> list[dict[str, Any]]:
    return [p.to_dict(include_toolchain_probe=probe) for p in TARGETS.values()]


def _safe_glob(pattern: str) -> list[str]:
    try:
        return sorted(glob.glob(pattern))
    except OSError:
        return []


def _query_gcc_version(compiler_path: str) -> tuple[bool, str | None, str | None]:
    try:
        proc = subprocess.run(
            [compiler_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0:
            first_line = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else ""
            return True, first_line or "unknown", None
        return False, None, (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, str(exc)


def probe_toolchain(profile: TargetProfile, *, query_version: bool = True) -> dict[str, Any]:
    """Locate the target cross-compiler via env override -> PATH -> known fallback globs."""
    tc = profile.toolchain
    checked: list[str] = []
    compiler_path: str | None = None
    source = "missing"

    # 1. Explicit environment variable override
    env_val = os.environ.get(tc.env_var, "").strip()
    if env_val:
        checked.append(f"env:{tc.env_var}={env_val}")
        p = Path(env_val)
        if p.is_file():
            compiler_path = str(p)
            source = "env"
        elif shutil.which(env_val):
            compiler_path = shutil.which(env_val)
            source = "env"

    # 2. System PATH
    if compiler_path is None:
        checked.append(f"PATH:{tc.gcc_name}")
        found_in_path = shutil.which(tc.gcc_name)
        if found_in_path:
            compiler_path = found_in_path
            source = "path"

    # 3. Known local fallback globs (e.g. C:\esp-tools\tools\riscv32-esp-elf\...\bin\...)
    if compiler_path is None:
        for pattern in tc.fallback_globs:
            checked.append(f"glob:{pattern}")
            matches = _safe_glob(pattern)
            if matches:
                compiler_path = matches[-1]  # newest version lexicographically
                source = "fallback"
                break

    if compiler_path is None:
        return {
            "found": False,
            "runnable": False,
            "compiler_path": None,
            "source": "missing",
            "version": None,
            "checked_locations": checked,
            "next_action": (
                f"Install {tc.gcc_name} or set {tc.env_var} to its full path "
                f"(or pass --synthetic for offline metadata/transport verification)."
            ),
        }

    runnable = True
    version = None
    probe_error = None
    if query_version:
        runnable, version, probe_error = _query_gcc_version(compiler_path)

    return {
        "found": True,
        "runnable": runnable,
        "compiler_path": compiler_path,
        "source": source,
        "version": version,
        "probe_error": probe_error,
        "checked_locations": checked,
        "next_action": (
            None
            if runnable
            else f"Found {compiler_path} but could not execute it ({probe_error}); "
            f"check environment permissions or use --synthetic for offline tests."
        ),
    }
