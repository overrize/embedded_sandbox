#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_irq_router.h"
#include "mdl_irq_timer.h"

/*
 * K5.9-Q1 Host C Regression Suite: Multi-Route GPTimer Internal-DRAM Context & Lifecycle.
 *
 * Faithfully mirrors ESP-IDF esp_driver_gptimer/src/gptimer.c:
 *   - CONFIG_GPTIMER_ISR_CACHE_SAFE=1 `esp_ptr_internal(user_data)` pointer range check
 *   - Strict non-NULL check for ALL routes (including route_id == 0!)
 *   - Strict GPTimer FSM transitions: INIT -> ENABLE -> RUN -> ENABLE -> INIT -> DELETED
 *     (`del_timer` asserts `fsm == FSM_INIT`, exposing the old start-failure leak bug!)
 *
 * Test coverage:
 *   1. Non-NULL internal DRAM pointer enforcement & invalid pointer/context negative cases.
 *   2. Two (and three) independent concurrent timer routes & callbacks with zero cross-talk.
 *   3. Partial startup failure reverse cleanup at EVERY stage (`new`, `register_cb`,
 *      `set_alarm`, `enable`, `start`) with zero leaked timers & clean recovery.
 *   4. Unload/disarm teardown order, stale-context late ISR rejection, in-disarm slot
 *      reuse guard (`disarming`), and clean post-unload route_id reuse across generations.
 */

typedef enum {
    MOCK_FSM_FREE = 0,
    MOCK_FSM_INIT,
    MOCK_FSM_ENABLE,
    MOCK_FSM_RUN,
} mock_gptimer_fsm_t;

typedef struct {
    bool               in_use;
    mock_gptimer_fsm_t fsm;
    bool               cb_registered;
    bool               alarm_set;
    uint32_t           period_us;
    void              *user_ctx;
} mock_gptimer_t;

#define MOCK_HW_TIMER_CAP 4

typedef struct {
    mock_gptimer_t timers[MOCK_HW_TIMER_CAP];
    uintptr_t      dram_lo;
    uintptr_t      dram_hi;
    int            fail_step; /* 0=none, 1=new, 2=reg_cb, 3=set_alarm, 4=enable, 5=start */
    int            live_timers;
    int            created;
    int            deleted;
    int            cb_reg_calls;
    int            cb_unreg_calls;
    int            enable_calls;
    int            disable_calls;
    int            start_calls;
    int            stop_calls;
    int            bad_ptr_rejects;
    /* Optional re-entrant hook fired inside mock_stop to verify `disarming` guard */
    bool           reentrant_attach_on_stop;
    mdl_irq_handle_t reentrant_handle;
    mdl_inst_id_t    reentrant_owner;
} mock_idf_gptimer_env_t;

static mock_idf_gptimer_env_t s_env;
static mdl_irq_timer_ctx_t    s_dram_ctxs[MDL_IRQ_MAX_ROUTES];
static mdl_irq_timer_mgr_t    s_tmgr;
static int                    s_isr_wakes = 0;

static mdl_inst_id_t mk_inst(int16_t slot, uint32_t gen)
{
    mdl_inst_id_t id = {.slot_id = slot, .generation = gen};
    return id;
}

static bool mock_esp_ptr_internal(const void *p)
{
    uintptr_t addr = (uintptr_t)p;
    return (addr >= s_env.dram_lo && addr < s_env.dram_hi);
}

static void *mock_new_timer(uint32_t resolution_hz, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    assert(resolution_hz == 1000000u);
    if (e->fail_step == 1) {
        e->fail_step = 0;
        return NULL;
    }
    for (int i = 0; i < MOCK_HW_TIMER_CAP; i++) {
        if (!e->timers[i].in_use) {
            memset(&e->timers[i], 0, sizeof(e->timers[i]));
            e->timers[i].in_use = true;
            e->timers[i].fsm = MOCK_FSM_INIT;
            e->live_timers++;
            e->created++;
            return &e->timers[i];
        }
    }
    return NULL;
}

