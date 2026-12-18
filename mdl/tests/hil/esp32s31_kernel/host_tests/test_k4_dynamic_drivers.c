#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_bus_api.h"
#include "mdl_irq_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"
#include "../main/mdl_irq_router.h"
#include "../main/mdl_service.h"

/*
 * K4 End-to-End Dynamic Driver Verification Suite (MOCK_PASS).
 *
 * Exercises the ACTUAL K2 service broker + K3 two-stage IRQ router + mock
 * device-agnostic bus primitives with:
 *   - Slot 0: ws2812_drv (GRB protocol, v1.0) -> hot-swapped to RGB protocol (v1.1)
 *   - Slot 1: gt1151_touch (I2C 0x14, 0x814E/0x8150, K3 50Hz timer IRQ)
 *   - Slot 2: app_touch_led (hardware-blind consumer using ONLY K2 services)
 */

static mdl_inst_id_t s_cur_inst = MDL_INST_INVALID;
static bool s_cur_staging = false;
static int s_rmt_tx_count = 0;
static mdl_pulse_item_t s_last_pulses[32];
static uint16_t s_last_pulse_count = 0;
static uint32_t s_last_post_low_us = 0;

static uint8_t s_gt1151_status = 0x81u; /* bit7=ready, 1 point */
static uint8_t s_gt1151_xy[4] = {0x90u, 0x01u, 0xF0u, 0x00u}; /* x=400 (0x0190), y=240 (0x00F0) */
static int s_gt1151_clears = 0;
static int s_hw_timers_active = 0;

/* ---- Mock device-agnostic bus primitives (ZERO WS2812/GT1151 knowledge) ---- */

static void mock_log(const char *m) { (void)m; }
static int  mock_atoi(const char *s) { (void)s; return 0; }

static int mock_i2c_write(int bus, int addr7, const void *data, uint32_t len)
{
    if (bus == 0 && addr7 == 0x14 && len == 3u) {
        const uint8_t *b = (const uint8_t *)data;
        if (b[0] == 0x81u && b[1] == 0x4Eu && b[2] == 0x00u) {
            s_gt1151_status = 0x00u;
            s_gt1151_clears++;
            return 0;
        }
    }
    return -1;
}

static int mock_i2c_write_read(int bus, int addr7, const void *tx, uint32_t txlen, void *rx, uint32_t rxlen)
{
    if (bus == 0 && addr7 == 0x14 && txlen == 2u) {
        const uint8_t *reg = (const uint8_t *)tx;
        uint16_t r = (uint16_t)(((uint16_t)reg[0] << 8) | reg[1]);
        if (r == 0x8140u && rxlen == 4u) {
            memcpy(rx, "1151", 4);
            return 0;
        }
        if (r == 0x814Eu && rxlen == 1u) {
            *(uint8_t *)rx = s_gt1151_status;
            return 0;
        }
        if (r == 0x8150u && rxlen == 4u) {
            memcpy(rx, s_gt1151_xy, 4);
            return 0;
        }
    }
    return -1;
}

static int mock_pulse_tx(int pin_idx, uint32_t res_hz, const mdl_pulse_item_t *items,
                         uint16_t count, uint32_t post_low_us, int8_t dma_ch)
{
    (void)dma_ch;
    if (pin_idx != 0 || res_hz != 10000000u || count > 32u) return -1;
    memcpy(s_last_pulses, items, count * sizeof(mdl_pulse_item_t));
    s_last_pulse_count = count;
    s_last_post_low_us = post_low_us;
    s_rmt_tx_count++;
    return 0;
}

/* ---- Bridge K2/K3 APIs ---- */

