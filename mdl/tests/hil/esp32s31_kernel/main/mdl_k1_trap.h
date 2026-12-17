#ifndef MDL_K1_TRAP_H
#define MDL_K1_TRAP_H

#include <stdbool.h>
#include <stdint.h>

/* Callback invoked in task context AFTER __wrap_xt_unhandled_exception
 * redirects a faulting module worker task away from the faulting instruction
 * via mret. Must never return (typically suspends/deletes self after notifying
 * the Supervisor). */
typedef void (*mdl_k1_fault_trampoline_fn_t)(int slot,
                                             uint32_t mcause,
                                             uint32_t mepc,
                                             uint32_t mtval);

void mdl_k1_trap_init(mdl_k1_fault_trampoline_fn_t trampoline_fn);

/* Register/unregister the FreeRTOS TaskHandle_t belonging to a module slot.
 * Called when a module's dedicated worker task starts / exits. */
void mdl_k1_trap_bind_slot_task(int slot, void *task_handle, uintptr_t text_lo, uintptr_t text_hi);
void mdl_k1_trap_unbind_slot_task(int slot);

#endif /* MDL_K1_TRAP_H */
