#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_irq_router.h"

/*
 * K5.4 Host Test Suite: IRQ/DMA Event Origin Separation & In-Flight IRQ Lifecycle.
 *
 * Covers:
 *   1. Strict separation of HW_ISR vs TASK_NOTIFY vs SIMULATED origins & wake hooks:
 *        - HW_ISR calls ONLY wake_bottom_half_isr (sets out_hpw) and increments hw_isr_fired.
 *        - TASK_NOTIFY calls ONLY wake_bottom_half_task (ZERO *FromISR!) and NEVER increments hw_isr_fired.
 *        - SIMULATED calls ONLY wake_bottom_half_task and increments sim_fired.
 *   2. In-flight IRQ concurrent with module unload (pending ring cleared + late ISR rejected).
 *   3. In-flight IRQ concurrent with module fault reclaim.
 *   4. In-flight IRQ concurrent with same-slot hot-swap (old_inst route disarmed & purged,
 *      new_inst route receives events cleanly, route_id reuse causes ZERO cross-generation delivery).
 */

static int s_isr_wakes = 0;
static int s_task_wakes = 0;
static int s_hw_dma_armed = 0;
static int s_hw_timer_armed = 0;

static mdl_inst_id_t mk(int16_t slot, uint32_t gen)
{
    mdl_inst_id_t id = {.slot_id = slot, .generation = gen};
    return id;
}

static int  arm_timer(int r, uint32_t p, void *ctx)  { (void)r; (void)p; (void)ctx; s_hw_timer_armed++; return 0; }
static void disarm_timer(int r, void *ctx)           { (void)r; (void)ctx; s_hw_timer_armed--; }
static int  arm_dma(int r, uint8_t ch, void *ctx)    { (void)r; (void)ch; (void)ctx; s_hw_dma_armed++; return 0; }
static void disarm_dma(int r, uint8_t ch, void *ctx) { (void)r; (void)ch; (void)ctx; s_hw_dma_armed--; }

static void wake_isr(int r, mdl_inst_id_t owner, bool *out_hpw, void *ctx)
{
    (void)r; (void)owner; (void)ctx;
    s_isr_wakes++;
    if (out_hpw) *out_hpw = true;
}

static void wake_task(int r, mdl_inst_id_t owner, void *ctx)
{
    (void)r; (void)owner; (void)ctx;
    s_task_wakes++;
}

static void reset_router(void)
{
    s_isr_wakes = s_task_wakes = s_hw_dma_armed = s_hw_timer_armed = 0;
    mdl_irq_hw_ops_t ops = {
        .hw_arm_timer          = arm_timer,
        .hw_disarm_timer       = disarm_timer,
        .hw_arm_dma            = arm_dma,
        .hw_disarm_dma         = disarm_dma,
        .wake_bottom_half_isr  = wake_isr,
        .wake_bottom_half_task = wake_task,
    };
    mdl_irq_router_init(&ops);
}

/* Test 1: Strict provenance accounting & ISR vs task wake-hook separation */
static void test_01_origin_and_context_separation(void)
{
    reset_router();
    mdl_inst_id_t drv = mk(0, 1);
    mdl_irq_handle_t h = mdl_irq_router_attach_dma(drv, 0, MDL_IRQ_BP_DROP_NEWEST, 8);
    assert(h >= 0 && s_hw_dma_armed == 1);

    /* 1a. Task-context notification: MUST NOT touch ISR wake hook or hw_isr_fired! */
    assert(mdl_irq_router_notify_from_task(h, 1000u, 24u));
    assert(s_isr_wakes == 0 && s_task_wakes == 1);

    mdl_irq_stats_t st;
    assert(mdl_irq_router_get_stats(h, &st) == 0);
    assert(st.fired == 1u);
    assert(st.hw_isr_fired == 0u);
    assert(st.task_notify_fired == 1u);
    assert(st.sim_fired == 0u);
    assert(st.last_origin == MDL_IRQ_ORIGIN_TASK_NOTIFY);

    /* 1b. Simulated event injection: MUST NOT touch ISR wake hook or hw_isr_fired! */
    assert(mdl_irq_router_inject_simulated(h, 2000u, 48u));
    assert(s_isr_wakes == 0 && s_task_wakes == 2);

    assert(mdl_irq_router_get_stats(h, &st) == 0);
    assert(st.fired == 2u);
    assert(st.hw_isr_fired == 0u);
    assert(st.task_notify_fired == 1u);
    assert(st.sim_fired == 1u);
    assert(st.last_origin == MDL_IRQ_ORIGIN_SIMULATED);

    /* 1c. Genuine hardware ISR top-half: calls ONLY wake_isr and increments hw_isr_fired! */
    bool hpw = false;
    assert(mdl_irq_router_top_half_isr(h, 3000u, 72u, &hpw) && hpw);
    assert(s_isr_wakes == 1 && s_task_wakes == 2);

    assert(mdl_irq_router_get_stats(h, &st) == 0);
    assert(st.fired == 3u);
    assert(st.hw_isr_fired == 1u);
    assert(st.task_notify_fired == 1u);
    assert(st.sim_fired == 1u);
    assert(st.last_origin == MDL_IRQ_ORIGIN_HW_ISR);

    /* Drain all 3 events */
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(h, &owner, &ev) && ev.payload == 24u);
    assert(mdl_irq_router_pop_event(h, &owner, &ev) && ev.payload == 48u);
    assert(mdl_irq_router_pop_event(h, &owner, &ev) && ev.payload == 72u);
    assert(!mdl_irq_router_pop_event(h, &owner, &ev));

    mdl_irq_router_on_inst_reclaim(drv);
    assert(s_hw_dma_armed == 0);
}

