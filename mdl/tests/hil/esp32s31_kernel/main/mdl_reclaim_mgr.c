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
    mgr->stats.capacity = MDL_DEFERRED_RECLAIM_CAP;
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        mgr->entries[i].inst = MDL_INST_INVALID;
    }
}

bool mdl_reclaim_reserve(mdl_reclaim_mgr_t *mgr, mdl_reclaim_ticket_t *out_ticket)
{
    if (out_ticket != NULL) *out_ticket = MDL_RECLAIM_TICKET_INVALID;
    if (mgr == NULL || out_ticket == NULL) return false;

    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (!mgr->entries[i].active && !mgr->entries[i].reserved) {
            mdl_deferred_entry_t *e = &mgr->entries[i];
            memset(e, 0, sizeof(*e));
            e->reserved = true;
            e->inst = MDL_INST_INVALID;
            mgr->stats.reserved++;
            *out_ticket = (mdl_reclaim_ticket_t)i;
            return true;
        }
    }
    return false;
}

void mdl_reclaim_cancel_reserve(mdl_reclaim_mgr_t *mgr, mdl_reclaim_ticket_t ticket)
{
    if (mgr == NULL) return;
    if (ticket < 0 || (uint32_t)ticket >= MDL_DEFERRED_RECLAIM_CAP) return;
    mdl_deferred_entry_t *e = &mgr->entries[ticket];
    if (e->reserved && !e->active) {
        e->reserved = false;
        e->slot_obj = NULL;
        e->inst = MDL_INST_INVALID;
        if (mgr->stats.reserved > 0u) mgr->stats.reserved--;
    }
}

void mdl_reclaim_note_overflow(mdl_reclaim_mgr_t *mgr)
{
    if (mgr == NULL) return;
    mgr->stats.table_overflows++;
}

static void populate_active_entry(mdl_reclaim_mgr_t *mgr,
                                  mdl_deferred_entry_t *e,
                                  bool was_reserved,
                                  void *slot_obj,
                                  mdl_inst_id_t inst,
                                  const char *mod_name,
                                  bool keep_fault_state,
                                  bool free_obj,
                                  uint32_t now_ms)
{
    if (was_reserved && mgr->stats.reserved > 0u) {
        mgr->stats.reserved--;
    }
    memset(e, 0, sizeof(*e));
    e->active            = true;
    e->reserved          = false;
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
}

mdl_reclaim_outcome_t mdl_reclaim_retire_with_ticket(mdl_reclaim_mgr_t *mgr,
                                                     mdl_reclaim_ticket_t ticket,
                                                     void *slot_obj,
                                                     mdl_inst_id_t inst,
                                                     const char *mod_name,
                                                     bool force_kill,
                                                     bool keep_fault_state,
                                                     bool free_obj,
                                                     uint32_t now_ms)
{
    if (mgr == NULL || slot_obj == NULL) {
        mdl_reclaim_cancel_reserve(mgr, ticket);
        return MDL_RECLAIM_DONE_NOW;
    }

    /* Check if already tracked in DEFERRED_RECLAIM to avoid duplicate entries. */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && mgr->entries[i].slot_obj == slot_obj) {
            /* Caller detached this slot from s_slots[]: upgrade ownership to free_obj. */
            if (free_obj) {
                mgr->entries[i].free_obj = true;
                mgr->entries[i].keep_fault_state = false;
            }
            /* Release any redundant pre-reserved ticket back to FREE. */
            mdl_reclaim_cancel_reserve(mgr, ticket);
            return MDL_RECLAIM_DEFERRED_PENDING;
        }
    }

    bool stopped_cleanly = true;
    if (mgr->ops.try_stop_and_drain != NULL) {
        stopped_cleanly = mgr->ops.try_stop_and_drain(slot_obj, force_kill, mgr->ops.ctx);
    }

    if (stopped_cleanly) {
        /* Worker is guaranteed stopped AND queue drained/destroyed: release ticket & reclaim! */
        mdl_reclaim_cancel_reserve(mgr, ticket);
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
    if (ticket >= 0 && (uint32_t)ticket < MDL_DEFERRED_RECLAIM_CAP &&
        mgr->entries[ticket].reserved && !mgr->entries[ticket].active) {
        populate_active_entry(mgr, &mgr->entries[ticket], true,
                              slot_obj, inst, mod_name,
                              keep_fault_state, free_obj, now_ms);
        return MDL_RECLAIM_DEFERRED_PENDING;
    }

    /* Unreserved fallback: claim a strictly FREE entry (NEVER steal a RESERVED ticket!). */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (!mgr->entries[i].active && !mgr->entries[i].reserved) {
            populate_active_entry(mgr, &mgr->entries[i], false,
                                  slot_obj, inst, mod_name,
                                  keep_fault_state, free_obj, now_ms);
            return MDL_RECLAIM_DEFERRED_PENDING;
        }
    }

    mgr->stats.table_overflows++;
    return MDL_RECLAIM_TABLE_FULL;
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
    return mdl_reclaim_retire_with_ticket(mgr,
                                          MDL_RECLAIM_TICKET_INVALID,
                                          slot_obj,
                                          inst,
                                          mod_name,
                                          force_kill,
                                          keep_fault_state,
                                          free_obj,
                                          now_ms);
}

