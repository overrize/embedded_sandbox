#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "crc32.h"
#include "driver/gptimer.h"
#include "driver/uart.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "mdl_persist_esp.h"
#include "mdl_runtime_esp.h"
#include "mdl_ui_sub3.h"
#include "mdl_ws2812_esp.h"
#include "protocol.h"

/* Extended MDLC commands (aligned with mdl/tools/harness/transport.py) */
#define MDL_CMD_DESCRIBE   5u
#define MDL_CMD_PARAM_GET  6u
#define MDL_CMD_PARAM_SET  7u
#define MDL_RESP_DESCRIBE  0x84u
#define MDL_RESP_PARAM     0x85u

#define RX_FRAME_CAP (64u * 1024u)
#define LINE_BUF_CAP 600u

static SemaphoreHandle_t s_tx_mtx = NULL;

/* ---- 1 kHz continuous hardware timer heartbeat ---- */
static volatile uint32_t s_hb_ticks = 0;
static volatile int64_t  s_hb_last_us = 0;
static volatile int64_t  s_hb_min_us = INT64_MAX;
static volatile int64_t  s_hb_max_us = 0;
static volatile uint32_t s_hb_over_1100 = 0;

static bool IRAM_ATTR hb_on_alarm(gptimer_handle_t timer,
                                  const gptimer_alarm_event_data_t *edata,
                                  void *user_ctx)
{
    (void)timer; (void)edata; (void)user_ctx;
    int64_t now = esp_timer_get_time();
    if (s_hb_ticks > 0u) {
        int64_t dt = now - s_hb_last_us;
        if (dt < s_hb_min_us) s_hb_min_us = dt;
        if (dt > s_hb_max_us) s_hb_max_us = dt;
        if (dt > 1100) s_hb_over_1100++;
    }
    s_hb_last_us = now;
    s_hb_ticks++;
    return false;
}

static void start_1khz_heartbeat(void)
{
    gptimer_handle_t timer = NULL;
    gptimer_config_t cfg = {
        .clk_src = GPTIMER_CLK_SRC_DEFAULT,
        .direction = GPTIMER_COUNT_UP,
        .resolution_hz = 1000000,
        .intr_priority = 3,
    };
    ESP_ERROR_CHECK(gptimer_new_timer(&cfg, &timer));
    gptimer_event_callbacks_t cbs = {.on_alarm = hb_on_alarm};
    ESP_ERROR_CHECK(gptimer_register_event_callbacks(timer, &cbs, NULL));
    gptimer_alarm_config_t alarm = {
        .alarm_count = 1000,
        .reload_count = 0,
        .flags.auto_reload_on_alarm = true,
    };
    ESP_ERROR_CHECK(gptimer_set_alarm_action(timer, &alarm));
    ESP_ERROR_CHECK(gptimer_enable(timer));
    ESP_ERROR_CHECK(gptimer_start(timer));
}

static esp_hb_snapshot_t hb_snapshot(void)
{
    esp_hb_snapshot_t snap;
    snap.ticks = s_hb_ticks;
    snap.min_dt_us = (s_hb_ticks > 1u) ? s_hb_min_us : 0;
    snap.max_dt_us = (s_hb_ticks > 1u) ? s_hb_max_us : 0;
    snap.over_1100us = s_hb_over_1100;
    return snap;
}

static void hb_reset(void)
{
    s_hb_ticks = 0;
    s_hb_last_us = 0;
    s_hb_min_us = INT64_MAX;
    s_hb_max_us = 0;
    s_hb_over_1100 = 0;
}

/* ---- UART0 safe writer ---- */
static void uart0_write_raw(const void *data, size_t len)
{
    if (data == NULL || len == 0) return;
    if (s_tx_mtx) xSemaphoreTake(s_tx_mtx, portMAX_DELAY);
    uart_write_bytes(UART_NUM_0, (const char *)data, len);
    if (s_tx_mtx) xSemaphoreGive(s_tx_mtx);
}

static void console_writer(const char *data, size_t len)
{
    uart0_write_raw(data, len);
}

