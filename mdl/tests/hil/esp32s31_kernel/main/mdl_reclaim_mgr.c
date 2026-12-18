#include "mdl_reclaim_mgr.h"

#include <stdio.h>
#include <string.h>

void mdl_reclaim_mgr_init(mdl_reclaim_mgr_t *mgr, const mdl_reclaim_ops_t *ops)
{
    if (mgr == NULL) return;
    memset(mgr, 0, sizeof(*mgr));
    if (ops != NULL) {
        mgr->ops = *ops;
    }
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        mgr->entries[i].inst = MDL_INST_INVALID;
    }
}

mdl_reclaim_outcome_t mdl_reclaim_retire(mdl_reclaim_mgr_t *mgr,
                                         void *slot_obj,
                                         mdl_inst_id_t inst,
                                         const char *mod_name,
                                         bool force_kill,
                                         bool keep_fault_state,
                                         bool free_obj,
                                         uint32_t now_ms)
{
    if (mgr == NULL || slot_obj == NULL) return MDL_RECLAIM_DONE_NOW;

    /* Check if already tracked in DEFERRED_RECLAIM to avoid duplicate entries. */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && mgr->entries[i].slot_obj == slot_obj) {
            /* If the caller detached this slot from s_slots[], upgrade ownership to free_obj. */
            if (free_obj) {
                mgr->entries[i].free_obj = true;
                mgr->entries[i].keep_fault_state = false;
            }
            return MDL_RECLAIM_DEFERRED_PENDING;
        }
    }

    bool stopped_cleanly = true;
    if (mgr->ops.try_stop_and_drain != NULL) {
        stopped_cleanly = mgr->ops.try_stop_and_drain(slot_obj, force_kill, mgr->ops.ctx);
    }

    if (stopped_cleanly) {
        /* Worker is guaranteed stopped AND queue drained/destroyed: safe to reclaim! */
        if (mgr->ops.reclaim_resources != NULL) {
            mgr->ops.reclaim_resources(slot_obj, keep_fault_state, mgr->ops.ctx);
        }
        if (free_obj && mgr->ops.free_slot_obj != NULL) {
            mgr->ops.free_slot_obj(slot_obj, mgr->ops.ctx);
        }
        return MDL_RECLAIM_DONE_NOW;
    }

    /*
     * P0 SAFETY RULE: Worker is STILL ALIVE (or senders not drained).
     * DO NOT call reclaim_resources() or free_slot_obj()!
     * Keep exec_block, allocs[], task stack, and queue intact and enqueue for Supervisor.
     */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (!mgr->entries[i].active) {
            mdl_deferred_entry_t *e = &mgr->entries[i];
            memset(e, 0, sizeof(*e));
            e->active            = true;
            e->slot_obj          = slot_obj;
            e->inst              = inst;
            e->keep_fault_state  = keep_fault_state;
            e->free_obj          = free_obj;
            e->first_deferred_ms = now_ms;
            e->last_retry_ms     = now_ms;
            e->retry_count       = 0u;
            if (mod_name != NULL) {
                snprintf(e->mod_name, sizeof(e->mod_name), "%.15s", mod_name);
            }
            mgr->stats.pending++;
            mgr->stats.total_deferred++;
            return MDL_RECLAIM_DEFERRED_PENDING;
        }
    }

    mgr->stats.table_overflows++;
    return MDL_RECLAIM_TABLE_FULL;
}

uint32_t mdl_reclaim_supervisor_tick(mdl_reclaim_mgr_t *mgr, uint32_t now_ms)
{
    if (mgr == NULL) return 0u;
    uint32_t recovered = 0u;

    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        mdl_deferred_entry_t *e = &mgr->entries[i];
        if (!e->active) continue;

        e->last_retry_ms = now_ms;
        e->retry_count++;

        bool stopped_cleanly = true;
        if (mgr->ops.try_stop_and_drain != NULL) {
            stopped_cleanly = mgr->ops.try_stop_and_drain(e->slot_obj, true, mgr->ops.ctx);
        }
        if (stopped_cleanly) {
            void *obj = e->slot_obj;
            bool keep_fault = e->keep_fault_state;
            bool do_free = e->free_obj;

            e->active = false;
            e->slot_obj = NULL;
            e->inst = MDL_INST_INVALID;
            if (mgr->stats.pending > 0u) mgr->stats.pending--;
            mgr->stats.total_recovered++;

            if (mgr->ops.reclaim_resources != NULL) {
                mgr->ops.reclaim_resources(obj, keep_fault, mgr->ops.ctx);
            }
            if (do_free && mgr->ops.free_slot_obj != NULL) {
                mgr->ops.free_slot_obj(obj, mgr->ops.ctx);
            }
            recovered++;
        }
    }

    return recovered;
}

bool mdl_reclaim_is_deferred(const mdl_reclaim_mgr_t *mgr, mdl_inst_id_t inst)
{
    if (mgr == NULL || !mdl_inst_is_valid(inst)) return false;
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && mdl_inst_eq(mgr->entries[i].inst, inst)) {
            return true;
        }
    }
    return false;
}

void mdl_reclaim_get_stats(const mdl_reclaim_mgr_t *mgr, mdl_reclaim_stats_t *out_stats)
{
    if (mgr == NULL || out_stats == NULL) return;
    *out_stats = mgr->stats;
}

uint32_t mdl_reclaim_list_deferred(const mdl_reclaim_mgr_t *mgr,
                                   mdl_deferred_entry_t *out_arr,
                                   uint32_t max_out)
{
    if (mgr == NULL || out_arr == NULL || max_out == 0u) return 0u;
    uint32_t n = 0u;
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP && n < max_out; i++) {
        if (mgr->entries[i].active) {
            out_arr[n++] = mgr->entries[i];
        }
    }
    return n;
}
