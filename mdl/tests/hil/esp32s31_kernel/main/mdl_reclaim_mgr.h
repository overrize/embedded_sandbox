#ifndef MDL_RECLAIM_MGR_H
#define MDL_RECLAIM_MGR_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_instance.h"

/*
 * K5.7-C / K5.8-A Unified Deferred Resource Reclaim & Ownership Manager.
 *
 * P0 Memory-Safety & Ownership Invariants:
 *   1. When stop_worker_task() returns false (worker still holds a host mutex
 *      past the kill-wait window, or in-flight senders have not drained), the
 *      module worker task may STILL BE EXECUTING!
 *      - NEVER free exec_block, module allocs[], task stack, work_q, done_sem,
 *        active RPC slots, or the slot struct itself while the worker is alive.
 *   2. Every live instance MUST ALWAYS have a unique, traceable, bounded owner:
 *      either the active slot table (s_slots[]), the staging table
 *      (s_staging_slots[]), or an ACTIVE entry in this deferred reclaim table.
 *   3. No caller may detach a live instance from s_slots[] / s_staging_slots[]
 *      unless either:
 *        (a) the instance is ALREADY owned by this table, OR
 *        (b) the caller holds a valid pre-reserved ticket (mdl_reclaim_reserve)
 *            guaranteeing an entry if stop fails, OR
 *        (c) stop_worker_task() has ALREADY succeeded (immediate DONE_NOW).
 *      If the deferred table is full during unload and the worker is still
 *      alive, the instance MUST remain in s_slots[] marked retire_pending so
 *      Supervisor retries it every tick until resources are reclaimed once.
 *   4. Unload-all MUST NEVER report success while ANY instance remains pending
 *      in this table OR retained in-slot with retire_pending.
 */

#ifndef MDL_DEFERRED_RECLAIM_CAP
#define MDL_DEFERRED_RECLAIM_CAP 32u
#endif

#define MDL_RECLAIM_TICKET_INVALID ((mdl_reclaim_ticket_t)-1)

typedef int32_t mdl_reclaim_ticket_t;

typedef enum {
    MDL_RECLAIM_DONE_NOW         = 0,  /* Worker stopped & all resources reclaimed immediately */
    MDL_RECLAIM_DEFERRED_PENDING = 1,  /* Worker still alive; tracked in table for supervisor retry */
    MDL_RECLAIM_TABLE_FULL       = -1, /* Deferred table full; caller retains ownership! */
} mdl_reclaim_outcome_t;

typedef enum {
    MDL_DETACH_DONE_NOW         = 0, /* Stopped, detached, reclaimed & freed immediately */
    MDL_DETACH_QUEUED_DEFERRED  = 1, /* Detached from slot table & owned by DEFERRED_RECLAIM table */
    MDL_DETACH_RETAINED_IN_SLOT = 2, /* Table full & worker still alive; retained in slot table for retry */
} mdl_detach_outcome_t;

typedef enum {
    MDL_UNLOAD_OK                  = 0, /* Stopped, reclaimed & freed immediately */
    MDL_UNLOAD_DEFERRED_PENDING    = 1, /* Detached & queued in DEFERRED_RECLAIM table */
    MDL_UNLOAD_RETAINED_TABLE_FULL = 2, /* Table full; retained in slot table for supervisor retry */
    MDL_UNLOAD_ALREADY_DEFERRED    = 3, /* Already detached earlier & still pending in DEFERRED_RECLAIM */
    MDL_UNLOAD_NOT_FOUND           = 4, /* No loaded or deferred module with this name */
} mdl_unload_result_t;

typedef struct {
    uint32_t stopped_now;      /* Slots stopped & freed during this unload-all call */
    uint32_t queued_deferred;  /* Slots moved into DEFERRED_RECLAIM during this call */
    uint32_t retained_in_slot; /* Slots kept in-slot (table full) during this call */
    uint32_t total_pending;    /* Global pending count in DEFERRED_RECLAIM after this call */
    uint32_t total_retained;   /* Global in-slot retire_pending count after this call */
} mdl_unload_all_report_t;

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

/*
 * Portable adapter to the kernel's slot table so that real caller ownership
 * decisions (named unload, unload-all, table-full in-slot retention, and
 * supervisor in-slot retries) execute the exact same production code on both
 * ESP32-S31 and PC low-capacity host tests.
 */
