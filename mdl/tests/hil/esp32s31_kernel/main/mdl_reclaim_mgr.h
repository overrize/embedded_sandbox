#ifndef MDL_RECLAIM_MGR_H
#define MDL_RECLAIM_MGR_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_instance.h"

/*
 * K5.7-C Unified Deferred Resource Reclaim Manager (DEFERRED_RECLAIM).
 *
 * P0 Memory-Safety Invariant:
 *   When stop_worker_task() returns false (e.g. worker still holds a host mutex
 *   past the kill-wait window, or in-flight senders have not drained), the module
 *   worker task may STILL BE EXECUTING!
 *   Therefore:
 *     - NEVER free exec_block, module allocs[], task stack, work_q, done_sem,
 *       active RPC slots, or the slot struct itself while the worker is alive.
 *     - NEVER report unload as succeeded early.
 *     - NEVER silently drop/forget an un-reclaimed instance.
 *   Instead, transition the instance into MDL_RECLAIM_DEFERRED inside this host-
 *   managed table so the Supervisor retries safe termination on every tick and
 *   performs full resource reclaim ONLY after worker stop + queue drain succeed.
 */

#ifndef MDL_DEFERRED_RECLAIM_CAP
#define MDL_DEFERRED_RECLAIM_CAP 32u
#endif

typedef enum {
    MDL_RECLAIM_DONE_NOW         = 0, /* Worker stopped & all resources reclaimed immediately */
    MDL_RECLAIM_DEFERRED_PENDING = 1, /* Worker still alive; tracked for supervisor retry */
    MDL_RECLAIM_TABLE_FULL       = -1,/* Deferred table full (exposed loudly as critical fault) */
} mdl_reclaim_outcome_t;

typedef struct {
    /* Attempt safe stop + sender drain + queue destroy.
     * MUST return true ONLY when worker is guaranteed stopped AND queue destroyed. */
    bool (*try_stop_and_drain)(void *slot_obj, bool force_kill, void *ctx);
    /* Reclaim exec_block, allocs, services, IRQs, bus, RPCs. Called ONLY after stop==true! */
    void (*reclaim_resources)(void *slot_obj, bool keep_fault_state, void *ctx);
    /* Free slot_obj container itself (when free_obj==true). Called ONLY after reclaim! */
    void (*free_slot_obj)(void *slot_obj, void *ctx);
    void *ctx;
} mdl_reclaim_ops_t;

typedef struct {
    bool          active;
    void         *slot_obj;
    mdl_inst_id_t inst;
    char          mod_name[16];
    bool          keep_fault_state;
    bool          free_obj;
    uint32_t      first_deferred_ms;
    uint32_t      last_retry_ms;
    uint32_t      retry_count;
} mdl_deferred_entry_t;

typedef struct {
    uint32_t pending;
    uint32_t total_deferred;
    uint32_t total_recovered;
    uint32_t table_overflows;
} mdl_reclaim_stats_t;

typedef struct {
    mdl_deferred_entry_t entries[MDL_DEFERRED_RECLAIM_CAP];
    mdl_reclaim_ops_t    ops;
    mdl_reclaim_stats_t  stats;
} mdl_reclaim_mgr_t;

void mdl_reclaim_mgr_init(mdl_reclaim_mgr_t *mgr, const mdl_reclaim_ops_t *ops);

/*
 * Unified retirement entrypoint used by ALL shutdown paths (init_fail, persist_fail,
 * hot-swap RETIRE_OLD, unload, watchdog kill, fault reclaim).
 */
mdl_reclaim_outcome_t mdl_reclaim_retire(mdl_reclaim_mgr_t *mgr,
                                         void *slot_obj,
                                         mdl_inst_id_t inst,
                                         const char *mod_name,
                                         bool force_kill,
                                         bool keep_fault_state,
                                         bool free_obj,
                                         uint32_t now_ms);

/*
 * Invoked periodically by the Supervisor task. Retries safe stop + full reclaim
 * for every DEFERRED_RECLAIM instance. Returns number of instances completed this tick.
 */
uint32_t mdl_reclaim_supervisor_tick(mdl_reclaim_mgr_t *mgr, uint32_t now_ms);

/* Query whether a specific instance is currently waiting in DEFERRED_RECLAIM. */
bool mdl_reclaim_is_deferred(const mdl_reclaim_mgr_t *mgr, mdl_inst_id_t inst);

/* Snapshot counters & active deferred entries for JSON/console diagnostics. */
void mdl_reclaim_get_stats(const mdl_reclaim_mgr_t *mgr, mdl_reclaim_stats_t *out_stats);
uint32_t mdl_reclaim_list_deferred(const mdl_reclaim_mgr_t *mgr,
                                   mdl_deferred_entry_t *out_arr,
                                   uint32_t max_out);

#endif /* MDL_RECLAIM_MGR_H */
