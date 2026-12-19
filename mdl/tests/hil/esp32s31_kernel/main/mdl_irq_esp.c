#include "mdl_irq_esp.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/gptimer.h"
#include "esp_attr.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mdl_format.h"
#include "mdl_irq_router.h"
#include "mdl_irq_timer.h"
#include "mdl_kernel_rt.h"

/* Whitelisted board GPIO mapping (identical to mdl_kernel_rt.c, device-agnostic) */
static const int s_wl_gpio_num[] = {37, 46, 47, 0, 1, 58, 59};
static const bool s_wl_hard_owned[] = {false, false, false, false, false, true, true};
#define WL_GPIO_COUNT ((int)(sizeof(s_wl_gpio_num) / sizeof(s_wl_gpio_num[0])))

static TaskHandle_t s_bh_task = NULL;
static bool s_gpio_isr_service_installed = false;
/*
 * K5.9-Q1: Stable, non-NULL, per-route internal DRAM callback contexts.
 * Non-zero static initializer places both tables explicitly in `.dram1` -> `.dram0.data`
 * (internal DRAM), satisfying ESP-IDF `CONFIG_GPTIMER_ISR_CACHE_SAFE=y` `esp_ptr_internal()`.
 */
static DRAM_ATTR mdl_irq_timer_ctx_t s_timer_ctxs[MDL_IRQ_MAX_ROUTES] = {
    {.magic = MDL_IRQ_TIMER_CTX_MAGIC, .route_id = 0, .generation = 0u, .active = false},
};
static DRAM_ATTR mdl_irq_timer_ctx_t s_gpio_ctxs[MDL_IRQ_MAX_ROUTES] = {
    {.magic = MDL_IRQ_TIMER_CTX_MAGIC, .route_id = 0, .generation = 0u, .active = false},
};
static mdl_irq_timer_mgr_t s_timer_mgr;
static volatile int s_gdma_route_map[4] = {-1, -1, -1, -1};
static volatile int s_rmt_tx_route_map[4] = {-1, -1, -1, -1};
static int s_route_gpio_num[MDL_IRQ_MAX_ROUTES];

/* ---- Wake Hooks (strictly separated: ISR vs Task context!) ---- */

/* ISR-ONLY wake hook: sets *out_hpw instead of blindly yielding inside IDF callbacks. */
static void IRAM_ATTR wake_bh_from_isr(int route_id, mdl_inst_id_t owner_inst,
                                       bool *out_hpw, void *ctx)
{
    (void)owner_inst; (void)ctx;
    if (out_hpw != NULL) *out_hpw = false;
    if (s_bh_task != NULL && route_id >= 0 && route_id < 32) {
        BaseType_t hpw = pdFALSE;
        xTaskNotifyFromISR(s_bh_task, (1u << (unsigned)route_id), eSetBits, &hpw);
        if (out_hpw != NULL && hpw == pdTRUE) {
            *out_hpw = true;
        }
    }
}

/* TASK-ONLY wake hook: uses non-ISR xTaskNotify() (ZERO *FromISR calls!). */
static void wake_bh_from_task(int route_id, mdl_inst_id_t owner_inst, void *ctx)
{
    (void)owner_inst; (void)ctx;
    if (s_bh_task != NULL && route_id >= 0 && route_id < 32) {
        (void)xTaskNotify(s_bh_task, (1u << (unsigned)route_id), eSetBits);
    }
}

/* ---- Top Half ISRs (Host-owned, IRAM-safe, ZERO untrusted module code!) ---- */

/* GPIO ISR (void signature -> must yield explicitly if hpw == true). */
static void IRAM_ATTR gpio_top_half_isr(void *arg)
{
    int route_id = -1;
    if (!mdl_irq_timer_isr_extract_route(arg, &route_id)) {
        return;
    }
    int gnum = s_route_gpio_num[route_id];
    uint32_t level = (uint32_t)gpio_get_level((gpio_num_t)gnum);
    uint32_t ts_us = (uint32_t)esp_timer_get_time();
    bool hpw = false;
    (void)mdl_irq_router_top_half_isr(route_id, ts_us, level, &hpw);
    if (hpw) {
        portYIELD_FROM_ISR();
    }
}

