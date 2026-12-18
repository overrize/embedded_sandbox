#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_bus_tx.h"
#include "mdl_irq_router.h"

/*
 * K5.6-C Host Test Suite:
 *   1. Strict separation between RMT_TX_DONE HW IRQ and GDMA Completion IRQ
 *      (non-DMA RMT completion NEVER triggers or increments GDMA counters!).
 *   2. Bus TX timeout triggers immediate hw_abort(), quiesces hardware, and keeps
 *      channel healthy for subsequent transmissions & clean forced-kill reclaim.
 */

static int s_gdma_armed = 0;
static int s_rmt_armed  = 0;
static int s_gdma_map[4] = {-1, -1, -1, -1};
static int s_rmt_map[4]  = {-1, -1, -1, -1};

static int  arm_gdma(int r, uint8_t ch, void *ctx)   { (void)ctx; s_gdma_armed++; s_gdma_map[ch] = r; return 0; }
static void disarm_gdma(int r, uint8_t ch, void *ctx){ (void)r; (void)ctx; s_gdma_armed--; s_gdma_map[ch] = -1; }
static int  arm_rmt(int r, uint8_t ch, void *ctx)    { (void)ctx; s_rmt_armed++; s_rmt_map[ch] = r; return 0; }
static void disarm_rmt(int r, uint8_t ch, void *ctx) { (void)r; (void)ctx; s_rmt_armed--; s_rmt_map[ch] = -1; }

static void wake_isr(int r, mdl_inst_id_t owner, bool *hpw, void *ctx)
{
    (void)r; (void)owner; (void)ctx;
    if (hpw) *hpw = true;
}

typedef struct {
    bool     open;
    bool     hw_busy;
    bool     force_timeout_next;
    uint32_t opens;
    uint32_t closes;
    uint32_t aborts;
    uint32_t ok_txs;
} mock_rmt_t;

static mock_rmt_t s_rmt;

static void *rmt_open(int idx, int pin, uint32_t res_hz, void *ctx)
{
    (void)idx; (void)pin; (void)res_hz;
    mock_rmt_t *m = (mock_rmt_t *)ctx;
    m->open = true;
    m->hw_busy = false;
    m->opens++;
    return m;
}

static void rmt_close(int idx, void *h, void *ctx)
{
    (void)idx; (void)h;
    mock_rmt_t *m = (mock_rmt_t *)ctx;
    assert(!m->hw_busy); /* Hardware MUST be quiescent before delete! */
    m->open = false;
    m->closes++;
}

static void rmt_abort(int idx, void *h, void *ctx)
{
    (void)idx; (void)h;
    mock_rmt_t *m = (mock_rmt_t *)ctx;
    m->hw_busy = false;
    m->aborts++;
}

static int rmt_tx(int idx, void *h, const mdl_pulse_item_t *items, uint16_t count,
                  uint32_t post_low_us, int8_t irq_ch, void *ctx)
{
    (void)idx; (void)h; (void)items; (void)post_low_us;
    mock_rmt_t *m = (mock_rmt_t *)ctx;
    assert(m->open && !m->hw_busy);
    if (m->force_timeout_next) {
        m->force_timeout_next = false;
        m->hw_busy = true; /* Simulate unfinished HW TX when timeout hits */
        return MDL_BUS_ERR_TX_TIMEOUT;
    }
    m->ok_txs++;
    if (irq_ch >= 0 && irq_ch < 4 && s_rmt_map[irq_ch] >= 0) {
        bool hpw = false;
        assert(mdl_irq_router_top_half_isr(s_rmt_map[irq_ch], 50000u, (uint32_t)count, &hpw));
        assert(hpw);
    }
    return 0;
}