static void send_mdlc_response(uint8_t resp_code, const void *payload, uint32_t len)
{
    uint8_t hdr[9];
    uint32_t magic = MDL_PROTO_MAGIC;
    memcpy(hdr, &magic, 4);
    hdr[4] = resp_code;
    memcpy(hdr + 5, &len, 4);

    /* CRC32 covers cmd/resp + len + payload (matches mdl_proto.py) */
    uint8_t *crc_buf = (uint8_t *)malloc(5u + len);
    uint32_t crc = 0;
    if (crc_buf != NULL) {
        memcpy(crc_buf, hdr + 4, 5u);
        if (len > 0 && payload != NULL) {
            memcpy(crc_buf + 5u, payload, len);
        }
        crc = mdl_crc32(crc_buf, 5u + len);
        free(crc_buf);
    }

    if (s_tx_mtx) xSemaphoreTake(s_tx_mtx, portMAX_DELAY);
    uart_write_bytes(UART_NUM_0, (const char *)hdr, sizeof(hdr));
    if (len > 0 && payload != NULL) {
        uart_write_bytes(UART_NUM_0, (const char *)payload, len);
    }
    uart_write_bytes(UART_NUM_0, (const char *)&crc, 4);
    if (s_tx_mtx) xSemaphoreGive(s_tx_mtx);
}

/* ---- MDLC frame dispatcher ---- */
static void handle_mdlc_frame(uint8_t cmd, const uint8_t *payload, uint32_t len)
{
    char err[128] = {0};
    switch (cmd) {
    case MDL_CMD_LOAD:
    case MDL_CMD_LOAD_PERSIST: {
        bool persist = (cmd == MDL_CMD_LOAD_PERSIST);
        if (esp_mdl_load_image(payload, len, persist, err, sizeof(err))) {
            send_mdlc_response(MDL_RESP_OK, NULL, 0);
        } else {
            send_mdlc_response(MDL_RESP_ERROR, err, (uint32_t)strlen(err));
        }
        break;
    }
    case MDL_CMD_UNLOAD: {
        char mod_name[MDL_NAME_MAX] = {0};
        if (len > 0) {
            size_t n = (len < MDL_NAME_MAX - 1u) ? len : (MDL_NAME_MAX - 1u);
            memcpy(mod_name, payload, n);
            mod_name[n] = '\0';
        }
        if (esp_mdl_unload(mod_name, err, sizeof(err))) {
            send_mdlc_response(MDL_RESP_OK, NULL, 0);
        } else {
            send_mdlc_response(MDL_RESP_ERROR, err, (uint32_t)strlen(err));
        }
        break;
    }
    case MDL_CMD_STATUS: {
        mdl_proto_status_t st = {
            .state = esp_mdl_slot0_state(),
            ._reserved = {0, 0, 0},
            .fault_pc = 0,
            .fault_text_offset = 0xFFFFFFFFu,
        };
        send_mdlc_response(MDL_RESP_STATUS, &st, sizeof(st));
        break;
    }
    case MDL_CMD_PARAM_GET: {
        /* payload: name[16] + uint16_t key_id */
        if (len < 18u) {
            set_err:
            send_mdlc_response(MDL_RESP_ERROR, "param frame too short", 21);
            break;
        }
        char mod_name[MDL_NAME_MAX + 1] = {0};
        memcpy(mod_name, payload, MDL_NAME_MAX);
        uint16_t key_id = 0;
        memcpy(&key_id, payload + 16, 2);
        int32_t val = 0;
        if (esp_mdl_param_get(mod_name, key_id, &val, err, sizeof(err))) {
            send_mdlc_response(MDL_RESP_PARAM, &val, 4);
        } else {
            send_mdlc_response(MDL_RESP_ERROR, err, (uint32_t)strlen(err));
        }
        break;
    }
    case MDL_CMD_PARAM_SET: {
        /* payload: name[16] + uint16_t key_id + int32_t val */
        if (len < 22u) goto set_err;
        char mod_name[MDL_NAME_MAX + 1] = {0};
        memcpy(mod_name, payload, MDL_NAME_MAX);
        uint16_t key_id = 0;
        int32_t val = 0;
        memcpy(&key_id, payload + 16, 2);
        memcpy(&val, payload + 18, 4);
        if (esp_mdl_param_set(mod_name, key_id, val, err, sizeof(err))) {
            send_mdlc_response(MDL_RESP_PARAM, &val, 4);
        } else {
            send_mdlc_response(MDL_RESP_ERROR, err, (uint32_t)strlen(err));
        }
        break;
    }
    default:
        snprintf(err, sizeof(err), "unknown MDLC cmd 0x%02x", (unsigned)cmd);
        send_mdlc_response(MDL_RESP_ERROR, err, (uint32_t)strlen(err));
        break;
    }
}

