#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_bus_api.h"
#include "mdl_irq_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"
#include "../main/mdl_instance.h"
#include "../main/mdl_irq_router.h"
#include "../main/mdl_service.h"

/*
 * K5.1 Real Transactional Hot-Swap Lifecycle Integration Test (MOCK_PASS).
 *
 * Models the EXACT 5-phase kernel loader state machine:
 *   PREPARE -> INITIALIZE (staging) -> COMMIT -> RETIRE_OLD / ROLLBACK
 * with global instance identity (slot_id + monotonic generation) across:
 *   - Active/staging slot table
 *   - Service broker (STAGING -> COMMIT -> RETIRE_OLD / ROLLBACK)
 *   - IRQ router + HW timer
 *   - Bus RMT channel ownership
 *   - Per-instance heap allocations
 *
 * Verifies the exact regression & full acceptance sequence:
 *   V1 install -> Consumer call V1 -> V2 install (check V1 live mid-init!)
 *   -> COMMIT + RETIRE_OLD(V1) -> query("led.rgb") MUST SUCCEED (no -2 NOT_FOUND!)
 *   -> Consumer stale handle -> re-acquire -> call V2 succeeds
 *   -> Deliberate failing V3 (registers staging v1.2 then returns -42) -> ROLLBACK
 *   -> V2 STILL active & callable WITHOUT consumer re-acquire
 *   -> Persist failure rollback -> V2 STILL active & callable
 *   -> Unload all instances -> ALL resource counters strictly return to 0 baseline!
 */

typedef int (*mod_init_fn_t)(const host_api_t *);
typedef int (*mod_cmd_fn_t)(const host_api_t *, int, const char *const *);
typedef int (*mod_evt_fn_t)(const host_api_t *, const mdl_event_t *);

typedef struct {
    bool          occupied;
    bool          is_staging;
    mdl_inst_id_t inst;
    const char   *name;
    mod_init_fn_t init_fn;
    mod_cmd_fn_t  cmd_fn;
    mod_evt_fn_t  evt_fn;
    int           alloc_count;
} sim_slot_t;

#define SIM_MAX_SLOTS 8
static sim_slot_t s_active[SIM_MAX_SLOTS];
static sim_slot_t s_staging[SIM_MAX_SLOTS];
static uint32_t   s_gen_seq = 0u;
static sim_slot_t *s_cur = NULL;

/* Simulated hardware resources with instance ownership tracking */
typedef struct {
    bool          in_use;
    mdl_inst_id_t owner_inst;
    int           pin_idx;
} sim_bus_chan_t;

static sim_bus_chan_t s_bus_chans[4];
static int s_hw_timers_active = 0;
static int s_total_allocs_live = 0;
static int s_bus_chans_live = 0;

static mdl_pulse_item_t s_last_pulses[32];
static uint16_t s_last_pulse_count = 0;
static uint32_t s_last_post_low_us = 0;
static uint8_t  s_gt_status = 0x81u;
static uint8_t  s_gt_xy[4] = {0x90u, 0x01u, 0xF0u, 0x00u}; /* x=400, y=240 */

static uint32_t next_gen(void) { return ++s_gen_seq; }

static void mock_log(const char *m) { (void)m; }
static int  mock_atoi(const char *s) { (void)s; return 0; }

static void *mock_alloc(size_t n)
{
    (void)n;
    if (s_cur == NULL) return NULL;
    s_cur->alloc_count++;
    s_total_allocs_live++;
    return (void *)(uintptr_t)(0x1000u + (uintptr_t)s_total_allocs_live);
}

static void mock_free(void *p)
{
    (void)p;
    if (s_cur != NULL && s_cur->alloc_count > 0) {
        s_cur->alloc_count--;
        s_total_allocs_live--;
    }
}