static void test_01_rmt_tx_done_and_gdma_strictly_separated(void)
{
    s_gdma_armed = s_rmt_armed = 0;
    for (int i = 0; i < 4; i++) { s_gdma_map[i] = -1; s_rmt_map[i] = -1; }
    mdl_irq_hw_ops_t iops = {
        .hw_arm_dma           = arm_gdma,
        .hw_disarm_dma        = disarm_gdma,
        .hw_arm_rmt_tx        = arm_rmt,
        .hw_disarm_rmt_tx     = disarm_rmt,
        .wake_bottom_half_isr = wake_isr,
    };
    mdl_irq_router_init(&iops);

    mdl_inst_id_t drv = {0, 1};
    /* Channel 0 on RMT_TX_DONE and channel 0 on GDMA MUST coexist as distinct hardware IRQ types */
    mdl_irq_handle_t h_rmt  = mdl_irq_router_attach_rmt_tx(drv, 0, MDL_IRQ_BP_DROP_NEWEST, 4);
    mdl_irq_handle_t h_gdma = mdl_irq_router_attach_dma(drv, 0, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(h_rmt >= 0 && h_gdma >= 0 && h_rmt != h_gdma);
    assert(s_rmt_armed == 1 && s_gdma_armed == 1);

    memset(&s_rmt, 0, sizeof(s_rmt));
    mdl_bus_hal_ops_t bops = {
        .hw_open = rmt_open, .hw_close = rmt_close,
        .hw_transmit = rmt_tx, .hw_abort = rmt_abort, .ctx = &s_rmt,
    };
    mdl_bus_tx_mgr_t mgr;
    mdl_bus_tx_init(&mgr, &bops);

    mdl_pulse_item_t p[2] = {{3, 1, 9, 0}, {9, 1, 3, 0}};
    assert(mdl_bus_tx_pulse(&mgr, drv, false, 0, 10000000u, p, 2u, 320u, 0) == 0);

    /* Non-DMA RMT completion MUST increment ONLY RMT_TX_DONE and NEVER GDMA! */
    mdl_irq_stats_t st_rmt, st_gdma;
    assert(mdl_irq_router_get_stats(h_rmt, &st_rmt) == 0);
    assert(mdl_irq_router_get_stats(h_gdma, &st_gdma) == 0);
    assert(st_rmt.fired == 1u && st_rmt.hw_isr_fired == 1u);
    assert(st_gdma.fired == 0u && st_gdma.hw_isr_fired == 0u);

    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(h_rmt, &owner, &ev));
    assert(ev.source == MDL_EVT_SRC_RMT_TX_DONE && ev.payload == 2u);
    assert(!mdl_irq_router_pop_event(h_gdma, &owner, &ev));

    /* Genuine GDMA fire goes ONLY to GDMA route */
    bool hpw = false;
    assert(mdl_irq_router_top_half_isr(h_gdma, 60000u, 128u, &hpw) && hpw);
    assert(mdl_irq_router_pop_event(h_gdma, &owner, &ev));
    assert(ev.source == MDL_EVT_SRC_GDMA_DONE && ev.payload == 128u);

    /* Timeout -> MUST invoke hw_abort() and leave HW quiescent & recoverable! */
    s_rmt.force_timeout_next = true;
    assert(mdl_bus_tx_pulse(&mgr, drv, false, 0, 10000000u, p, 2u, 320u, 0) == MDL_BUS_ERR_TX_TIMEOUT);
    assert(mgr.tx_timeouts == 1u && mgr.hw_aborts == 1u && s_rmt.aborts == 1u);
    assert(!s_rmt.hw_busy); /* Aborted cleanly! */

    /* Next TX succeeds right after abort */
    assert(mdl_bus_tx_pulse(&mgr, drv, false, 0, 10000000u, p, 2u, 320u, 0) == 0);
    assert(s_rmt.ok_txs == 2u);

    /* Full reclaim on unload/kill */
    mdl_bus_tx_reclaim(&mgr, drv);
    mdl_irq_router_on_inst_reclaim(drv);
    assert(mdl_bus_tx_active_count(&mgr) == 0u && s_rmt.opens == s_rmt.closes);
    assert(s_rmt_armed == 0 && s_gdma_armed == 0);
}

int main(void)
{
    test_01_rmt_tx_done_and_gdma_strictly_separated();
    printf("K5.6-C RMT_TX_DONE vs GDMA separation & bus timeout-abort tests: ALL PASS\n");
    return 0;
}