/* GPTimer ISR (bool signature -> returns hpw to IDF gptimer ISR wrapper). */
static bool IRAM_ATTR timer_top_half_isr(gptimer_handle_t timer,
                                         const gptimer_alarm_event_data_t *edata,
                                         void *user_ctx)
{
    (void)timer; (void)edata;
    int route_id = -1;
    if (!mdl_irq_timer_isr_extract_route(user_ctx, &route_id)) {
        return false;
    }
    uint32_t ts_us = (uint32_t)esp_timer_get_time();
    bool hpw = false;
    (void)mdl_irq_router_top_half_isr(route_id, ts_us, 1u, &hpw);
    return hpw;
}

/* Genuine RMT peripheral TX-done hardware ISR (distinct from GDMA!). */
bool IRAM_ATTR mdl_irq_esp_notify_rmt_tx_done_isr(uint8_t rmt_ch, uint32_t num_symbols)
{
    if (!xPortInIsrContext()) {
        return false;
    }
    if (rmt_ch >= 4u) return false;
    int route_id = s_rmt_tx_route_map[rmt_ch];
    if (route_id < 0) return false;
    uint32_t ts_us = (uint32_t)esp_timer_get_time();
    bool hpw = false;
    (void)mdl_irq_router_top_half_isr(route_id, ts_us, num_symbols, &hpw);
    return hpw;
}

/* Genuine hardware GDMA completion ISR entry (enforces xPortInIsrContext()). */
bool IRAM_ATTR mdl_irq_esp_notify_gdma_done_isr(uint8_t gdma_ch, uint32_t bytes_done)
{
    if (!xPortInIsrContext()) {
        /* Hard runtime barrier: refuse task-context callers from entering *FromISR path! */
        return false;
    }
    if (gdma_ch >= 4u) return false;
    int route_id = s_gdma_route_map[gdma_ch];
    if (route_id < 0) return false;
    uint32_t ts_us = (uint32_t)esp_timer_get_time();
    bool hpw = false;
    (void)mdl_irq_router_top_half_isr(route_id, ts_us, bytes_done, &hpw);
    return hpw;
}

/* Explicit non-ISR task-context completion notification (NEVER labeled HW DMA IRQ!). */
bool mdl_irq_esp_notify_task_done(uint8_t dma_ch, uint32_t bytes_done)
{
    if (xPortInIsrContext() || dma_ch >= 4u) return false;
    int route_id = s_gdma_route_map[dma_ch];
    if (route_id < 0) return false;
    uint32_t ts_us = (uint32_t)esp_timer_get_time();
    return mdl_irq_router_notify_from_task(route_id, ts_us, bytes_done);
}

/* ---- Hardware arm / disarm callbacks ---- */

static int hw_arm_gpio(int route_id, int pin_idx, uint8_t edge, void *ctx)
{
    (void)ctx;
    if (pin_idx < 0 || pin_idx >= WL_GPIO_COUNT || s_wl_hard_owned[pin_idx]) return -1;
    if (!s_gpio_isr_service_installed) {
        esp_err_t err = gpio_install_isr_service(0);
        if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) return -1;
        s_gpio_isr_service_installed = true;
    }

    gpio_num_t g = (gpio_num_t)s_wl_gpio_num[pin_idx];
    gpio_int_type_t itype = GPIO_INTR_DISABLE;
    if (edge == MDL_EDGE_RISING)       itype = GPIO_INTR_POSEDGE;
    else if (edge == MDL_EDGE_FALLING) itype = GPIO_INTR_NEGEDGE;
    else if (edge == MDL_EDGE_BOTH)    itype = GPIO_INTR_ANYEDGE;
    else return -1;

    gpio_config_t cfg = {
        .pin_bit_mask = (1ULL << (unsigned)g),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = itype,
    };
    if (gpio_config(&cfg) != ESP_OK) return -1;
    s_route_gpio_num[route_id] = (int)g;
    s_gpio_ctxs[route_id].magic = MDL_IRQ_TIMER_CTX_MAGIC;
    s_gpio_ctxs[route_id].route_id = route_id;
    s_gpio_ctxs[route_id].generation++;
    s_gpio_ctxs[route_id].active = true;
    if (gpio_isr_handler_add(g, gpio_top_half_isr, &s_gpio_ctxs[route_id]) != ESP_OK) {
        s_gpio_ctxs[route_id].active = false;
        s_gpio_ctxs[route_id].generation++;
        (void)gpio_set_intr_type(g, GPIO_INTR_DISABLE);
        return -1;
    }
    return 0;
}

