#include "mdl_k1_lifecycle.h"

#include <stdio.h>
#include <string.h>

#define PARKED_FOREVER 0xFFFFFFFFu

void mdl_k1_guard_reset(mdl_k1_slot_guard_t *g, uint32_t timeout_ms)
{
    if (g == NULL) return;
    memset(g, 0, sizeof(*g));
    g->occupied = true;
    g->exec_timeout_ms = (timeout_ms > 0u) ? timeout_ms : MDL_K1_EXEC_TIMEOUT_MS;
}

void mdl_k1_guard_work_begin(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->running_work = true;
    g->parked = false;
    g->parked_until_ms = 0u;
    g->work_start_ms = now_ms;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_work_end(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->running_work = false;
    g->parked = true;
    g->parked_until_ms = PARKED_FOREVER;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_feed(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_park(mdl_k1_slot_guard_t *g, uint32_t now_ms, uint32_t duration_ms)
{
    if (g == NULL) return;
    g->parked = true;
    if (duration_ms == PARKED_FOREVER) {
        g->parked_until_ms = PARKED_FOREVER;
    } else {
        /* Add 500 ms scheduling slack so legitimate delay_ms() never false-trips. */
        g->parked_until_ms = now_ms + duration_ms + 500u;
    }
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_unpark(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->parked = false;
    g->parked_until_ms = 0u;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_mark_fault(mdl_k1_slot_guard_t *g,
                             uint32_t mcause,
                             uint32_t mepc,
                             uint32_t mtval,
                             uintptr_t text_lo,
                             uintptr_t text_hi,
                             const char *reason)
{
    if (g == NULL) return;
    g->faulted = true;
    g->running_work = false;
    g->fault_mcause = mcause;
    g->fault_mepc = mepc;
    g->fault_mtval = mtval;
    if ((uintptr_t)mepc >= text_lo && (uintptr_t)mepc < text_hi) {
        g->fault_text_offset = (uint32_t)((uintptr_t)mepc - text_lo);
    } else {
        g->fault_text_offset = 0xFFFFFFFFu;
    }
    snprintf(g->fault_reason, sizeof(g->fault_reason), "%s",
             (reason != NULL && reason[0] != '\0') ? reason : mdl_k1_mcause_name(mcause));
}

mdl_k1_action_t mdl_k1_supervisor_evaluate(const mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL || !g->occupied) {
        return MDL_K1_ACT_NONE;
    }
    if (g->faulted) {
        return g->reclaimed ? MDL_K1_ACT_NONE : MDL_K1_ACT_RECLAIM_FAULTED;
    }
    if (!g->running_work) {
        return MDL_K1_ACT_NONE;
    }
    if (g->parked) {
        if (g->parked_until_ms == PARKED_FOREVER) {
            return MDL_K1_ACT_NONE;
        }
        /* Signed wrap-safe comparison: still within parked window? */
        if ((int32_t)(now_ms - g->parked_until_ms) < 0) {
            return MDL_K1_ACT_NONE;
        }
    }
    uint32_t limit = (g->exec_timeout_ms > 0u) ? g->exec_timeout_ms : MDL_K1_EXEC_TIMEOUT_MS;
    uint32_t elapsed = now_ms - g->last_feed_ms;
    if (elapsed >= limit) {
        return MDL_K1_ACT_KILL_WATCHDOG;
    }
    return MDL_K1_ACT_NONE;
}

const char *mdl_k1_mcause_name(uint32_t mcause)
{
    switch (mcause) {
    case 0:  return "inst_addr_misaligned";
    case 1:  return "inst_access_fault";
    case 2:  return "illegal_instruction";
    case 3:  return "breakpoint";
    case 4:  return "load_addr_misaligned";
    case 5:  return "load_access_fault";
    case 6:  return "store_addr_misaligned";
    case 7:  return "store_access_fault";
    case 8:  return "ecall_from_umode";
    case 11: return "ecall_from_mmode";
    case 0xFFFF0001u: return "watchdog_timeout";
    case 0xFFFF0002u: return "init_timeout";
    default: return "cpu_exception";
    }
}
