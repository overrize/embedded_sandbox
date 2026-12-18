#include "mdl_k1_lifecycle.h"

#include <stdio.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#define MDL_K1_IRAM IRAM_ATTR
#else
#define MDL_K1_IRAM
#endif

#define PARKED_FOREVER 0xFFFFFFFFu

void mdl_k1_guard_reset(mdl_k1_slot_guard_t *g, uint32_t timeout_ms)
{
    if (g == NULL) return;
    memset(g, 0, sizeof(*g));
    g->occupied = true;
    g->exec_timeout_ms = (timeout_ms > 0u) ? timeout_ms : MDL_K1_EXEC_TIMEOUT_MS;
}

void mdl_k1_guard_work_begin(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->running_work = true;
    g->parked = false;
    g->parked_until_ms = 0u;
    g->work_start_ms = now_ms;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_work_end(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->running_work = false;
    g->parked = true;
    g->parked_until_ms = PARKED_FOREVER;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_feed(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_park(mdl_k1_slot_guard_t *g, uint32_t now_ms, uint32_t duration_ms)
{
    if (g == NULL) return;
    g->parked = true;
    if (duration_ms == PARKED_FOREVER) {
        g->parked_until_ms = PARKED_FOREVER;
    } else {
        /* Add 500 ms scheduling slack so legitimate delay_ms() never false-trips. */
        g->parked_until_ms = now_ms + duration_ms + 500u;
    }
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_unpark(mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL) return;
    g->parked = false;
    g->parked_until_ms = 0u;
    g->last_feed_ms = now_ms;
}

void mdl_k1_guard_mark_fault(mdl_k1_slot_guard_t *g,
                             uint32_t mcause,
                             uint32_t mepc,
                             uint32_t mtval,
                             uintptr_t text_lo,
                             uintptr_t text_hi,
                             const char *reason)
{
    if (g == NULL) return;
    g->faulted = true;
    g->running_work = false;
    g->fault_mcause = mcause;
    g->fault_mepc = mepc;
    g->fault_mtval = mtval;
    if ((uintptr_t)mepc >= text_lo && (uintptr_t)mepc < text_hi) {
        g->fault_text_offset = (uint32_t)((uintptr_t)mepc - text_lo);
    } else {
        g->fault_text_offset = 0xFFFFFFFFu;
    }
    snprintf(g->fault_reason, sizeof(g->fault_reason), "%s",
             (reason != NULL && reason[0] != '\0') ? reason : mdl_k1_mcause_name(mcause));
}

mdl_k1_action_t mdl_k1_supervisor_evaluate(const mdl_k1_slot_guard_t *g, uint32_t now_ms)
{
    if (g == NULL || !g->occupied) {
        return MDL_K1_ACT_NONE;
    }
    if (g->faulted) {
        return g->reclaimed ? MDL_K1_ACT_NONE : MDL_K1_ACT_RECLAIM_FAULTED;
    }
    if (!g->running_work) {
        return MDL_K1_ACT_NONE;
    }
    if (g->parked) {
        if (g->parked_until_ms == PARKED_FOREVER) {
            return MDL_K1_ACT_NONE;
        }
        /* Signed wrap-safe comparison: still within parked window? */
        if ((int32_t)(now_ms - g->parked_until_ms) < 0) {
            return MDL_K1_ACT_NONE;
        }
    }
    uint32_t limit = (g->exec_timeout_ms > 0u) ? g->exec_timeout_ms : MDL_K1_EXEC_TIMEOUT_MS;
    uint32_t elapsed = now_ms - g->last_feed_ms;
    if (elapsed >= limit) {
        return MDL_K1_ACT_KILL_WATCHDOG;
    }
    return MDL_K1_ACT_NONE;
}

const char *mdl_k1_mcause_name(uint32_t mcause)
{
    if ((mcause & 0x80000000u) != 0u) {
        return "async_interrupt_fault";
    }
    switch (mcause) {
    case 0:  return "inst_addr_misaligned";
    case 1:  return "inst_access_fault";
    case 2:  return "illegal_instruction";
    case 3:  return "breakpoint";
    case 4:  return "load_addr_misaligned";
    case 5:  return "load_access_fault";
    case 6:  return "store_addr_misaligned";
    case 7:  return "store_access_fault";
    case 8:  return "ecall_umode";
    case 11: return "ecall_mmode";
    default: return "cpu_exception";
    }
}

const char *mdl_k1_trap_class_name(mdl_trap_class_t cls)
{
    switch (cls) {
    case MDL_TRAP_MODULE_CODE:  return "MODULE_CODE";
    case MDL_TRAP_HOST_SERVICE: return "HOST_SERVICE";
    case MDL_TRAP_SYSTEM:       return "SYSTEM";
    case MDL_TRAP_UNKNOWN:
    default:                    return "UNKNOWN";
    }
}

void mdl_k1_trap_table_init(mdl_k1_trap_table_t *tbl)
{
    if (tbl == NULL) return;
    memset(tbl, 0, sizeof(*tbl));
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        tbl->entries[i].inst = MDL_INST_INVALID;
    }
}

bool mdl_k1_trap_table_bind(mdl_k1_trap_table_t *tbl,
                            mdl_inst_id_t inst,
                            void *task_handle,
                            uintptr_t text_lo,
                            uintptr_t text_hi)
{
    if (tbl == NULL || !mdl_inst_is_valid(inst) || task_handle == NULL || text_lo >= text_hi) {
        return false;
    }
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (tbl->entries[i].armed && mdl_inst_eq(tbl->entries[i].inst, inst)) {
            tbl->entries[i].task_handle = task_handle;
            tbl->entries[i].text_lo = text_lo;
            tbl->entries[i].text_hi = text_hi;
            return true;
        }
    }
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (!tbl->entries[i].armed && tbl->entries[i].task_handle == NULL) {
            tbl->entries[i].inst = inst;
            tbl->entries[i].text_lo = text_lo;
            tbl->entries[i].text_hi = text_hi;
            tbl->entries[i].phase = MDL_PHASE_IDLE;
            tbl->entries[i].host_critical_depth = 0u;
            tbl->entries[i].task_handle = task_handle;
            tbl->entries[i].armed = true;
            return true;
        }
    }
    return false;
}

