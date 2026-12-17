#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../main/mdl_k1_lifecycle.h"

static void test_watchdog_timeout_and_feed(void)
{
    mdl_k1_slot_guard_t g;
    mdl_k1_guard_reset(&g, 3000u);

    /* Idle module must never be killed. */
    assert(mdl_k1_supervisor_evaluate(&g, 10000u) == MDL_K1_ACT_NONE);

    /* Start work at t=1000ms; still healthy at t=3999ms. */
    mdl_k1_guard_work_begin(&g, 1000u);
    assert(mdl_k1_supervisor_evaluate(&g, 3999u) == MDL_K1_ACT_NONE);

    /* Explicit watchdog_feed() at t=3500ms extends deadline to 6500ms. */
    mdl_k1_guard_feed(&g, 3500u);
    assert(mdl_k1_supervisor_evaluate(&g, 6499u) == MDL_K1_ACT_NONE);
    assert(mdl_k1_supervisor_evaluate(&g, 6500u) == MDL_K1_ACT_KILL_WATCHDOG);
}

static void test_parked_sleep_is_exempt_until_expiry(void)
{
    mdl_k1_slot_guard_t g;
    mdl_k1_guard_reset(&g, 3000u);

    mdl_k1_guard_work_begin(&g, 1000u);
    /* Legitimate delay_ms(5000): must NOT trigger watchdog during sleep + 500ms slack. */
    mdl_k1_guard_park(&g, 1100u, 5000u);
    assert(mdl_k1_supervisor_evaluate(&g, 6000u) == MDL_K1_ACT_NONE);
    assert(mdl_k1_supervisor_evaluate(&g, 6599u) == MDL_K1_ACT_NONE);

    /* Returning from delay_ms() unparks and refreshes feed timestamp. */
    mdl_k1_guard_unpark(&g, 6100u);
    assert(mdl_k1_supervisor_evaluate(&g, 9099u) == MDL_K1_ACT_NONE);
    assert(mdl_k1_supervisor_evaluate(&g, 9100u) == MDL_K1_ACT_KILL_WATCHDOG);

    /* Event-loop indefinite park is always exempt. */
    mdl_k1_guard_work_end(&g, 9200u);
    assert(mdl_k1_supervisor_evaluate(&g, 999999u) == MDL_K1_ACT_NONE);
}

static void test_fault_classification_and_reclaim_once(void)
{
    mdl_k1_slot_guard_t g;
    mdl_k1_guard_reset(&g, 3000u);
    mdl_k1_guard_work_begin(&g, 500u);

    /* Simulated Store Access Fault (mcause=7) inside text [0x30001000, 0x30002000). */
    mdl_k1_guard_mark_fault(&g, 7u, 0x30001124u, 0x00000000u,
                            0x30001000u, 0x30002000u, NULL);
    assert(g.faulted);
    assert(!g.running_work);
    assert(g.fault_text_offset == 0x124u);
    assert(strcmp(g.fault_reason, "store_access_fault") == 0);

    /* Supervisor must trigger reclaim exactly once. */
    assert(mdl_k1_supervisor_evaluate(&g, 600u) == MDL_K1_ACT_RECLAIM_FAULTED);
    g.reclaimed = true;
    assert(mdl_k1_supervisor_evaluate(&g, 700u) == MDL_K1_ACT_NONE);

    /* Fault outside text reports 0xFFFFFFFF offset. */
    mdl_k1_guard_mark_fault(&g, 2u, 0x42000000u, 0u,
                            0x30001000u, 0x30002000u, NULL);
    assert(g.fault_text_offset == 0xFFFFFFFFu);
    assert(strcmp(g.fault_reason, "illegal_instruction") == 0);
}

static void test_u32_tick_wraparound_safety(void)
{
    mdl_k1_slot_guard_t g;
    mdl_k1_guard_reset(&g, 3000u);
    mdl_k1_guard_work_begin(&g, 0xFFFFFF00u);
    assert(mdl_k1_supervisor_evaluate(&g, 0x00000500u) == MDL_K1_ACT_NONE);
    assert(mdl_k1_supervisor_evaluate(&g, 0x00000AB8u) == MDL_K1_ACT_KILL_WATCHDOG);
}

int main(void)
{
    test_watchdog_timeout_and_feed();
    test_parked_sleep_is_exempt_until_expiry();
    test_fault_classification_and_reclaim_once();
    test_u32_tick_wraparound_safety();
    printf("K1 lifecycle host unit tests: 4/4 PASS\n");
    return 0;
}
