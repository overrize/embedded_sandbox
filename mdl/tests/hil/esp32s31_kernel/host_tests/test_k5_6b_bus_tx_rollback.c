#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_bus_tx.h"
#include "mdl_service.h"

/*
 * K5.6-B Host Test Suite: Transactional Hardware Bus Resource Rollback & Handoff.
 *
 * Uses a realistic stateful mock HAL (tracking open handles, active pin_idx,
 * resolution_hz, and transmitted pulse frames) integrated with mdl_service.c to prove:
 *   1. V1 outputs normally at 10 MHz -> V2 (staging) claims same pin at 20 MHz ->
 *      V2 init FAILS -> ROLLBACK restores 10 MHz HW config -> V1 service & HW output
 *      continue working seamlessly!
 *   2. V2 succeeds & COMMITs -> real RETIRE_OLD(V1) reclaim does NOT close V2's HW channel
 *      -> consumer re-acquires V2 handle & outputs successfully!
 *   3. Cross-slot hijack rejected; fresh-slot failed init releases HW cleanly; final
 *      unload returns all open HW handles to 0 (hw_opens == hw_closes).
 */

typedef struct {
    bool     open;
    int      pin_idx;
    uint32_t resolution_hz;
    uint32_t tx_count;
    uint16_t last_pulse_count;
} mock_hw_chan_t;

typedef struct {
    mock_hw_chan_t hw[MDL_BUS_MAX_CHANS];
    uint32_t       total_opens;
    uint32_t       total_closes;
    uint32_t       total_txs;
    uint32_t       last_tx_res_hz;
} mock_hal_t;

static mock_hal_t       s_hal;
static mdl_bus_tx_mgr_t s_mgr;

static void *mock_hw_open(int idx, int pin_idx, uint32_t res_hz, void *ctx)
{
    mock_hal_t *h = (mock_hal_t *)ctx;
    assert(idx >= 0 && idx < MDL_BUS_MAX_CHANS);
    assert(!h->hw[idx].open); /* Must close before reopening */
    h->hw[idx].open = true;
    h->hw[idx].pin_idx = pin_idx;
    h->hw[idx].resolution_hz = res_hz;
    h->hw[idx].tx_count = 0u;
    h->total_opens++;
    return &h->hw[idx];
}

static void mock_hw_close(int idx, void *handle, void *ctx)
{
    mock_hal_t *h = (mock_hal_t *)ctx;
    assert(idx >= 0 && idx < MDL_BUS_MAX_CHANS);
    assert(handle == &h->hw[idx] && h->hw[idx].open);
    h->hw[idx].open = false;
    h->hw[idx].resolution_hz = 0u;
    h->total_closes++;
}

static int mock_hw_transmit(int idx, void *handle,
                            const mdl_pulse_item_t *items, uint16_t count,
                            uint32_t post_low_us, int8_t irq_ch, void *ctx)
{
    (void)items; (void)post_low_us; (void)irq_ch;
    mock_hal_t *h = (mock_hal_t *)ctx;
    assert(idx >= 0 && idx < MDL_BUS_MAX_CHANS);
    assert(handle == &h->hw[idx] && h->hw[idx].open);
    h->hw[idx].tx_count++;
    h->hw[idx].last_pulse_count = count;
    h->total_txs++;
    h->last_tx_res_hz = h->hw[idx].resolution_hz;
    return 0;
}

typedef struct {
    mdl_inst_id_t inst;
    uint32_t      res_hz;
    uint8_t       tag;
} drv_ctx_t;

static int drv_led_handler(uint32_t op, const uint8_t *req, uint16_t rlen,
                           uint8_t *resp, uint16_t rcap, uint16_t *olen, void *ctx)
{
    (void)op; (void)req; (void)rlen;
    drv_ctx_t *d = (drv_ctx_t *)ctx;
    mdl_pulse_item_t pulse[2] = {
        {.dur0 = 3, .lvl0 = 1, .dur1 = 9, .lvl1 = 0},
        {.dur0 = 9, .lvl0 = 1, .dur1 = 3, .lvl1 = 0},
    };
    int rc = mdl_bus_tx_pulse(&s_mgr, d->inst, false, 0, d->res_hz, pulse, 2u, 320u, -1);
    if (rc != 0) return MDL_SVC_ERR_BUSY;
    if (resp && rcap >= 1u) {
        resp[0] = d->tag;
        if (olen) *olen = 1u;
    }
    return MDL_SVC_OK;
}