mdl_detach_outcome_t mdl_reclaim_detach_and_retire_slot(mdl_reclaim_mgr_t *mgr,
                                                        const mdl_slot_table_ops_t *tbl,
                                                        uint32_t idx,
                                                        void *slot_obj,
                                                        bool force_kill,
                                                        bool count_overflow,
                                                        uint32_t now_ms)
{
    if (mgr == NULL || tbl == NULL || slot_obj == NULL) return MDL_DETACH_DONE_NOW;

    mdl_inst_id_t inst = (tbl->get_inst != NULL) ? tbl->get_inst(slot_obj, tbl->ctx) : MDL_INST_INVALID;
    const char *name = (tbl->get_name != NULL) ? tbl->get_name(slot_obj, tbl->ctx) : "";

    /*
     * Case 1: Already owned by DEFERRED_RECLAIM (e.g., watchdog deferred with free_obj=false).
     * Zero new deferred entries needed -> safe to detach from s_slots[] and upgrade to free_obj=true.
     */
    if (mdl_reclaim_is_deferred_obj(mgr, slot_obj)) {
        if (tbl->set_retire_pending != NULL) tbl->set_retire_pending(slot_obj, false, tbl->ctx);
        if (tbl->detach_slot != NULL) tbl->detach_slot(idx, slot_obj, false, tbl->ctx);
        mdl_reclaim_outcome_t ro = mdl_reclaim_retire_with_ticket(
            mgr, MDL_RECLAIM_TICKET_INVALID, slot_obj, inst, name,
            force_kill, false, true, now_ms);
        return (ro == MDL_RECLAIM_DONE_NOW) ? MDL_DETACH_DONE_NOW : MDL_DETACH_QUEUED_DEFERRED;
    }

    /*
     * Case 2: Pre-reserve a deferred slot BEFORE detaching from s_slots[].
     * Guarantees slot_obj can NEVER become orphaned if stop_worker_task() returns false!
     */
    mdl_reclaim_ticket_t ticket = MDL_RECLAIM_TICKET_INVALID;
    if (mdl_reclaim_reserve(mgr, &ticket)) {
        if (tbl->set_retire_pending != NULL) tbl->set_retire_pending(slot_obj, false, tbl->ctx);
        if (tbl->detach_slot != NULL) tbl->detach_slot(idx, slot_obj, false, tbl->ctx);
        mdl_reclaim_outcome_t ro = mdl_reclaim_retire_with_ticket(
            mgr, ticket, slot_obj, inst, name,
            force_kill, false, true, now_ms);
        return (ro == MDL_RECLAIM_DONE_NOW) ? MDL_DETACH_DONE_NOW : MDL_DETACH_QUEUED_DEFERRED;
    }

    /*
     * Case 3: Deferred table is FULL. DO NOT detach from s_slots[] before verifying
     * immediate stop! Close the work-queue gate to block new senders, then try stop.
     */
    if (tbl->close_gate_only != NULL) tbl->close_gate_only(slot_obj, tbl->ctx);

    bool stopped_cleanly = true;
    if (mgr->ops.try_stop_and_drain != NULL) {
        stopped_cleanly = mgr->ops.try_stop_and_drain(slot_obj, force_kill, mgr->ops.ctx);
    }

    if (stopped_cleanly) {
        /* Worker stopped immediately: NO deferred table entry needed!
         * Detach from s_slots[] FIRST so GPIO/successor checks see slot empty, then reclaim & free. */
        if (tbl->set_retire_pending != NULL) tbl->set_retire_pending(slot_obj, false, tbl->ctx);
        if (tbl->detach_slot != NULL) tbl->detach_slot(idx, slot_obj, false, tbl->ctx);
        if (mgr->ops.reclaim_resources != NULL) {
            mgr->ops.reclaim_resources(slot_obj, false, mgr->ops.ctx);
        }
        if (mgr->ops.free_slot_obj != NULL) {
            mgr->ops.free_slot_obj(slot_obj, mgr->ops.ctx);
        }
        return MDL_DETACH_DONE_NOW;
    }

    /*
     * Worker is still alive AND deferred table is full:
     * Retain unique ownership in s_slots[idx] and mark retire_pending so Supervisor
     * retries it on every tick without ever losing the pointer or double-freeing.
     */
    if (tbl->set_retire_pending != NULL) tbl->set_retire_pending(slot_obj, true, tbl->ctx);
    if (count_overflow) {
        mdl_reclaim_note_overflow(mgr);
    }
    return MDL_DETACH_RETAINED_IN_SLOT;
}

