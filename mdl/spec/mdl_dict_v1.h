/*
 * AUTO-GENERATED FILE -- DO NOT EDIT BY HAND.
 * Source of truth: mdl/spec/dict_v1.json
 * Dict version   : 1 (policy: append-only)
 * Dict CRC32     : 0xD29338BB
 *
 * Architecture-independent C99 dictionary constants and compact metadata
 * wire structs shared by ARMv7-M (AT32F435) and RISC-V RV32 (ESP32-S31).
 * Regenerate with: python -m mdl.tools.harness dict gen-header
 */
#ifndef MDL_DICT_V1_H
#define MDL_DICT_V1_H

#include <stdint.h>

#define MDL_DICT_VERSION        1u
#define MDL_DICT_CRC32          0xD29338BBu
#define MDL_DICT_META_MAGIC     0x4D44u /* 'DM' little-endian */
#define MDL_DICT_MAX_TPL_ARGS   4u
#define MDL_DICT_MAX_PARAMS     8u
#define MDL_DICT_MAX_TAG_LEN    16u

/* Module version helper: major.minor -> uint16_t */
#define MDL_DICT_MOD_VER(maj, min) ((uint16_t)((((uint16_t)(maj) & 0xFFu) << 8) | ((uint16_t)(min) & 0xFFu)))

/* Parameter flags */
#define MDL_DICT_PFLAG_WRITABLE   (1u << 0)
#define MDL_DICT_PFLAG_PERSISTENT (1u << 1)

/* ---- Architectures ---- */
#define MDL_DICT_ARCH_ARMV7M             1u /* ARM Cortex-M4 (ARMv7E-M) */
#define MDL_DICT_ARCH_RV32               2u /* RISC-V RV32 */

/* ---- Board Profiles ---- */
#define MDL_DICT_BOARD_AT32F435          1u /* AT32F435VCT7 (UYUP-RPI-A-2.4) */
#define MDL_DICT_BOARD_ESP32S31          2u /* ESP32-S31 DevKit (RISC-V RV32) */
#define MDL_DICT_BOARD_RV32_GENERIC      3u /* Generic RV32IMAC Board */

/* ---- Module Categories (uint8_t) ---- */
#define MDL_DICT_CAT_UNKNOWN             0u /* Uncategorized */
#define MDL_DICT_CAT_UI                  1u /* UI & Display */
#define MDL_DICT_CAT_AI                  2u /* AI & Inference */
#define MDL_DICT_CAT_CONTROL             3u /* Control & Actuation */
#define MDL_DICT_CAT_DRIVER              4u /* Peripheral Driver */
#define MDL_DICT_CAT_COMM                5u /* Communication & Protocol */
#define MDL_DICT_CAT_DIAG                6u /* Diagnostics & Benchmark */
#define MDL_DICT_CAT_STORAGE             7u /* Storage & Logging */
#define MDL_DICT_CAT_SYSTEM              8u /* System & Supervision */

