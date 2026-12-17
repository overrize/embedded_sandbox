#include "mdl_runtime_esp.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "arch_if.h"
#include "crc32.h"
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_app_desc.h"
#include "esp_cpu.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host_api.h"
#include "mdl_dict_v1.h"
#include "mdl_persist_esp.h"
#include "mdl_ui_api.h"
#include "mdl_ui_sub3.h"
#include "mdl_ws2812_esp.h"
#include "registry.h"

#define ESP_MDL_MAX_ALLOCS_PER_SLOT 16

typedef struct {
    uint16_t key_id;
    uint8_t  value_type;
    uint8_t  flags;
    int32_t  min_val;
    int32_t  max_val;
    int32_t  value;
} esp_param_entry_t;

typedef struct {
    module_t          core; /* Shared arch-independent core struct */
    void             *exec_block;
    size_t            exec_block_size;
    uint32_t          image_crc32;
    bool              persisted;
    uint32_t          load_us;
    uint8_t           dict_meta[ESP_MDL_MAX_DICT_BYTES];
    uint16_t          dict_meta_len;
    esp_param_entry_t params[ESP_MDL_MAX_PARAMS];
    uint8_t           param_count;
    void             *allocs[ESP_MDL_MAX_ALLOCS_PER_SLOT];
} esp_slot_t;

static esp_slot_t *s_slots[ESP_MDL_MAX_SLOTS];
static SemaphoreHandle_t s_rt_mtx = NULL;

static esp_slot_t *alloc_slot_obj(void)
{
    esp_slot_t *p = (esp_slot_t *)heap_caps_calloc(1, sizeof(esp_slot_t),
                                                   MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p != NULL) return p;
    return (esp_slot_t *)calloc(1, sizeof(esp_slot_t));
}
static int s_active_caller_slot = -1;
static void (*s_console_writer)(const char *data, size_t len) = NULL;
static i2c_master_bus_handle_t s_i2c0_bus = NULL;

static inline void rt_lock(void)   { if (s_rt_mtx) xSemaphoreTake(s_rt_mtx, portMAX_DELAY); }
static inline void rt_unlock(void) { if (s_rt_mtx) xSemaphoreGive(s_rt_mtx); }

/* Korvo-1 V1.0/V1.1 GPIO whitelist:
 *   0 = GPIO37 (WS2812 RGB LED, yields)
 *   1 = GPIO46 (FREE, camera header)
 *   2 = GPIO47 (FREE, camera header)
 *   3 = GPIO0  (I2C0 SDA)
 *   4 = GPIO1  (I2C0 SCL)
 *   5 = GPIO58 (HARD: console UART0 TX)
 *   6 = GPIO59 (HARD: console UART0 RX)
 */
typedef struct {
    int         gpio_num;
    const char *label;
    bool        hard_owned;
} gpio_wl_t;

static const gpio_wl_t s_gpio_wl[] = {
    {37, "GPIO37 (WS2812_LED)", false},
    {46, "GPIO46 (FREE_D0)",    false},
    {47, "GPIO47 (FREE_D1)",    false},
    {0,  "GPIO0 (I2C0_SDA)",    false},
    {1,  "GPIO1 (I2C0_SCL)",    false},
    {58, "GPIO58 (U0TXD)",      true},
    {59, "GPIO59 (U0RXD)",      true},
};
#define GPIO_WL_COUNT ((int)(sizeof(s_gpio_wl) / sizeof(s_gpio_wl[0])))

void esp_mdl_set_console_writer(void (*writer)(const char *data, size_t len))
{
    s_console_writer = writer;
}

void esp_mdl_puts(const char *s)
{
    if (s == NULL) return;
    size_t n = strlen(s);
    if (s_console_writer != NULL) {
        s_console_writer(s, n);
    } else {
        fwrite(s, 1, n, stdout);
    }
}

/* ---- host_api_t v10 implementation for ESP32-S31 ---- */

static void host_log_impl(const char *msg)
{
    if (msg == NULL) return;
    esp_mdl_puts(msg);
    size_t n = strlen(msg);
    if (n == 0 || msg[n - 1] != '\n') {
        esp_mdl_puts("\r\n");
    }
}

static bool caller_claimed_res(uint8_t kind, uint8_t id)
{
    if (s_active_caller_slot < 0 || s_active_caller_slot >= ESP_MDL_MAX_SLOTS ||
        s_slots[s_active_caller_slot] == NULL) {
        return false;
    }
    const module_t *m = &s_slots[s_active_caller_slot]->core;
    for (uint8_t i = 0; i < m->res_count; i++) {
        if (m->res[i].kind == kind && m->res[i].id == id) {
            return true;
        }
    }
    return false;
}

static int host_gpio_set_impl(int pin, int level)
{
    if (pin < 0 || pin >= GPIO_WL_COUNT || s_gpio_wl[pin].hard_owned) {
        return -1;
    }
    if (!caller_claimed_res(MDL_RES_KIND_GPIO, (uint8_t)pin)) {
        return -1;
    }
    gpio_num_t g = (gpio_num_t)s_gpio_wl[pin].gpio_num;
    gpio_set_direction(g, GPIO_MODE_OUTPUT);
    gpio_set_level(g, level ? 1 : 0);
    return 0;
}

static int host_gpio_get_impl(int pin)
{
    if (pin < 0 || pin >= GPIO_WL_COUNT || s_gpio_wl[pin].hard_owned) {
        return -1;
    }
    if (!caller_claimed_res(MDL_RES_KIND_GPIO, (uint8_t)pin)) {
        return -1;
    }
    gpio_num_t g = (gpio_num_t)s_gpio_wl[pin].gpio_num;
    gpio_set_direction(g, GPIO_MODE_INPUT);
    return gpio_get_level(g);
}