static int mock_register_cb(void *timer_handle, void *user_ctx, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_INIT);

    /* Enforce BOTH non-NULL (even for route 0!) AND internal DRAM range (IDF cache-safe rule). */
    if (user_ctx == NULL || !mock_esp_ptr_internal(user_ctx)) {
        e->bad_ptr_rejects++;
        return -1;
    }
    if (e->fail_step == 2) {
        e->fail_step = 0;
        return -1;
    }
    t->cb_registered = true;
    t->user_ctx = user_ctx;
    e->cb_reg_calls++;
    return 0;
}

static int mock_unregister_cb(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_INIT);
    assert(t->cb_registered);
    t->cb_registered = false;
    t->user_ctx = NULL;
    e->cb_unreg_calls++;
    return 0;
}

static int mock_set_alarm(void *timer_handle, uint32_t period_us, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && period_us > 0u);
    if (e->fail_step == 3) {
        e->fail_step = 0;
        return -1;
    }
    t->alarm_set = true;
    t->period_us = period_us;
    return 0;
}

static int mock_enable(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_INIT);
    if (e->fail_step == 4) {
        e->fail_step = 0;
        return -1;
    }
    t->fsm = MOCK_FSM_ENABLE;
    e->enable_calls++;
    return 0;
}

static int mock_start(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_ENABLE);
    if (e->fail_step == 5) {
        e->fail_step = 0;
        return -1;
    }
    t->fsm = MOCK_FSM_RUN;
    e->start_calls++;
    return 0;
}

static int mock_stop(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && (t->fsm == MOCK_FSM_RUN || t->fsm == MOCK_FSM_ENABLE));
    t->fsm = MOCK_FSM_ENABLE;
    e->stop_calls++;

    if (e->reentrant_attach_on_stop) {
        e->reentrant_attach_on_stop = false;
        /* Simulate a second consumer attaching mid-disarm: MUST NOT steal the disarming route slot! */
        e->reentrant_handle = mdl_irq_router_attach_timer(
            e->reentrant_owner, 25000u, MDL_IRQ_BP_COALESCE, 4);
    }
    return 0;
}

static int mock_disable(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_ENABLE);
    t->fsm = MOCK_FSM_INIT;
    e->disable_calls++;
    return 0;
}

static int mock_del_timer(void *timer_handle, void *hal_ctx)
{
    mock_idf_gptimer_env_t *e = (mock_idf_gptimer_env_t *)hal_ctx;
    mock_gptimer_t *t = (mock_gptimer_t *)timer_handle;
    /* Exact ESP-IDF gptimer.c:198 invariant: timer MUST be in GPTIMER_FSM_INIT! */
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_INIT);
    assert(!t->cb_registered);
    t->in_use = false;
    t->fsm = MOCK_FSM_FREE;
    e->live_timers--;
    e->deleted++;
    return 0;
}

/* Simulates ESP-IDF gptimer_default_isr -> timer_top_half_isr */
static bool simulate_hw_timer_isr_with_ctx(void *user_ctx, uint32_t ts_us)
{
    int route_id = -1;
    if (!mdl_irq_timer_isr_extract_route(user_ctx, &route_id)) {
        return false;
    }
    bool hpw = false;
    (void)mdl_irq_router_top_half_isr(route_id, ts_us, 1u, &hpw);
    return hpw;
}

static bool simulate_hw_timer_fire(int route_id, uint32_t ts_us)
{
    mock_gptimer_t *t = (mock_gptimer_t *)s_tmgr.handles[route_id];
    assert(t != NULL && t->in_use && t->fsm == MOCK_FSM_RUN && t->cb_registered);
    return simulate_hw_timer_isr_with_ctx(t->user_ctx, ts_us);
}

static int bridge_arm_timer(int route_id, uint32_t period_us, void *ctx)
{
    (void)ctx;
    return mdl_irq_timer_arm(&s_tmgr, route_id, period_us);
}

static void bridge_disarm_timer(int route_id, void *ctx)
{
    (void)ctx;
    mdl_irq_timer_disarm(&s_tmgr, route_id);
}