static bool slot_table_has_active_name(const mdl_slot_table_ops_t *tbl, const char *name)
{
    if (tbl == NULL || name == NULL || name[0] == '\0') return false;
    if (tbl->get_slot != NULL) {
        for (uint32_t i = 0; i < tbl->max_slots; i++) {
            void *s = tbl->get_slot(i, tbl->ctx);
            if (s == NULL) continue;
            if (tbl->is_empty != NULL && tbl->is_empty(s, tbl->ctx)) continue;
            const char *sname = (tbl->get_name != NULL) ? tbl->get_name(s, tbl->ctx) : NULL;
            if (sname != NULL && strncmp(sname, name, 16u) == 0) {
                return true;
            }
        }
    }
    if (tbl->has_staging_name != NULL && tbl->has_staging_name(name, tbl->ctx)) {
        return true;
    }
    return false;
}

mdl_unload_result_t mdl_reclaim_unload_named(mdl_reclaim_mgr_t *mgr,
                                             const mdl_slot_table_ops_t *tbl,
                                             const char *name,
                                             uint32_t now_ms)
{
    if (mgr == NULL || tbl == NULL || tbl->get_slot == NULL || name == NULL || name[0] == '\0') {
        return MDL_UNLOAD_NOT_FOUND;
    }

    /*
     * K5.9-A1: Scan ALL slots (never early-return on first match) AND always
     * check deferred reclaim + staging for any remaining same-name generation.
     * Stopping a newer generation cleanly MUST NOT report MDL_UNLOAD_OK while
     * an older generation of the same name is still pending reclaim or retained.
     */
    bool matched_any_slot = false;
    bool any_retained_table_full = false;
    bool any_queued_deferred = false;

    for (uint32_t i = 0; i < tbl->max_slots; i++) {
        void *s = tbl->get_slot(i, tbl->ctx);
        if (s == NULL) continue;
        if (tbl->is_empty != NULL && tbl->is_empty(s, tbl->ctx)) continue;
        const char *sname = (tbl->get_name != NULL) ? tbl->get_name(s, tbl->ctx) : NULL;
        if (sname != NULL && strncmp(sname, name, 16u) == 0) {
            matched_any_slot = true;
            mdl_detach_outcome_t dout = mdl_reclaim_detach_and_retire_slot(
                mgr, tbl, i, s, false, true, now_ms);
            if (dout == MDL_DETACH_QUEUED_DEFERRED) {
                any_queued_deferred = true;
            } else if (dout == MDL_DETACH_RETAINED_IN_SLOT) {
                any_retained_table_full = true;
            }
        }
    }

    if (any_retained_table_full) {
        return MDL_UNLOAD_RETAINED_TABLE_FULL;
    }
    if (any_queued_deferred) {
        return MDL_UNLOAD_DEFERRED_PENDING;
    }
    if (mdl_reclaim_has_pending_name(mgr, name) || slot_table_has_active_name(tbl, name)) {
        return MDL_UNLOAD_ALREADY_DEFERRED;
    }
    if (matched_any_slot) {
        return MDL_UNLOAD_OK;
    }
    return MDL_UNLOAD_NOT_FOUND;
}