/* ---- Text console dispatcher ---- */
static void handle_console_line(char *line)
{
    char *argv[8];
    int argc = 0;
    char *p = line;
    while (*p != '\0' && argc < 8) {
        while (*p == ' ' || *p == '\t') p++;
        if (*p == '\0') break;
        argv[argc++] = p;
        while (*p != '\0' && *p != ' ' && *p != '\t') p++;
        if (*p != '\0') *p++ = '\0';
    }
    if (argc == 0) {
        esp_mdl_puts("> ");
        return;
    }

    char err[128] = {0};
    if (strcmp(argv[0], "json") == 0) {
        esp_hb_snapshot_t hb = hb_snapshot();
        esp_mdl_print_json(&hb);
    } else if (strcmp(argv[0], "slots") == 0 || strcmp(argv[0], "status") == 0) {
        esp_mdl_print_slots();
    } else if (strcmp(argv[0], "hb") == 0) {
        esp_hb_snapshot_t hb = hb_snapshot();
        char out[128];
        snprintf(out, sizeof(out),
                 "hb_1khz: ticks=%" PRIu32 " min=%" PRId64 "us max=%" PRId64 "us over_1100us=%" PRIu32 "\r\n",
                 hb.ticks, hb.min_dt_us, hb.max_dt_us, hb.over_1100us);
        esp_mdl_puts(out);
    } else if (strcmp(argv[0], "hb_reset") == 0) {
        hb_reset();
        esp_mdl_puts("hb reset ok\r\n");
    } else if (strcmp(argv[0], "unload") == 0) {
        const char *target = "";
        bool forget_flag = false;
        for (int a = 1; a < argc; a++) {
            if (strcmp(argv[a], "--forget") == 0) {
                forget_flag = true;
            } else if (target[0] == '\0') {
                target = argv[a];
            }
        }
        bool ok = esp_mdl_unload(target, err, sizeof(err));
        if (forget_flag) {
            bool fok = esp_mdl_forget(target);
            if (!ok && fok && target[0] != '\0') {
                ok = true; /* Allow forgetting a persisted module even if not in RAM */
            } else if (!fok) {
                ok = false;
                snprintf(err, sizeof(err), "unloaded RAM, but flash forget failed");
            }
        }
        if (ok) {
            esp_mdl_puts(forget_flag ? "unload+forget ok\r\n" : "unload ok\r\n");
        } else {
            esp_mdl_puts("error: ");
            esp_mdl_puts(err);
            esp_mdl_puts("\r\n");
        }
    } else if (strcmp(argv[0], "forget") == 0) {
        const char *target = (argc >= 2) ? argv[1] : NULL;
        esp_mdl_puts(esp_mdl_forget(target) ? "persist erased\r\n" : "persist erase failed\r\n");
    } else if (strcmp(argv[0], "persist_corrupt") == 0) {
        esp_mdl_puts(mdl_persist_corrupt_active_bank() ? "active bank corrupted\r\n" : "corrupt failed\r\n");
    } else if (strcmp(argv[0], "param") == 0 && argc >= 4) {
        uint16_t key_id = (uint16_t)strtoul(argv[3], NULL, 0);
        if (strcmp(argv[1], "get") == 0) {
            int32_t val = 0;
            if (esp_mdl_param_get(argv[2], key_id, &val, err, sizeof(err))) {
                char out[64];
                snprintf(out, sizeof(out), "param %s[%u]=%" PRId32 "\r\n", argv[2], (unsigned)key_id, val);
                esp_mdl_puts(out);
            } else {
                esp_mdl_puts("error: "); esp_mdl_puts(err); esp_mdl_puts("\r\n");
            }
        } else if (strcmp(argv[1], "set") == 0 && argc >= 5) {
            int32_t val = (int32_t)strtol(argv[4], NULL, 0);
            if (esp_mdl_param_set(argv[2], key_id, val, err, sizeof(err))) {
                char out[64];
                snprintf(out, sizeof(out), "param %s[%u]=%" PRId32 " ok\r\n", argv[2], (unsigned)key_id, val);
                esp_mdl_puts(out);
            } else {
                esp_mdl_puts("error: "); esp_mdl_puts(err); esp_mdl_puts("\r\n");
            }
        }
    } else if (strcmp(argv[0], "app") == 0 && argc >= 2) {
        if (strcmp(argv[1], "home") == 0) {
            esp_ui_go_home();
            esp_mdl_puts("app home ok\r\n");
        } else if (strcmp(argv[1], "open") == 0 && argc >= 3) {
            if (esp_ui_open_app_by_name(argv[2])) {
                esp_mdl_puts("app open ok\r\n");
            } else {
                esp_mdl_puts("error: app not found\r\n");
            }
        }
    } else if (strcmp(argv[0], "tap") == 0 && argc >= 3) {
        esp_ui_inject_tap((int32_t)strtol(argv[1], NULL, 0), (int32_t)strtol(argv[2], NULL, 0));
        esp_mdl_puts("tap queued\r\n");
    } else if (strcmp(argv[0], "drag") == 0 && argc >= 5) {
        esp_ui_inject_drag((int32_t)strtol(argv[1], NULL, 0), (int32_t)strtol(argv[2], NULL, 0),
                           (int32_t)strtol(argv[3], NULL, 0), (int32_t)strtol(argv[4], NULL, 0));
        esp_mdl_puts("drag queued\r\n");
    } else if (strcmp(argv[0], "led") == 0 && argc >= 4) {
        esp_ws2812_set_rgb((uint8_t)strtoul(argv[1], NULL, 0),
                           (uint8_t)strtoul(argv[2], NULL, 0),
                           (uint8_t)strtoul(argv[3], NULL, 0));
        esp_mdl_puts("led ok\r\n");
    } else if (strcmp(argv[0], "help") == 0) {
        esp_mdl_puts("commands: json | slots | hb | hb_reset | unload [name] | forget | app open/home | tap x y | drag x1 y1 x2 y2 | led r g b | param get/set | <module_cmd>\r\n");
    } else {
        int rc = 0;
        if (esp_mdl_run_command(argc, argv, &rc) == 0) {
            char out[64];
            snprintf(out, sizeof(out), "cmd_ret=%d\r\n", rc);
            esp_mdl_puts(out);
        } else {
            esp_mdl_puts("unknown command: ");
            esp_mdl_puts(argv[0]);
            esp_mdl_puts("\r\n");
        }
    }
    esp_mdl_puts("> ");
}