static int b_reg(const char *n, uint16_t ma, uint16_t mi, mdl_svc_handler_t h, void *c)
{ return mdl_svc_broker_register(s_cur_inst, s_cur_staging, n, ma, mi, h, c); }
static int b_unreg(const char *n) { return mdl_svc_broker_unregister(s_cur_inst, n); }
static int b_query(const char *n, mdl_svc_info_t *o) { return mdl_svc_broker_query(n, o); }
static int b_acq(const char *n, uint16_t ma, uint16_t mi, mdl_svc_handle_t *o)
{ return mdl_svc_broker_acquire(s_cur_inst, n, ma, mi, o); }
static int b_rel(mdl_svc_handle_t h) { return mdl_svc_broker_release(s_cur_inst, h); }
static int b_call(mdl_svc_handle_t h, uint32_t op, const void *rq, uint16_t rl, void *rs, uint16_t rc, uint16_t *ol, uint32_t to)
{ return mdl_svc_broker_call(s_cur_inst, h, op, rq, rl, rs, rc, ol, to); }
static int b_dep(const char *n, uint16_t ma, uint16_t mi) { return mdl_svc_broker_declare_dep(s_cur_inst, n, ma, mi); }
static int b_sub(const char *t) { return mdl_svc_broker_subscribe(s_cur_inst, t); }
static int b_unsub(const char *t) { return mdl_svc_broker_unsubscribe(s_cur_inst, t); }
static int b_pub(const char *t, uint32_t c, const void *d, uint16_t l) { return mdl_svc_broker_publish(s_cur_inst, t, c, d, l); }
static int b_poll(mdl_svc_event_t *o) { return mdl_svc_broker_poll_event(s_cur_inst, o); }

static int  hw_arm_timer(int r, uint32_t p, void *ctx) { (void)r; (void)p; (void)ctx; s_hw_timers_active++; return 0; }
static void hw_disarm_timer(int r, void *ctx)          { (void)r; (void)ctx; s_hw_timers_active--; }

static mdl_irq_handle_t i_attach_timer(uint32_t p, mdl_irq_backpressure_t pol, uint16_t qd)
{ return mdl_irq_router_attach_timer(s_cur_inst, p, pol, qd); }
static int i_detach(mdl_irq_handle_t h) { return mdl_irq_router_detach(s_cur_inst, h); }
static int i_stats(mdl_irq_handle_t h, mdl_irq_stats_t *o) { return mdl_irq_router_get_stats(h, o); }

static const mdl_service_api_t s_svc_api = {
    b_reg, b_unreg, b_query, b_acq, b_rel, b_call, b_dep, b_sub, b_unsub, b_pub, b_poll
};
static const mdl_irq_api_t s_irq_api = {
    NULL, i_attach_timer, NULL, i_detach, i_stats, NULL
};
static const mdl_bus_api_t s_bus_api = { mock_pulse_tx };

static mdl_host_kernel_ext_t s_ext = {
    .base = {
        .abi_ver        = HOST_API_ABI_VERSION,
        .log            = mock_log,
        .atoi           = mock_atoi,
        .i2c_write      = mock_i2c_write,
        .i2c_write_read = mock_i2c_write_read,
    },
    .ext_magic   = MDL_KERNEL_EXT_MAGIC,
    .ext_version = MDL_KERNEL_EXT_VERSION,
    .svc         = &s_svc_api,
    .irq         = &s_irq_api,
    .bus         = &s_bus_api,
};

/* Helper: decode 8 pulse symbols back to a byte using dur0 threshold (>= 6 ticks -> bit 1). */
static uint8_t decode_byte(const mdl_pulse_item_t *p)
{
    uint8_t v = 0;
    for (int i = 0; i < 8; i++) {
        v = (uint8_t)((v << 1) | ((p[i].dur0 >= 6u) ? 1u : 0u));
    }
    return v;
}

/* Include the actual dynamic driver implementations with renamed entry points! */
#define module_init  ws2812_grb_init
#define module_cmd   ws2812_grb_cmd
#define __mdl_abi_ver __abi_ws_grb
#define __mdl_name    __name_ws_grb
#define __mdl_command __cmd_ws_grb
#define __mdl_resources __res_ws_grb
#define s_host s_host_ws_grb
#define s_bus  s_bus_ws_grb
#define s_cur_rgb s_rgb_ws_grb
#define led_svc_handler led_svc_grb
#include "../../../modules/ws2812_drv/module.c"
#undef module_init
#undef module_cmd
#undef __mdl_abi_ver
#undef __mdl_name
#undef __mdl_command
#undef __mdl_resources
#undef s_host
#undef s_bus
#undef s_cur_rgb
#undef led_svc_handler