static void host_delay_ms_impl(uint32_t ms)
{
    vTaskDelay(pdMS_TO_TICKS(ms));
}

static void *host_alloc_impl(size_t n)
{
    if (n == 0 || s_active_caller_slot < 0 || s_active_caller_slot >= ESP_MDL_MAX_SLOTS ||
        s_slots[s_active_caller_slot] == NULL) {
        return NULL;
    }
    esp_slot_t *s = s_slots[s_active_caller_slot];
    for (int i = 0; i < ESP_MDL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] == NULL) {
            void *p = heap_caps_malloc(n, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            if (p != NULL) {
                s->allocs[i] = p;
            }
            return p;
        }
    }
    return NULL;
}

static void host_free_impl(void *p)
{
    if (p == NULL || s_active_caller_slot < 0 || s_active_caller_slot >= ESP_MDL_MAX_SLOTS ||
        s_slots[s_active_caller_slot] == NULL) {
        return;
    }
    esp_slot_t *s = s_slots[s_active_caller_slot];
    for (int i = 0; i < ESP_MDL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] == p) {
            heap_caps_free(p);
            s->allocs[i] = NULL;
            return;
        }
    }
}

static uint32_t host_uptime_ms_impl(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000LL);
}

static int host_atoi_impl(const char *s)
{
    if (s == NULL) return 0;
    return (int)strtol(s, NULL, 10);
}

static void host_watchdog_feed_impl(void)
{
    if (s_active_caller_slot >= 0 && s_active_caller_slot < ESP_MDL_MAX_SLOTS &&
        s_slots[s_active_caller_slot] != NULL) {
        s_slots[s_active_caller_slot]->core.last_active_tick = host_uptime_ms_impl();
    }
}

static uint32_t host_cycles_impl(void)
{
    return esp_cpu_get_cycle_count();
}

static bool ensure_i2c0(void)
{
    if (s_i2c0_bus != NULL) return true;
    i2c_master_bus_config_t cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = 0,
        .scl_io_num = 1,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    return (i2c_new_master_bus(&cfg, &s_i2c0_bus) == ESP_OK);
}

static int host_i2c_write_impl(int bus, int addr7, const void *data, uint32_t len)
{
    if (bus != 0 || addr7 < 0x08 || addr7 > 0x77 || data == NULL || len == 0 || len > 256) return -1;
    if (!caller_claimed_res(MDL_RES_KIND_I2C, (uint8_t)bus) || !ensure_i2c0()) return -1;
    i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 100000};
    i2c_master_dev_handle_t dev = NULL;
    if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) return -3;
    esp_err_t err = i2c_master_transmit(dev, (const uint8_t *)data, len, 100);
    i2c_master_bus_rm_device(dev);
    return (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
}

static int host_i2c_read_impl(int bus, int addr7, void *data, uint32_t len)
{
    if (bus != 0 || addr7 < 0x08 || addr7 > 0x77 || data == NULL || len == 0 || len > 256) return -1;
    if (!caller_claimed_res(MDL_RES_KIND_I2C, (uint8_t)bus) || !ensure_i2c0()) return -1;
    i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 100000};
    i2c_master_dev_handle_t dev = NULL;
    if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) return -3;
    esp_err_t err = i2c_master_receive(dev, (uint8_t *)data, len, 100);
    i2c_master_bus_rm_device(dev);
    return (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
}

static int host_i2c_write_read_impl(int bus, int addr7, const void *tx, uint32_t txlen, void *rx, uint32_t rxlen)
{
    if (bus != 0 || addr7 < 0x08 || addr7 > 0x77 || tx == NULL || rx == NULL || txlen == 0 || rxlen == 0 || txlen > 256 || rxlen > 256) return -1;
    if (!caller_claimed_res(MDL_RES_KIND_I2C, (uint8_t)bus) || !ensure_i2c0()) return -1;
    i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 100000};
    i2c_master_dev_handle_t dev = NULL;
    if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) return -3;
    esp_err_t err = i2c_master_transmit_receive(dev, (const uint8_t *)tx, txlen, (uint8_t *)rx, rxlen, 100);
    i2c_master_bus_rm_device(dev);
    return (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
}

static int host_uart_config_stub(int b, uint32_t r) { (void)b; (void)r; return -1; }
static int host_uart_write_stub(int b, const void *d, uint32_t l) { (void)b; (void)d; (void)l; return -1; }
static int host_uart_read_stub(int b, void *d, uint32_t l) { (void)b; (void)d; (void)l; return -1; }
static int host_uart_loop_stub(int b, int e) { (void)b; (void)e; return -1; }
static int host_adc_stub(int ch) { (void)ch; return -1; }
static int host_spi_cfg_stub(int b, int m, uint32_t h) { (void)b; (void)m; (void)h; return -1; }
static int host_spi_xfer_stub(int b, const void *t, void *r, uint32_t l) { (void)b; (void)t; (void)r; (void)l; return -1; }

