#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_k1_lifecycle.h"

/*
 * K5.3 Host Test Suite: Instance-Scoped Trap Binding & 4-Way Fault Classification.
 *
 * Proves:
 *   1. Retiring old instance (slot_id + old_gen) NEVER unbinds new instance
 *      (slot_id + new_gen) in the same slot.
 *   2. Exact 4-way classification:
 *        - MDL_TRAP_MODULE_CODE  (ONLY class permitted to trampoline-recover)
 *        - MDL_TRAP_HOST_SERVICE (syscall phase / host critical lock / PC outside .text -> escalate!)
 *        - MDL_TRAP_SYSTEM       (ISR / host task / async interrupt mcause -> escalate!)
 *        - MDL_TRAP_UNKNOWN      (generation mismatch / IDLE phase / non-recoverable mcause -> escalate!)
 */

static void test_01_hotswap_unbind_isolation(void)
{
    mdl_k1_trap_table_t tbl;
    mdl_k1_trap_table_init(&tbl);

    mdl_inst_id_t v1 = {0, 1};
    mdl_inst_id_t v2 = {0, 2};
    void *task_v1 = (void *)(uintptr_t)0x10010000u;
    void *task_v2 = (void *)(uintptr_t)0x10020000u;

    assert(mdl_k1_trap_table_bind(&tbl, v1, task_v1, 0x40010000u, 0x40011000u));
    assert(mdl_k1_trap_table_bind(&tbl, v2, task_v2, 0x40020000u, 0x40021000u));
    mdl_k1_trap_table_set_phase(&tbl, v1, MDL_PHASE_MODULE_CODE);
    mdl_k1_trap_table_set_phase(&tbl, v2, MDL_PHASE_MODULE_CODE);

    /* Retire old V1: MUST NOT unbind V2! */
    mdl_k1_trap_table_unbind(&tbl, v1, task_v1);

    /* Mismatched task_handle unbind for V2 MUST also be ignored! */
    mdl_k1_trap_table_unbind(&tbl, v2, task_v1);

    /* V1 is now unbound -> classified as SYSTEM (non-module task), no recovery */
    mdl_k1_trap_ctx_t ctx_v1 = {
        .in_isr = false, .current_task = task_v1, .expected_generation = 1u,
        .mcause = 5u, .mepc = 0x40010100u, .mtval = 0u,
    };
    mdl_k1_trap_decision_t dec;
    mdl_k1_classify_trap(&tbl, &ctx_v1, &dec);
    assert(dec.trap_class == MDL_TRAP_SYSTEM);
    assert(!dec.can_recover_by_trampoline);

    /* V2 is STILL bound and accurately recovers on a genuine module code fault! */
    mdl_k1_trap_ctx_t ctx_v2 = {
        .in_isr = false, .current_task = task_v2, .expected_generation = 2u,
        .mcause = 2u, /* illegal_instruction */
        .mepc = 0x40020240u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_v2, &dec);
    assert(dec.trap_class == MDL_TRAP_MODULE_CODE);
    assert(dec.can_recover_by_trampoline);
    assert(mdl_inst_eq(dec.matched_inst, v2));
}

static void test_02_module_code_vs_host_service(void)
{
    mdl_k1_trap_table_t tbl;
    mdl_k1_trap_table_init(&tbl);

    mdl_inst_id_t inst = {1, 42};
    void *task = (void *)(uintptr_t)0x20010000u;
    assert(mdl_k1_trap_table_bind(&tbl, inst, task, 0x40100000u, 0x40102000u));
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_MODULE_CODE);

    mdl_k1_trap_ctx_t ctx = {
        .in_isr = false, .current_task = task, .expected_generation = 42u,
        .mcause = 5u, /* load_access_fault */
        .mepc = 0x40100500u, .mtval = 0x0u,
    };
    mdl_k1_trap_decision_t dec;

    /* 2a. Strict module code fault -> MDL_TRAP_MODULE_CODE (recoverable) */
    mdl_k1_classify_trap(&tbl, &ctx, &dec);
    assert(dec.trap_class == MDL_TRAP_MODULE_CODE);
    assert(dec.can_recover_by_trampoline == true);

    /* 2b. Fault during HOST_SYSCALL phase -> MDL_TRAP_HOST_SERVICE (MUST escalate!) */
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_HOST_SYSCALL);
    mdl_k1_classify_trap(&tbl, &ctx, &dec);
    assert(dec.trap_class == MDL_TRAP_HOST_SERVICE);
    assert(dec.can_recover_by_trampoline == false);
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_MODULE_CODE);

    /* 2c. Fault while holding a host critical lock -> MDL_TRAP_HOST_SERVICE (MUST escalate!) */
    mdl_k1_trap_table_critical_enter(&tbl, inst);
    mdl_k1_classify_trap(&tbl, &ctx, &dec);
    assert(dec.trap_class == MDL_TRAP_HOST_SERVICE);
    assert(dec.can_recover_by_trampoline == false);
    mdl_k1_trap_table_critical_exit(&tbl, inst);

    /* Verify recovery restored after critical_exit */
    mdl_k1_classify_trap(&tbl, &ctx, &dec);
    assert(dec.trap_class == MDL_TRAP_MODULE_CODE);
    assert(dec.can_recover_by_trampoline == true);

    /* 2d. PC outside module [text_lo, text_hi) -> MDL_TRAP_HOST_SERVICE (MUST escalate!) */
    mdl_k1_trap_ctx_t ctx_host_pc = ctx;
    ctx_host_pc.mepc = 0x42001234u; /* Host Flash / IDF code address */
    mdl_k1_classify_trap(&tbl, &ctx_host_pc, &dec);
    assert(dec.trap_class == MDL_TRAP_HOST_SERVICE);
    assert(dec.can_recover_by_trampoline == false);

    /* Exact boundary check: text_hi is exclusive! */
    ctx_host_pc.mepc = 0x40102000u;
    mdl_k1_classify_trap(&tbl, &ctx_host_pc, &dec);
    assert(dec.trap_class == MDL_TRAP_HOST_SERVICE);
    assert(dec.can_recover_by_trampoline == false);
}