typedef struct {
    uint32_t max_slots;
    void          *(*get_slot)(uint32_t idx, void *ctx);
    mdl_inst_id_t  (*get_inst)(void *slot_obj, void *ctx);
    const char    *(*get_name)(void *slot_obj, void *ctx);
    bool           (*is_empty)(void *slot_obj, void *ctx);
    bool           (*is_retire_pending)(void *slot_obj, void *ctx);
    void           (*set_retire_pending)(void *slot_obj, bool pending, void *ctx);
    /* Close work-queue gate ONLY while keeping slot_obj uniquely owned by s_slots[idx]. */
    void           (*close_gate_only)(void *slot_obj, void *ctx);
    /* Atomically remove slot_obj from s_slots[idx] (or s_staging_slots[idx]) and close gate. */
    void           (*detach_slot)(uint32_t idx, void *slot_obj, bool is_staging, void *ctx);
    /* Optional: true if an in-flight staging instance matches name (or any staging if name==NULL/""). */
    bool           (*has_staging_name)(const char *name, void *ctx);
    void          *ctx;
} mdl_slot_table_ops_t;

typedef struct {
    bool          active;
    bool          reserved;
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
    uint32_t reserved;
    uint32_t capacity;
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
 * Pre-reserve a deferred reclaim entry BEFORE any irreversible operation
 * (e.g. starting a staging worker, committing a hot-swap, or detaching a slot).
 * Returns true and outputs a valid ticket, or false if capacity is exhausted.
 * Does NOT increment table_overflows on its own; callers call
 * mdl_reclaim_note_overflow() when an operation is actually rejected/retained.
 */
bool mdl_reclaim_reserve(mdl_reclaim_mgr_t *mgr, mdl_reclaim_ticket_t *out_ticket);
void mdl_reclaim_cancel_reserve(mdl_reclaim_mgr_t *mgr, mdl_reclaim_ticket_t ticket);
void mdl_reclaim_note_overflow(mdl_reclaim_mgr_t *mgr);

/*
 * Retire an instance using an optional pre-reserved ticket.
 * Any valid ticket passed in is ALWAYS consumed (converted to ACTIVE if stop
 * fails, or cancelled back to FREE if stop succeeds or the object is already
 * tracked in the table). When a valid ticket is supplied, TABLE_FULL is
 * mathematically impossible.
 */
mdl_reclaim_outcome_t mdl_reclaim_retire_with_ticket(mdl_reclaim_mgr_t *mgr,
                                                     mdl_reclaim_ticket_t ticket,
                                                     void *slot_obj,
                                                     mdl_inst_id_t inst,
                                                     const char *mod_name,
                                                     bool force_kill,
                                                     bool keep_fault_state,
                                                     bool free_obj,
                                                     uint32_t now_ms);

/*
 * Unreserved retirement entrypoint (used by in-slot watchdog/fault paths where
 * slot_obj remains in s_slots[] if TABLE_FULL is returned).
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
 * Production slot-table ownership transfer & unload/supervisor coordinators.
 */
mdl_detach_outcome_t mdl_reclaim_detach_and_retire_slot(mdl_reclaim_mgr_t *mgr,
                                                        const mdl_slot_table_ops_t *tbl,
                                                        uint32_t idx,
                                                        void *slot_obj,
                                                        bool force_kill,
                                                        bool count_overflow,
                                                        uint32_t now_ms);

mdl_unload_result_t mdl_reclaim_unload_named(mdl_reclaim_mgr_t *mgr,
                                             const mdl_slot_table_ops_t *tbl,
                                             const char *name,
                                             uint32_t now_ms);

/*
 * Unload every slot in tbl. Returns true ONLY when all slots are detached/freed
 * AND global deferred pending == 0 AND global in-slot retained == 0.
 */
bool mdl_reclaim_unload_all(mdl_reclaim_mgr_t *mgr,
                            const mdl_slot_table_ops_t *tbl,
                            uint32_t now_ms,
                            mdl_unload_all_report_t *out_report);

/*
 * K5.9-A Production Unload + Forget Decision Coordinator.
 *
 * Guarantees (using strictly typed status codes, ZERO error-string matching):
 *   1. If forget_flag && !persist_write_allowed (SAFE_BOOT / RO):
 *      fails immediately with MDL_UF_ERR_SAFE_BOOT_READ_ONLY and ZERO Flash write calls.
 *   2. If RAM unload is deferred/retained/incomplete (named or all):
 *      NEVER invokes remove_named() or forget_all() (ZERO Flash write calls);
 *      persisted apps remain untouched.
 *   3. Named persist-only (absent in RAM & deferred table, present in Flash):
 *      erases Flash only when has_persisted_named() is true; if absent everywhere,
 *      fails with MDL_UF_ERR_NOT_FOUND and ZERO Flash write calls.
 *   4. Flash erase failure propagates MDL_UF_ERR_PERSIST_ERASE_FAILED (ok=false).
 */
typedef struct {
    bool  persist_write_allowed;
    bool (*has_persisted_named)(const char *name, void *ctx);
    bool (*remove_named)(const char *name, void *ctx);
    bool (*forget_all)(void *ctx);
    void (*clear_persisted_flags)(const char *name, void *ctx);
    void *ctx;
} mdl_persist_ops_t;

typedef enum {
    MDL_UF_OK                          = 0,
    MDL_UF_OK_PERSIST_ONLY_FORGOTTEN   = 1,
    MDL_UF_ERR_SAFE_BOOT_READ_ONLY     = 2,
    MDL_UF_ERR_RAM_DEFERRED_PENDING    = 3,
    MDL_UF_ERR_RAM_RETAINED_TABLE_FULL = 4,
    MDL_UF_ERR_RAM_ALREADY_DEFERRED    = 5,
    MDL_UF_ERR_RAM_ALL_INCOMPLETE      = 6,
    MDL_UF_ERR_NOT_FOUND               = 7,
    MDL_UF_ERR_PERSIST_ERASE_FAILED    = 8,
    MDL_UF_ERR_INVALID_ARG             = 9,
} mdl_unload_forget_status_t;

typedef struct {
    mdl_unload_forget_status_t status;
    bool                       ok;
    bool                       ram_unload_attempted;
    mdl_unload_result_t        ram_named_result;
    mdl_unload_all_report_t    ram_all_report;
    bool                       persist_write_called;
    bool                       persist_erased;
} mdl_unload_forget_report_t;

mdl_unload_forget_status_t mdl_reclaim_unload_and_forget(
    mdl_reclaim_mgr_t *mgr,
    const mdl_slot_table_ops_t *tbl,
    const mdl_persist_ops_t *persist,
    const char *name,
    bool forget_flag,
    uint32_t now_ms,
    mdl_unload_forget_report_t *out_report);

/*
 * Invoked periodically by the Supervisor task. Retries safe stop + full reclaim
 * for every ACTIVE DEFERRED_RECLAIM instance. Returns number completed this tick.
 */
uint32_t mdl_reclaim_supervisor_tick(mdl_reclaim_mgr_t *mgr, uint32_t now_ms);

/*
 * Invoked by the Supervisor task after mdl_reclaim_supervisor_tick() to retry
 * any instances that were retained in s_slots[] (retire_pending == true) due
 * to table-full saturation during unload.
 * Returns number of in-slot instances completed & freed this tick.
 */
uint32_t mdl_reclaim_supervisor_retry_in_slot(mdl_reclaim_mgr_t *mgr,
                                              const mdl_slot_table_ops_t *tbl,
                                              uint32_t now_ms,
                                              uint32_t *out_promoted_to_deferred,
                                              uint32_t *out_still_retained);

/* Query helpers */
bool     mdl_reclaim_is_deferred(const mdl_reclaim_mgr_t *mgr, mdl_inst_id_t inst);
bool     mdl_reclaim_is_deferred_obj(const mdl_reclaim_mgr_t *mgr, const void *slot_obj);
bool     mdl_reclaim_has_pending_name(const mdl_reclaim_mgr_t *mgr, const char *mod_name);
uint32_t mdl_reclaim_pending_count(const mdl_reclaim_mgr_t *mgr);
uint32_t mdl_reclaim_free_slots(const mdl_reclaim_mgr_t *mgr);

/* Snapshot counters & active deferred entries for JSON/console diagnostics. */
void mdl_reclaim_get_stats(const mdl_reclaim_mgr_t *mgr, mdl_reclaim_stats_t *out_stats);
uint32_t mdl_reclaim_list_deferred(const mdl_reclaim_mgr_t *mgr,
                                   mdl_deferred_entry_t *out_arr,
                                   uint32_t max_out);

#endif /* MDL_RECLAIM_MGR_H */