void mdl_k1_trap_table_unbind(mdl_k1_trap_table_t *tbl,
                              mdl_inst_id_t inst,
                              void *task_handle)
{
    if (tbl == NULL || !mdl_inst_is_valid(inst)) return;
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (!mdl_inst_eq(tbl->entries[i].inst, inst)) continue;
        if (task_handle != NULL && tbl->entries[i].task_handle != task_handle) continue;
        tbl->entries[i].armed = false;
        tbl->entries[i].task_handle = NULL;
        tbl->entries[i].inst = MDL_INST_INVALID;
        tbl->entries[i].text_lo = 0;
        tbl->entries[i].text_hi = 0;
        tbl->entries[i].phase = MDL_PHASE_IDLE;
        tbl->entries[i].host_critical_depth = 0u;
    }
}

void mdl_k1_trap_table_set_phase(mdl_k1_trap_table_t *tbl,
                                 mdl_inst_id_t inst,
                                 mdl_exec_phase_t phase)
{
    if (tbl == NULL || !mdl_inst_is_valid(inst)) return;
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (tbl->entries[i].armed && mdl_inst_eq(tbl->entries[i].inst, inst)) {
            tbl->entries[i].phase = phase;
            return;
        }
    }
}

void mdl_k1_trap_table_critical_enter(mdl_k1_trap_table_t *tbl, mdl_inst_id_t inst)
{
    if (tbl == NULL || !mdl_inst_is_valid(inst)) return;
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (tbl->entries[i].armed && mdl_inst_eq(tbl->entries[i].inst, inst)) {
            tbl->entries[i].host_critical_depth++;
            return;
        }
    }
}

void mdl_k1_trap_table_critical_exit(mdl_k1_trap_table_t *tbl, mdl_inst_id_t inst)
{
    if (tbl == NULL || !mdl_inst_is_valid(inst)) return;
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (tbl->entries[i].armed && mdl_inst_eq(tbl->entries[i].inst, inst)) {
            if (tbl->entries[i].host_critical_depth > 0u) {
                tbl->entries[i].host_critical_depth--;
            }
            return;
        }
    }
}

static MDL_K1_IRAM bool is_recoverable_sync_mcause(uint32_t mcause)
{
    /* Bit 31 set => asynchronous interrupt, never a recoverable module instruction fault. */
    if ((mcause & 0x80000000u) != 0u) return false;
    switch (mcause) {
    case 0:  /* instruction address misaligned */
    case 1:  /* instruction access fault */
    case 2:  /* illegal instruction */
    case 3:  /* breakpoint */
    case 4:  /* load address misaligned */
    case 5:  /* load access fault */
    case 6:  /* store/AMO address misaligned */
    case 7:  /* store/AMO access fault */
        return true;
    default:
        return false;
    }
}

