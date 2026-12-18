#include "mdl_bus_esp.h"

#include <string.h>

#include "driver/rmt_encoder.h"
#include "driver/rmt_tx.h"
#include "esp_attr.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "mdl_bus_tx.h"
#include "mdl_format.h"
#include "mdl_irq_esp.h"
#include "mdl_kernel_rt.h"

/* Device-agnostic pulse transmitter backed by ESP32-S31 RMT hardware (non-DMA mode).
 * Zero protocol/timing/byte-order knowledge lives here.
 *
 * K5.6-B: Channel ownership, PREPARE/COMMIT/ROLLBACK transitions, and HW
 *         configuration restore on failed hot-swap are delegated to mdl_bus_tx_mgr_t.
 * K5.6-C:
 *   - RMT TX-done hardware ISR notifies ONLY MDL_IRQ_SRC_RMT_TX_DONE (NEVER GDMA!).
 *   - `rmt_tx_wait_all_done(chan, timeout_ms)` uses explicit milliseconds (`int`),
 *     NOT `pdMS_TO_TICKS(...)`.
 *   - Symbol buffer `tx_syms[]` resides in static channel-owned DRAM (NEVER on task
 *     stack!) so a wait timeout can NEVER cause hardware DMA/RMT stack UAF.
 *   - On timeout, `esp_hal_abort()` calls `rmt_disable()` + `rmt_enable()` while still
 *     holding `s_bus_mtx` so hardware is fully quiescent before releasing the mutex.
 */

#define MDL_RMT_TX_TIMEOUT_MS 50

static const int  s_wl_gpio_num[]   = {37, 46, 47, 0, 1, 58, 59};
static const bool s_wl_hard_owned[] = {false, false, false, false, false, true, true};
#define WL_GPIO_COUNT ((int)(sizeof(s_wl_gpio_num) / sizeof(s_wl_gpio_num[0])))

typedef struct {
    rmt_channel_handle_t chan;
    rmt_encoder_handle_t copy_enc;
    volatile int8_t      pending_rmt_irq_ch;
    /* Static channel-owned DRAM buffer: NEVER allocated on caller's task stack! */
    rmt_symbol_word_t    tx_syms[MDL_PULSE_MAX_ITEMS];
} esp_rmt_hw_slot_t;

static esp_rmt_hw_slot_t s_hw_slots[MDL_BUS_MAX_CHANS];
static mdl_bus_tx_mgr_t  s_bus_mgr;
static SemaphoreHandle_t s_bus_mtx = NULL;

/* Genuine hardware RMT TX-done ISR callback (IRAM-resident, non-DMA RMT IRQ). */
static bool IRAM_ATTR rmt_hw_tx_done_isr(rmt_channel_handle_t tx_chan,
                                         const rmt_tx_done_event_data_t *edata,
                                         void *user_ctx)
{
    (void)tx_chan;
    esp_rmt_hw_slot_t *hw = (esp_rmt_hw_slot_t *)user_ctx;
    if (hw == NULL) return false;
    int8_t ch = hw->pending_rmt_irq_ch;
    hw->pending_rmt_irq_ch = -1;
    if (ch >= 0 && ch < 4) {
        uint32_t syms = (edata != NULL) ? (uint32_t)edata->num_symbols : 0u;
        return mdl_irq_esp_notify_rmt_tx_done_isr((uint8_t)ch, syms);
    }
    return false;
}