static void bridge_wake_isr(int route_id, mdl_inst_id_t owner, bool *out_hpw, void *ctx)
{
    (void)route_id; (void)owner; (void)ctx;
    s_isr_wakes++;
    if (out_hpw) *out_hpw = true;
}

static void reset_all(void)
{
    memset(&s_env, 0, sizeof(s_env));
    s_env.dram_lo = (uintptr_t)&s_dram_ctxs[0];
    s_env.dram_hi = (uintptr_t)&s_dram_ctxs[MDL_IRQ_MAX_ROUTES];
    s_env.reentrant_handle = MDL_IRQ_INVALID_HANDLE;
    s_isr_wakes = 0;

    mdl_irq_timer_hal_t thal = {
        .new_timer     = mock_new_timer,
        .register_cb   = mock_register_cb,
        .unregister_cb = mock_unregister_cb,
        .set_alarm     = mock_set_alarm,
        .enable        = mock_enable,
        .start         = mock_start,
        .stop          = mock_stop,
        .disable       = mock_disable,
        .del_timer     = mock_del_timer,
        .hal_ctx       = &s_env,
    };
    mdl_irq_timer_mgr_init(&s_tmgr, s_dram_ctxs, &thal);

    mdl_irq_hw_ops_t iops = {
        .hw_arm_timer         = bridge_arm_timer,
        .hw_disarm_timer      = bridge_disarm_timer,
        .wake_bottom_half_isr = bridge_wake_isr,
    };
    mdl_irq_router_init(&iops);
}

/* Test 1: Non-NULL internal DRAM pointer validation + bad pointer / corrupt context rejection */
static void test_01_non_null_dram_ctx_and_negative_validation(void)
{
    reset_all();

    /* 1a. Verify mock IDF cache-safe check rejects NULL, small int (0x1), and non-DRAM stack ptr */
    void *raw_t = mock_new_timer(1000000u, &s_env);
    assert(raw_t != NULL);
    assert(mock_register_cb(raw_t, NULL, &s_env) != 0);
    assert(mock_register_cb(raw_t, (void *)(intptr_t)1, &s_env) != 0);
    int stack_var = 0;
    assert(mock_register_cb(raw_t, &stack_var, &s_env) != 0);
    assert(s_env.bad_ptr_rejects == 3);
    assert(mock_del_timer(raw_t, &s_env) == 0);
    assert(s_env.live_timers == 0);

    /* 1b. Verify mdl_irq_timer_isr_extract_route rejects NULL, bad magic, inactive, out-of-range */
    int rid = 99;
    assert(!mdl_irq_timer_isr_extract_route(NULL, &rid));
    assert(rid == 99);

    mdl_irq_timer_ctx_t bad_ctx = {
        .magic = 0xDEADBEEFu, .route_id = 0, .generation = 1u, .active = true,
    };
    assert(!mdl_irq_timer_isr_extract_route(&bad_ctx, &rid));

    bad_ctx.magic = MDL_IRQ_TIMER_CTX_MAGIC;
    bad_ctx.active = false;
    assert(!mdl_irq_timer_isr_extract_route(&bad_ctx, &rid));

    bad_ctx.active = true;
    bad_ctx.route_id = -1;
    assert(!mdl_irq_timer_isr_extract_route(&bad_ctx, &rid));

    bad_ctx.route_id = MDL_IRQ_MAX_ROUTES;
    assert(!mdl_irq_timer_isr_extract_route(&bad_ctx, &rid));

    /* 1c. Verify arming route 0 passes NON-NULL &s_dram_ctxs[0] (never NULL!) */
    mdl_inst_id_t cons_a = mk_inst(1, 1);
    mdl_irq_handle_t h0 = mdl_irq_router_attach_timer(cons_a, 35000u, MDL_IRQ_BP_COALESCE, 4);
    assert(h0 == 0);
    mock_gptimer_t *t0 = (mock_gptimer_t *)s_tmgr.handles[0];
    assert(t0 != NULL && t0->user_ctx == (void *)&s_dram_ctxs[0]);
    assert(t0->user_ctx != NULL && mock_esp_ptr_internal(t0->user_ctx));
    assert(s_dram_ctxs[0].route_id == 0 && s_dram_ctxs[0].active);

    mdl_irq_router_on_inst_reclaim(cons_a);
    assert(s_env.live_timers == 0 && s_env.created == s_env.deleted);
}