static mdl_host_api_ext_t s_host_api_ext = {
    .base = {
        .abi_ver        = HOST_API_ABI_VERSION,
        .log            = host_log_impl,
        .gpio_set       = host_gpio_set_impl,
        .gpio_get       = host_gpio_get_impl,
        .delay_ms       = host_delay_ms_impl,
        .alloc          = host_alloc_impl,
        .free           = host_free_impl,
        .uptime_ms      = host_uptime_ms_impl,
        .atoi           = host_atoi_impl,
        .watchdog_feed  = host_watchdog_feed_impl,
        .cycles         = host_cycles_impl,
        .i2c_write      = host_i2c_write_impl,
        .i2c_read       = host_i2c_read_impl,
        .i2c_write_read = host_i2c_write_read_impl,
        .uart_config    = host_uart_config_stub,
        .uart_write     = host_uart_write_stub,
        .uart_read      = host_uart_read_stub,
        .uart_loopback  = host_uart_loop_stub,
        .adc_read       = host_adc_stub,
        .adc_read_mv    = host_adc_stub,
        .spi_config     = host_spi_cfg_stub,
        .spi_transfer   = host_spi_xfer_stub,
    },
    .ext_magic   = MDL_HOST_EXT_MAGIC,
    .ext_version = MDL_UI_API_VERSION,
    .ui          = NULL,
};
#define s_host_api (s_host_api_ext.base)

/* ---- helpers ---- */

static void set_err(char *buf, size_t cap, const char *msg)
{
    if (buf != NULL && cap > 0) {
        snprintf(buf, cap, "%s", msg ? msg : "error");
    }
}

static void reclaim_slot_resources(esp_slot_t *s)
{
    for (int i = 0; i < ESP_MDL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] != NULL) {
            heap_caps_free(s->allocs[i]);
            s->allocs[i] = NULL;
        }
    }
    /* Return claimed non-hard GPIOs to input/floating safe state */
    for (uint8_t i = 0; i < s->core.res_count; i++) {
        if (s->core.res[i].kind == MDL_RES_KIND_GPIO) {
            int idx = (int)s->core.res[i].id;
            if (idx >= 0 && idx < GPIO_WL_COUNT && !s_gpio_wl[idx].hard_owned) {
                gpio_reset_pin((gpio_num_t)s_gpio_wl[idx].gpio_num);
            }
        }
    }
    if (s->exec_block != NULL) {
        heap_caps_free(s->exec_block);
        s->exec_block = NULL;
        s->exec_block_size = 0;
    }
    memset(&s->core, 0, sizeof(s->core));
    s->core.state = MDL_SLOT_EMPTY;
    s->image_crc32 = 0;
    s->persisted = false;
    s->load_us = 0;
    s->dict_meta_len = 0;
    s->param_count = 0;
}

static void parse_dict_params(esp_slot_t *s, const uint8_t *meta, uint16_t meta_len)
{
    s->dict_meta_len = 0;
    s->param_count = 0;
    if (meta == NULL || meta_len < sizeof(mdl_dict_meta_hdr_t) || meta_len > ESP_MDL_MAX_DICT_BYTES) {
        return;
    }
    mdl_dict_meta_hdr_t hdr;
    memcpy(&hdr, meta, sizeof(hdr));
    if (hdr.magic != MDL_DICT_META_MAGIC) {
        return;
    }
    memcpy(s->dict_meta, meta, meta_len);
    s->dict_meta_len = meta_len;

    size_t off = sizeof(mdl_dict_meta_hdr_t) + (size_t)hdr.tpl_arg_count * sizeof(int32_t);
    uint8_t pcnt = hdr.param_count;
    if (pcnt > ESP_MDL_MAX_PARAMS) pcnt = ESP_MDL_MAX_PARAMS;
    for (uint8_t i = 0; i < pcnt; i++) {
        if (off + sizeof(mdl_dict_param_def_t) > meta_len) {
            break;
        }
        mdl_dict_param_def_t pd;
        memcpy(&pd, meta + off, sizeof(pd));
        off += sizeof(mdl_dict_param_def_t);
        s->params[s->param_count].key_id     = pd.key_id;
        s->params[s->param_count].value_type = pd.value_type;
        s->params[s->param_count].flags      = pd.flags;
        s->params[s->param_count].min_val    = pd.min_val;
        s->params[s->param_count].max_val    = pd.max_val;
        s->params[s->param_count].value      = pd.default_val;
        s->param_count++;
    }
}

static bool check_resources(const mdl_res_t *res, uint32_t count, int exclude_slot,
                            char *err_buf, size_t err_cap)
{
    if (count > MDL_MAX_RES) {
        set_err(err_buf, err_cap, "resource claim count exceeds MDL_MAX_RES");
        return false;
    }
    for (uint32_t i = 0; i < count; i++) {
        if (res[i].kind == MDL_RES_KIND_NONE || res[i].kind > MDL_RES_KIND_MAX) {
            set_err(err_buf, err_cap, "malformed resource kind");
            return false;
        }
        if (res[i].kind == MDL_RES_KIND_GPIO) {
            int idx = (int)res[i].id;
            if (idx >= GPIO_WL_COUNT) {
                snprintf(err_buf, err_cap, "resource conflict: GPIO index %d not in board whitelist", idx);
                return false;
            }
            if (s_gpio_wl[idx].hard_owned) {
                snprintf(err_buf, err_cap, "resource conflict: %s is HARD-owned by host", s_gpio_wl[idx].label);
                return false;
            }
        }
        /* Cross-slot check */
        for (int s = 0; s < ESP_MDL_MAX_SLOTS; s++) {
            if (s == exclude_slot || s_slots[s] == NULL || s_slots[s]->core.state == MDL_SLOT_EMPTY) continue;
            const module_t *other = &s_slots[s]->core;
            for (uint8_t j = 0; j < other->res_count; j++) {
                if (other->res[j].kind == res[i].kind && other->res[j].id == res[i].id) {
                    snprintf(err_buf, err_cap, "resource conflict: kind=%u id=%u already held by %s",
                             (unsigned)res[i].kind, (unsigned)res[i].id, other->name);
                    return false;
                }
            }
        }
    }
    return true;
}

