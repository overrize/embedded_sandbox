"""Cross-architecture MDL self-description & Agent-Ready Harness SDK."""
from __future__ import annotations

from .core import MdlHarness
from .dict_codec import DEFAULT_C_HEADER_PATH, DEFAULT_DICT_PATH, DictCodec, DictError
from .targets import (
    MDL_ARCH_ARMV7M,
    MDL_ARCH_RV32,
    TargetProfile,
    get_target,
    list_targets,
    probe_toolchain,
)
from .transport import (
    DeviceTransport,
    EXIT_ARG_ERROR,
    EXIT_BUILD_ERROR,
    EXIT_CONFLICT_ERROR,
    EXIT_DEVICE_ERROR,
    EXIT_OK,
    MockDeviceTransport,
    SerialDeviceTransport,
    TransportError,
    build_synthetic_mdl_image,
    parse_mdl_image,
)

__all__ = [
    "DEFAULT_C_HEADER_PATH",
    "DEFAULT_DICT_PATH",
    "DeviceTransport",
    "DictCodec",
    "DictError",
    "EXIT_ARG_ERROR",
    "EXIT_BUILD_ERROR",
    "EXIT_CONFLICT_ERROR",
    "EXIT_DEVICE_ERROR",
    "EXIT_OK",
    "MDL_ARCH_ARMV7M",
    "MDL_ARCH_RV32",
    "MdlHarness",
    "MockDeviceTransport",
    "SerialDeviceTransport",
    "TargetProfile",
    "TransportError",
    "build_synthetic_mdl_image",
    "get_target",
    "list_targets",
    "parse_mdl_image",
    "probe_toolchain",
]