void MDL_K1_IRAM mdl_k1_classify_trap(const mdl_k1_trap_table_t *tbl,
                                      const mdl_k1_trap_ctx_t *ctx,
                                      mdl_k1_trap_decision_t *out)
{
    if (out == NULL) return;
    out->trap_class = MDL_TRAP_UNKNOWN;
    out->can_recover_by_trampoline = false;
    out->matched_inst = MDL_INST_INVALID;
    out->entry_index = -1;
    out->reason = "invalid_args";

    if (tbl == NULL || ctx == NULL) {
        return;
    }

    /* 1. ISR context or asynchronous interrupt mcause => always SYSTEM panic. */
    if (ctx->in_isr) {
        out->trap_class = MDL_TRAP_SYSTEM;
        out->reason = "fault_in_isr_context";
        return;
    }
    if ((ctx->mcause & 0x80000000u) != 0u) {
        out->trap_class = MDL_TRAP_SYSTEM;
        out->reason = "async_interrupt_trap";
        return;
    }

    /* 2. Lookup current task in armed module trap table. */
    if (ctx->current_task == NULL) {
        out->trap_class = MDL_TRAP_SYSTEM;
        out->reason = "no_current_task";
        return;
    }
    int32_t found = -1;
    for (uint32_t i = 0; i < MDL_K1_TRAP_TABLE_CAP; i++) {
        if (tbl->entries[i].armed && tbl->entries[i].task_handle == ctx->current_task) {
            found = (int32_t)i;
            break;
        }
    }
    if (found < 0) {
        /* Fault occurred in a host/system task (not a bound module worker). */
        out->trap_class = MDL_TRAP_SYSTEM;
        out->reason = "non_module_host_task";
        return;
    }

    const mdl_k1_trap_entry_t *e = &tbl->entries[found];
    out->matched_inst = e->inst;
    out->entry_index = found;

    /* 3. Verify generation identity if caller supplied expected_generation. */
    if (ctx->expected_generation != 0u && e->inst.generation != ctx->expected_generation) {
        out->trap_class = MDL_TRAP_UNKNOWN;
        out->reason = "instance_generation_mismatch";
        return;
    }

    /* 4. Check execution phase & host critical lock state.
     * NEVER silently delete a task that crashed while holding host locks or inside host code! */
    if (e->host_critical_depth > 0u || e->phase == MDL_PHASE_KERNEL_CRITICAL) {
        out->trap_class = MDL_TRAP_HOST_SERVICE;
        out->reason = "fault_in_host_critical_section";
        return;
    }
    if (e->phase == MDL_PHASE_HOST_SYSCALL) {
        out->trap_class = MDL_TRAP_HOST_SERVICE;
        out->reason = "fault_in_host_syscall";
        return;
    }
    if (e->phase == MDL_PHASE_IDLE) {
        out->trap_class = MDL_TRAP_UNKNOWN;
        out->reason = "fault_while_worker_idle";
        return;
    }

    /* 5. Verify faulting PC lies strictly inside this module instance's relocated .text range. */
    if (e->text_lo == 0u || e->text_lo >= e->text_hi) {
        out->trap_class = MDL_TRAP_UNKNOWN;
        out->reason = "invalid_module_text_bounds";
        return;
    }
    if (ctx->mepc < e->text_lo || ctx->mepc >= e->text_hi) {
        /* Worker task was nominally in MODULE_CODE phase, but mepc is outside module .text
         * (e.g., fault inside ROM/IDF/host helper called from module). Escalate as HOST_SERVICE! */
        out->trap_class = MDL_TRAP_HOST_SERVICE;
        out->reason = "mepc_outside_module_text";
        return;
    }

    /* 6. Verify mcause is a synchronous recoverable CPU exception. */
    if (!is_recoverable_sync_mcause(ctx->mcause)) {
        out->trap_class = MDL_TRAP_UNKNOWN;
        out->reason = "non_recoverable_mcause";
        return;
    }

    /* All 6 invariants proven: safe to redirect to module fault trampoline! */
    out->trap_class = MDL_TRAP_MODULE_CODE;
    out->can_recover_by_trampoline = true;
    out->reason = "recoverable_module_code_fault";
}