void esp_mdl_runtime_init(void)
{
    if (s_rt_mtx == NULL) {
        s_rt_mtx = xSemaphoreCreateMutex();
    }
    s_host_api_ext.ui = esp_ui_get_api();
    memset(s_slots, 0, sizeof(s_slots));
    mdl_persist_init();
}

static bool load_image_locked(const uint8_t *image, size_t len, bool persist,
                              char *err_buf, size_t err_cap)
{
    int64_t t0 = esp_timer_get_time();

    if (image == NULL || len < sizeof(mdl_header_t)) {
        set_err(err_buf, err_cap, "image smaller than header");
        return false;
    }
    const mdl_header_t *hdr = (const mdl_header_t *)image;
    if (hdr->magic != MDL_MAGIC) {
        set_err(err_buf, err_cap, "bad magic (not an MDL0 image)");
        return false;
    }
    const uint8_t *payload = image + sizeof(mdl_header_t);
    size_t payload_len = len - sizeof(mdl_header_t);
    if (mdl_crc32(payload, payload_len) != hdr->crc32) {
        set_err(err_buf, err_cap, "crc32 mismatch (corrupt transfer?)");
        return false;
    }
    if (hdr->abi_ver != HOST_API_ABI_VERSION) {
        snprintf(err_buf, err_cap, "abi_ver mismatch: image v%u, host expects v%u",
                 (unsigned)hdr->abi_ver, (unsigned)HOST_API_ABI_VERSION);
        return false;
    }
    if (hdr->arch != (uint16_t)MDL_ARCH_RV32) {
        snprintf(err_buf, err_cap, "arch mismatch: image arch=%u, host expects RV32 (%u)",
                 (unsigned)hdr->arch, (unsigned)MDL_ARCH_RV32);
        return false;
    }

    /* Validate payload offsets */
    size_t got_bytes = (size_t)hdr->got_count * 4u;
    size_t reloc_bytes = (size_t)hdr->reloc_count * sizeof(mdl_reloc_t);
    size_t res_bytes = (size_t)hdr->res_count * sizeof(mdl_res_t);
    if ((size_t)hdr->text_size + (size_t)hdr->data_size > payload_len ||
        (size_t)hdr->got_off + got_bytes > payload_len ||
        (size_t)hdr->reloc_off + reloc_bytes > payload_len ||
        (size_t)hdr->res_off + res_bytes > payload_len ||
        hdr->init_off >= hdr->text_size) {
        set_err(err_buf, err_cap, "malformed payload offsets");
        return false;
    }

    /* Slot selection: same name replaces atomically, else pick free slot */
    int target_idx = -1;
    bool replacing = false;
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
            strncmp(s_slots[i]->core.name, hdr->name, MDL_NAME_MAX) == 0) {
            target_idx = i;
            replacing = true;
            break;
        }
    }
    if (target_idx < 0) {
        for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
            if (s_slots[i] == NULL || s_slots[i]->core.state == MDL_SLOT_EMPTY) {
                target_idx = i;
                break;
            }
        }
    }
    if (target_idx < 0) {
        set_err(err_buf, err_cap, "registry table full; unload a module first");
        return false;
    }

    /* Unique console command name check across other slots */
    if (hdr->cmd_off != 0u && hdr->cmd_name[0] != '\0') {
        for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
            if (i == target_idx || s_slots[i] == NULL || s_slots[i]->core.state == MDL_SLOT_EMPTY) continue;
            if (s_slots[i]->core.cmd_name[0] != '\0' &&
                strncmp(s_slots[i]->core.cmd_name, hdr->cmd_name, MDL_CMD_NAME_MAX) == 0) {
                snprintf(err_buf, err_cap, "command conflict: `%s` already owned by %s",
                         hdr->cmd_name, s_slots[i]->core.name);
                return false;
            }
        }
    }

    /* Resource conflict check BEFORE touching any live slot */
    const mdl_res_t *res_src = (const mdl_res_t *)(payload + hdr->res_off);
    if (!check_resources(res_src, hdr->res_count, target_idx, err_buf, err_cap)) {
        return false;
    }

    /* Validate reloc bounds */
    size_t data_region_needed = got_bytes + (size_t)hdr->data_size + (size_t)hdr->bss_size;
    const mdl_reloc_t *reloc_src = (const mdl_reloc_t *)(payload + hdr->reloc_off);
    for (uint32_t i = 0; i < hdr->reloc_count; i++) {
        if ((size_t)reloc_src[i].got_offset + 4u > got_bytes + (size_t)hdr->data_size) {
            set_err(err_buf, err_cap, "reloc entry points outside data/GOT area");
            return false;
        }
    }

    /* Pre-flight Flash capacity check BEFORE touching SRAM/UI (prevents split-brain!) */
    if (persist && !mdl_persist_can_fit(hdr->name, (uint32_t)len)) {
        uint32_t fp_tot = 0, fp_used = 0;
        mdl_persist_stats(&fp_tot, &fp_used);
        snprintf(err_buf, err_cap,
                 "flash persist full: `%s` (%uB) does not fit (used=%uB/%uB)",
                 hdr->name, (unsigned)len, (unsigned)fp_used, (unsigned)fp_tot);
        return false;
    }

    /* Allocate NEW executable internal SRAM block while OLD module stays untouched! */
    size_t total_mem = (size_t)hdr->text_size + data_region_needed;
    size_t alloc_sz = (total_mem + 63u) & ~(size_t)63u;
    if (alloc_sz < 64u) alloc_sz = 64u;

    void *new_block = heap_caps_aligned_alloc(64, alloc_sz,
                                              MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    if (new_block == NULL) {
        snprintf(err_buf, err_cap, "OOM: need %uB executable internal SRAM (largest=%uB)",
                 (unsigned)alloc_sz,
                 (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL));
        return false;
    }

    /* Allocate staging descriptor on demand (PSRAM-first, 0 B cost when unloaded) */
    esp_slot_t *staging = alloc_slot_obj();
    if (staging == NULL) {
        heap_caps_free(new_block);
        set_err(err_buf, err_cap, "OOM allocating module descriptor");
        return false;
    }
    staging->exec_block = new_block;
    staging->exec_block_size = alloc_sz;
    staging->image_crc32 = hdr->crc32;
    staging->core.state = MDL_SLOT_LOADED;
    staging->core.text_lo = (uintptr_t)new_block;
    staging->core.text_hi = staging->core.text_lo + hdr->text_size;
    staging->core.data_lo = staging->core.text_hi;
    staging->core.data_hi = staging->core.data_lo + data_region_needed;
    staging->core.entry = (void *)(staging->core.text_lo + hdr->init_off);
    if (hdr->cmd_off != 0u && hdr->cmd_off < hdr->text_size) {
        staging->core.cmd_entry = (void *)(staging->core.text_lo + hdr->cmd_off);
        memcpy(staging->core.cmd_name, hdr->cmd_name, MDL_CMD_NAME_MAX);
        staging->core.cmd_name[MDL_CMD_NAME_MAX - 1] = '\0';
    }
    memcpy(staging->core.name, hdr->name, MDL_NAME_MAX);
    staging->core.name[MDL_NAME_MAX - 1] = '\0';
    staging->core.res_count = (uint8_t)hdr->res_count;
    for (uint8_t i = 0; i < staging->core.res_count; i++) {
        staging->core.res[i] = res_src[i];
    }

    /* Copy [text][got][data] and zero [bss] */
    memcpy((void *)staging->core.text_lo, payload, hdr->text_size);
    if (got_bytes > 0) {
        memcpy((void *)staging->core.data_lo, payload + hdr->got_off, got_bytes);
    }
    if (hdr->data_size > 0) {
        memcpy((void *)(staging->core.data_lo + got_bytes),
               payload + hdr->text_size, hdr->data_size);
    }
    if (hdr->bss_size > 0) {
        memset((void *)(staging->core.data_lo + got_bytes + hdr->data_size), 0, hdr->bss_size);
    }

    /* Apply RV32 relocations + D-Cache writeback / I-Cache invalidate + fence.i */
    arch_apply_relocs(&staging->core, reloc_src, hdr->reloc_count);
    arch_code_sync(new_block, alloc_sz);

    /* Extract optional trailing dictionary metadata (0x4D44 'DM' right after res[]) */
    size_t tail_off = (size_t)hdr->res_off + res_bytes;
    if (tail_off + sizeof(mdl_dict_meta_hdr_t) <= payload_len) {
        uint16_t dm_magic = 0;
        memcpy(&dm_magic, payload + tail_off, 2);
        if (dm_magic == MDL_DICT_META_MAGIC) {
            size_t dm_len = payload_len - tail_off;
            if (dm_len <= ESP_MDL_MAX_DICT_BYTES) {
                parse_dict_params(staging, payload + tail_off, (uint16_t)dm_len);
            }
        }
    }

    /* Swap into slot temporarily to run module_init(); roll back cleanly if init < 0! */
    esp_slot_t *backup = replacing ? s_slots[target_idx] : NULL;
    s_slots[target_idx] = staging;
    staging->core.state = MDL_SLOT_RUNNING;
    staging->core.last_active_tick = host_uptime_ms_impl();

    s_active_caller_slot = target_idx;
    esp_ui_stage_begin(target_idx, staging->core.name,
                       (uint32_t)staging->core.text_lo, (void *)staging->core.data_lo);
    int init_rc = arch_call_privileged(staging->core.entry, (void *)staging->core.data_lo, &s_host_api);
    s_active_caller_slot = -1;

    if (init_rc < 0) {
        /* ROLLBACK: discard staged UI & free new module, restore old version intact! */
        esp_ui_stage_abort();
        reclaim_slot_resources(staging);
        free(staging);
        s_slots[target_idx] = backup;
        if (replacing && backup != NULL) {
            snprintf(err_buf, err_cap, "module_init() returned %d; rolled back to previous `%s`",
                     init_rc, backup->core.name);
        } else {
            snprintf(err_buf, err_cap, "module_init() returned %d; load aborted", init_rc);
        }
        return false;
    }

    /* Atomic Flash commit BEFORE committing UI & destroying backup (ZERO split-brain!) */
    if (persist) {
        if (!mdl_persist_save(image, (uint32_t)len)) {
            esp_ui_stage_abort();
            reclaim_slot_resources(staging);
            free(staging);
            s_slots[target_idx] = backup;
            if (replacing) {
                set_err(err_buf, err_cap, "flash persist save failed; rolled back to previous module");
            } else {
                set_err(err_buf, err_cap, "flash persist save failed; load aborted");
            }
            return false;
        }
        staging->persisted = true;
    } else {
        staging->persisted = false;
    }

    /* Commit UI registration & detach old UI callbacks BEFORE freeing old exec_block! */
    esp_ui_stage_commit(target_idx, replacing);

    if (replacing && backup != NULL) {
        reclaim_slot_resources(backup);
        free(backup);
    }

    staging->load_us = (uint32_t)(esp_timer_get_time() - t0);
    return true;
}