/* ---- Capability Bitmask (uint32_t) ---- */
#define MDL_DICT_CAP_GPIO_BIT            0u
#define MDL_DICT_CAP_GPIO                (1u << 0u) /* GPIO */
#define MDL_DICT_CAP_GPIO_IRQ_BIT        1u
#define MDL_DICT_CAP_GPIO_IRQ            (1u << 1u) /* GPIO IRQ */
#define MDL_DICT_CAP_I2C_BIT             2u
#define MDL_DICT_CAP_I2C                 (1u << 2u) /* I2C Master */
#define MDL_DICT_CAP_UART_BIT            3u
#define MDL_DICT_CAP_UART                (1u << 3u) /* UART Stream */
#define MDL_DICT_CAP_SPI_BIT             4u
#define MDL_DICT_CAP_SPI                 (1u << 4u) /* SPI Full-Duplex */
#define MDL_DICT_CAP_ADC_BIT             5u
#define MDL_DICT_CAP_ADC                 (1u << 5u) /* ADC Sampling */
#define MDL_DICT_CAP_TIMER_PWM_BIT       6u
#define MDL_DICT_CAP_TIMER_PWM           (1u << 6u) /* Timer / PWM */
#define MDL_DICT_CAP_DISPLAY_UI_BIT      7u
#define MDL_DICT_CAP_DISPLAY_UI          (1u << 7u) /* Display UI */
#define MDL_DICT_CAP_TOUCH_INPUT_BIT     8u
#define MDL_DICT_CAP_TOUCH_INPUT         (1u << 8u) /* Touch / Input */
#define MDL_DICT_CAP_AI_INT8_BIT         9u
#define MDL_DICT_CAP_AI_INT8             (1u << 9u) /* AI INT8 Inference */
#define MDL_DICT_CAP_AI_FP32_BIT         10u
#define MDL_DICT_CAP_AI_FP32             (1u << 10u) /* AI FP32 Inference */
#define MDL_DICT_CAP_DSP_FFT_BIT         11u
#define MDL_DICT_CAP_DSP_FFT             (1u << 11u) /* DSP / FFT */
#define MDL_DICT_CAP_CONSOLE_CMD_BIT     12u
#define MDL_DICT_CAP_CONSOLE_CMD         (1u << 12u) /* Console Command */
#define MDL_DICT_CAP_EVENT_DRIVEN_BIT    13u
#define MDL_DICT_CAP_EVENT_DRIVEN        (1u << 13u) /* Event-Driven */
#define MDL_DICT_CAP_RUNTIME_PARAMS_BIT  14u
#define MDL_DICT_CAP_RUNTIME_PARAMS      (1u << 14u) /* Runtime Hot Params */
#define MDL_DICT_CAP_FLASH_PERSIST_BIT   15u
#define MDL_DICT_CAP_FLASH_PERSIST       (1u << 15u) /* Flash Persistent */
#define MDL_DICT_CAP_DMA_BUFFER_BIT      16u
#define MDL_DICT_CAP_DMA_BUFFER          (1u << 16u) /* DMA Buffer */
#define MDL_DICT_CAP_PSRAM_WEIGHTS_BIT   17u
#define MDL_DICT_CAP_PSRAM_WEIGHTS       (1u << 17u) /* PSRAM Weights/FB */
#define MDL_DICT_CAP_BENCHMARK_BIT       18u
#define MDL_DICT_CAP_BENCHMARK           (1u << 18u) /* Benchmark */
#define MDL_DICT_CAP_TELEMETRY_BIT       19u
#define MDL_DICT_CAP_TELEMETRY           (1u << 19u) /* Telemetry */

/* ---- Roles & Summary Templates (uint16_t) ---- */
#define MDL_DICT_ROLE_GENERIC            0u /* "Generic MDL module" */
#define MDL_DICT_ROLE_AI_MLP_INT8        1u /* "{0}x{1}->{2} INT8 MLP" */
#define MDL_DICT_ROLE_AI_CNN_INT8        2u /* "{0}x{1}x{2}->{3} INT8 CNN" */
#define MDL_DICT_ROLE_AI_ANOMALY_DETECTOR 3u /* "{0}-ch INT8 anomaly detector @ {1}Hz" */
#define MDL_DICT_ROLE_UI_STATUS_DASHBOARD 4u /* "{0}x{1} status dashboard @ {2}FPS" */
#define MDL_DICT_ROLE_UI_CANVAS_WIDGET   5u /* "{0}x{1} canvas widget ({2}bpp)" */
#define MDL_DICT_ROLE_UI_LED_INDICATOR   6u /* "LED indicator (pin {0}, {1}ms period)" */
#define MDL_DICT_ROLE_CTRL_PID_LOOP      7u /* "PID controller @ {0}Hz (ch {1})" */
#define MDL_DICT_ROLE_CTRL_PWM_ACTUATOR  8u /* "PWM actuator @ {0}Hz ({1} ch)" */
#define MDL_DICT_ROLE_CTRL_THRESHOLD_GUARD 9u /* "Threshold guard (lo={0}, hi={1})" */
#define MDL_DICT_ROLE_DRV_I2C_SENSOR     10u /* "I2C{0} sensor (addr 0x{1:02X}, {2}Hz)" */
#define MDL_DICT_ROLE_DRV_SPI_DEVICE     11u /* "SPI{0} device driver @ {1}kHz" */
#define MDL_DICT_ROLE_DRV_ADC_SAMPLER    12u /* "ADC ch{0} sampler @ {1}Hz (avg {2})" */
#define MDL_DICT_ROLE_DRV_GPIO_BUTTON    13u /* "GPIO pin {0} IRQ button ({1}ms debounce)" */
#define MDL_DICT_ROLE_COMM_UART_BRIDGE   14u /* "UART{0} bridge @ {1}bps" */
#define MDL_DICT_ROLE_COMM_TELEMETRY_PUB 15u /* "Telemetry publisher ({0}ms interval)" */
#define MDL_DICT_ROLE_DIAG_LATENCY_BENCH 16u /* "Latency benchmark ({0} samples)" */
#define MDL_DICT_ROLE_DIAG_SANDBOX_PROBE 17u /* "Sandbox isolation probe (mode {0})" */
#define MDL_DICT_ROLE_SYS_WATCHDOG_GUARD 18u /* "Watchdog health guard ({0}ms)" */

