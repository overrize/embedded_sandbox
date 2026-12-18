#include "mdl_bus_esp.h"

#include <string.h>

#include "driver/rmt_encoder.h"
#include "driver/rmt_tx.h"
#include "esp_attr.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "mdl_format.h"
#include "mdl_irq_esp.h"
#include "mdl_kernel_rt.h"

/* Device-agnostic pulse transmitter backed by ESP32-S31 RMT hardware.
 * Zero protocol/timing/byte-order knowledge lives here.
 *
 * K5.4 IRQ Provenance Rule:
 *   - Completion notifications for RMT pulse transmissions are delivered ONLY from
 *     the genuine ESP-IDF RMT hardware TX-done ISR callback (`rmt_hw_tx_done_isr`),
 *     NEVER by calling a `*FromISR` routine from task context after `rmt_tx_wait_all_done()`.
 */

static const int  s_wl_gpio_num[]   = {37, 46, 47, 0, 1, 58, 59};
static const bool s_wl_hard_owned[] = {false, false, false, false, false, true, true};
#define WL_GPIO_COUNT ((int)(sizeof(s_wl_gpio_num) / sizeof(s_wl_gpio_num[0])))

typedef struct {
    bool                 in_use;
    mdl_inst_id_t        owner_inst;
    int                  pin_idx;
    uint32_t             resolution_hz;
    rmt_channel_handle_t chan;
    rmt_encoder_handle_t copy_enc;
    volatile int8_t      pending_dma_irq_ch; /* -1 when none armed for current TX */
} pulse_chan_t;

#define MAX_PULSE_CHANS 4

static pulse_chan_t s_chans[MAX_PULSE_CHANS];
static SemaphoreHandle_t s_bus_mtx = NULL;

/* Genuine hardware RMT TX-done ISR callback (IRAM-resident, runs in hardware ISR context). */
static bool IRAM_ATTR rmt_hw_tx_done_isr(rmt_channel_handle_t tx_chan,
                                         const rmt_tx_done_event_data_t *edata,
                                         void *user_ctx)
{
    (void)tx_chan;
    pulse_chan_t *c = (pulse_chan_t *)user_ctx;
    if (c == NULL) return false;
    int8_t ch = c->pending_dma_irq_ch;
    c->pending_dma_irq_ch = -1;
    if (ch >= 0 && ch < 4) {
        uint32_t syms = (edata != NULL) ? (uint32_t)edata->num_symbols : 0u;
        return mdl_irq_esp_notify_hw_dma_done_isr((uint8_t)ch, syms);
    }
    return false;
}

static void release_chan(pulse_chan_t *c)
{
    if (!c->in_use) return;
    c->pending_dma_irq_ch = -1;
    if (c->chan != NULL) {
        rmt_disable(c->chan);
        rmt_tx_event_callbacks_t null_cbs = {.on_trans_done = NULL};
        (void)rmt_tx_register_event_callbacks(c->chan, &null_cbs, NULL);
        rmt_del_channel(c->chan);
        c->chan = NULL;
    }
    if (c->copy_enc != NULL) {
        rmt_del_encoder(c->copy_enc);
        c->copy_enc = NULL;
    }
    memset(c, 0, sizeof(*c));
    c->pending_dma_irq_ch = -1;
}

static void on_inst_reclaim_bus(mdl_inst_id_t inst)
{
    if (!mdl_inst_is_valid(inst)) return;
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    for (int i = 0; i < MAX_PULSE_CHANS; i++) {
        if (s_chans[i].in_use && mdl_inst_eq(s_chans[i].owner_inst, inst)) {
            release_chan(&s_chans[i]);
        }
    }
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
}