bool esp_mdl_load_image(const uint8_t *image, size_t len, bool persist,
                        char *err_buf, size_t err_cap)
{
    rt_lock();
    bool ok = load_image_locked(image, len, persist, err_buf, err_cap);
    rt_unlock();
    return ok;
}

bool esp_mdl_unload(const char *name, char *err_buf, size_t err_cap)
{
    rt_lock();
    if (name == NULL || name[0] == '\0') {
        for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
            if (s_slots[i] != NULL) {
                esp_ui_unregister_slot(i);
                reclaim_slot_resources(s_slots[i]);
                free(s_slots[i]);
                s_slots[i] = NULL;
            }
        }
        rt_unlock();
        return true;
    }
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
            strncmp(s_slots[i]->core.name, name, MDL_NAME_MAX) == 0) {
            esp_ui_unregister_slot(i);
            reclaim_slot_resources(s_slots[i]);
            free(s_slots[i]);
            s_slots[i] = NULL;
            rt_unlock();
            return true;
        }
    }
    rt_unlock();
    snprintf(err_buf, err_cap, "no loaded module named `%s`", name);
    return false;
}

bool esp_mdl_forget(const char *name)
{
    rt_lock();
    bool ok = false;
    if (name == NULL || name[0] == '\0') {
        ok = mdl_persist_forget();
        if (ok) {
            for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
                if (s_slots[i] != NULL) s_slots[i]->persisted = false;
            }
        }
    } else {
        ok = mdl_persist_remove(name);
        if (ok) {
            for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
                if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
                    strncmp(s_slots[i]->core.name, name, MDL_NAME_MAX) == 0) {
                    s_slots[i]->persisted = false;
                }
            }
        }
    }
    rt_unlock();
    return ok;
}