static void test_03_system_and_unknown_faults(void)
{
    mdl_k1_trap_table_t tbl;
    mdl_k1_trap_table_init(&tbl);

    mdl_inst_id_t inst = {2, 99};
    void *mod_task  = (void *)(uintptr_t)0x30010000u;
    void *host_task = (void *)(uintptr_t)0x30099999u;
    assert(mdl_k1_trap_table_bind(&tbl, inst, mod_task, 0x40200000u, 0x40201000u));
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_MODULE_CODE);

    mdl_k1_trap_decision_t dec;

    /* 3a. Fault in ISR context -> SYSTEM */
    mdl_k1_trap_ctx_t ctx_isr = {
        .in_isr = true, .current_task = mod_task, .expected_generation = 99u,
        .mcause = 5u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_isr, &dec);
    assert(dec.trap_class == MDL_TRAP_SYSTEM);
    assert(!dec.can_recover_by_trampoline);

    /* 3b. Fault in non-module host task -> SYSTEM */
    mdl_k1_trap_ctx_t ctx_host = {
        .in_isr = false, .current_task = host_task, .expected_generation = 0u,
        .mcause = 5u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_host, &dec);
    assert(dec.trap_class == MDL_TRAP_SYSTEM);
    assert(!dec.can_recover_by_trampoline);

    /* 3c. Asynchronous interrupt mcause (bit 31 set) -> SYSTEM */
    mdl_k1_trap_ctx_t ctx_async = {
        .in_isr = false, .current_task = mod_task, .expected_generation = 99u,
        .mcause = 0x80000007u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_async, &dec);
    assert(dec.trap_class == MDL_TRAP_SYSTEM);
    assert(!dec.can_recover_by_trampoline);

    /* 3d. Generation mismatch between trap table & live TLS -> UNKNOWN */
    mdl_k1_trap_ctx_t ctx_gen = {
        .in_isr = false, .current_task = mod_task, .expected_generation = 100u,
        .mcause = 5u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_gen, &dec);
    assert(dec.trap_class == MDL_TRAP_UNKNOWN);
    assert(!dec.can_recover_by_trampoline);

    /* 3e. Worker in IDLE phase -> UNKNOWN */
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_IDLE);
    mdl_k1_trap_ctx_t ctx_idle = {
        .in_isr = false, .current_task = mod_task, .expected_generation = 99u,
        .mcause = 5u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_idle, &dec);
    assert(dec.trap_class == MDL_TRAP_UNKNOWN);
    assert(!dec.can_recover_by_trampoline);

    /* 3f. Non-recoverable mcause (ecall_mmode=11) -> UNKNOWN */
    mdl_k1_trap_table_set_phase(&tbl, inst, MDL_PHASE_MODULE_CODE);
    mdl_k1_trap_ctx_t ctx_ecall = {
        .in_isr = false, .current_task = mod_task, .expected_generation = 99u,
        .mcause = 11u, .mepc = 0x40200100u, .mtval = 0u,
    };
    mdl_k1_classify_trap(&tbl, &ctx_ecall, &dec);
    assert(dec.trap_class == MDL_TRAP_UNKNOWN);
    assert(!dec.can_recover_by_trampoline);

    assert(strcmp(mdl_k1_trap_class_name(MDL_TRAP_MODULE_CODE), "MODULE_CODE") == 0);
    assert(strcmp(mdl_k1_trap_class_name(MDL_TRAP_HOST_SERVICE), "HOST_SERVICE") == 0);
    assert(strcmp(mdl_k1_trap_class_name(MDL_TRAP_SYSTEM), "SYSTEM") == 0);
    assert(strcmp(mdl_k1_trap_class_name(MDL_TRAP_UNKNOWN), "UNKNOWN") == 0);
}

int main(void)
{
    test_01_hotswap_unbind_isolation();
    test_02_module_code_vs_host_service();
    test_03_system_and_unknown_faults();
    printf("K5.3 instance-scoped trap binding & 4-way fault classification host tests (3/3 suites): ALL PASS\n");
    return 0;
}
