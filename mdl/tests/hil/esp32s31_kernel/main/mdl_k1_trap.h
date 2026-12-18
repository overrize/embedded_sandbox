#ifndef MDL_K1_TRAP_H
#define MDL_K1_TRAP_H

#include <stdbool.h>
#include <stdint.h>

#include "mdl_instance.h"
#include "mdl_k1_lifecycle.h"

/* Callback invoked in task context AFTER __wrap_xt_unhandled_exception
 * classifies a trap strictly as MDL_TRAP_MODULE_CODE and redirects via mret.
 * Must never return. */
typedef void (*mdl_k1_fault_trampoline_fn_t)(int slot,
                                             uint32_t generation,
                                             uint32_t mcause,
                                             uint32_t mepc,
                                             uint32_t mtval);

/* Optional hook to read live instance generation from current task's TLS
 * for cross-checking against the trap table entry. */
typedef uint32_t (*mdl_k1_current_gen_fn_t)(void);

void mdl_k1_trap_init(mdl_k1_fault_trampoline_fn_t trampoline_fn,
                      mdl_k1_current_gen_fn_t current_gen_fn);

/* Instance-scoped trap binding (slot_id + generation + task_handle).
 * Unbinding checks exact generation & task_handle so a retiring old instance
 * NEVER removes the trap binding of a newly committed instance in the same slot! */
bool mdl_k1_trap_bind_inst(mdl_inst_id_t inst, void *task_handle,
                           uintptr_t text_lo, uintptr_t text_hi);
void mdl_k1_trap_unbind_inst(mdl_inst_id_t inst, void *task_handle);

/* Execution phase & host critical-lock depth tracking for 4-way classification. */
void mdl_k1_trap_set_phase(mdl_inst_id_t inst, mdl_exec_phase_t phase);
void mdl_k1_trap_critical_enter(mdl_inst_id_t inst);
void mdl_k1_trap_critical_exit(mdl_inst_id_t inst);

#endif /* MDL_K1_TRAP_H */