void esp_mdl_restore_persisted(void)
{
    uint32_t cnt = mdl_persist_count();
    if (cnt == 0u) return;

    uint8_t *buf = (uint8_t *)heap_caps_malloc(MDL_PERSIST_BANK_SIZE, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (buf == NULL) {
        buf = (uint8_t *)malloc(MDL_PERSIST_BANK_SIZE);
    }
    if (buf == NULL) return;

    for (uint32_t i = 0; i < cnt; i++) {
        uint32_t len = mdl_persist_read(i, buf, MDL_PERSIST_BANK_SIZE);
        if (len == 0u) continue;
        char err[96] = {0};
        if (esp_mdl_load_image(buf, len, false, err, sizeof(err))) {
            const mdl_header_t *h = (const mdl_header_t *)buf;
            for (int s = 0; s < ESP_MDL_MAX_SLOTS; s++) {
                if (s_slots[s] != NULL && s_slots[s]->core.state != MDL_SLOT_EMPTY &&
                    strncmp(s_slots[s]->core.name, h->name, MDL_NAME_MAX) == 0) {
                    s_slots[s]->persisted = true;
                    break;
                }
            }
            char line[80];
            snprintf(line, sizeof(line), "[host] restored persisted MDL: %s\r\n", h->name);
            esp_mdl_puts(line);
        } else {
            char line[140];
            snprintf(line, sizeof(line), "[host] skipped persisted MDL #%u: %s\r\n",
                     (unsigned)i, err);
            esp_mdl_puts(line);
        }
    }
    free(buf);
}

int esp_mdl_run_command(int argc, char **argv, int *out_ret)
{
    if (argc < 1 || argv == NULL || argv[0] == NULL) return -1;
    rt_lock();
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        esp_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state == MDL_SLOT_RUNNING && s->core.cmd_entry != NULL &&
            strcmp(s->core.cmd_name, argv[0]) == 0) {
            s_active_caller_slot = i;
            int rc = arch_call_module3(s->core.cmd_entry, (void *)s->core.data_lo,
                                       &s_host_api, argc, (const void *)argv);
            s_active_caller_slot = -1;
            rt_unlock();
            if (out_ret != NULL) *out_ret = rc;
            return 0;
        }
    }
    rt_unlock();
    return -1;
}

bool esp_mdl_param_get(const char *mod_name, uint16_t key_id, int32_t *out_val,
                       char *err_buf, size_t err_cap)
{
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        esp_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY &&
            strncmp(s->core.name, mod_name, MDL_NAME_MAX) == 0) {
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (s->params[p].key_id == key_id) {
                    if (out_val) *out_val = s->params[p].value;
                    return true;
                }
            }
            snprintf(err_buf, err_cap, "param key %u not declared by `%s`", (unsigned)key_id, mod_name);
            return false;
        }
    }
    snprintf(err_buf, err_cap, "module `%s` not loaded", mod_name);
    return false;
}

bool esp_mdl_param_set_raw(const char *mod_name, uint16_t key_id, int32_t val,
                           char *err_buf, size_t err_cap)
{
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        esp_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY &&
            strncmp(s->core.name, mod_name, MDL_NAME_MAX) == 0) {
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (s->params[p].key_id == key_id) {
                    s->params[p].value = val;
                    return true;
                }
            }
            snprintf(err_buf, err_cap, "param key %u not declared by `%s`", (unsigned)key_id, mod_name);
            return false;
        }
    }
    snprintf(err_buf, err_cap, "module `%s` not loaded", mod_name);
    return false;
}