bool mdl_reclaim_unload_all(mdl_reclaim_mgr_t *mgr,
                            const mdl_slot_table_ops_t *tbl,
                            uint32_t now_ms,
                            mdl_unload_all_report_t *out_report)
{
    mdl_unload_all_report_t rep;
    memset(&rep, 0, sizeof(rep));

    if (mgr != NULL && tbl != NULL && tbl->get_slot != NULL) {
        for (uint32_t i = 0; i < tbl->max_slots; i++) {
            void *s = tbl->get_slot(i, tbl->ctx);
            if (s == NULL) continue;
            mdl_detach_outcome_t dout = mdl_reclaim_detach_and_retire_slot(
                mgr, tbl, i, s, false, true, now_ms);
            if (dout == MDL_DETACH_DONE_NOW) {
                rep.stopped_now++;
            } else if (dout == MDL_DETACH_QUEUED_DEFERRED) {
                rep.queued_deferred++;
            } else {
                rep.retained_in_slot++;
            }
        }

        for (uint32_t i = 0; i < tbl->max_slots; i++) {
            void *s = tbl->get_slot(i, tbl->ctx);
            if (s != NULL) {
                rep.total_retained++;
            }
        }
        if (tbl->has_staging_name != NULL && tbl->has_staging_name(NULL, tbl->ctx)) {
            rep.total_retained++;
        }
    }

    rep.total_pending = mdl_reclaim_pending_count(mgr);
    if (out_report != NULL) {
        *out_report = rep;
    }

    /* Success ONLY when zero slots remain in table AND zero instances remain pending! */
    return (rep.total_pending == 0u && rep.total_retained == 0u);
}