static void *esp_hal_open(int chan_idx, int pin_idx, uint32_t resolution_hz, void *ctx)
{
    (void)ctx;
    if (chan_idx < 0 || chan_idx >= MDL_BUS_MAX_CHANS ||
        pin_idx < 0 || pin_idx >= WL_GPIO_COUNT || s_wl_hard_owned[pin_idx]) {
        return NULL;
    }
    esp_rmt_hw_slot_t *hw = &s_hw_slots[chan_idx];
    memset(hw, 0, sizeof(*hw));
    hw->pending_rmt_irq_ch = -1;

    rmt_tx_channel_config_t tx_cfg = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .gpio_num = s_wl_gpio_num[pin_idx],
        .mem_block_symbols = 64,
        .resolution_hz = resolution_hz,
        .trans_queue_depth = 4,
        .flags.with_dma = 0, /* Explicit non-DMA RMT peripheral mode */
    };
    if (rmt_new_tx_channel(&tx_cfg, &hw->chan) != ESP_OK) {
        hw->chan = NULL;
        return NULL;
    }
    rmt_copy_encoder_config_t enc_cfg = {};
    if (rmt_new_copy_encoder(&enc_cfg, &hw->copy_enc) != ESP_OK) {
        rmt_del_channel(hw->chan);
        hw->chan = NULL;
        return NULL;
    }
    rmt_tx_event_callbacks_t cbs = {.on_trans_done = rmt_hw_tx_done_isr};
    if (rmt_tx_register_event_callbacks(hw->chan, &cbs, hw) != ESP_OK) {
        rmt_del_encoder(hw->copy_enc);
        rmt_del_channel(hw->chan);
        hw->copy_enc = NULL;
        hw->chan = NULL;
        return NULL;
    }
    if (rmt_enable(hw->chan) != ESP_OK) {
        rmt_tx_event_callbacks_t null_cbs = {.on_trans_done = NULL};
        (void)rmt_tx_register_event_callbacks(hw->chan, &null_cbs, NULL);
        rmt_del_encoder(hw->copy_enc);
        rmt_del_channel(hw->chan);
        hw->copy_enc = NULL;
        hw->chan = NULL;
        return NULL;
    }
    return (void *)hw;
}

static void esp_hal_close(int chan_idx, void *hw_handle, void *ctx)
{
    (void)chan_idx; (void)ctx;
    esp_rmt_hw_slot_t *hw = (esp_rmt_hw_slot_t *)hw_handle;
    if (hw == NULL) return;
    hw->pending_rmt_irq_ch = -1;
    if (hw->chan != NULL) {
        /* rmt_disable() halts any in-flight hardware TX before unregistering ISR & deleting. */
        (void)rmt_disable(hw->chan);
        rmt_tx_event_callbacks_t null_cbs = {.on_trans_done = NULL};
        (void)rmt_tx_register_event_callbacks(hw->chan, &null_cbs, NULL);
        (void)rmt_del_channel(hw->chan);
        hw->chan = NULL;
    }
    if (hw->copy_enc != NULL) {
        (void)rmt_del_encoder(hw->copy_enc);
        hw->copy_enc = NULL;
    }
}

static void esp_hal_abort(int chan_idx, void *hw_handle, void *ctx)
{
    (void)chan_idx; (void)ctx;
    esp_rmt_hw_slot_t *hw = (esp_rmt_hw_slot_t *)hw_handle;
    if (hw == NULL || hw->chan == NULL) return;
    /* Disarm callback target first, then halt & re-enable RMT hardware so no
     * unfinished transaction keeps accessing hw->tx_syms[] after timeout. */
    hw->pending_rmt_irq_ch = -1;
    (void)rmt_disable(hw->chan);
    (void)rmt_enable(hw->chan);
}