bool esp_mdl_param_set(const char *mod_name, uint16_t key_id, int32_t val,
                       char *err_buf, size_t err_cap)
{
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        esp_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY &&
            strncmp(s->core.name, mod_name, MDL_NAME_MAX) == 0) {
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (s->params[p].key_id == key_id) {
                    if ((s->params[p].flags & MDL_DICT_PFLAG_WRITABLE) == 0u) {
                        snprintf(err_buf, err_cap, "param key %u is read-only", (unsigned)key_id);
                        return false;
                    }
                    if (val < s->params[p].min_val || val > s->params[p].max_val) {
                        snprintf(err_buf, err_cap, "value %" PRId32 " out of range [%" PRId32 ", %" PRId32 "]",
                                 val, s->params[p].min_val, s->params[p].max_val);
                        return false;
                    }
                    s->params[p].value = val;
                    esp_ui_on_param_changed(i, key_id, val);
                    return true;
                }
            }
            snprintf(err_buf, err_cap, "param key %u not declared by `%s`", (unsigned)key_id, mod_name);
            return false;
        }
    }
    snprintf(err_buf, err_cap, "module `%s` not loaded", mod_name);
    return false;
}

static const char *state_str(mdl_slot_state_t st)
{
    switch (st) {
    case MDL_SLOT_EMPTY:   return "EMPTY";
    case MDL_SLOT_LOADED:  return "LOADED";
    case MDL_SLOT_RUNNING: return "RUNNING";
    case MDL_SLOT_FAULTED: return "FAULTED";
    }
    return "UNKNOWN";
}