/* Test 2: Two (and three) independent concurrent timer routes & callbacks */
static void test_02_two_and_three_independent_timer_callbacks(void)
{
    reset_all();
    mdl_inst_id_t cons_a = mk_inst(1, 10);
    mdl_inst_id_t cons_b = mk_inst(2, 20);
    mdl_inst_id_t cons_c = mk_inst(3, 30);

    mdl_irq_handle_t ha = mdl_irq_router_attach_timer(cons_a, 35000u, MDL_IRQ_BP_DROP_NEWEST, 8);
    mdl_irq_handle_t hb = mdl_irq_router_attach_timer(cons_b, 35000u, MDL_IRQ_BP_DROP_NEWEST, 8);
    mdl_irq_handle_t hc = mdl_irq_router_attach_timer(cons_c, 50000u, MDL_IRQ_BP_DROP_NEWEST, 8);
    assert(ha == 0 && hb == 1 && hc == 2);
    assert(s_env.live_timers == 3 && s_env.bad_ptr_rejects == 0);

    mock_gptimer_t *ta = (mock_gptimer_t *)s_tmgr.handles[ha];
    mock_gptimer_t *tb = (mock_gptimer_t *)s_tmgr.handles[hb];
    mock_gptimer_t *tc = (mock_gptimer_t *)s_tmgr.handles[hc];
    assert(ta->user_ctx == (void *)&s_dram_ctxs[0]);
    assert(tb->user_ctx == (void *)&s_dram_ctxs[1]);
    assert(tc->user_ctx == (void *)&s_dram_ctxs[2]);
    assert(ta->user_ctx != tb->user_ctx && tb->user_ctx != tc->user_ctx);

    /* Interleaved hardware fires on route 0, route 1, route 2 */
    assert(simulate_hw_timer_fire(ha, 10000u));
    assert(simulate_hw_timer_fire(hb, 11000u));
    assert(simulate_hw_timer_fire(hb, 12000u));
    assert(simulate_hw_timer_fire(hc, 13000u));
    assert(simulate_hw_timer_fire(ha, 14000u));
    assert(simulate_hw_timer_fire(hb, 15000u));

    /* Verify strict per-route delivery with ZERO cross-talk */
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;

    assert(mdl_irq_router_pop_event(ha, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_a) && ev.source == MDL_EVT_SRC_TIMER_IRQ && ev.id == 0u && ev.cycles == 10000u);
    assert(mdl_irq_router_pop_event(ha, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_a) && ev.id == 0u && ev.cycles == 14000u);
    assert(!mdl_irq_router_pop_event(ha, &owner, &ev));

    assert(mdl_irq_router_pop_event(hb, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_b) && ev.id == 1u && ev.cycles == 11000u);
    assert(mdl_irq_router_pop_event(hb, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_b) && ev.id == 1u && ev.cycles == 12000u);
    assert(mdl_irq_router_pop_event(hb, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_b) && ev.id == 1u && ev.cycles == 15000u);
    assert(!mdl_irq_router_pop_event(hb, &owner, &ev));

    assert(mdl_irq_router_pop_event(hc, &owner, &ev));
    assert(mdl_inst_eq(owner, cons_c) && ev.id == 2u && ev.cycles == 13000u);
    assert(!mdl_irq_router_pop_event(hc, &owner, &ev));

    mdl_irq_stats_t sa, sb, sc;
    assert(mdl_irq_router_get_stats(ha, &sa) == 0 && sa.hw_isr_fired == 2u && sa.delivered == 2u);
    assert(mdl_irq_router_get_stats(hb, &sb) == 0 && sb.hw_isr_fired == 3u && sb.delivered == 3u);
    assert(mdl_irq_router_get_stats(hc, &sc) == 0 && sc.hw_isr_fired == 1u && sc.delivered == 1u);

    mdl_irq_router_on_inst_reclaim(cons_c);
    mdl_irq_router_on_inst_reclaim(cons_b);
    mdl_irq_router_on_inst_reclaim(cons_a);
    assert(s_env.live_timers == 0 && s_env.created == s_env.deleted);
    assert(s_env.enable_calls == s_env.disable_calls);
    assert(s_env.cb_reg_calls == s_env.cb_unreg_calls);
}