mdl_unload_forget_status_t mdl_reclaim_unload_and_forget(
    mdl_reclaim_mgr_t *mgr,
    const mdl_slot_table_ops_t *tbl,
    const mdl_persist_ops_t *persist,
    const char *name,
    bool forget_flag,
    uint32_t now_ms,
    mdl_unload_forget_report_t *out_report)
{
    mdl_unload_forget_report_t rep;
    memset(&rep, 0, sizeof(rep));
    rep.status = MDL_UF_ERR_INVALID_ARG;
    rep.ram_named_result = MDL_UNLOAD_NOT_FOUND;

    if (mgr == NULL || tbl == NULL) {
        if (out_report != NULL) *out_report = rep;
        return rep.status;
    }

    /* Rule 1: SAFE_BOOT / read-only persistence refuses --forget BEFORE any write or RAM mutation. */
    if (forget_flag) {
        if (persist == NULL || !persist->persist_write_allowed) {
            rep.status = MDL_UF_ERR_SAFE_BOOT_READ_ONLY;
            rep.ok = false;
            if (out_report != NULL) *out_report = rep;
            return rep.status;
        }
    }

    bool is_named = (name != NULL && name[0] != '\0');
    if (is_named) {
        rep.ram_unload_attempted = true;
        mdl_unload_result_t r = mdl_reclaim_unload_named(mgr, tbl, name, now_ms);
        rep.ram_named_result = r;

        switch (r) {
        case MDL_UNLOAD_OK:
            /* Defense-in-depth: never report OK or erase Flash if any same-name
             * generation still resides in DEFERRED_RECLAIM, active slots, or staging. */
            if (mdl_reclaim_has_pending_name(mgr, name) || slot_table_has_active_name(tbl, name)) {
                rep.ram_named_result = MDL_UNLOAD_ALREADY_DEFERRED;
                rep.status = MDL_UF_ERR_RAM_ALREADY_DEFERRED;
                rep.ok = false;
                break;
            }
            if (!forget_flag) {
                rep.status = MDL_UF_OK;
                rep.ok = true;
            } else if (persist->has_persisted_named != NULL &&
                       !persist->has_persisted_named(name, persist->ctx)) {
                /* RAM unloaded cleanly and target was not persisted in Flash: zero Flash writes needed. */
                rep.status = MDL_UF_OK;
                rep.ok = true;
            } else if (persist->remove_named == NULL) {
                rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
                rep.ok = false;
            } else {
                rep.persist_write_called = true;
                bool fok = persist->remove_named(name, persist->ctx);
                if (fok) {
                    if (persist->clear_persisted_flags != NULL) {
                        persist->clear_persisted_flags(name, persist->ctx);
                    }
                    rep.persist_erased = true;
                    rep.status = MDL_UF_OK;
                    rep.ok = true;
                } else {
                    rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
                    rep.ok = false;
                }
            }
            break;

        case MDL_UNLOAD_DEFERRED_PENDING:
            /* Worker still active in DEFERRED_RECLAIM -> FORBIDDEN to erase persisted Flash copy! */
            rep.status = MDL_UF_ERR_RAM_DEFERRED_PENDING;
            rep.ok = false;
            break;

        case MDL_UNLOAD_RETAINED_TABLE_FULL:
            /* Worker still active & retained in-slot -> FORBIDDEN to erase persisted Flash copy! */
            rep.status = MDL_UF_ERR_RAM_RETAINED_TABLE_FULL;
            rep.ok = false;
            break;

        case MDL_UNLOAD_ALREADY_DEFERRED:
            /* Previously detached worker still pending reclaim -> FORBIDDEN to erase Flash copy! */
            rep.status = MDL_UF_ERR_RAM_ALREADY_DEFERRED;
            rep.ok = false;
            break;

        case MDL_UNLOAD_NOT_FOUND:
        default:
            /* Defense-in-depth: never treat as persist-only if any same-name instance remains. */
            if (mdl_reclaim_has_pending_name(mgr, name) || slot_table_has_active_name(tbl, name)) {
                rep.ram_named_result = MDL_UNLOAD_ALREADY_DEFERRED;
                rep.status = MDL_UF_ERR_RAM_ALREADY_DEFERRED;
                rep.ok = false;
                break;
            }
            /* Not loaded and not deferred in RAM. */
            if (forget_flag &&
                persist->has_persisted_named != NULL &&
                persist->has_persisted_named(name, persist->ctx)) {
                /* Persisted-only module (no running or deferred RAM instance): erase Flash copy. */
                if (persist->remove_named == NULL) {
                    rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
                    rep.ok = false;
                } else {
                    rep.persist_write_called = true;
                    bool fok = persist->remove_named(name, persist->ctx);
                    if (fok) {
                        if (persist->clear_persisted_flags != NULL) {
                            persist->clear_persisted_flags(name, persist->ctx);
                        }
                        rep.persist_erased = true;
                        rep.status = MDL_UF_OK_PERSIST_ONLY_FORGOTTEN;
                        rep.ok = true;
                    } else {
                        rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
                        rep.ok = false;
                    }
                }
            } else {
                /* Absent in RAM, absent in deferred reclaim, and absent in Flash -> 0 writes, NOT_FOUND. */
                rep.status = MDL_UF_ERR_NOT_FOUND;
                rep.ok = false;
            }
            break;
        }
    } else {
        /* Unload ALL (name empty/NULL) */
        rep.ram_unload_attempted = true;
        bool all_clear = mdl_reclaim_unload_all(mgr, tbl, now_ms, &rep.ram_all_report);
        if (!all_clear) {
            /* Pending or retained RAM instances remain -> FORBIDDEN to wipe persisted store! */
            rep.status = MDL_UF_ERR_RAM_ALL_INCOMPLETE;
            rep.ok = false;
        } else if (!forget_flag) {
            rep.status = MDL_UF_OK;
            rep.ok = true;
        } else if (persist->forget_all == NULL) {
            rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
            rep.ok = false;
        } else {
            rep.persist_write_called = true;
            bool fok = persist->forget_all(persist->ctx);
            if (fok) {
                if (persist->clear_persisted_flags != NULL) {
                    persist->clear_persisted_flags(NULL, persist->ctx);
                }
                rep.persist_erased = true;
                rep.status = MDL_UF_OK;
                rep.ok = true;
            } else {
                rep.status = MDL_UF_ERR_PERSIST_ERASE_FAILED;
                rep.ok = false;
            }
        }
    }

    if (out_report != NULL) *out_report = rep;
    return rep.status;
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
            e->reserved = false;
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

uint32_t mdl_reclaim_supervisor_retry_in_slot(mdl_reclaim_mgr_t *mgr,
                                              const mdl_slot_table_ops_t *tbl,
                                              uint32_t now_ms,
                                              uint32_t *out_promoted_to_deferred,
                                              uint32_t *out_still_retained)
{
    uint32_t completed = 0u;
    uint32_t promoted = 0u;
    uint32_t retained = 0u;

    if (mgr != NULL && tbl != NULL && tbl->get_slot != NULL && tbl->is_retire_pending != NULL) {
        for (uint32_t i = 0; i < tbl->max_slots; i++) {
            void *s = tbl->get_slot(i, tbl->ctx);
            if (s == NULL || !tbl->is_retire_pending(s, tbl->ctx)) continue;

            mdl_detach_outcome_t dout = mdl_reclaim_detach_and_retire_slot(
                mgr, tbl, i, s, true, false, now_ms);
            if (dout == MDL_DETACH_DONE_NOW) {
                completed++;
            } else if (dout == MDL_DETACH_QUEUED_DEFERRED) {
                promoted++;
            } else {
                retained++;
            }
        }
    }

    if (out_promoted_to_deferred != NULL) *out_promoted_to_deferred = promoted;
    if (out_still_retained != NULL) *out_still_retained = retained;
    return completed;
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

bool mdl_reclaim_is_deferred_obj(const mdl_reclaim_mgr_t *mgr, const void *slot_obj)
{
    if (mgr == NULL || slot_obj == NULL) return false;
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && mgr->entries[i].slot_obj == slot_obj) {
            return true;
        }
    }
    return false;
}

bool mdl_reclaim_has_pending_name(const mdl_reclaim_mgr_t *mgr, const char *mod_name)
{
    if (mgr == NULL || mod_name == NULL || mod_name[0] == '\0') return false;
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && strncmp(mgr->entries[i].mod_name, mod_name, 16u) == 0) {
            return true;
        }
    }
    return false;
}

uint32_t mdl_reclaim_pending_count(const mdl_reclaim_mgr_t *mgr)
{
    if (mgr == NULL) return 0u;
    return mgr->stats.pending;
}

uint32_t mdl_reclaim_free_slots(const mdl_reclaim_mgr_t *mgr)
{
    if (mgr == NULL) return 0u;
    uint32_t used = mgr->stats.pending + mgr->stats.reserved;
    return (used < MDL_DEFERRED_RECLAIM_CAP) ? (MDL_DEFERRED_RECLAIM_CAP - used) : 0u;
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