void esp_mdl_print_json(const esp_hb_snapshot_t *hb)
{
    char buf[512];
    size_t exec_free = heap_caps_get_free_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    size_t exec_largest = heap_caps_get_largest_free_block(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    size_t exec_total = heap_caps_get_total_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    size_t dma_free = heap_caps_get_free_size(MALLOC_CAP_DMA);
    size_t dma_largest = heap_caps_get_largest_free_block(MALLOC_CAP_DMA);
    size_t dma_total = heap_caps_get_total_size(MALLOC_CAP_DMA);
    size_t ps_total = esp_psram_is_initialized() ? esp_psram_get_size() : 0;
    size_t ps_free = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
    size_t ps_largest = heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM);
    uint32_t fp_total = 0, fp_used = 0;
    mdl_persist_stats(&fp_total, &fp_used);

    char sha_hex[17] = {0};
    esp_app_get_elf_sha256(sha_hex, sizeof(sha_hex));

    snprintf(buf, sizeof(buf),
             "{\"abi\":%u,\"arch\":%u,\"board\":%u,\"build\":\"esp32s31-springboard-v2\","
             "\"app_elf_sha256\":\"%s\",\"uptime_ms\":%" PRIu32 ","
             "\"max_slots\":%d,\"stored\":%" PRIu32 ",",
             (unsigned)HOST_API_ABI_VERSION, (unsigned)MDL_ARCH_RV32,
             (unsigned)MDL_DICT_BOARD_ESP32S31, sha_hex, host_uptime_ms_impl(),
             ESP_MDL_MAX_SLOTS, mdl_persist_count());
    esp_mdl_puts(buf);

    if (hb != NULL) {
        snprintf(buf, sizeof(buf),
                 "\"heartbeat_1khz\":{\"ticks\":%" PRIu32 ",\"min_us\":%" PRId64
                 ",\"max_us\":%" PRId64 ",\"over_1100us\":%" PRIu32 "},",
                 hb->ticks, hb->min_dt_us, hb->max_dt_us, hb->over_1100us);
        esp_mdl_puts(buf);
    }

    snprintf(buf, sizeof(buf),
             "\"arena\":{\"free\":%u,\"largest\":%u},"
             "\"memory_regions\":{"
             "\"iram\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},"
             "\"dma\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},",
             (unsigned)exec_free, (unsigned)exec_largest,
             (unsigned)exec_total, (unsigned)(exec_total > exec_free ? exec_total - exec_free : 0),
             (unsigned)exec_free, (unsigned)exec_largest,
             (unsigned)dma_total, (unsigned)(dma_total > dma_free ? dma_total - dma_free : 0),
             (unsigned)dma_free, (unsigned)dma_largest);
    esp_mdl_puts(buf);

    snprintf(buf, sizeof(buf),
             "\"psram\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},"
             "\"flash_persist\":{\"total_bytes\":%" PRIu32 ",\"used_bytes\":%" PRIu32
             ",\"free_bytes\":%" PRIu32 ",\"largest_block_bytes\":%" PRIu32 "}},",
             (unsigned)ps_total, (unsigned)(ps_total > ps_free ? ps_total - ps_free : 0),
             (unsigned)ps_free, (unsigned)ps_largest,
             fp_total, fp_used, (fp_total > fp_used ? fp_total - fp_used : 0u),
             (fp_total > fp_used ? fp_total - fp_used : 0u));
    esp_mdl_puts(buf);

    esp_mdl_puts("\"slots\":[");
    int printed_slots = 0;
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        const esp_slot_t *s = s_slots[i];
        if (s == NULL || s->core.state == MDL_SLOT_EMPTY) continue;
        if (printed_slots != 0) esp_mdl_puts(",");
        printed_slots++;
        snprintf(buf, sizeof(buf), "{\"i\":%d,\"state\":\"%s\"", i, state_str(s->core.state));
        esp_mdl_puts(buf);
        snprintf(buf, sizeof(buf),
                 ",\"name\":\"%s\",\"cmd\":\"%s\",\"text\":%" PRIu32
                 ",\"alloc_bytes\":%u,\"crc32\":\"0x%08" PRIX32 "\",\"persisted\":%s,\"load_us\":%" PRIu32 ",\"claims\":%u",
                 s->core.name, s->core.cmd_name, (uint32_t)s->core.text_lo,
                 (unsigned)s->exec_block_size, s->image_crc32, s->persisted ? "true" : "false",
                 s->load_us, (unsigned)s->core.res_count);
        esp_mdl_puts(buf);

        if (s->dict_meta_len > 0) {
            esp_mdl_puts(",\"dict_meta_hex\":\"");
            for (uint16_t k = 0; k < s->dict_meta_len; k++) {
                snprintf(buf, sizeof(buf), "%02x", s->dict_meta[k]);
                esp_mdl_puts(buf);
            }
            esp_mdl_puts("\"");
        }
        if (s->param_count > 0) {
            esp_mdl_puts(",\"params\":{");
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (p != 0) esp_mdl_puts(",");
                snprintf(buf, sizeof(buf), "\"%u\":%" PRId32,
                         (unsigned)s->params[p].key_id, s->params[p].value);
                esp_mdl_puts(buf);
            }
            esp_mdl_puts("}");
        }
        esp_mdl_puts("}");
    }
    esp_mdl_puts("],\"persisted_modules\":[");
    uint32_t pcnt = mdl_persist_count();
    uint32_t p_printed = 0;
    for (uint32_t i = 0; i < pcnt; i++) {
        mdl_persist_entry_info_t pinfo;
        if (!mdl_persist_read_info(i, &pinfo)) continue;
        if (p_printed != 0u) esp_mdl_puts(",");
        p_printed++;
        snprintf(buf, sizeof(buf),
                 "{\"name\":\"%s\",\"stored_bytes\":%" PRIu32 ",\"crc32\":\"0x%08" PRIX32 "\"}",
                 pinfo.name, pinfo.stored_bytes, pinfo.crc32);
        esp_mdl_puts(buf);
    }
    int pb = -1;
    uint32_t pseq = 0, pcnt_b = 0;
    mdl_persist_bank_info(&pb, &pseq, &pcnt_b);
    snprintf(buf, sizeof(buf),
             "],\"persist_bank\":{\"active_bank\":%d,\"seq\":%" PRIu32 ",\"count\":%" PRIu32 "}",
             pb, pseq, pcnt_b);
    esp_mdl_puts(buf);

    esp_ui_stats_t ui = {0};
    esp_ui_get_stats(&ui);
    uint8_t wr = 0, wg = 0, wb = 0;
    esp_ws2812_get_rgb(&wr, &wg, &wb);
    snprintf(buf, sizeof(buf),
             ",\"ws2812\":[%u,%u,%u],\"ui\":{\"lcd_ready\":%s,\"touch_ready\":%s,"
             "\"touch_points\":%" PRIu32 ",\"ui_frames\":%" PRIu32 ",\"aurora_ticks\":%" PRIu32
             ",\"lv_obj_count\":%" PRIu32 ",\"mode\":\"%s\",\"active_app\":\"%s\","
             "\"active_app_pc\":%" PRIu32 ",\"installed_apps\":%u,\"fb_px\":[\"%04X\",\"%04X\"],\"apps\":[",
             (unsigned)wr, (unsigned)wg, (unsigned)wb,
             ui.lcd_ready ? "true" : "false",
             ui.touch_ready ? "true" : "false",
             ui.touch_points, ui.ui_frames, ui.aurora_ticks,
             ui.lv_obj_count, ui.in_app ? "app" : "home",
             ui.active_app, ui.active_app_pc, (unsigned)ui.installed_apps,
             (unsigned)ui.fb_px_top, (unsigned)ui.fb_px_mid);
    esp_mdl_puts(buf);

    static esp_ui_app_info_t apps[ESP_MDL_MAX_SLOTS];
    int n_apps = esp_ui_list_apps(apps, ESP_MDL_MAX_SLOTS);
    for (int i = 0; i < n_apps; i++) {
        if (i != 0) esp_mdl_puts(",");
        snprintf(buf, sizeof(buf),
                 "{\"slot\":%d,\"name\":\"%s\",\"title\":\"%s\",\"badge\":\"%s\","
                 "\"icon_cx\":%" PRId32 ",\"icon_cy\":%" PRId32 ",\"text_addr\":%" PRIu32 "}",
                 apps[i].slot, apps[i].mod_name, apps[i].title, apps[i].badge,
                 apps[i].icon_cx, apps[i].icon_cy, apps[i].text_addr);
        esp_mdl_puts(buf);
    }
    esp_mdl_puts("]},\"fault\":null}\r\n");
}

void esp_mdl_print_slots(void)
{
    char line[128];
    int used = 0;
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        const esp_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY) {
            used++;
            snprintf(line, sizeof(line),
                     "slot[%d] %-16s state=%-7s cmd=%-12s text=0x%08" PRIx32 " alloc=%uB persist=%d dict=%uB\r\n",
                     i, s->core.name, state_str(s->core.state),
                     s->core.cmd_name[0] ? s->core.cmd_name : "-",
                     (uint32_t)s->core.text_lo, (unsigned)s->exec_block_size,
                     (int)s->persisted, (unsigned)s->dict_meta_len);
            esp_mdl_puts(line);
        }
    }
    uint32_t fp_tot = 0, fp_used = 0;
    mdl_persist_stats(&fp_tot, &fp_used);
    snprintf(line, sizeof(line), "%d active modules | Flash: %" PRIu32 "/%" PRIu32 "B (%" PRIu32 " persisted)\r\n",
             used, fp_used, fp_tot, mdl_persist_count());
    esp_mdl_puts(line);
}

uint8_t esp_mdl_slot0_state(void)
{
    return (s_slots[0] != NULL) ? (uint8_t)s_slots[0]->core.state : (uint8_t)MDL_SLOT_EMPTY;
}
