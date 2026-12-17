#include "mdl_k1_trap.h"

#include <stddef.h>
#include "esp_attr.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mdl_kernel_rt.h"
#include "riscv/rvruntime-frames.h"

typedef struct {
    void *volatile task_handle;
    volatile uintptr_t text_lo;
    volatile uintptr_t text_hi;
    volatile bool armed;
} trap_slot_entry_t;

static trap_slot_entry_t s_trap_slots[MDL_KERNEL_MAX_SLOTS];
static mdl_k1_fault_trampoline_fn_t s_trampoline = NULL;

/* Real ESP-IDF unhandled exception handler (linked via -Wl,--wrap=xt_unhandled_exception). */
extern void __real_xt_unhandled_exception(void *frame);

void mdl_k1_trap_init(mdl_k1_fault_trampoline_fn_t trampoline_fn)
{
    s_trampoline = trampoline_fn;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        s_trap_slots[i].task_handle = NULL;
        s_trap_slots[i].text_lo = 0;
        s_trap_slots[i].text_hi = 0;
        s_trap_slots[i].armed = false;
    }
}

void mdl_k1_trap_bind_slot_task(int slot, void *task_handle, uintptr_t text_lo, uintptr_t text_hi)
{
    if (slot < 0 || slot >= MDL_KERNEL_MAX_SLOTS) return;
    s_trap_slots[slot].text_lo = text_lo;
    s_trap_slots[slot].text_hi = text_hi;
    s_trap_slots[slot].task_handle = task_handle;
    s_trap_slots[slot].armed = (task_handle != NULL);
}

void mdl_k1_trap_unbind_slot_task(int slot)
{
    if (slot < 0 || slot >= MDL_KERNEL_MAX_SLOTS) return;
    s_trap_slots[slot].armed = false;
    s_trap_slots[slot].task_handle = NULL;
    s_trap_slots[slot].text_lo = 0;
    s_trap_slots[slot].text_hi = 0;
}

static void IRAM_ATTR fault_trampoline_entry(int slot, uint32_t mcause, uint32_t mepc, uint32_t mtval)
{
    if (s_trampoline != NULL) {
        s_trampoline(slot, mcause, mepc, mtval);
    }
    /* Fallback safety park if trampoline ever returned. */
    for (;;) {
        vTaskSuspend(NULL);
    }
}

/*
 * Intercept synchronous RISC-V CPU exceptions before ESP-IDF panics/resets.
 *
 * vectors.S calls `xt_unhandled_exception(RvExcFrame *frame)` and, when it
 * returns, executes `_return_from_exception` (restore mepc + regs + mret).
 * If the faulting task is an armed MDL module worker task (and NOT a host task
 * or ISR), we disarm that slot, redirect frame->mepc to fault_trampoline_entry,
 * pass (slot, mcause, mepc, mtval) in a0..a3, and return cleanly so the host
 * loader channel and sibling modules continue uninterrupted!
 */
void IRAM_ATTR __wrap_xt_unhandled_exception(void *frame_ptr)
{
    if (frame_ptr != NULL && s_trampoline != NULL && !xPortInIsrContext()) {
        TaskHandle_t cur = xTaskGetCurrentTaskHandle();
        if (cur != NULL) {
            for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
                if (s_trap_slots[i].armed && s_trap_slots[i].task_handle == (void *)cur) {
                    RvExcFrame *f = (RvExcFrame *)frame_ptr;
                    uint32_t orig_mcause = (uint32_t)f->mcause;
                    uint32_t orig_mepc   = (uint32_t)f->mepc;
                    uint32_t orig_mtval  = (uint32_t)f->mtval;

                    /* Disarm immediately to prevent recursive trap loops inside trampoline. */
                    s_trap_slots[i].armed = false;

                    f->a0   = (long)i;
                    f->a1   = (long)orig_mcause;
                    f->a2   = (long)orig_mepc;
                    f->a3   = (long)orig_mtval;
                    f->mepc = (long)(uintptr_t)&fault_trampoline_entry;
                    return; /* vectors.S executes mret -> fault_trampoline_entry() */
                }
            }
        }
    }

    /* Host / ISR / unknown exception: delegate untouched to stock ESP-IDF panic handler. */
    __real_xt_unhandled_exception(frame_ptr);
}