#define module_init  ws2812_rgb_init
#define module_cmd   ws2812_rgb_cmd
#define __mdl_abi_ver __abi_ws_rgb
#define __mdl_name    __name_ws_rgb
#define __mdl_command __cmd_ws_rgb
#define __mdl_resources __res_ws_rgb
#define s_bus  s_bus_ws_rgb
#define s_cur_rgb s_rgb_ws_rgb
#define led_svc_handler led_svc_rgb
#include "../../../modules/ws2812_rgb_order_drv/module.c"
#undef module_init
#undef module_cmd
#undef __mdl_abi_ver
#undef __mdl_name
#undef __mdl_command
#undef __mdl_resources
#undef s_bus
#undef s_cur_rgb
#undef led_svc_handler

#define module_init  gt1151_init
#define module_event gt1151_event
#define module_cmd   gt1151_cmd
#define __mdl_abi_ver __abi_gt
#define __mdl_name    __name_gt
#define __mdl_command __cmd_gt
#define __mdl_resources __res_gt
#define __mdl_events  __evt_gt
#define s_host s_host_gt
#define s_svc  s_svc_gt
#include "../../../modules/gt1151_touch/module.c"
#undef module_init
#undef module_event
#undef module_cmd
#undef __mdl_abi_ver
#undef __mdl_name
#undef __mdl_command
#undef __mdl_resources
#undef __mdl_events
#undef s_host
#undef s_svc

#define module_init app_init
#define module_cmd  app_cmd
#define __mdl_abi_ver __abi_app
#define __mdl_name    __name_app
#define __mdl_command __cmd_app
#define s_svc s_svc_app
#include "../../../modules/app_touch_led_demo/module.c"
#undef module_init
#undef module_cmd
#undef __mdl_abi_ver
#undef __mdl_name
#undef __mdl_command
#undef s_svc

