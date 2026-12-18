#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../main/mdl_irq_router.h"

static int s_gpio_armed = 0;
static int s_timer_armed = 0;
static int s_dma_armed = 0;
static int s_wake_calls = 0;

static mdl_inst_id_t mk(int16_t slot, uint32_t gen)
{
    mdl_inst_id_t id = {.slot_id = slot, .generation = gen};
    return id;
}

static int  mock_arm_gpio(int r, int pin, uint8_t edge, void *ctx)  { (void)r; (void)pin; (void)edge; (void)ctx; s_gpio_armed++; return 0; }
static void mock_disarm_gpio(int r, int pin, void *ctx)             { (void)r; (void)pin; (void)ctx; s_gpio_armed--; }
static int  mock_arm_timer(int r, uint32_t p, void *ctx)            { (void)r; (void)p; (void)ctx; s_timer_armed++; return 0; }
static void mock_disarm_timer(int r, void *ctx)                     { (void)r; (void)ctx; s_timer_armed--; }
static int  mock_arm_dma(int r, uint8_t ch, void *ctx)              { (void)r; (void)ch; (void)ctx; s_dma_armed++; return 0; }
static void mock_disarm_dma(int r, uint8_t ch, void *ctx)           { (void)r; (void)ch; (void)ctx; s_dma_armed--; }
static void mock_wake_isr(int r, mdl_inst_id_t inst, bool *out_hpw, void *ctx)
{
    (void)r; (void)inst; (void)ctx;
    if (out_hpw) *out_hpw = true;
    s_wake_calls++;
}

static void init_router(void)
{
    s_gpio_armed = s_timer_armed = s_dma_armed = s_wake_calls = 0;
    mdl_irq_hw_ops_t ops = {
        .hw_arm_gpio          = mock_arm_gpio,
        .hw_disarm_gpio       = mock_disarm_gpio,
        .hw_arm_timer         = mock_arm_timer,
        .hw_disarm_timer      = mock_disarm_timer,
        .hw_arm_dma           = mock_arm_dma,
        .hw_disarm_dma        = mock_disarm_dma,
        .wake_bottom_half_isr = mock_wake_isr,
    };
    mdl_irq_router_init(&ops);
}

static void test_01_gpio_irq_two_stage_and_conflict(void)
{
    init_router();
    mdl_inst_id_t m1 = mk(1, 10), m2 = mk(2, 11);
    mdl_irq_handle_t h = mdl_irq_router_attach_gpio(m1, 2, MDL_EDGE_RISING, MDL_IRQ_BP_DROP_NEWEST, 4);
    assert(h >= 0 && s_gpio_armed == 1);

    assert(mdl_irq_router_attach_gpio(m2, 2, MDL_EDGE_FALLING, MDL_IRQ_BP_DROP_NEWEST, 4) == MDL_IRQ_INVALID_HANDLE);

    bool hpw = false;
    assert(mdl_irq_router_top_half_isr(h, 123000u, 1u, &hpw) && hpw);
    assert(mdl_irq_router_top_half_isr(h, 125000u, 0u, &hpw) && hpw);
    assert(s_wake_calls == 2);

    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(h, &owner, &ev));
    assert(mdl_inst_eq(owner, m1) && ev.source == MDL_EVT_SRC_GPIO_IRQ && ev.id == 2 && ev.coalesced == 1 && ev.cycles == 123000u && ev.payload == 1u);
    assert(mdl_irq_router_pop_event(h, &owner, &ev));
    assert(ev.cycles == 125000u && ev.payload == 0u);
    assert(!mdl_irq_router_pop_event(h, &owner, &ev));

    assert(mdl_irq_router_detach(m2, h) < 0);
    assert(mdl_irq_router_detach(mk(1, 99), h) < 0); /* Wrong generation rejected! */
    assert(mdl_irq_router_detach(m1, h) == 0 && s_gpio_armed == 0);
}

