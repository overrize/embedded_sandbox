#ifndef MDL_K1_LIFECYCLE_H
#define MDL_K1_LIFECYCLE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_instance.h"

/* Portable K1/K5.3 module lifecycle, watchdog policy & 4-way trap classification core.
 * Compiles cleanly both inside ESP-IDF (esp32s31_kernel) and natively on host
 * for deterministic unit testing (MOCK_PASS).
 *
 * Security model note (RV32 ESP32-S31):
 *   Explicitly classified as TRUSTED NATIVE PLUGIN mode (NO PMP hardware write-isolation).
 *   Only synchronous traps proven to originate strictly inside module .text while
 *   outside any host syscall or host critical lock are eligible for trampoline recovery.
 */

#define MDL_K1_INIT_TIMEOUT_MS    2000u
#define MDL_K1_EXEC_TIMEOUT_MS    3000u
#define MDL_K1_SUPERVISOR_TICK_MS 100u

#ifndef MDL_K1_TRAP_TABLE_CAP
#define MDL_K1_TRAP_TABLE_CAP 64u
#endif

typedef enum {
    MDL_K1_ACT_NONE = 0,
    MDL_K1_ACT_KILL_WATCHDOG,
    MDL_K1_ACT_RECLAIM_FAULTED,
} mdl_k1_action_t;

typedef enum {
    MDL_PHASE_IDLE            = 0,
    MDL_PHASE_MODULE_CODE     = 1,
    MDL_PHASE_HOST_SYSCALL    = 2,
    MDL_PHASE_KERNEL_CRITICAL = 3,
} mdl_exec_phase_t;

typedef enum {
    MDL_TRAP_MODULE_CODE  = 0, /* Fault strictly inside module .text, safe for trampoline */
    MDL_TRAP_HOST_SERVICE = 1, /* Fault in module task during host syscall / critical lock / host PC */
    MDL_TRAP_SYSTEM       = 2, /* Fault in ISR, non-module host task, or async interrupt mcause */
    MDL_TRAP_UNKNOWN      = 3, /* Generation mismatch, invalid bounds, IDLE phase, etc. */
} mdl_trap_class_t;

typedef struct {
    bool     occupied;
    bool     running_work;      /* True while inside module_init / cmd / event */
    bool     parked;            /* True while legitimately sleeping (delay_ms / queue wait) */
    bool     faulted;           /* Set by trap handler or watchdog */
    bool     reclaimed;         /* Set once supervisor reclaimed all resources */
    uint32_t parked_until_ms;   /* 0xFFFFFFFF = parked indefinitely (event loop wait) */
    uint32_t work_start_ms;     /* Uptime when current execution slice started */
    uint32_t last_feed_ms;      /* Last explicit watchdog_feed() or wake-up */
    uint32_t exec_timeout_ms;   /* Timeout threshold (default MDL_K1_EXEC_TIMEOUT_MS) */
    uint32_t fault_mcause;
    uint32_t fault_mepc;
    uint32_t fault_mtval;
    uint32_t fault_text_offset;
    char     fault_reason[48];
} mdl_k1_slot_guard_t;

typedef struct {
    volatile bool             armed;
    mdl_inst_id_t             inst;
    void *volatile            task_handle;
    volatile uintptr_t        text_lo;
    volatile uintptr_t        text_hi;
    volatile mdl_exec_phase_t phase;
    volatile uint32_t         host_critical_depth;
} mdl_k1_trap_entry_t;

typedef struct {
    mdl_k1_trap_entry_t entries[MDL_K1_TRAP_TABLE_CAP];
} mdl_k1_trap_table_t;

typedef struct {
    bool               in_isr;
    void              *current_task;
    /* Expected live generation for current_task (0 if unknown/untracked by caller). */
    uint32_t           expected_generation;
    uint32_t           mcause;
    uintptr_t          mepc;
    uintptr_t          mtval;
} mdl_k1_trap_ctx_t;

typedef struct {
    mdl_trap_class_t   trap_class;
    bool               can_recover_by_trampoline;
    mdl_inst_id_t      matched_inst;
    int32_t            entry_index;
    const char        *reason;
} mdl_k1_trap_decision_t;

void mdl_k1_guard_reset(mdl_k1_slot_guard_t *g, uint32_t timeout_ms);
void mdl_k1_guard_work_begin(mdl_k1_slot_guard_t *g, uint32_t now_ms);
void mdl_k1_guard_work_end(mdl_k1_slot_guard_t *g, uint32_t now_ms);
void mdl_k1_guard_feed(mdl_k1_slot_guard_t *g, uint32_t now_ms);
void mdl_k1_guard_park(mdl_k1_slot_guard_t *g, uint32_t now_ms, uint32_t duration_ms);
void mdl_k1_guard_unpark(mdl_k1_slot_guard_t *g, uint32_t now_ms);
void mdl_k1_guard_mark_fault(mdl_k1_slot_guard_t *g,
                             uint32_t mcause,
                             uint32_t mepc,
                             uint32_t mtval,
                             uintptr_t text_lo,
                             uintptr_t text_hi,
                             const char *reason);

/* Evaluated periodically by the Supervisor task. Pure function of guard state + now_ms. */
mdl_k1_action_t mdl_k1_supervisor_evaluate(const mdl_k1_slot_guard_t *g, uint32_t now_ms);

/* Map RISC-V mcause exception code / trap class to a concise diagnostic string. */
const char *mdl_k1_mcause_name(uint32_t mcause);
const char *mdl_k1_trap_class_name(mdl_trap_class_t cls);

/* K5.3 Instance-scoped trap binding table & 4-way fault classifier */
void mdl_k1_trap_table_init(mdl_k1_trap_table_t *tbl);
bool mdl_k1_trap_table_bind(mdl_k1_trap_table_t *tbl,
                            mdl_inst_id_t inst,
                            void *task_handle,
                            uintptr_t text_lo,
                            uintptr_t text_hi);
void mdl_k1_trap_table_unbind(mdl_k1_trap_table_t *tbl,
                              mdl_inst_id_t inst,
                              void *task_handle);
void mdl_k1_trap_table_set_phase(mdl_k1_trap_table_t *tbl,
                                 mdl_inst_id_t inst,
                                 mdl_exec_phase_t phase);
void mdl_k1_trap_table_critical_enter(mdl_k1_trap_table_t *tbl, mdl_inst_id_t inst);
void mdl_k1_trap_table_critical_exit(mdl_k1_trap_table_t *tbl, mdl_inst_id_t inst);

/* Classify a CPU trap and decide whether safe trampoline recovery is permitted. */
void mdl_k1_classify_trap(const mdl_k1_trap_table_t *tbl,
                          const mdl_k1_trap_ctx_t *ctx,
                          mdl_k1_trap_decision_t *out);

#endif /* MDL_K1_LIFECYCLE_H */