static int mock_i2c_write(int bus, int addr7, const void *data, uint32_t len)
{
    if (bus == 0 && addr7 == 0x14 && len == 3u) {
        const uint8_t *b = (const uint8_t *)data;
        if (b[0] == 0x81u && b[1] == 0x4Eu && b[2] == 0x00u) {
            s_gt_status = 0x00u;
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
        if (r == 0x8140u && rxlen == 4u) { memcpy(rx, "1151", 4); return 0; }
        if (r == 0x814Eu && rxlen == 1u) { *(uint8_t *)rx = s_gt_status; return 0; }
        if (r == 0x8150u && rxlen == 4u) { memcpy(rx, s_gt_xy, 4); return 0; }
    }
    return -1;
}

static void sim_bus_reclaim(mdl_inst_id_t inst)
{
    for (int i = 0; i < 4; i++) {
        if (s_bus_chans[i].in_use && mdl_inst_eq(s_bus_chans[i].owner_inst, inst)) {
            memset(&s_bus_chans[i], 0, sizeof(s_bus_chans[i]));
            s_bus_chans_live--;
        }
    }
}

static int mock_pulse_tx(int pin_idx, uint32_t res_hz, const mdl_pulse_item_t *items,
                         uint16_t count, uint32_t post_low_us, int8_t dma_ch)
{
    (void)dma_ch;
    if (s_cur == NULL || pin_idx != 0 || res_hz != 10000000u || count > 32u) return -1;
    int idx = -1;
    for (int i = 0; i < 4; i++) {
        if (s_bus_chans[i].in_use && s_bus_chans[i].pin_idx == pin_idx) {
            if (s_bus_chans[i].owner_inst.slot_id != s_cur->inst.slot_id) return -1;
            idx = i;
            break;
        }
    }
    if (idx < 0) {
        for (int i = 0; i < 4; i++) {
            if (!s_bus_chans[i].in_use) { idx = i; s_bus_chans_live++; break; }
        }
    }
    if (idx < 0) return -3;
    s_bus_chans[idx].in_use = true;
    s_bus_chans[idx].owner_inst = s_cur->inst;
    s_bus_chans[idx].pin_idx = pin_idx;
    memcpy(s_last_pulses, items, count * sizeof(mdl_pulse_item_t));
    s_last_pulse_count = count;
    s_last_post_low_us = post_low_us;
    return 0;
}

/* Broker & IRQ bridges reading exact s_cur->inst & s_cur->is_staging */
static int b_reg(const char *n, uint16_t ma, uint16_t mi, mdl_svc_handler_t h, void *c)
{ return mdl_svc_broker_register(s_cur->inst, s_cur->is_staging, n, ma, mi, h, c); }
static int b_unreg(const char *n) { return mdl_svc_broker_unregister(s_cur->inst, n); }
static int b_query(const char *n, mdl_svc_info_t *o) { return mdl_svc_broker_query(n, o); }
static int b_acq(const char *n, uint16_t ma, uint16_t mi, mdl_svc_handle_t *o)
{ return mdl_svc_broker_acquire(s_cur->inst, n, ma, mi, o); }
static int b_rel(mdl_svc_handle_t h) { return mdl_svc_broker_release(s_cur->inst, h); }
static int b_call(mdl_svc_handle_t h, uint32_t op, const void *rq, uint16_t rl,
                  void *rs, uint16_t rc, uint16_t *ol, uint32_t to)
{ return mdl_svc_broker_call(s_cur->inst, h, op, rq, rl, rs, rc, ol, to); }
static int b_dep(const char *n, uint16_t ma, uint16_t mi)
{ return mdl_svc_broker_declare_dep(s_cur->inst, n, ma, mi); }
static int b_sub(const char *t) { return mdl_svc_broker_subscribe(s_cur->inst, t); }
static int b_unsub(const char *t) { return mdl_svc_broker_unsubscribe(s_cur->inst, t); }
static int b_pub(const char *t, uint32_t c, const void *d, uint16_t l)
{ return mdl_svc_broker_publish(s_cur->inst, t, c, d, l); }
static int b_poll(mdl_svc_event_t *o) { return mdl_svc_broker_poll_event(s_cur->inst, o); }

static int  hw_arm_timer(int r, uint32_t p, void *ctx) { (void)r; (void)p; (void)ctx; s_hw_timers_active++; return 0; }
static void hw_disarm_timer(int r, void *ctx)          { (void)r; (void)ctx; s_hw_timers_active--; }

static mdl_irq_handle_t i_attach_timer(uint32_t p, mdl_irq_backpressure_t pol, uint16_t qd)
{ return mdl_irq_router_attach_timer(s_cur->inst, p, pol, qd); }
static int i_detach(mdl_irq_handle_t h) { return mdl_irq_router_detach(s_cur->inst, h); }
static int i_stats(mdl_irq_handle_t h, mdl_irq_stats_t *o) { return mdl_irq_router_get_stats(h, o); }

static int sim_dispatch(mdl_inst_id_t caller_inst, mdl_inst_id_t provider_inst,
                        mdl_svc_handler_t handler, void *handler_ctx,
                        uint32_t opcode, const uint8_t *req, uint16_t req_len,
                        uint8_t *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                        uint32_t timeout_ms, void *user_ctx)
{
    (void)caller_inst; (void)timeout_ms; (void)user_ctx;
    sim_slot_t *saved = s_cur;
    sim_slot_t *prov = &s_active[provider_inst.slot_id];
    if (!prov->occupied || !mdl_inst_eq(prov->inst, provider_inst)) {
        return MDL_SVC_ERR_PROVIDER_GONE;
    }
    s_cur = prov;
    int rc = handler(opcode, req, req_len, resp, resp_cap, out_resp_len, handler_ctx);
    s_cur = saved;
    return rc;
}

static const mdl_service_api_t s_svc_api = {
    b_reg, b_unreg, b_query, b_acq, b_rel, b_call, b_dep, b_sub, b_unsub, b_pub, b_poll
};
static const mdl_irq_api_t s_irq_api = { NULL, i_attach_timer, NULL, i_detach, i_stats, NULL };
static const mdl_bus_api_t s_bus_api = { mock_pulse_tx };

static mdl_host_kernel_ext_t s_ext = {
    .base = {
        .abi_ver        = HOST_API_ABI_VERSION,
        .log            = mock_log,
        .alloc          = mock_alloc,
        .free           = mock_free,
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

static uint8_t decode_byte(const mdl_pulse_item_t *p)
{
    uint8_t v = 0;
    for (int i = 0; i < 8; i++) v = (uint8_t)((v << 1) | ((p[i].dur0 >= 6u) ? 1u : 0u));
    return v;
}

/* Pull in REAL dynamic driver & consumer module source code! */
#define module_init  ws2812_v1_init
#define module_cmd   ws2812_v1_cmd
#define __mdl_abi_ver __abi_v1
#define __mdl_name    __name_v1
#define __mdl_command __cmd_v1
#define __mdl_resources __res_v1
#define s_host s_host_v1
#define s_bus  s_bus_v1
#define s_cur_rgb s_rgb_v1
#define led_svc_handler led_svc_v1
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

#define module_init  ws2812_v2_init
#define module_cmd   ws2812_v2_cmd
#define __mdl_abi_ver __abi_v2
#define __mdl_name    __name_v2
#define __mdl_command __cmd_v2
#define __mdl_resources __res_v2
#define s_bus  s_bus_v2
#define s_cur_rgb s_rgb_v2
#define led_svc_handler led_svc_v2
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

#define module_init  ws2812_v3_fail_init
#define module_cmd   ws2812_v3_fail_cmd
#define __mdl_abi_ver __abi_v3
#define __mdl_name    __name_v3
#define __mdl_command __cmd_v3
#define __mdl_resources __res_v3
#define fail_v3_handler led_svc_v3
#include "../../../modules/ws2812_fail_v3/module.c"
#undef module_init
#undef module_cmd
#undef __mdl_abi_ver
#undef __mdl_name
#undef __mdl_command
#undef __mdl_resources
#undef fail_v3_handler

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

/* Full 5-phase transactional loader matching mdl_kernel_rt.c exactly! */
static void sim_reclaim_instance(sim_slot_t *s)
{
    mdl_irq_router_on_inst_reclaim(s->inst);
    sim_bus_reclaim(s->inst);
    if (s->is_staging) {
        mdl_svc_broker_rollback_instance(s->inst);
    } else {
        mdl_svc_broker_on_inst_unload(s->inst);
    }
    s_total_allocs_live -= s->alloc_count;
    s->alloc_count = 0;
    memset(s, 0, sizeof(*s));
}

typedef void (*mid_init_hook_t)(void);

static bool sim_tx_load(int slot_id, const char *name,
                        mod_init_fn_t init_fn, mod_cmd_fn_t cmd_fn, mod_evt_fn_t evt_fn,
                        bool fail_persist, mid_init_hook_t mid_hook)
{
    /* Phase 1: PREPARE */
    bool replacing = s_active[slot_id].occupied;
    sim_slot_t old_copy = s_active[slot_id];
    mdl_inst_id_t old_inst = replacing ? old_copy.inst : MDL_INST_INVALID;

    sim_slot_t *stg = &s_staging[slot_id];
    memset(stg, 0, sizeof(*stg));
    stg->occupied        = true;
    stg->is_staging      = true;
    stg->inst.slot_id    = (int16_t)slot_id;
    stg->inst.generation = next_gen();
    stg->name            = name;
    stg->init_fn         = init_fn;
    stg->cmd_fn          = cmd_fn;
    stg->evt_fn          = evt_fn;

    /* Phase 2: INITIALIZE (old instance remains 100% live in s_active[slot_id]!) */
    sim_slot_t *prev_cur = s_cur;
    s_cur = stg;
    int rc = init_fn(&s_ext.base);
    s_cur = prev_cur;

    if (mid_hook != NULL) {
        mid_hook();
    }

    if (rc < 0 || fail_persist) {
        /* TX ROLLBACK: reclaim ONLY staging new_inst; old_inst untouched! */
        sim_reclaim_instance(stg);
        return false;
    }

    /* Phase 3: COMMIT */
    stg->is_staging = false;
    s_active[slot_id] = *stg;
    memset(stg, 0, sizeof(*stg));
    mdl_svc_broker_commit_instance(old_inst, s_active[slot_id].inst);

    /* Phase 4: RETIRE_OLD (real old-instance cleanup, exact reproduction of K4 bug!) */
    if (replacing) {
        sim_reclaim_instance(&old_copy);
    }
    return true;
}

static void sim_unload_slot(int slot_id)
{
    if (!s_active[slot_id].occupied) return;
    sim_slot_t copy = s_active[slot_id];
    memset(&s_active[slot_id], 0, sizeof(s_active[slot_id]));
    sim_reclaim_instance(&copy);
}

static void verify_v1_still_callable_during_v2_init(void)
{
    /* While V2 is in STAGING (before COMMIT), V1 MUST still be ACTIVE and callable! */
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK);
    assert(info.ver_major == 1u && info.ver_minor == 0u); /* Still V1! */

    sim_slot_t *saved = s_cur;
    s_cur = &s_active[2]; /* consumer */
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    /* Still GRB order from V1! */
    assert(decode_byte(&s_last_pulses[0]) == 127u);
    assert(decode_byte(&s_last_pulses[8]) == 127u);
    assert(decode_byte(&s_last_pulses[16]) == 180u);
    s_cur = saved;
}

int main(void)
{
    memset(s_active, 0, sizeof(s_active));
    memset(s_staging, 0, sizeof(s_staging));
    memset(s_bus_chans, 0, sizeof(s_bus_chans));

    mdl_svc_broker_ops_t sops = {.dispatch_fn = sim_dispatch};
    mdl_svc_broker_init(&sops);
    mdl_irq_hw_ops_t iops = {.hw_arm_timer = hw_arm_timer, .hw_disarm_timer = hw_disarm_timer};
    mdl_irq_router_init(&iops);

    /* 1. Install V1 (slot 0), GT1151 (slot 1), Consumer App (slot 2) */
    assert(sim_tx_load(0, "ws2812_drv", ws2812_v1_init, ws2812_v1_cmd, NULL, false, NULL));
    assert(sim_tx_load(1, "gt1151_touch", gt1151_init, gt1151_cmd, gt1151_event, false, NULL));
    assert(sim_tx_load(2, "app_touch_led", app_init, app_cmd, NULL, false, NULL));

    /* Deliver one GT1151 timer event so touch sample is (400, 240, pressed=1) */
    assert(mdl_irq_router_inject_simulated(s_timer_irq, 20000u, 1u));
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(s_timer_irq, &owner, &ev));
    assert(mdl_inst_eq(owner, s_active[1].inst));
    s_cur = &s_active[1];
    assert(gt1151_event(&s_ext.base, &ev) == 0);

    /* 2. Consumer calls V1 -> succeeds with GRB order (G=127, R=127, B=180) */
    s_cur = &s_active[2];
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    assert(decode_byte(&s_last_pulses[0]) == 127u && s_last_post_low_us == 320u);

    /* 3. Install V2 (slot 0) with FULL PREPARE->INIT->COMMIT->RETIRE_OLD(V1)!
     *    Mid-init hook proves V1 stays live until COMMIT! */
    assert(sim_tx_load(0, "ws2812_drv", ws2812_v2_init, ws2812_v2_cmd, NULL, false,
                       verify_v1_still_callable_during_v2_init));

    /* 4. CRITICAL REGRESSION CHECK: after RETIRE_OLD(V1) ran mdl_svc_broker_on_inst_unload(V1),
     *    query("led.rgb") MUST return OK with V2 (v1.1), NEVER -2 NOT_FOUND! */
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK);
    assert(info.ver_major == 1u && info.ver_minor == 1u && info.provider_slot == 0);
    assert(mdl_svc_broker_query(MDL_SVC_INPUT_TOUCH, &info) == MDL_SVC_OK);

    /* 5. Update touch to (80, 400) -> consumer old handle gets STALE_HANDLE, re-acquires V2, succeeds! */
    s_gt_status = 0x81u;
    s_gt_xy[0] = 80; s_gt_xy[1] = 0; s_gt_xy[2] = 0x90u; s_gt_xy[3] = 0x01u;
    assert(mdl_irq_router_inject_simulated(s_timer_irq, 40000u, 1u));
    assert(mdl_irq_router_pop_event(s_timer_irq, &owner, &ev));
    s_cur = &s_active[1];
    assert(gt1151_event(&s_ext.base, &ev) == 0);

    s_cur = &s_active[2];
    mdl_svc_handle_t saved_v2_handle_before = s_led_h; /* Still V1 handle -> will refresh inside app_cmd */
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    assert(s_led_h != saved_v2_handle_before);
    mdl_svc_handle_t v2_handle = s_led_h;
    /* V2 sends RGB order: R=25, G=212, B=180, post_low=300us */
    assert(decode_byte(&s_last_pulses[0]) == 25u);
    assert(decode_byte(&s_last_pulses[8]) == 212u);
    assert(decode_byte(&s_last_pulses[16]) == 180u);
    assert(s_last_post_low_us == 300u);

    /* 6. Deliberately install failing V3 (registers STAGING v1.2 then returns -42) -> ROLLBACK! */
    assert(!sim_tx_load(0, "ws2812_drv", ws2812_v3_fail_init, ws2812_v3_fail_cmd, NULL, false, NULL));

    /* V2 MUST still be ACTIVE (v1.1), zero STAGING leftovers, and consumer's existing v2_handle works! */
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK);
    assert(info.ver_major == 1u && info.ver_minor == 1u);
    mdl_svc_resource_counts_t cnts;
    mdl_svc_broker_get_counts(&cnts);
    assert(cnts.staging_services == 0);

    s_cur = &s_active[2];
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    assert(s_led_h == v2_handle); /* Did NOT even get invalidated by failed V3! */

    /* 7. Deliberately fail persist phase during V1 reload -> ROLLBACK leaves V2 intact! */
    assert(!sim_tx_load(0, "ws2812_drv", ws2812_v1_init, ws2812_v1_cmd, NULL, true, NULL));
    assert(mdl_svc_broker_query(MDL_SVC_LED_RGB, &info) == MDL_SVC_OK);
    assert(info.ver_major == 1u && info.ver_minor == 1u);
    s_cur = &s_active[2];
    assert(app_cmd(&s_ext.base, 1, NULL) == 0);
    assert(s_led_h == v2_handle);

    /* 8. Unload all test instances -> ALL resources MUST return strictly to 0 baseline! */
    sim_unload_slot(2);
    sim_unload_slot(1);
    sim_unload_slot(0);

    mdl_svc_broker_get_counts(&cnts);
    assert(cnts.active_services == 0 && cnts.staging_services == 0);
    assert(cnts.active_handles == 0 && cnts.active_deps == 0 && cnts.active_subs == 0);
    mdl_irq_route_info_t irqs[8];
    assert(mdl_irq_router_list(irqs, 8) == 0);
    assert(s_hw_timers_active == 0);
    assert(s_bus_chans_live == 0);
    assert(s_total_allocs_live == 0);

    printf("K5.1 transactional hot-swap lifecycle integration test (V1->V2+retire->V3_fail->persist_fail->baseline): ALL PASS\n");
    return 0;
}