static int direct_dispatch(mdl_inst_id_t caller, mdl_inst_id_t prov,
                           mdl_svc_handler_t h, void *hctx,
                           uint32_t op, const uint8_t *req, uint16_t rlen,
                           uint8_t *resp, uint16_t rcap, uint16_t *olen,
                           uint32_t timeout_ms, void *uctx)
{
    (void)caller; (void)prov; (void)timeout_ms; (void)uctx;
    return h(op, req, rlen, resp, rcap, olen, hctx);
}

int main(void)
{
    memset(&s_hal, 0, sizeof(s_hal));
    mdl_bus_hal_ops_t hal_ops = {
        .hw_open     = mock_hw_open,
        .hw_close    = mock_hw_close,
        .hw_transmit = mock_hw_transmit,
        .ctx         = &s_hal,
    };
    mdl_bus_tx_init(&s_mgr, &hal_ops);

    mdl_svc_broker_ops_t bops = {.dispatch_fn = direct_dispatch};
    mdl_svc_broker_init(&bops);

    mdl_inst_id_t v1       = {0, 1};
    mdl_inst_id_t v2_fail  = {0, 2};
    mdl_inst_id_t v2_ok    = {0, 3};
    mdl_inst_id_t consumer = {1, 10};
    mdl_inst_id_t rogue    = {2, 20};
    mdl_inst_id_t fresh_ng = {3, 30};

    drv_ctx_t ctx_v1 = {.inst = v1, .res_hz = 10000000u, .tag = 0x11u};
    drv_ctx_t ctx_v2 = {.inst = v2_ok, .res_hz = 10000000u, .tag = 0x22u};
    mdl_pulse_item_t init_pulse[1] = {{.dur0 = 4, .lvl0 = 1, .dur1 = 8, .lvl1 = 0}};

    /* ---- Phase 1: Install V1 & verify normal output at 10 MHz ---- */
    assert(mdl_bus_tx_pulse(&s_mgr, v1, true, 0, 10000000u, init_pulse, 1u, 320u, -1) == 0);
    assert(mdl_svc_broker_register(v1, true, "led.rgb", 1, 0, drv_led_handler, &ctx_v1) == MDL_SVC_OK);
    mdl_bus_tx_commit(&s_mgr, MDL_INST_INVALID, v1);
    mdl_svc_broker_commit_instance(MDL_INST_INVALID, v1);

    mdl_svc_handle_t h_led = MDL_SVC_INVALID_HANDLE;
    assert(mdl_svc_broker_acquire(consumer, "led.rgb", 1, 0, &h_led) == MDL_SVC_OK);
    uint8_t out = 0;
    uint16_t olen = 0;
    assert(mdl_svc_broker_call(consumer, h_led, 1u, NULL, 0u, &out, 1u, &olen, 100u) == MDL_SVC_OK);
    assert(out == 0x11u && s_hal.last_tx_res_hz == 10000000u && mdl_bus_tx_active_count(&s_mgr) == 1u);

    /* ---- Phase 2: V2_fail (staging, same slot) claims pin 0 with DIFFERENT 20 MHz & FAILS ---- */
    assert(mdl_bus_tx_pulse(&s_mgr, v2_fail, true, 0, 20000000u, init_pulse, 1u, 320u, -1) == 0);
    assert(s_hal.last_tx_res_hz == 20000000u);
    assert(mdl_svc_broker_register(v2_fail, true, "led.rgb", 1, 1, drv_led_handler, &ctx_v2) == MDL_SVC_OK);

    /* V2_fail returns error from module_init() -> full TX ROLLBACK! */
    mdl_bus_tx_rollback(&s_mgr, v2_fail);
    mdl_svc_broker_rollback_instance(v2_fail);
    mdl_bus_tx_reclaim(&s_mgr, v2_fail);

    /* Physical HW MUST be restored to V1's 10 MHz and V1 MUST continue serving! */
    assert(s_mgr.config_restores == 1u);
    assert(s_hal.hw[0].open && s_hal.hw[0].resolution_hz == 10000000u);
    assert(mdl_bus_tx_active_count(&s_mgr) == 1u);

    out = 0;
    assert(mdl_svc_broker_call(consumer, h_led, 1u, NULL, 0u, &out, 1u, &olen, 100u) == MDL_SVC_OK);
    assert(out == 0x11u && s_hal.last_tx_res_hz == 10000000u);

    /* ---- Phase 3: V2_ok installs, COMMITs, and real RETIRE_OLD(V1) preserves V2's HW! ---- */
    uint32_t closes_before_v2 = s_hal.total_closes;
    assert(mdl_bus_tx_pulse(&s_mgr, v2_ok, true, 0, 10000000u, init_pulse, 1u, 320u, -1) == 0);
    /* Same 10 MHz resolution reused without even closing V1's HW handle! */
    assert(s_hal.total_closes == closes_before_v2);
    assert(mdl_svc_broker_register(v2_ok, true, "led.rgb", 1, 1, drv_led_handler, &ctx_v2) == MDL_SVC_OK);

    mdl_bus_tx_commit(&s_mgr, v1, v2_ok);
    mdl_svc_broker_commit_instance(v1, v2_ok);

    /* Real old-instance retirement MUST NOT close V2's committed HW channel! */
    mdl_bus_tx_reclaim(&s_mgr, v1);
    mdl_svc_broker_on_inst_unload(v1);
    assert(s_hal.total_closes == closes_before_v2);
    assert(mdl_bus_tx_active_count(&s_mgr) == 1u && s_hal.hw[0].open);

    /* Old handle is stale; consumer re-acquires V2 and drives HW cleanly! */
    assert(mdl_svc_broker_call(consumer, h_led, 1u, NULL, 0u, &out, 1u, &olen, 100u) == MDL_SVC_ERR_STALE_HANDLE);
    assert(mdl_svc_broker_release(consumer, h_led) == MDL_SVC_OK);
    assert(mdl_svc_broker_acquire(consumer, "led.rgb", 1, 1, &h_led) == MDL_SVC_OK);
    out = 0;
    assert(mdl_svc_broker_call(consumer, h_led, 1u, NULL, 0u, &out, 1u, &olen, 100u) == MDL_SVC_OK);
    assert(out == 0x22u && s_hal.last_tx_res_hz == 10000000u);

    /* ---- Phase 4: Cross-slot hijack blocked & fresh-slot failed init cleans up ---- */
    assert(mdl_bus_tx_pulse(&s_mgr, rogue, true, 0, 10000000u, init_pulse, 1u, 0u, -1) == -1);
    assert(s_mgr.cross_slot_rejects == 1u);

    assert(mdl_bus_tx_pulse(&s_mgr, fresh_ng, true, 1, 10000000u, init_pulse, 1u, 0u, -1) == 0);
    assert(mdl_bus_tx_active_count(&s_mgr) == 2u);
    mdl_bus_tx_rollback(&s_mgr, fresh_ng);
    assert(mdl_bus_tx_active_count(&s_mgr) == 1u);

    /* ---- Phase 5: Unload V2 & consumer -> strict 0 baseline ---- */
    mdl_svc_broker_on_inst_unload(consumer);
    mdl_svc_broker_on_inst_unload(v2_ok);
    mdl_bus_tx_reclaim(&s_mgr, v2_ok);
    assert(mdl_bus_tx_active_count(&s_mgr) == 0u);
    assert(s_hal.total_opens == s_hal.total_closes);

    printf("K5.6-B transactional HW bus rollback & handoff HAL tests (opens=%u closes=%u restores=%u): ALL PASS\n",
           (unsigned)s_hal.total_opens, (unsigned)s_hal.total_closes, (unsigned)s_mgr.config_restores);
    return 0;
}