static void hw_disarm_gpio(int route_id, int pin_idx, void *ctx)
{
    (void)ctx;
    if (route_id >= 0 && route_id < MDL_IRQ_MAX_ROUTES) {
        s_gpio_ctxs[route_id].active = false;
        s_gpio_ctxs[route_id].generation++;
    }
    if (pin_idx < 0 || pin_idx >= WL_GPIO_COUNT || s_wl_hard_owned[pin_idx]) return;
    gpio_num_t g = (gpio_num_t)s_wl_gpio_num[pin_idx];
    gpio_set_intr_type(g, GPIO_INTR_DISABLE);
    gpio_isr_handler_remove(g);
}

/* ---- ESP-IDF GPTimer HAL adapters for mdl_irq_timer_mgr_t ---- */

static void *esp_gptimer_new(uint32_t resolution_hz, void *hal_ctx)
{
    (void)hal_ctx;
    gptimer_handle_t t = NULL;
    gptimer_config_t cfg = {
        .clk_src = GPTIMER_CLK_SRC_DEFAULT,
        .direction = GPTIMER_COUNT_UP,
        .resolution_hz = resolution_hz,
    };
    if (gptimer_new_timer(&cfg, &t) != ESP_OK) {
        return NULL;
    }
    return (void *)t;
}

static int esp_gptimer_register_cb(void *timer_handle, void *user_ctx, void *hal_ctx)
{
    (void)hal_ctx;
    gptimer_event_callbacks_t cbs = {.on_alarm = timer_top_half_isr};
    return (gptimer_register_event_callbacks((gptimer_handle_t)timer_handle, &cbs, user_ctx) == ESP_OK)
               ? 0
               : -1;
}

static int esp_gptimer_unregister_cb(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    gptimer_event_callbacks_t null_cbs = {.on_alarm = NULL};
    return (gptimer_register_event_callbacks((gptimer_handle_t)timer_handle, &null_cbs, NULL) == ESP_OK)
               ? 0
               : -1;
}

static int esp_gptimer_set_alarm(void *timer_handle, uint32_t period_us, void *hal_ctx)
{
    (void)hal_ctx;
    gptimer_alarm_config_t alarm = {
        .alarm_count = period_us,
        .reload_count = 0,
        .flags.auto_reload_on_alarm = true,
    };
    return (gptimer_set_alarm_action((gptimer_handle_t)timer_handle, &alarm) == ESP_OK) ? 0 : -1;
}

static int esp_gptimer_enable(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    return (gptimer_enable((gptimer_handle_t)timer_handle) == ESP_OK) ? 0 : -1;
}

static int esp_gptimer_start(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    return (gptimer_start((gptimer_handle_t)timer_handle) == ESP_OK) ? 0 : -1;
}

static int esp_gptimer_stop(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    return (gptimer_stop((gptimer_handle_t)timer_handle) == ESP_OK) ? 0 : -1;
}

static int esp_gptimer_disable(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    return (gptimer_disable((gptimer_handle_t)timer_handle) == ESP_OK) ? 0 : -1;
}

static int esp_gptimer_del(void *timer_handle, void *hal_ctx)
{
    (void)hal_ctx;
    return (gptimer_del_timer((gptimer_handle_t)timer_handle) == ESP_OK) ? 0 : -1;
}

static int hw_arm_timer(int route_id, uint32_t period_us, void *ctx)
{
    (void)ctx;
    return mdl_irq_timer_arm(&s_timer_mgr, route_id, period_us);
}