/* Test 3: Partial startup failure reverse cleanup at EVERY stage */
static void test_03_partial_startup_failure_reverse_cleanup(void)
{
    reset_all();
    mdl_inst_id_t cons_a = mk_inst(1, 1);
    mdl_inst_id_t cons_b = mk_inst(2, 2);

    /* Arm Consumer A on route 0 first so failures happen on route 1 (just like real board!) */
    mdl_irq_handle_t ha = mdl_irq_router_attach_timer(cons_a, 35000u, MDL_IRQ_BP_COALESCE, 4);
    assert(ha == 0 && s_env.live_timers == 1);

    /* Inject failure at every step: 1=new, 2=register_cb, 3=set_alarm, 4=enable, 5=start */
    for (int step = 1; step <= 5; step++) {
        int prev_disable = s_env.disable_calls;
        int prev_unreg   = s_env.cb_unreg_calls;
        int prev_deleted = s_env.deleted;

        s_env.fail_step = step;
        mdl_irq_handle_t hb = mdl_irq_router_attach_timer(cons_b, 35000u, MDL_IRQ_BP_COALESCE, 4);
        assert(hb == MDL_IRQ_INVALID_HANDLE);
        assert(s_env.fail_step == 0);

        /* Route 0 MUST remain untouched, route 1 MUST have ZERO leaked timer or active ctx! */
        assert(s_env.live_timers == 1);
        assert(s_tmgr.handles[1] == NULL);
        assert(!s_dram_ctxs[1].active);

        if (step >= 2) {
            /* new_timer succeeded -> del_timer MUST have been called in INIT state! */
            assert(s_env.deleted == prev_deleted + 1);
        }
        if (step >= 3) {
            /* register_cb succeeded -> unregister_cb MUST have been called! */
            assert(s_env.cb_unreg_calls == prev_unreg + 1);
        }
        if (step == 5) {
            /* enable succeeded, start failed -> disable MUST precede unregister & del_timer! */
            assert(s_env.disable_calls == prev_disable + 1);
        }

        /* Route 0 continues firing cleanly across all route-1 startup failures */
        assert(simulate_hw_timer_fire(ha, (uint32_t)(20000 + step * 1000)));
        mdl_inst_id_t owner = MDL_INST_INVALID;
        mdl_event_t ev;
        assert(mdl_irq_router_pop_event(ha, &owner, &ev) && mdl_inst_eq(owner, cons_a));
    }

    /* After all 5 injected failures, route 1 attaches normally and fires cleanly! */
    mdl_irq_handle_t hb = mdl_irq_router_attach_timer(cons_b, 35000u, MDL_IRQ_BP_COALESCE, 4);
    assert(hb == 1 && s_env.live_timers == 2);
    assert(simulate_hw_timer_fire(hb, 99000u));
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(hb, &owner, &ev) && mdl_inst_eq(owner, cons_b));

    mdl_irq_router_on_inst_reclaim(cons_b);
    mdl_irq_router_on_inst_reclaim(cons_a);
    assert(s_env.live_timers == 0 && s_env.created == s_env.deleted);
    assert(s_env.enable_calls == s_env.disable_calls);
    assert(s_env.cb_reg_calls == s_env.cb_unreg_calls);
}

