#include "mdl_k1_trap.h"

#include <stddef.h>
#include <string.h>
#include "esp_attr.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mdl_kernel_rt.h"
#include "riscv/rvruntime-frames.h"

#define TRAP_TABLE_CAP (MDL_KERNEL_MAX_SLOTS * 2) /* Accommodates concurrent old + staging instances */

typedef struct {
    volatile bool      armed;
    mdl_inst_id_t      inst;
    void *volatile     task_handle;
    volatile uintptr_t text_lo;
    volatile uintptr_t text_hi;
} trap_inst_entry_t;

static trap_inst_entry_t s_trap_entries[TRAP_TABLE_CAP];
static mdl_k1_fault_trampoline_fn_t s_trampoline = NULL;

extern void __real_xt_unhandled_exception(void *frame);

void mdl_k1_trap_init(mdl_k1_fault_trampoline_fn_t trampoline_fn)
{
    s_trampoline = trampoline_fn;
    memset(s_trap_entries, 0, sizeof(s_trap_entries));
}

bool mdl_k1_trap_bind_inst(mdl_inst_id_t inst, void *task_handle,
                           uintptr_t text_lo, uintptr_t text_hi)
{
    if (!mdl_inst_is_valid(inst) || task_handle == NULL) return false;
    for (int i = 0; i < TRAP_TABLE_CAP; i++) {
        if (s_trap_entries[i].armed && mdl_inst_eq(s_trap_entries[i].inst, inst)) {
            s_trap_entries[i].task_handle = task_handle;
            s_trap_entries[i].text_lo = text_lo;
            s_trap_entries[i].text_hi = text_hi;
            return true;
        }
    }
    for (int i = 0; i < TRAP_TABLE_CAP; i++) {
        if (!s_trap_entries[i].armed && s_trap_entries[i].task_handle == NULL) {
            s_trap_entries[i].inst = inst;
            s_trap_entries[i].text_lo = text_lo;
            s_trap_entries[i].text_hi = text_hi;
            s_trap_entries[i].task_handle = task_handle;
            s_trap_entries[i].armed = true;
            return true;
        }
    }
    return false;
}

void mdl_k1_trap_unbind_inst(mdl_inst_id_t inst)
{
    if (!mdl_inst_is_valid(inst)) return;
    for (int i = 0; i < TRAP_TABLE_CAP; i++) {
        if (mdl_inst_eq(s_trap_entries[i].inst, inst)) {
            s_trap_entries[i].armed = false;
            s_trap_entries[i].task_handle = NULL;
            s_trap_entries[i].inst = MDL_INST_INVALID;
            s_trap_entries[i].text_lo = 0;
            s_trap_entries[i].text_hi = 0;
        }
    }
}

static void IRAM_ATTR fault_trampoline_entry(int slot, uint32_t generation,
                                             uint32_t mcause, uint32_t mepc, uint32_t mtval)
{
    if (s_trampoline != NULL) {
        s_trampoline(slot, generation, mcause, mepc, mtval);
    }
    for (;;) {
        vTaskSuspend(NULL);
    }
}

void IRAM_ATTR __wrap_xt_unhandled_exception(void *frame_ptr)
{
    if (frame_ptr != NULL && s_trampoline != NULL && !xPortInIsrContext()) {
        TaskHandle_t cur = xTaskGetCurrentTaskHandle();
        if (cur != NULL) {
            for (int i = 0; i < TRAP_TABLE_CAP; i++) {
                if (s_trap_entries[i].armed && s_trap_entries[i].task_handle == (void *)cur) {
                    RvExcFrame *f = (RvExcFrame *)frame_ptr;
                    uint32_t orig_mcause = (uint32_t)f->mcause;
                    uint32_t orig_mepc   = (uint32_t)f->mepc;
                    uint32_t orig_mtval  = (uint32_t)f->mtval;
                    mdl_inst_id_t inst   = s_trap_entries[i].inst;

                    s_trap_entries[i].armed = false;

                    f->a0   = (long)inst.slot_id;
                    f->a1   = (long)inst.generation;
                    f->a2   = (long)orig_mcause;
                    f->a3   = (long)orig_mepc;
                    f->a4   = (long)orig_mtval;
                    f->mepc = (long)(uintptr_t)&fault_trampoline_entry;
                    return;
                }
            }
        }
    }

    __real_xt_unhandled_exception(frame_ptr);
}