static void hw_disarm_timer(int route_id, void *ctx)
{
    (void)ctx;
    mdl_irq_timer_disarm(&s_timer_mgr, route_id);
}

static int hw_arm_dma(int route_id, uint8_t dma_ch, void *ctx)
{
    (void)ctx;
    if (dma_ch >= 4u) return -1;
    s_gdma_route_map[dma_ch] = route_id;
    return 0;
}

static void hw_disarm_dma(int route_id, uint8_t dma_ch, void *ctx)
{
    (void)route_id; (void)ctx;
    if (dma_ch >= 4u) return;
    s_gdma_route_map[dma_ch] = -1;
}

static int hw_arm_rmt_tx(int route_id, uint8_t rmt_ch, void *ctx)
{
    (void)ctx;
    if (rmt_ch >= 4u) return -1;
    s_rmt_tx_route_map[rmt_ch] = route_id;
    return 0;
}

static void hw_disarm_rmt_tx(int route_id, uint8_t rmt_ch, void *ctx)
{
    (void)route_id; (void)ctx;
    if (rmt_ch >= 4u) return;
    s_rmt_tx_route_map[rmt_ch] = -1;
}

/* ---- Bottom-Half dispatcher task (drains rings -> posts to module K1 worker task) ---- */

static void irq_bh_dispatcher_task(void *arg)
{
    (void)arg;
    for (;;) {
        uint32_t bits = 0;
        if (xTaskNotifyWait(0u, 0xFFFFFFFFu, &bits, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        for (int r = 0; r < MDL_IRQ_MAX_ROUTES; r++) {
            if ((bits & (1u << (unsigned)r)) == 0u) continue;
            mdl_inst_id_t owner_inst = MDL_INST_INVALID;
            mdl_event_t ev;
            while (mdl_irq_router_pop_event(r, &owner_inst, &ev)) {
                (void)mdl_kernel_post_event(owner_inst, &ev);
            }
        }
    }
}

/* ---- Module-facing K3 API bridge (enforces resource claims) ---- */

static mdl_irq_handle_t api_attach_gpio(int pin_idx, uint8_t edge,
                                        mdl_irq_backpressure_t policy, uint16_t queue_depth)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    if (!mdl_inst_is_valid(inst) || !mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_GPIO, (uint8_t)pin_idx)) {
        return MDL_IRQ_INVALID_HANDLE;
    }
    return mdl_irq_router_attach_gpio(inst, pin_idx, edge, policy, queue_depth);
}

static mdl_irq_handle_t api_attach_timer(uint32_t period_us,
                                         mdl_irq_backpressure_t policy, uint16_t queue_depth)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    if (!mdl_inst_is_valid(inst)) return MDL_IRQ_INVALID_HANDLE;
    return mdl_irq_router_attach_timer(inst, period_us, policy, queue_depth);
}

static mdl_irq_handle_t api_attach_dma(uint8_t dma_channel,
                                       mdl_irq_backpressure_t policy, uint16_t queue_depth)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    if (!mdl_inst_is_valid(inst)) return MDL_IRQ_INVALID_HANDLE;
    return mdl_irq_router_attach_dma(inst, dma_channel, policy, queue_depth);
}

static mdl_irq_handle_t api_attach_rmt_tx_done(uint8_t rmt_ch,
                                               mdl_irq_backpressure_t policy, uint16_t queue_depth)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    if (!mdl_inst_is_valid(inst)) return MDL_IRQ_INVALID_HANDLE;
    return mdl_irq_router_attach_rmt_tx(inst, rmt_ch, policy, queue_depth);
}

static int api_detach(mdl_irq_handle_t handle)
{
    return mdl_irq_router_detach(mdl_kernel_current_inst(), handle);
}

static int api_get_stats(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats)
{
    return mdl_irq_router_get_stats(handle, out_stats);
}

static const mdl_irq_api_t s_irq_api = {
    .attach_gpio        = api_attach_gpio,
    .attach_timer       = api_attach_timer,
    .attach_dma         = api_attach_dma,
    .detach             = api_detach,
    .get_stats          = api_get_stats,
    .attach_rmt_tx_done = api_attach_rmt_tx_done,
};

