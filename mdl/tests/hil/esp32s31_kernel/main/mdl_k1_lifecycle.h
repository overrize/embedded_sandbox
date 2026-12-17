#ifndef MDL_K1_LIFECYCLE_H
#define MDL_K1_LIFECYCLE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Portable K1 module lifecycle, watchdog policy & fault classification core.
 * Compiles cleanly both inside ESP-IDF (esp32s31_kernel) and natively on host
 * for deterministic unit testing (MOCK_PASS). */

#define MDL_K1_INIT_TIMEOUT_MS   2000u
#define MDL_K1_EXEC_TIMEOUT_MS   3000u
#define MDL_K1_SUPERVISOR_TICK_MS 100u

typedef enum {
    MDL_K1_ACT_NONE = 0,
    MDL_K1_ACT_KILL_WATCHDOG,
    MDL_K1_ACT_RECLAIM_FAULTED,
} mdl_k1_action_t;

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

/* Map RISC-V mcause exception code to a concise human-readable diagnostic string. */
const char *mdl_k1_mcause_name(uint32_t mcause);

#endif /* MDL_K1_LIFECYCLE_H */
