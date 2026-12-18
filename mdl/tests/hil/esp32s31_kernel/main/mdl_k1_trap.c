#include "mdl_k1_trap.h"

#include <stddef.h>
#include "esp_attr.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "riscv/rvruntime-frames.h"

static mdl_k1_trap_table_t          s_trap_tbl;
static mdl_k1_fault_trampoline_fn_t s_trampoline = NULL;
static mdl_k1_current_gen_fn_t      s_current_gen_fn = NULL;

extern void __real_xt_unhandled_exception(void *frame);

void mdl_k1_trap_init(mdl_k1_fault_trampoline_fn_t trampoline_fn,
                      mdl_k1_current_gen_fn_t current_gen_fn)
{
    s_trampoline = trampoline_fn;
    s_current_gen_fn = current_gen_fn;
    mdl_k1_trap_table_init(&s_trap_tbl);
}

bool mdl_k1_trap_bind_inst(mdl_inst_id_t inst, void *task_handle,
                           uintptr_t text_lo, uintptr_t text_hi)
{
    return mdl_k1_trap_table_bind(&s_trap_tbl, inst, task_handle, text_lo, text_hi);
}

void mdl_k1_trap_unbind_inst(mdl_inst_id_t inst, void *task_handle)
{
    mdl_k1_trap_table_unbind(&s_trap_tbl, inst, task_handle);
}

void mdl_k1_trap_set_phase(mdl_inst_id_t inst, mdl_exec_phase_t phase)
{
    mdl_k1_trap_table_set_phase(&s_trap_tbl, inst, phase);
}

void mdl_k1_trap_critical_enter(mdl_inst_id_t inst)
{
    mdl_k1_trap_table_critical_enter(&s_trap_tbl, inst);
}

void mdl_k1_trap_critical_exit(mdl_inst_id_t inst)
{
    mdl_k1_trap_table_critical_exit(&s_trap_tbl, inst);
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
    if (frame_ptr != NULL && s_trampoline != NULL) {
        RvExcFrame *f = (RvExcFrame *)frame_ptr;
        bool in_isr = (xPortInIsrContext() != 0);
        TaskHandle_t cur = in_isr ? NULL : xTaskGetCurrentTaskHandle();
        uint32_t expected_gen = (!in_isr && cur != NULL && s_current_gen_fn != NULL)
                                    ? s_current_gen_fn()
                                    : 0u;

        mdl_k1_trap_ctx_t ctx = {
            .in_isr              = in_isr,
            .current_task        = (void *)cur,
            .expected_generation = expected_gen,
            .mcause              = (uint32_t)f->mcause,
            .mepc                = (uintptr_t)f->mepc,
            .mtval               = (uintptr_t)f->mtval,
        };
        mdl_k1_trap_decision_t dec;
        mdl_k1_classify_trap(&s_trap_tbl, &ctx, &dec);

        /*
         * K5.3 Safety Rule:
         * ONLY MDL_TRAP_MODULE_CODE is permitted to recover by redirecting the
         * module worker task to fault_trampoline_entry.
         * MDL_TRAP_HOST_SERVICE, MDL_TRAP_SYSTEM, and MDL_TRAP_UNKNOWN MUST
         * escalate directly to __real_xt_unhandled_exception() so host locks,
         * heap integrity, or kernel bugs are NEVER silently masked!
         */
        if (dec.can_recover_by_trampoline &&
            dec.trap_class == MDL_TRAP_MODULE_CODE &&
            dec.entry_index >= 0 &&
            (uint32_t)dec.entry_index < MDL_K1_TRAP_TABLE_CAP) {
            uint32_t orig_mcause = (uint32_t)f->mcause;
            uint32_t orig_mepc   = (uint32_t)f->mepc;
            uint32_t orig_mtval  = (uint32_t)f->mtval;

            s_trap_tbl.entries[dec.entry_index].armed = false;

            f->a0   = (long)dec.matched_inst.slot_id;
            f->a1   = (long)dec.matched_inst.generation;
            f->a2   = (long)orig_mcause;
            f->a3   = (long)orig_mepc;
            f->a4   = (long)orig_mtval;
            f->mepc = (long)(uintptr_t)&fault_trampoline_entry;
            return;
        }
    }

    __real_xt_unhandled_exception(frame_ptr);
}