void mdl_irq_esp_init(void)
{
    for (int i = 0; i < MDL_IRQ_MAX_ROUTES; i++) {
        s_gpio_ctxs[i].magic = MDL_IRQ_TIMER_CTX_MAGIC;
        s_gpio_ctxs[i].route_id = i;
        s_gpio_ctxs[i].generation = 0u;
        s_gpio_ctxs[i].active = false;
    }
    mdl_irq_timer_hal_t timer_hal = {
        .new_timer     = esp_gptimer_new,
        .register_cb   = esp_gptimer_register_cb,
        .unregister_cb = esp_gptimer_unregister_cb,
        .set_alarm     = esp_gptimer_set_alarm,
        .enable        = esp_gptimer_enable,
        .start         = esp_gptimer_start,
        .stop          = esp_gptimer_stop,
        .disable       = esp_gptimer_disable,
        .del_timer     = esp_gptimer_del,
        .hal_ctx       = NULL,
    };
    mdl_irq_timer_mgr_init(&s_timer_mgr, s_timer_ctxs, &timer_hal);
    for (int i = 0; i < 4; i++) {
        s_gdma_route_map[i] = -1;
        s_rmt_tx_route_map[i] = -1;
    }

    mdl_irq_hw_ops_t ops = {
        .hw_arm_gpio           = hw_arm_gpio,
        .hw_disarm_gpio        = hw_disarm_gpio,
        .hw_arm_timer          = hw_arm_timer,
        .hw_disarm_timer       = hw_disarm_timer,
        .hw_arm_dma            = hw_arm_dma,
        .hw_disarm_dma         = hw_disarm_dma,
        .hw_arm_rmt_tx         = hw_arm_rmt_tx,
        .hw_disarm_rmt_tx      = hw_disarm_rmt_tx,
        .wake_bottom_half_isr  = wake_bh_from_isr,
        .wake_bottom_half_task = wake_bh_from_task,
        .ctx                   = NULL,
    };
    mdl_irq_router_init(&ops);
    mdl_kernel_register_reclaim_hook(mdl_irq_router_on_inst_reclaim);

    if (s_bh_task == NULL) {
        xTaskCreatePinnedToCore(irq_bh_dispatcher_task, "mdl_irq_bh", 3072, NULL,
                                5, &s_bh_task, 0);
    }
}

const mdl_irq_api_t *mdl_irq_esp_get_api(void)
{
    return &s_irq_api;
}

void mdl_irq_esp_print(void)
{
    mdl_irq_route_info_t list[MDL_IRQ_MAX_ROUTES];
    int n = mdl_irq_router_list(list, MDL_IRQ_MAX_ROUTES);
    char line[192];
    for (int i = 0; i < n; i++) {
        const char *sname = "UNKNOWN";
        if (list[i].source == MDL_IRQ_SRC_GPIO)             sname = "GPIO";
        else if (list[i].source == MDL_IRQ_SRC_TIMER)       sname = "TIMER";
        else if (list[i].source == MDL_IRQ_SRC_GDMA)        sname = "GDMA";
        else if (list[i].source == MDL_IRQ_SRC_RMT_TX_DONE) sname = "RMT_TX";
        snprintf(line, sizeof(line),
                 "irq[%d] %-6s param=%" PRIu32 " slot=%d gen=%" PRIu32
                 " fired=%" PRIu32 " (hw_isr=%" PRIu32 " task=%" PRIu32 " sim=%" PRIu32 ")"
                 " deliv=%" PRIu32 " merged=%" PRIu32 " drop=%" PRIu32 "\r\n",
                 list[i].route_id, sname, list[i].param, (int)list[i].owner_inst.slot_id,
                 list[i].owner_inst.generation, list[i].stats.fired,
                 list[i].stats.hw_isr_fired, list[i].stats.task_notify_fired,
                 list[i].stats.sim_fired, list[i].stats.delivered,
                 list[i].stats.merged, list[i].stats.dropped);
        mdl_kernel_puts(line);
    }
    snprintf(line, sizeof(line), "%d active IRQ routes\r\n", n);
    mdl_kernel_puts(line);
}