static int esp_hal_transmit(int chan_idx, void *hw_handle,
                            const mdl_pulse_item_t *items, uint16_t count,
                            uint32_t post_low_us, int8_t irq_ch, void *ctx)
{
    (void)chan_idx; (void)ctx;
    esp_rmt_hw_slot_t *hw = (esp_rmt_hw_slot_t *)hw_handle;
    if (hw == NULL || hw->chan == NULL || hw->copy_enc == NULL) return -3;

    /* Copy pulse items into static channel-owned DRAM buffer (ZERO stack buffer UAF!). */
    for (uint16_t i = 0; i < count; i++) {
        hw->tx_syms[i].duration0 = items[i].dur0;
        hw->tx_syms[i].level0    = items[i].lvl0;
        hw->tx_syms[i].duration1 = items[i].dur1;
        hw->tx_syms[i].level1    = items[i].lvl1;
    }

    hw->pending_rmt_irq_ch = (irq_ch >= 0 && irq_ch < 4) ? irq_ch : -1;
    rmt_transmit_config_t tcfg = {.loop_count = 0};
    esp_err_t err = rmt_transmit(hw->chan, hw->copy_enc, hw->tx_syms,
                                 (size_t)count * sizeof(rmt_symbol_word_t), &tcfg);
    if (err == ESP_OK) {
        /* K5.6-C: rmt_tx_wait_all_done() takes milliseconds (int), NOT TickType_t! */
        err = rmt_tx_wait_all_done(hw->chan, MDL_RMT_TX_TIMEOUT_MS);
    }
    hw->pending_rmt_irq_ch = -1;

    if (err == ESP_ERR_TIMEOUT) {
        return MDL_BUS_ERR_TX_TIMEOUT;
    }
    if (err == ESP_OK && post_low_us > 0u) {
        esp_rom_delay_us(post_low_us);
    }
    return (err == ESP_OK) ? 0 : -4;
}

static void on_inst_reclaim_bus(mdl_inst_id_t inst)
{
    if (!mdl_inst_is_valid(inst)) return;
    mdl_kernel_host_lock_enter();
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    mdl_bus_tx_reclaim(&s_bus_mgr, inst);
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
    mdl_kernel_host_lock_exit();
}

void mdl_bus_esp_commit(mdl_inst_id_t old_inst, mdl_inst_id_t new_inst)
{
    mdl_kernel_host_lock_enter();
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    mdl_bus_tx_commit(&s_bus_mgr, old_inst, new_inst);
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
    mdl_kernel_host_lock_exit();
}

void mdl_bus_esp_rollback(mdl_inst_id_t failed_inst)
{
    mdl_kernel_host_lock_enter();
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    mdl_bus_tx_rollback(&s_bus_mgr, failed_inst);
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
    mdl_kernel_host_lock_exit();
}

static int bus_pulse_tx_impl(int pin_idx,
                             uint32_t resolution_hz,
                             const mdl_pulse_item_t *items,
                             uint16_t count,
                             uint32_t post_low_us,
                             int8_t rmt_irq_ch)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    bool is_staging = mdl_kernel_current_is_staging();
    if (!mdl_inst_is_valid(inst) || pin_idx < 0 || pin_idx >= WL_GPIO_COUNT || s_wl_hard_owned[pin_idx]) {
        return -1;
    }
    if (!mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_GPIO, (uint8_t)pin_idx)) {
        return -1;
    }

    mdl_kernel_host_lock_enter();
    if (s_bus_mtx) xSemaphoreTake(s_bus_mtx, portMAX_DELAY);
    int rc = mdl_bus_tx_pulse(&s_bus_mgr, inst, is_staging, pin_idx, resolution_hz,
                              items, count, post_low_us, rmt_irq_ch);
    if (s_bus_mtx) xSemaphoreGive(s_bus_mtx);
    mdl_kernel_host_lock_exit();
    return rc;
}

static const mdl_bus_api_t s_bus_api = {
    .pulse_tx = bus_pulse_tx_impl,
};

void mdl_bus_esp_init(void)
{
    if (s_bus_mtx == NULL) {
        s_bus_mtx = xSemaphoreCreateMutex();
    }
    memset(s_hw_slots, 0, sizeof(s_hw_slots));
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        s_hw_slots[i].pending_rmt_irq_ch = -1;
    }
    mdl_bus_hal_ops_t hal = {
        .hw_open     = esp_hal_open,
        .hw_close    = esp_hal_close,
        .hw_transmit = esp_hal_transmit,
        .hw_abort    = esp_hal_abort,
        .ctx         = NULL,
    };
    mdl_bus_tx_init(&s_bus_mgr, &hal);
    mdl_kernel_register_reclaim_hook(on_inst_reclaim_bus);
}

const mdl_bus_api_t *mdl_bus_esp_get_api(void)
{
    return &s_bus_api;
}