/* Test 2: In-flight IRQ concurrent with module unload & fault */
static void test_02_inflight_irq_during_unload_and_fault(void)
{
    reset_router();
    mdl_inst_id_t mod = mk(1, 10);
    mdl_irq_handle_t h = mdl_irq_router_attach_timer(mod, 5000u, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(h >= 0 && s_hw_timer_armed == 1);

    /* Two hardware IRQs fire and sit in-flight in the ring before BH runs */
    assert(mdl_irq_router_top_half_isr(h, 5000u, 111u, NULL));
    assert(mdl_irq_router_top_half_isr(h, 10000u, 222u, NULL));

    /* Module faults/unloads BEFORE BH drains the ring! */
    mdl_irq_router_on_inst_reclaim(mod);
    assert(s_hw_timer_armed == 0);

    /* BH wakes up late: MUST NOT pop stale events from retired instance! */
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(!mdl_irq_router_pop_event(h, &owner, &ev));

    /* Late hardware ISR firing right after disarm MUST be rejected cleanly! */
    bool hpw = true;
    assert(!mdl_irq_router_top_half_isr(h, 15000u, 333u, &hpw));
    assert(hpw == false);
    assert(!mdl_irq_router_notify_from_task(h, 15000u, 333u));
}

/* Test 3: In-flight IRQ concurrent with same-slot hot-swap & route_id reuse */
static void test_03_inflight_irq_during_hotswap_and_reuse(void)
{
    reset_router();
    mdl_inst_id_t v1 = mk(0, 1);
    mdl_inst_id_t v2 = mk(0, 2);

    /* V1 owns timer route r1 (id=0) and DMA ch0 route d1 (id=1) */
    mdl_irq_handle_t r1 = mdl_irq_router_attach_timer(v1, 20000u, MDL_IRQ_BP_COALESCE, 4);
    mdl_irq_handle_t d1 = mdl_irq_router_attach_dma(v1, 0, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(r1 == 0 && d1 == 1 && s_hw_timer_armed == 1 && s_hw_dma_armed == 1);

    /* V2 attaches its own timer route r2 (id=2) during staging INITIALIZE */
    mdl_irq_handle_t r2 = mdl_irq_router_attach_timer(v2, 20000u, MDL_IRQ_BP_COALESCE, 4);
    assert(r2 == 2 && s_hw_timer_armed == 2);

    /* In-flight IRQs hit BOTH V1 and V2 right before V1 retires */
    assert(mdl_irq_router_top_half_isr(r1, 20000u, 0x1111u, NULL));
    assert(mdl_irq_router_top_half_isr(d1, 20100u, 0x2222u, NULL));
    assert(mdl_irq_router_top_half_isr(r2, 20200u, 0x3333u, NULL));

    /* Retire V1 ONLY! */
    mdl_irq_router_on_inst_reclaim(v1);
    assert(s_hw_timer_armed == 1); /* r2 STILL armed! */
    assert(s_hw_dma_armed == 0);   /* d1 disarmed cleanly */

    /* V1's stale in-flight events MUST be gone */
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(!mdl_irq_router_pop_event(r1, &owner, &ev));
    assert(!mdl_irq_router_pop_event(d1, &owner, &ev));

    /* V2's in-flight event MUST arrive intact with exact v2 identity */
    assert(mdl_irq_router_pop_event(r2, &owner, &ev));
    assert(mdl_inst_eq(owner, v2) && ev.payload == 0x3333u);

    /* V2 now re-acquires DMA ch0 (reuses route slot 0 where V1's old r1 lived!):
     * MUST contain ZERO leftover events from V1! */
    mdl_irq_handle_t d2 = mdl_irq_router_attach_dma(v2, 0, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(d2 == 0 && s_hw_dma_armed == 1);
    assert(!mdl_irq_router_pop_event(d2, &owner, &ev));

    /* New HW ISR on d2 goes cleanly to V2 */
    bool hpw = false;
    assert(mdl_irq_router_top_half_isr(d2, 30000u, 0x4444u, &hpw) && hpw);
    assert(mdl_irq_router_pop_event(d2, &owner, &ev));
    assert(mdl_inst_eq(owner, v2) && ev.payload == 0x4444u);

    /* Final reclaim -> zero active routes */
    mdl_irq_router_on_inst_reclaim(v2);
    assert(s_hw_timer_armed == 0 && s_hw_dma_armed == 0);
    mdl_irq_route_info_t active[MDL_IRQ_MAX_ROUTES];
    assert(mdl_irq_router_list(active, MDL_IRQ_MAX_ROUTES) == 0);
}

int main(void)
{
    test_01_origin_and_context_separation();
    test_02_inflight_irq_during_unload_and_fault();
    test_03_inflight_irq_during_hotswap_and_reuse();
    printf("K5.4 IRQ/DMA origin separation & in-flight lifecycle host tests (3/3 suites): ALL PASS\n");
    return 0;
}