/* ---- Unified UART0 RX state machine (MDLC binary + text console) ---- */
typedef enum {
    RX_IDLE = 0,
    RX_MAGIC_1,
    RX_MAGIC_2,
    RX_MAGIC_3,
    RX_HDR,
    RX_PAYLOAD,
    RX_CRC,
} rx_state_t;

void app_main(void)
{
    s_tx_mtx = xSemaphoreCreateMutex();

    /* Install interrupt-driven UART0 driver (64 KiB RX buffer @ 921600 bps, binary safe) */
    uart_config_t ucfg = {
        .baud_rate = 921600,
        .data_bits = UART_DATA_8_BITS,
        .parity    = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, 65536, 4096, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(UART_NUM_0, &ucfg));

    esp_mdl_set_console_writer(console_writer);
    esp_mdl_runtime_init();
    esp_ws2812_init(37);
    esp_ws2812_set_rgb(0, 32, 64); /* Clearly visible cyan boot-alive indicator */
    esp_ui_sub3_start(hb_snapshot);
    start_1khz_heartbeat();

    esp_mdl_puts("\r\n[esp32s31_mdl] ready (ABI v10, RV32, 320MHz, 921600bps, LVGL SpringBoard)\r\n");
    esp_mdl_restore_persisted();
    esp_mdl_puts("> ");

    uint8_t *frame_buf = (uint8_t *)malloc(5u + RX_FRAME_CAP);
    uint8_t rx_chunk[512];
    char line_buf[LINE_BUF_CAP];
    size_t line_len = 0;

    rx_state_t st = RX_IDLE;
    uint32_t hdr_pos = 0;
    uint8_t  frame_cmd = 0;
    uint32_t frame_len = 0;
    uint32_t pay_pos = 0;
    uint8_t  crc_bytes[4];
    uint32_t crc_pos = 0;

    for (;;) {
        size_t avail = 0;
        uart_get_buffered_data_len(UART_NUM_0, &avail);
        size_t want = (avail > 0) ? ((avail < sizeof(rx_chunk)) ? avail : sizeof(rx_chunk)) : 1u;
        int n = uart_read_bytes(UART_NUM_0, rx_chunk, want, pdMS_TO_TICKS(5));
        if (n <= 0) continue;

        for (int i = 0; i < n; i++) {
            uint8_t b = rx_chunk[i];

            if (st == RX_IDLE) {
                if (b == 'M' && line_len == 0) {
                    st = RX_MAGIC_1;
                    continue;
                }
                if (b == '\r' || b == '\n') {
                    if (line_len > 0) {
                        line_buf[line_len] = '\0';
                        handle_console_line(line_buf);
                        line_len = 0;
                    }
                } else if (b >= 0x20 && b < 0x7F) {
                    if (line_len < LINE_BUF_CAP - 1u) {
                        line_buf[line_len++] = (char)b;
                    }
                }
            } else if (st == RX_MAGIC_1) {
                if (b == 'D') {
                    st = RX_MAGIC_2;
                } else {
                    line_buf[0] = 'M';
                    line_len = 1;
                    st = RX_IDLE;
                    if (b == '\r' || b == '\n') {
                        line_buf[line_len] = '\0';
                        handle_console_line(line_buf);
                        line_len = 0;
                    } else if (b >= 0x20 && b < 0x7F) {
                        line_buf[line_len++] = (char)b;
                    }
                }
            } else if (st == RX_MAGIC_2) {
                if (b == 'L') {
                    st = RX_MAGIC_3;
                } else {
                    line_buf[0] = 'M'; line_buf[1] = 'D';
                    line_len = 2;
                    st = RX_IDLE;
                    if (b >= 0x20 && b < 0x7F && line_len < LINE_BUF_CAP - 1u) {
                        line_buf[line_len++] = (char)b;
                    }
                }
            } else if (st == RX_MAGIC_3) {
                if (b == 'C') {
                    st = RX_HDR;
                    hdr_pos = 0;
                } else {
                    line_buf[0] = 'M'; line_buf[1] = 'D'; line_buf[2] = 'L';
                    line_len = 3;
                    st = RX_IDLE;
                    if (b >= 0x20 && b < 0x7F && line_len < LINE_BUF_CAP - 1u) {
                        line_buf[line_len++] = (char)b;
                    }
                }
            } else if (st == RX_HDR) {
                frame_buf[hdr_pos++] = b;
                if (hdr_pos == 5u) {
                    frame_cmd = frame_buf[0];
                    memcpy(&frame_len, frame_buf + 1, 4);
                    if (frame_len > RX_FRAME_CAP) {
                        send_mdlc_response(MDL_RESP_ERROR, "frame exceeds 64K RX cap", 24);
                        st = RX_IDLE;
                    } else if (frame_len == 0u) {
                        crc_pos = 0;
                        st = RX_CRC;
                    } else {
                        pay_pos = 0;
                        st = RX_PAYLOAD;
                    }
                }
            } else if (st == RX_PAYLOAD) {
                frame_buf[5u + pay_pos++] = b;
                if (pay_pos == frame_len) {
                    crc_pos = 0;
                    st = RX_CRC;
                }
            } else if (st == RX_CRC) {
                crc_bytes[crc_pos++] = b;
                if (crc_pos == 4u) {
                    uint32_t expected_crc = 0;
                    memcpy(&expected_crc, crc_bytes, 4);
                    uint32_t actual_crc = mdl_crc32(frame_buf, 5u + frame_len);
                    st = RX_IDLE;
                    if (actual_crc != expected_crc) {
                        send_mdlc_response(MDL_RESP_ERROR, "MDLC frame CRC mismatch", 23);
                    } else {
                        handle_mdlc_frame(frame_cmd, frame_buf + 5u, frame_len);
                    }
                }
            }
        }
    }
}