int main(void)
{
    mdl_svc_broker_init(NULL);
    mdl_irq_hw_ops_t hw = {.hw_arm_timer = hw_arm_timer, .hw_disarm_timer = hw_disarm_timer};
    mdl_irq_router_init(&hw);

    mdl_inst_id_t ws_v1 = {0, 1}, ws_v2 = {0, 2}, gt_inst = {1, 3}, app_inst = {2, 4};

    /* 1. Install ws2812_drv (slot 0, gen 1) -> service "led.rgb" v1.0 appears automatically. */
    s_cur_inst = ws_v1; s_cur_staging = true;
    assert(ws2812_grb_init(&s_ext.base) == 0);
    mdl_svc_broker_commit_instance(MDL_INST_INVALID, ws_v1);
    s_cur_staging = false;
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK);
    assert(info.ver_major == 1u && info.ver_minor == 0u && info.provider_slot == 0);
    assert(s_last_pulse_count == 24u && s_last_post_low_us == 320u);

    /* 2. Install gt1151_touch (slot 1, gen 3) -> service "input.touch" v1.0 & K3 HW timer appear. */
    s_cur_inst = gt_inst; s_cur_staging = true;
    assert(gt1151_init(&s_ext.base) == 0);
    mdl_svc_broker_commit_instance(MDL_INST_INVALID, gt_inst);
    s_cur_staging = false;
    assert(mdl_svc_broker_query(MDL_SVC_INPUT_TOUCH, &info) == MDL_SVC_OK);
    assert(s_hw_timers_active == 1);

    /* 3. Install hardware-blind consumer app (slot 2, gen 4). */
    s_cur_inst = app_inst;
    assert(app_init(&s_ext.base) == 0);

    /* 4. Fire K3 hardware timer Top Half -> Bottom Half runs gt1151_event() -> reads x=400,y=240! */
    assert(mdl_irq_router_inject_simulated(s_timer_irq, 20000u, 1u));
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(s_timer_irq, &owner, &ev) && mdl_inst_eq(owner, gt_inst));
    s_cur_inst = gt_inst;
    assert(gt1151_event(&s_ext.base, &ev) == 0);
    assert(s_gt1151_clears == 1 && s_gt1151_status == 0x00u);

    /* Consumer app also receives published touch event! */
    mdl_svc_event_t sev;
    assert(mdl_svc_broker_poll_event(app_inst, &sev) == MDL_SVC_OK);
    assert(sev.data_len == sizeof(mdl_touch_sample_t));
    mdl_touch_sample_t *ts = (mdl_touch_sample_t *)sev.data;
    assert(ts->x == 400 && ts->y == 240 && ts->pressed == 1u);

    /* 5. Run consumer app -> drives GRB pulses for RGB=(127, 127, 180) -> wire order G, R, B! */
    s_cur_inst = app_inst;
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    assert(decode_byte(&s_last_pulses[0]) == 127u);  /* G */
    assert(decode_byte(&s_last_pulses[8]) == 127u);  /* R */
    assert(decode_byte(&s_last_pulses[16]) == 180u); /* B */
    assert(s_last_pulses[0].dur0 == 3u && s_last_pulses[1].dur0 == 9u); /* WS2812B 300/900ns */

    /* 6. Transactional hot-swap to RGB/SK6812 (v1.1, gen 2) + REAL old-instance reclaim! */
    s_cur_inst = ws_v2; s_cur_staging = true;
    assert(ws2812_rgb_init(&s_ext.base) == 0);
    mdl_svc_broker_commit_instance(ws_v1, ws_v2);
    s_cur_staging = false;
    mdl_svc_broker_on_inst_unload(ws_v1); /* Real old-instance retirement MUST keep V2 alive! */
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK && info.ver_minor == 1u);
    /* gt1151_touch (slot 1) is completely unaffected! */
    assert(mdl_svc_broker_query(MDL_SVC_INPUT_TOUCH, &info) == MDL_SVC_OK && s_hw_timers_active == 1);

    /* Update touch to x=80, y=400 -> R=25, G=212, B=180; app transparently re-acquires & sends RGB order! */
    s_gt1151_status = 0x81u;
    s_gt1151_xy[0] = 80; s_gt1151_xy[1] = 0; s_gt1151_xy[2] = 0x90u; s_gt1151_xy[3] = 0x01u;
    assert(mdl_irq_router_inject_simulated(s_timer_irq, 40000u, 1u));
    assert(mdl_irq_router_pop_event(s_timer_irq, &owner, &ev));
    s_cur_inst = gt_inst;
    assert(gt1151_event(&s_ext.base, &ev) == 0);

    s_cur_inst = app_inst;
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    /* Swapped wire order: R first (25), G second (212), B third (180), SK6812 600ns T1H! */
    assert(decode_byte(&s_last_pulses[0]) == 25u);   /* R */
    assert(decode_byte(&s_last_pulses[8]) == 212u);  /* G */
    assert(decode_byte(&s_last_pulses[16]) == 180u); /* B */
    assert(s_last_post_low_us == 300u);

    /* 7. Unload all instances -> services disappear & K3 hardware timer reclaimed to 0! */
    mdl_svc_broker_on_inst_unload(app_inst);
    mdl_svc_broker_on_inst_unload(ws_v2);
    mdl_svc_broker_on_inst_unload(gt_inst);
    mdl_irq_router_on_inst_reclaim(gt_inst);
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_ERR_NOT_FOUND);
    assert(mdl_svc_broker_query(MDL_SVC_INPUT_TOUCH, &info) == MDL_SVC_ERR_NOT_FOUND);
    assert(s_hw_timers_active == 0);

    printf("K4 dynamic drivers end-to-end host tests (WS2812 GRB->RGB hot-swap + GT1151 + App): ALL PASS\n");
    return 0;
}