/* ---- Units (uint8_t) ---- */
#define MDL_DICT_UNIT_NONE               0u /* Dimensionless */
#define MDL_DICT_UNIT_MS                 1u /* Milliseconds */
#define MDL_DICT_UNIT_US                 2u /* Microseconds */
#define MDL_DICT_UNIT_HZ                 3u /* Hertz */
#define MDL_DICT_UNIT_KHZ                4u /* Kilohertz */
#define MDL_DICT_UNIT_MV                 5u /* Millivolts */
#define MDL_DICT_UNIT_PERCENT            6u /* Percentage (0..100) */
#define MDL_DICT_UNIT_FPS                7u /* Frames per second */
#define MDL_DICT_UNIT_BPS                8u /* Bits per second */
#define MDL_DICT_UNIT_BYTES              9u /* Bytes */
#define MDL_DICT_UNIT_Q8                 10u /* Fixed-point Q8.8 (value / 256) */
#define MDL_DICT_UNIT_Q16                11u /* Fixed-point Q16.16 (value / 65536) */
#define MDL_DICT_UNIT_COUNT              12u /* Discrete item count */
#define MDL_DICT_UNIT_BOOL               13u /* Boolean flag (0 or 1) */
#define MDL_DICT_UNIT_HEX                14u /* Hexadecimal address/identifier */
#define MDL_DICT_UNIT_ENUM               15u /* Enumerated discrete state */
#define MDL_DICT_UNIT_DEGC_X10           16u /* Tenths of a degree Celsius */

/* ---- Parameter Value Types (uint8_t) ---- */
#define MDL_DICT_PTYPE_I32               0u /* int32_t */
#define MDL_DICT_PTYPE_U32               1u /* uint32_t */
#define MDL_DICT_PTYPE_BOOL              2u /* uint8_t */
#define MDL_DICT_PTYPE_Q8                3u /* int32_t */
#define MDL_DICT_PTYPE_Q16               4u /* int32_t */

/* ---- Parameter Keys (uint16_t) ---- */
#define MDL_DICT_PARAM_PERIOD_MS         1u /* Period */
#define MDL_DICT_PARAM_SAMPLE_HZ         2u /* Sample Rate */
#define MDL_DICT_PARAM_THRESHOLD         3u /* Threshold */
#define MDL_DICT_PARAM_THRESHOLD_MV      4u /* Voltage Threshold */
#define MDL_DICT_PARAM_BRIGHTNESS        5u /* Brightness */
#define MDL_DICT_PARAM_GAIN_Q8           6u /* Gain (Q8.8) */
#define MDL_DICT_PARAM_KP_Q8             7u /* PID Kp (Q8.8) */
#define MDL_DICT_PARAM_KI_Q8             8u /* PID Ki (Q8.8) */
#define MDL_DICT_PARAM_KD_Q8             9u /* PID Kd (Q8.8) */
#define MDL_DICT_PARAM_CONFIDENCE_PCT    10u /* Confidence Threshold */
#define MDL_DICT_PARAM_QUANT_SCALE_Q16   11u /* Quantization Scale */
#define MDL_DICT_PARAM_TARGET_FPS        12u /* Target FPS */
#define MDL_DICT_PARAM_DUTY_PCT          13u /* PWM Duty Cycle */
#define MDL_DICT_PARAM_DEBOUNCE_MS       14u /* Debounce Window */
#define MDL_DICT_PARAM_BAUD_RATE         15u /* Baud Rate */
#define MDL_DICT_PARAM_I2C_ADDR          16u /* I2C 7-bit Address */
#define MDL_DICT_PARAM_LOG_LEVEL         17u /* Log Level */
#define MDL_DICT_PARAM_ENABLE            18u /* Enable */
#define MDL_DICT_PARAM_WINDOW_SIZE       19u /* Window Size */
#define MDL_DICT_PARAM_BATCH_SIZE        20u /* Batch Size */