static void test_02_timer_coalescing_and_min_period_guard(void)
{
    init_router();
    mdl_inst_id_t m0 = mk(0, 1);
    assert(mdl_irq_router_attach_timer(m0, 500u, MDL_IRQ_BP_COALESCE, 4) == MDL_IRQ_INVALID_HANDLE);

    mdl_irq_handle_t ht = mdl_irq_router_attach_timer(m0, 10000u, MDL_IRQ_BP_COALESCE, 4);
    assert(ht >= 0 && s_timer_armed == 1);

    for (uint32_t i = 1; i <= 5; i++) {
        assert(mdl_irq_router_top_half_isr(ht, i * 10000u, i, NULL));
    }
    mdl_irq_stats_t st;
    assert(mdl_irq_router_get_stats(ht, &st) == 0);
    assert(st.fired == 5 && st.merged == 4 && st.dropped == 0);

    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(ht, &owner, &ev));
    assert(mdl_inst_eq(owner, m0) && ev.source == MDL_EVT_SRC_TIMER_IRQ && ev.coalesced == 5u && ev.cycles == 50000u && ev.payload == 5u);
    assert(!mdl_irq_router_pop_event(ht, &owner, &ev));
}

static void test_03_dma_backpressure_drop_oldest_vs_newest(void)
{
    init_router();
    mdl_inst_id_t m1 = mk(1, 2);
    mdl_irq_handle_t h_old = mdl_irq_router_attach_dma(m1, 0, MDL_IRQ_BP_DROP_OLDEST, 2);
    mdl_irq_handle_t h_new = mdl_irq_router_attach_dma(m1, 1, MDL_IRQ_BP_DROP_NEWEST, 2);
    assert(h_old >= 0 && h_new >= 0 && s_dma_armed == 2);

    for (uint32_t i = 1; i <= 4; i++) {
        mdl_irq_router_top_half_isr(h_old, i * 100u, i, NULL);
        mdl_irq_router_top_half_isr(h_new, i * 100u, i, NULL);
    }

    mdl_inst_id_t owner = MDL_INST_INVALID;
    mdl_event_t ev;
    assert(mdl_irq_router_pop_event(h_old, &owner, &ev) && ev.payload == 3u);
    assert(mdl_irq_router_pop_event(h_old, &owner, &ev) && ev.payload == 4u);
    assert(mdl_irq_router_pop_event(h_new, &owner, &ev) && ev.payload == 1u);
    assert(mdl_irq_router_pop_event(h_new, &owner, &ev) && ev.payload == 2u);

    mdl_irq_stats_t st;
    assert(mdl_irq_router_get_stats(h_old, &st) == 0 && st.dropped == 2 && st.delivered == 2);
}

static void test_04_instance_scoped_reclaim_preserves_new_generation(void)
{
    init_router();
    mdl_inst_id_t s3_old = mk(3, 10), s3_new = mk(3, 11), s4 = mk(4, 12);
    assert(mdl_irq_router_attach_gpio(s3_old, 1, MDL_EDGE_BOTH, MDL_IRQ_BP_DROP_NEWEST, 4) >= 0);
    assert(mdl_irq_router_attach_timer(s3_old, 20000u, MDL_IRQ_BP_COALESCE, 4) >= 0);
    assert(mdl_irq_router_attach_timer(s3_new, 20000u, MDL_IRQ_BP_COALESCE, 4) >= 0);
    assert(mdl_irq_router_attach_dma(s3_old, 2, MDL_IRQ_BP_DROP_OLDEST, 4) >= 0);
    assert(mdl_irq_router_attach_timer(s4, 50000u, MDL_IRQ_BP_COALESCE, 4) >= 0);
    assert(s_gpio_armed == 1 && s_timer_armed == 3 && s_dma_armed == 1);

    /* Retiring s3_old MUST NOT tear down s3_new's timer in the same slot! */
    mdl_irq_router_on_inst_reclaim(s3_old);
    assert(s_gpio_armed == 0 && s_timer_armed == 2 && s_dma_armed == 0);

    mdl_irq_route_info_t list[8];
    int n = mdl_irq_router_list(list, 8);
    assert(n == 2);
    assert(mdl_inst_eq(list[0].owner_inst, s3_new) || mdl_inst_eq(list[1].owner_inst, s3_new));
}

int main(void)
{
    test_01_gpio_irq_two_stage_and_conflict();
    test_02_timer_coalescing_and_min_period_guard();
    test_03_dma_backpressure_drop_oldest_vs_newest();
    test_04_instance_scoped_reclaim_preserves_new_generation();
    printf("K3 dynamic two-stage IRQ router host unit tests: 4/4 PASS\n");
    return 0;
}