/* Test 4: Unload, stale ISR rejection, in-disarm slot guard, and clean route reuse */
static void test_04_unload_stale_isr_disarming_guard_and_reuse(void)
{
    reset_all();
    mdl_inst_id_t cons_a = mk_inst(1, 1);
    mdl_inst_id_t cons_b = mk_inst(2, 2);
    mdl_inst_id_t cons_c = mk_inst(3, 3);
    mdl_inst_id_t cons_d = mk_inst(4, 4);

    mdl_irq_handle_t ha = mdl_irq_router_attach_timer(cons_a, 35000u, MDL_IRQ_BP_DROP_NEWEST, 4);
    mdl_irq_handle_t hb = mdl_irq_router_attach_timer(cons_b, 35000u, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(ha == 0 && hb == 1);

    void *old_a_ctx = ((mock_gptimer_t *)s_tmgr.handles[ha])->user_ctx;
    uint32_t gen_a = s_dram_ctxs[0].generation;
    assert(old_a_ctx == (void *)&s_dram_ctxs[0]);

    /* Queue an in-flight event on route 0 before unloading A */
    assert(simulate_hw_timer_fire(ha, 10000u));

    /* Arm re-entrant attach during mock_stop(route 0): cons_c MUST NOT steal route 0 while disarming! */
    s_env.reentrant_attach_on_stop = true;
    s_env.reentrant_owner = cons_c;

    /* Unload Consumer A */
    mdl_irq_router_on_inst_reclaim(cons_a);
    assert(!s_dram_ctxs[0].active);
    assert(s_dram_ctxs[0].generation > gen_a);
    assert(s_tmgr.handles[0] == NULL);

    /* Re-entrant attach MUST have received route 2 (NOT disarming route 0!) */
    assert(s_env.reentrant_handle == 2);
    assert(s_env.live_timers == 2); /* route 1 (B) + route 2 (C) */

    /* Negative: late ISR firing with A's old user_ctx MUST be rejected cleanly! */
    int wakes_before = s_isr_wakes;
    assert(!simulate_hw_timer_isr_with_ctx(old_a_ctx, 15000u));
    assert(s_isr_wakes == wakes_before);

    /* Route 0 ring MUST be empty (no leftover event from A) */
    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(!mdl_irq_router_pop_event(ha, &owner, &ev));

    /* Consumer B (route 1) and Consumer C (route 2) both keep firing cleanly */
    assert(simulate_hw_timer_fire(hb, 20000u));
    assert(simulate_hw_timer_fire(s_env.reentrant_handle, 21000u));
    assert(mdl_irq_router_pop_event(hb, &owner, &ev) && mdl_inst_eq(owner, cons_b));
    assert(mdl_irq_router_pop_event(s_env.reentrant_handle, &owner, &ev) && mdl_inst_eq(owner, cons_c));

    /* Now Consumer D attaches -> cleanly reuses freed route 0 with bumped generation! */
    mdl_irq_handle_t hd = mdl_irq_router_attach_timer(cons_d, 30000u, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(hd == 0);
    assert(s_dram_ctxs[0].active && s_dram_ctxs[0].route_id == 0);
    assert(s_dram_ctxs[0].generation > gen_a + 1u);
    assert(((mock_gptimer_t *)s_tmgr.handles[0])->user_ctx == (void *)&s_dram_ctxs[0]);

    assert(simulate_hw_timer_fire(hd, 30000u));
    assert(mdl_irq_router_pop_event(hd, &owner, &ev) && mdl_inst_eq(owner, cons_d) && ev.cycles == 30000u);

    /* Full teardown -> zero leaked timers and zero active routes */
    mdl_irq_router_on_inst_reclaim(cons_d);
    mdl_irq_router_on_inst_reclaim(cons_c);
    mdl_irq_router_on_inst_reclaim(cons_b);

    mdl_irq_route_info_t active[MDL_IRQ_MAX_ROUTES];
    assert(mdl_irq_router_list(active, MDL_IRQ_MAX_ROUTES) == 0);
    assert(s_env.live_timers == 0 && s_env.created == s_env.deleted);
    assert(s_env.enable_calls == s_env.disable_calls);
    assert(s_env.cb_reg_calls == s_env.cb_unreg_calls);
}

int main(void)
{
    test_01_non_null_dram_ctx_and_negative_validation();
    test_02_two_and_three_independent_timer_callbacks();
    test_03_partial_startup_failure_reverse_cleanup();
    test_04_unload_stale_isr_disarming_guard_and_reuse();
    printf("K5.9-Q1 Multi-route GPTimer DRAM context & lifecycle host tests (4/4 suites): ALL PASS\n");
    return 0;
}