/* ---- Memory Region Kinds (uint8_t) ---- */
#define MDL_DICT_MEM_IRAM                1u /* IRAM */
#define MDL_DICT_MEM_DRAM                2u /* DRAM */
#define MDL_DICT_MEM_SRAM_ARENA          3u /* SRAM Arena */
#define MDL_DICT_MEM_DMA                 4u /* DMA RAM */
#define MDL_DICT_MEM_PSRAM               5u /* PSRAM */
#define MDL_DICT_MEM_FLASH_PERSIST       6u /* Flash Persist Store */

/* ---- Resource Kinds (mirrors mdl_format.h mdl_res_kind_t) ---- */
#define MDL_DICT_RES_NONE                0u /* None */
#define MDL_DICT_RES_GPIO                1u /* GPIO */
#define MDL_DICT_RES_I2C                 2u /* I2C */
#define MDL_DICT_RES_UART                3u /* UART */
#define MDL_DICT_RES_TIMER               4u /* Timer/PWM */
#define MDL_DICT_RES_ADC                 5u /* ADC Channel */
#define MDL_DICT_RES_SPI                 6u /* SPI */

/* ---- Compact On-Device Self-Description Wire Structs ---- */
/*
 * Wire layout (little-endian, naturally aligned on ARMv7-M & RV32):
 *   [mdl_dict_meta_hdr_t (20B)]
 *   [int32_t tpl_args[tpl_arg_count]]
 *   [mdl_dict_param_def_t param_defs[param_count] (16B each)]
 *   [char custom_tag[custom_tag_len]]
 */
typedef struct {
    uint16_t key_id;
    uint8_t  value_type;
    uint8_t  flags;
    int32_t  default_val;
    int32_t  min_val;
    int32_t  max_val;
} mdl_dict_param_def_t;

typedef struct {
    uint16_t magic;          /* MDL_DICT_META_MAGIC (0x4D44) */
    uint16_t dict_ver;       /* MDL_DICT_VERSION */
    uint32_t dict_hash;      /* MDL_DICT_CRC32 */
    uint8_t  category_id;    /* MDL_DICT_CAT_* */
    uint8_t  tpl_arg_count;  /* 0..MDL_DICT_MAX_TPL_ARGS */
    uint16_t role_id;        /* MDL_DICT_ROLE_* */
    uint32_t cap_bits;       /* bitwise OR of MDL_DICT_CAP_* */
    uint8_t  param_count;    /* 0..MDL_DICT_MAX_PARAMS */
    uint8_t  custom_tag_len; /* 0..MDL_DICT_MAX_TAG_LEN */
    uint16_t module_ver;     /* MDL_DICT_MOD_VER(maj, min) */
} mdl_dict_meta_hdr_t;

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(mdl_dict_param_def_t) == 16u, "mdl_dict_param_def_t must be 16 bytes");
_Static_assert(sizeof(mdl_dict_meta_hdr_t) == 20u, "mdl_dict_meta_hdr_t must be 20 bytes");
#endif

/* Optional static declaration macro for modules targeting v2+ loaders/harness.
 * Kept in its own read-only section (.mdl_dict_meta) so existing v1 loaders
 * remain unaffected while the harness/packer can extract it cleanly. */
#define MDL_MODULE_DICT_HDR(cat_id, role, caps, n_args, n_params, tag_len, mod_ver) \
    __attribute__((used, section(".mdl_dict_meta")))                              \
    const mdl_dict_meta_hdr_t __mdl_dict_meta_hdr = {                              \
        MDL_DICT_META_MAGIC,                                                       \
        MDL_DICT_VERSION,                                                          \
        MDL_DICT_CRC32,                                                            \
        (uint8_t)(cat_id),                                                         \
        (uint8_t)(n_args),                                                         \
        (uint16_t)(role),                                                          \
        (uint32_t)(caps),                                                          \
        (uint8_t)(n_params),                                                       \
        (uint8_t)(tag_len),                                                        \
        (uint16_t)(mod_ver),                                                       \
    }

#endif /* MDL_DICT_V1_H */