static pulse_chan_t *get_or_create_chan(mdl_inst_id_t inst, int pin_idx, uint32_t resolution_hz)
{
    for (int i = 0; i < MAX_PULSE_CHANS; i++) {
        if (s_chans[i].in_use && s_chans[i].pin_idx == pin_idx) {
            /* Allow same-slot hot-swap successor to reuse/reclaim channel handoff cleanly,
             * while blocking any DIFFERENT slot from hijacking the pin! */
            if (s_chans[i].owner_inst.slot_id != inst.slot_id) return NULL;
            if (mdl_inst_eq(s_chans[i].owner_inst, inst) && s_chans[i].resolution_hz == resolution_hz) {
                return &s_chans[i];
            }
            release_chan(&s_chans[i]);
            break;
        }
    }

    int free_idx = -1;
    for (int i = 0; i < MAX_PULSE_CHANS; i++) {
        if (!s_chans[i].in_use) {
            free_idx = i;
            break;
        }
    }
    if (free_idx < 0) return NULL;

    pulse_chan_t *c = &s_chans[free_idx];
    c->pending_dma_irq_ch = -1;

    rmt_tx_channel_config_t tx_cfg = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .gpio_num = s_wl_gpio_num[pin_idx],
        .mem_block_symbols = 64,
        .resolution_hz = resolution_hz,
        .trans_queue_depth = 4,
    };
    if (rmt_new_tx_channel(&tx_cfg, &c->chan) != ESP_OK) {
        c->chan = NULL;
        return NULL;
    }
    rmt_copy_encoder_config_t enc_cfg = {};
    if (rmt_new_copy_encoder(&enc_cfg, &c->copy_enc) != ESP_OK) {
        rmt_del_channel(c->chan);
        c->chan = NULL;
        return NULL;
    }
    rmt_tx_event_callbacks_t cbs = {.on_trans_done = rmt_hw_tx_done_isr};
    if (rmt_tx_register_event_callbacks(c->chan, &cbs, c) != ESP_OK) {
        rmt_del_encoder(c->copy_enc);
        rmt_del_channel(c->chan);
        c->copy_enc = NULL;
        c->chan = NULL;
        return NULL;
    }
    if (rmt_enable(c->chan) != ESP_OK) {
        release_chan(c);
        return NULL;
    }
    c->in_use             = true;
    c->owner_inst         = inst;
    c->pin_idx            = pin_idx;
    c->resolution_hz      = resolution_hz;
    c->pending_dma_irq_ch = -1;
    return c;
}

static int bus_pulse_tx_impl(int pin_idx,
                             uint32_t resolution_hz,
                             const mdl_pulse_item_t *items,
                             uint16_t count,
                             uint32_t post_low_us,
                             int8_t dma_irq_ch)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    if (!mdl_inst_is_valid(inst) || pin_idx < 0 || pin_idx >= WL_GPIO_COUNT || s_wl_hard_owned[pin_idx]) {
        return -1;
    }
    if (!mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_GPIO, (uint8_t)pin_idx)) {
        return -1;
    }
    if (items == NULL || count == 0u || count > MDL_PULSE_MAX_ITEMS ||
        resolution_hz < 100000u || resolution_hz > 40000000u || post_low_us > 2000u) {
        return -2;
    }

    rmt_symbol_word_t syms[MDL_PULSE_MAX_ITEMS];
    for (uint16_t i = 0; i < count; i++) {
        syms[i].duration0 = items[i].dur0;
        syms[i].level0    = items[i].lvl0;
        syms[i].duration1 = items[i].dur1;
        syms[i].level1    = items[i].lvl1;
    }

    mdl_kernel_host_lock_enter();
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    pulse_chan_t *c = get_or_create_chan(inst, pin_idx, resolution_hz);
    if (c == NULL) {
        if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
        mdl_kernel_host_lock_exit();
        return -3;
    }

    /* Arm genuine hardware RMT TX-done ISR notification BEFORE starting transmission. */
    c->pending_dma_irq_ch = (dma_irq_ch >= 0 && dma_irq_ch < 4) ? dma_irq_ch : -1;

    rmt_transmit_config_t tcfg = {.loop_count = 0};
    esp_err_t err = rmt_transmit(c->chan, c->copy_enc, syms,
                                 (size_t)count * sizeof(rmt_symbol_word_t), &tcfg);
    if (err == ESP_OK) {
        err = rmt_tx_wait_all_done(c->chan, pdMS_TO_TICKS(50));
    }
    c->pending_dma_irq_ch = -1;
    if (err == ESP_OK && post_low_us > 0u) {
        esp_rom_delay_us(post_low_us);
    }
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
    mdl_kernel_host_lock_exit();

    /* K5.4: NO task-context call to *_isr() here! Completion was signaled by rmt_hw_tx_done_isr. */
    return (err == ESP_OK) ? 0 : -4;
}

static const mdl_bus_api_t s_bus_api = {
    .pulse_tx = bus_pulse_tx_impl,
};

void mdl_bus_esp_init(void)
{
    if (s_bus_mtx == NULL) {
        s_bus_mtx = xSemaphoreCreateMutex();
    }
    memset(s_chans, 0, sizeof(s_chans));
    for (int i = 0; i < MAX_PULSE_CHANS; i++) {
        s_chans[i].pending_dma_irq_ch = -1;
    }
    mdl_kernel_register_reclaim_hook(on_inst_reclaim_bus);
}

const mdl_bus_api_t *mdl_bus_esp_get_api(void)
{
    return &s_bus_api;
}
