/*
 * K5.9-A Host Verification Test: Production Unload + Forget Decision Policy
 *
 * Links directly against production `mdl_reclaim_mgr.c` (compiled with both
 * default CAP=32 and low-capacity -DMDL_DEFERRED_RECLAIM_CAP=1) and a fake
 * persistence store with strict write-call counters to prove:
 *   1. SAFE_BOOT (persist_write_allowed=false): ZERO Flash write/erase calls.
 *   2. Deferred / retained-in-slot / already-deferred / incomplete unload-all:
 *      ZERO Flash write/erase calls; persisted copies remain 100% intact.
 *   3. Named persist-only (absent in RAM & deferred, present in Flash):
 *      erases Flash copy and returns MDL_UF_OK_PERSIST_ONLY_FORGOTTEN.
 *   4. Absent everywhere (neither RAM, deferred, nor Flash):
 *      fails with MDL_UF_ERR_NOT_FOUND and ZERO Flash write/erase calls.
 *   5. RAM-only module with --forget: unloads RAM cleanly with ZERO Flash writes.
 *   6. Flash erase failure propagates MDL_UF_ERR_PERSIST_ERASE_FAILED (ok=false).
 */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "mdl_instance.h"
#include "mdl_reclaim_mgr.h"

#define TEST_MAX_SLOTS   8u
#define TEST_MAX_PERSIST 8u

typedef struct {
    int           slot_id;
    mdl_inst_id_t inst;
    char          name[16];
    bool          holding_lock;
    bool          retire_pending;
    bool          persisted;
    bool          faulted_reclaimed;
    bool          reclaimed;
    bool          freed;
} mock_slot_t;

typedef struct {
    bool active;
    char name[16];
} fake_persist_entry_t;

typedef struct {
    mock_slot_t         *slots[TEST_MAX_SLOTS];
    const char          *staging_names[TEST_MAX_SLOTS];
    fake_persist_entry_t store[TEST_MAX_PERSIST];
    bool                 force_erase_fail;
    uint32_t             has_calls;
    uint32_t             remove_calls;
    uint32_t             forget_all_calls;
    uint32_t             clear_flag_calls;
    uint32_t             reclaim_calls;
    uint32_t             free_calls;
} harness_ctx_t;

static uint32_t s_next_gen = 1u;

static mock_slot_t *alloc_slot(harness_ctx_t *h, uint32_t idx, const char *name,
                               bool holding_lock, bool persisted)
{
    mock_slot_t *s = (mock_slot_t *)calloc(1u, sizeof(mock_slot_t));
    assert(s != NULL);
    s->slot_id = (int)idx;
    s->inst.slot_id = (int16_t)idx;
    s->inst.generation = s_next_gen++;
    snprintf(s->name, sizeof(s->name), "%s", name);
    s->holding_lock = holding_lock;
    s->persisted = persisted;
    h->slots[idx] = s;
    return s;
}

static void fake_store_put(harness_ctx_t *h, const char *name)
{
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        if (h->store[i].active && strncmp(h->store[i].name, name, 16u) == 0) return;
    }
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        if (!h->store[i].active) {
            h->store[i].active = true;
            snprintf(h->store[i].name, sizeof(h->store[i].name), "%s", name);
            return;
        }
    }
    assert(0 && "fake store full");
}

static bool fake_store_exists(const harness_ctx_t *h, const char *name)
{
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        if (h->store[i].active && strncmp(h->store[i].name, name, 16u) == 0) return true;
    }
    return false;
}

static uint32_t fake_store_count(const harness_ctx_t *h)
{
    uint32_t n = 0;
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        if (h->store[i].active) n++;
    }
    return n;
}

/* ---- Reclaim ops ---- */
static bool op_try_stop(void *obj, bool force_kill, void *ctx)
{
    (void)force_kill;
    (void)ctx;
    mock_slot_t *s = (mock_slot_t *)obj;
    return !s->holding_lock;
}

static void op_reclaim(void *obj, bool keep_fault, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    mock_slot_t *s = (mock_slot_t *)obj;
    if (keep_fault) {
        assert(!s->reclaimed && !s->faulted_reclaimed);
        s->faulted_reclaimed = true;
    } else {
        assert(!s->reclaimed);
        s->reclaimed = true;
    }
    h->reclaim_calls++;
}

static void op_free(void *obj, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    mock_slot_t *s = (mock_slot_t *)obj;
    assert((s->reclaimed || s->faulted_reclaimed) && !s->freed);
    s->freed = true;
    h->free_calls++;
    free(s);
}

/* ---- Slot table ops ---- */
static void *tbl_get_slot(uint32_t idx, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    return (idx < TEST_MAX_SLOTS) ? h->slots[idx] : NULL;
}

static mdl_inst_id_t tbl_get_inst(void *obj, void *ctx)
{
    (void)ctx;
    return ((mock_slot_t *)obj)->inst;
}

static const char *tbl_get_name(void *obj, void *ctx)
{
    (void)ctx;
    return ((mock_slot_t *)obj)->name;
}

static bool tbl_is_empty(void *obj, void *ctx)
{
    (void)ctx;
    return (obj == NULL);
}

static bool tbl_is_retire_pending(void *obj, void *ctx)
{
    (void)ctx;
    return ((mock_slot_t *)obj)->retire_pending;
}

static void tbl_set_retire_pending(void *obj, bool p, void *ctx)
{
    (void)ctx;
    ((mock_slot_t *)obj)->retire_pending = p;
}

static void tbl_close_gate(void *obj, void *ctx)
{
    (void)obj;
    (void)ctx;
}

static void tbl_detach(uint32_t idx, void *obj, bool is_staging, void *ctx)
{
    (void)is_staging;
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    assert(idx < TEST_MAX_SLOTS && h->slots[idx] == obj);
    h->slots[idx] = NULL;
}

static bool tbl_has_staging_name(const char *name, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
        if (h->staging_names[i] == NULL) continue;
        if (name == NULL || name[0] == '\0') return true;
        if (strncmp(h->staging_names[i], name, 16u) == 0) return true;
    }
    return false;
}

/* ---- Persistence ops with strict counters ---- */
static bool p_has_named(const char *name, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    h->has_calls++;
    return fake_store_exists(h, name);
}

static bool p_remove_named(const char *name, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    h->remove_calls++;
    if (h->force_erase_fail) return false;
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        if (h->store[i].active && strncmp(h->store[i].name, name, 16u) == 0) {
            h->store[i].active = false;
            h->store[i].name[0] = '\0';
            return true;
        }
    }
    return true;
}

static bool p_forget_all(void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    h->forget_all_calls++;
    if (h->force_erase_fail) return false;
    for (uint32_t i = 0; i < TEST_MAX_PERSIST; i++) {
        h->store[i].active = false;
        h->store[i].name[0] = '\0';
    }
    return true;
}

static void p_clear_flags(const char *name, void *ctx)
{
    harness_ctx_t *h = (harness_ctx_t *)ctx;
    h->clear_flag_calls++;
    for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
        if (h->slots[i] == NULL) continue;
        if (name == NULL || name[0] == '\0' || strncmp(h->slots[i]->name, name, 16u) == 0) {
            h->slots[i]->persisted = false;
        }
    }
}

static void init_env(harness_ctx_t *h, mdl_reclaim_mgr_t *mgr,
                     mdl_slot_table_ops_t *tbl, mdl_persist_ops_t *pops,
                     bool persist_write_allowed)
{
    memset(h, 0, sizeof(*h));
    mdl_reclaim_ops_t rops = {
        .try_stop_and_drain = op_try_stop,
        .reclaim_resources  = op_reclaim,
        .free_slot_obj      = op_free,
        .ctx                = h,
    };
    mdl_reclaim_mgr_init(mgr, &rops);

    memset(tbl, 0, sizeof(*tbl));
    tbl->max_slots          = TEST_MAX_SLOTS;
    tbl->get_slot           = tbl_get_slot;
    tbl->get_inst           = tbl_get_inst;
    tbl->get_name           = tbl_get_name;
    tbl->is_empty           = tbl_is_empty;
    tbl->is_retire_pending  = tbl_is_retire_pending;
    tbl->set_retire_pending = tbl_set_retire_pending;
    tbl->close_gate_only    = tbl_close_gate;
    tbl->detach_slot        = tbl_detach;
    tbl->has_staging_name   = tbl_has_staging_name;
    tbl->ctx                = h;

    memset(pops, 0, sizeof(*pops));
    pops->persist_write_allowed = persist_write_allowed;
    pops->has_persisted_named   = p_has_named;
    pops->remove_named          = p_remove_named;
    pops->forget_all            = p_forget_all;
    pops->clear_persisted_flags = p_clear_flags;
    pops->ctx                   = h;
}

static void cleanup_remaining(harness_ctx_t *h, mdl_reclaim_mgr_t *mgr, mdl_slot_table_ops_t *tbl)
{
    for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
        if (h->slots[i] != NULL) h->slots[i]->holding_lock = false;
    }
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        if (mgr->entries[i].active && mgr->entries[i].slot_obj != NULL) {
            ((mock_slot_t *)mgr->entries[i].slot_obj)->holding_lock = false;
        }
    }
    mdl_reclaim_supervisor_tick(mgr, 9000u);
    uint32_t p = 0, r = 0;
    mdl_reclaim_supervisor_retry_in_slot(mgr, tbl, 9001u, &p, &r);
    mdl_unload_all_report_t ar;
    assert(mdl_reclaim_unload_all(mgr, tbl, 9002u, &ar));
}

static void test_01_named_normal_and_ram_only_and_not_found(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    alloc_slot(&h, 0, "app_a", false, true);
    alloc_slot(&h, 1, "app_b", false, true);
    alloc_slot(&h, 2, "ram_only", false, false);
    fake_store_put(&h, "app_a");
    fake_store_put(&h, "app_b");

    mdl_unload_forget_report_t rep;

    /* 1a. Named RAM + Flash -> both removed, neighbor app_b preserved */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "app_a", true, 100u, &rep) == MDL_UF_OK);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(h.slots[0] == NULL && h.slots[1] != NULL);
    assert(!fake_store_exists(&h, "app_a") && fake_store_exists(&h, "app_b"));
    assert(h.remove_calls == 1u && h.forget_all_calls == 0u);

    /* 1b. Named RAM-only with --forget -> RAM unloaded, ZERO unnecessary Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ram_only", true, 101u, &rep) == MDL_UF_OK);
    assert(rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.slots[2] == NULL);
    assert(h.remove_calls == 1u && h.forget_all_calls == 0u);

    /* 1c. Nonexistent everywhere with --forget -> MDL_UF_ERR_NOT_FOUND, ZERO Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ghost", true, 102u, &rep) == MDL_UF_ERR_NOT_FOUND);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 1u && h.forget_all_calls == 0u);

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T01 named normal / RAM-only / not-found\n");
}

static void test_02_named_deferred_already_deferred_and_persist_only_after_reclaim(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    mock_slot_t *s0 = alloc_slot(&h, 0, "busy_app", true, true);
    fake_store_put(&h, "busy_app");
    fake_store_put(&h, "neighbor");

    mdl_unload_forget_report_t rep;

    /* 2a. First unload --forget while worker holds lock -> DEFERRED_PENDING, ZERO Flash writes! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 200u, &rep)
           == MDL_UF_ERR_RAM_DEFERRED_PENDING);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);
    assert(fake_store_exists(&h, "busy_app") && fake_store_exists(&h, "neighbor"));

    /* 2b. Second unload --forget while still pending -> ALREADY_DEFERRED, ZERO Flash writes! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 210u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);
    assert(fake_store_exists(&h, "busy_app"));

    /* 2c. Worker releases lock & Supervisor finishes reclaim -> now busy_app is persist-only! */
    s0->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 220u) == 1u);
    assert(mdl_reclaim_pending_count(&mgr) == 0u);

    /* 2d. Named persist-only unload --forget -> succeeds and erases busy_app ONLY */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 230u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(h.remove_calls == 1u && h.forget_all_calls == 0u);
    assert(!fake_store_exists(&h, "busy_app") && fake_store_exists(&h, "neighbor"));

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T02 named deferred -> already_deferred -> supervisor reclaim -> persist-only forget\n");
}

static void test_03_table_full_retained_in_slot_never_erases_flash(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    /* Fill deferred table completely (works for any CAP=1..32) */
    uint32_t cap = MDL_DEFERRED_RECLAIM_CAP;
    mock_slot_t *fillers[MDL_DEFERRED_RECLAIM_CAP];
    for (uint32_t i = 0; i < cap; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "fill_%u", (unsigned)i);
        fillers[i] = (mock_slot_t *)calloc(1u, sizeof(mock_slot_t));
        assert(fillers[i] != NULL);
        fillers[i]->slot_id = (int)i;
        fillers[i]->inst.slot_id = (int16_t)i;
        fillers[i]->inst.generation = s_next_gen++;
        snprintf(fillers[i]->name, sizeof(fillers[i]->name), "%s", nm);
        fillers[i]->holding_lock = true;
        assert(mdl_reclaim_retire(&mgr, fillers[i], fillers[i]->inst, nm, false, false, true, 300u)
               == MDL_RECLAIM_DEFERRED_PENDING);
    }
    assert(mdl_reclaim_free_slots(&mgr) == 0u);

    alloc_slot(&h, 0, "victim", true, true);
    fake_store_put(&h, "victim");

    mdl_unload_forget_report_t rep;
    /* Named unload --forget when table full -> RETAINED_TABLE_FULL, ZERO Flash writes! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "victim", true, 310u, &rep)
           == MDL_UF_ERR_RAM_RETAINED_TABLE_FULL);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);
    assert(h.slots[0] != NULL && h.slots[0]->retire_pending);
    assert(fake_store_exists(&h, "victim"));

    /* Unload-all --forget while pending & retained exist -> RAM_ALL_INCOMPLETE, ZERO Flash writes! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "", true, 320u, &rep)
           == MDL_UF_ERR_RAM_ALL_INCOMPLETE);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(rep.ram_all_report.total_pending == cap && rep.ram_all_report.total_retained == 1u);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);
    assert(fake_store_exists(&h, "victim"));

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T03 table-full retained in-slot & unload-all incomplete preserve Flash (CAP=%u)\n",
           (unsigned)cap);
}

static void test_04_safe_boot_zero_flash_writes(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, false /* SAFE_BOOT read-only */);

    alloc_slot(&h, 0, "ram_test", false, false);
    fake_store_put(&h, "user_app1");
    fake_store_put(&h, "user_app2");

    mdl_unload_forget_report_t rep;

    /* 4a. Named --forget on loaded module -> refused BEFORE touching RAM or Flash */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ram_test", true, 400u, &rep)
           == MDL_UF_ERR_SAFE_BOOT_READ_ONLY);
    assert(!rep.ok && !rep.ram_unload_attempted && !rep.persist_write_called);
    assert(h.slots[0] != NULL);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);

    /* 4b. Named --forget on persisted-only user app -> refused, ZERO Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "user_app1", true, 401u, &rep)
           == MDL_UF_ERR_SAFE_BOOT_READ_ONLY);
    assert(!rep.ok && !rep.persist_write_called);
    assert(fake_store_exists(&h, "user_app1") && fake_store_count(&h) == 2u);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);

    /* 4c. Unload-all --forget -> refused, ZERO Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "", true, 402u, &rep)
           == MDL_UF_ERR_SAFE_BOOT_READ_ONLY);
    assert(!rep.ok && !rep.persist_write_called);
    assert(h.slots[0] != NULL && fake_store_count(&h) == 2u);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);

    /* 4d. RAM-only unload (forget_flag=false) in SAFE_BOOT -> succeeds with ZERO Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ram_test", false, 403u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && !rep.persist_write_called);
    assert(h.slots[0] == NULL && fake_store_count(&h) == 2u);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T04 SAFE_BOOT read-only enforces zero Flash writes across all forms\n");
}

static void test_05_unload_all_success_and_persist_erase_failures(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    /* 5a. Unload-all + forget when RAM empty & persisted apps exist -> clears Flash */
    fake_store_put(&h, "p1");
    fake_store_put(&h, "p2");
    mdl_unload_forget_report_t rep;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "", true, 500u, &rep) == MDL_UF_OK);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(h.forget_all_calls == 1u && fake_store_count(&h) == 0u);

    /* 5b. Unload-all + forget with one busy slot -> fails & preserves Flash */
    mock_slot_t *busy = alloc_slot(&h, 0, "busy_all", true, true);
    fake_store_put(&h, "p_keep");
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, NULL, true, 510u, &rep)
           == MDL_UF_ERR_RAM_ALL_INCOMPLETE);
    assert(!rep.ok && !rep.persist_write_called && h.forget_all_calls == 1u);
    assert(fake_store_exists(&h, "p_keep"));
    busy->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 520u) == 1u);

    /* 5c. Flash erase failure: named RAM+Flash */
    h.force_erase_fail = true;
    alloc_slot(&h, 1, "fl_fail", false, true);
    fake_store_put(&h, "fl_fail");
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "fl_fail", true, 530u, &rep)
           == MDL_UF_ERR_PERSIST_ERASE_FAILED);
    assert(!rep.ok && rep.persist_write_called && !rep.persist_erased);
    assert(h.slots[1] == NULL && fake_store_exists(&h, "fl_fail"));

    /* 5d. Flash erase failure: named persist-only */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "fl_fail", true, 540u, &rep)
           == MDL_UF_ERR_PERSIST_ERASE_FAILED);
    assert(!rep.ok && rep.persist_write_called && !rep.persist_erased);
    assert(fake_store_exists(&h, "fl_fail"));

    /* 5e. Flash erase failure: unload-all + forget */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "", true, 550u, &rep)
           == MDL_UF_ERR_PERSIST_ERASE_FAILED);
    assert(!rep.ok && rep.persist_write_called && !rep.persist_erased);
    assert(fake_store_exists(&h, "fl_fail"));

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T05 unload-all & Flash erase failure propagation\n");
}

static void test_06_two_gen_same_name_review_counterexample_and_hotswap(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    /*
     * 6a. Exact REVIEW.md counterexample:
     *   - gen1 "busy_app" unloaded into DEFERRED_RECLAIM (pending=1, 0 Flash writes)
     *   - gen2 "busy_app" loaded into slot 1 (stoppable)
     *   - unload+forget "busy_app" MUST stop gen2 cleanly yet STILL report pending
     *     (ok=false, remove_calls=0, Flash copy preserved) because gen1 is unreclaimed!
     */
    mock_slot_t *gen1 = alloc_slot(&h, 0, "busy_app", true, true);
    alloc_slot(&h, 2, "neighbor", false, true);
    fake_store_put(&h, "busy_app");
    fake_store_put(&h, "neighbor");

    mdl_unload_forget_report_t rep;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 600u, &rep)
           == MDL_UF_ERR_RAM_DEFERRED_PENDING);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == 0u);
    assert(mdl_reclaim_pending_count(&mgr) == 1u);
    assert(fake_store_exists(&h, "busy_app"));

    /* Insert stoppable gen2 with the exact same name in slot 1 (REVIEW.md repro) */
    alloc_slot(&h, 1, "busy_app", false, true);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 605u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 0u && h.forget_all_calls == 0u);
    assert(h.slots[1] == NULL); /* gen2 cleanly stopped & freed */
    assert(mdl_reclaim_pending_count(&mgr) == 1u); /* gen1 still tracked */
    assert(fake_store_exists(&h, "busy_app") && fake_store_exists(&h, "neighbor"));

    /* Plain unload without --forget MUST ALSO not falsely report ok while gen1 is pending */
    alloc_slot(&h, 1, "busy_app", false, true);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", false, 606u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && h.slots[1] == NULL && mdl_reclaim_pending_count(&mgr) == 1u);

    /* 6b. Unrelated neighbor "neighbor" is NOT blocked by pending "busy_app" */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "neighbor", true, 608u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(h.slots[2] == NULL && !fake_store_exists(&h, "neighbor"));
    assert(fake_store_exists(&h, "busy_app")); /* busy_app untouched! */
    assert(h.remove_calls == 1u);

    /* 6c. Supervisor recovers gen1 -> retry deletes "busy_app" ONCE; extra retry does 0 writes */
    gen1->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 610u) == 1u);
    assert(mdl_reclaim_pending_count(&mgr) == 0u);

    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 615u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(!fake_store_exists(&h, "busy_app") && h.remove_calls == 2u);

    /* Second retry after deletion: NOT_FOUND and ZERO additional Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "busy_app", true, 616u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(!rep.ok && !rep.persist_write_called && !rep.persist_erased);
    assert(h.remove_calls == 2u);

    /*
     * 6d. Real reachable hot-swap on the SAME slot (slot 0):
     *   - gen1 running in slot 0 holding lock
     *   - hot-swap reserves ticket, promotes gen2 into slot 0, retires gen1 -> DEFERRED_RECLAIM
     *   - unload+forget stops gen2, MUST still fail with 0 Flash writes until Supervisor reclaims gen1
     */
    mock_slot_t *hs_v1 = alloc_slot(&h, 0, "swap_app", true, true);
    fake_store_put(&h, "swap_app");

    mdl_reclaim_ticket_t ticket = MDL_RECLAIM_TICKET_INVALID;
    assert(mdl_reclaim_reserve(&mgr, &ticket));
    /* Atomic commit: slot 0 now points to hs_v2 (stoppable), hs_v1 retired with ticket */
    mock_slot_t *hs_v2 = (mock_slot_t *)calloc(1u, sizeof(mock_slot_t));
    assert(hs_v2 != NULL);
    hs_v2->slot_id = 0;
    hs_v2->inst.slot_id = 0;
    hs_v2->inst.generation = s_next_gen++;
    snprintf(hs_v2->name, sizeof(hs_v2->name), "%s", "swap_app");
    hs_v2->holding_lock = false;
    hs_v2->persisted = true;
    h.slots[0] = hs_v2;
    assert(mdl_reclaim_retire_with_ticket(&mgr, ticket, hs_v1, hs_v1->inst, "swap_app",
                                          false, false, true, 620u)
           == MDL_RECLAIM_DEFERRED_PENDING);
    assert(mdl_reclaim_pending_count(&mgr) == 1u);

    uint32_t before_rm = h.remove_calls;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "swap_app", true, 625u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == before_rm);
    assert(h.slots[0] == NULL && fake_store_exists(&h, "swap_app"));

    /* Retry while hs_v1 still locked -> still ALREADY_DEFERRED, 0 writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "swap_app", true, 626u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == before_rm);

    /* Supervisor completes reclaim of hs_v1 -> retry deletes ONCE -> second retry NOT_FOUND */
    hs_v1->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 630u) == 1u);
    assert(mdl_reclaim_pending_count(&mgr) == 0u);

    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "swap_app", true, 635u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && rep.persist_write_called && rep.persist_erased);
    assert(!fake_store_exists(&h, "swap_app") && h.remove_calls == before_rm + 1u);

    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "swap_app", true, 636u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == before_rm + 1u);

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T06 two-gen same-name (REVIEW repro + real hot-swap + neighbor + single delete)\n");
}

static void test_07_watchdog_associated_slots_and_hotswap_and_table_full(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    mdl_unload_forget_report_t rep;

    /*
     * 7a. Watchdog-associated slot (free_obj=false, keep_fault_state=true):
     *     slot stays in s_slots[0] AND is tracked in DEFERRED_RECLAIM.
     */
    mock_slot_t *w0 = alloc_slot(&h, 0, "wdog_app", true, true);
    alloc_slot(&h, 1, "ok_nb1", false, true);
    fake_store_put(&h, "wdog_app");
    fake_store_put(&h, "ok_nb1");

    assert(mdl_reclaim_retire(&mgr, w0, w0->inst, "wdog_app", true, true, false, 700u)
           == MDL_RECLAIM_DEFERRED_PENDING);
    assert(h.slots[0] == w0 && mdl_reclaim_pending_count(&mgr) == 1u);

    /* Unload+forget detaches slot 0, upgrades free_obj=true, MUST NOT erase Flash! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_app", true, 705u, &rep)
           == MDL_UF_ERR_RAM_DEFERRED_PENDING);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == 0u);
    assert(h.slots[0] == NULL && mdl_reclaim_pending_count(&mgr) == 1u);
    assert(fake_store_exists(&h, "wdog_app"));

    /* Neighbor ok_nb1 unloads+forgets freely */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ok_nb1", true, 706u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && !fake_store_exists(&h, "ok_nb1") && fake_store_exists(&h, "wdog_app"));
    assert(h.remove_calls == 1u);

    /* Supervisor recovers & frees w0 -> retry deletes wdog_app ONCE */
    uint32_t frees_before = h.free_calls;
    w0->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 710u) == 1u);
    assert(h.free_calls == frees_before + 1u && mdl_reclaim_pending_count(&mgr) == 0u);

    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_app", true, 715u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && rep.persist_erased && !fake_store_exists(&h, "wdog_app"));
    assert(h.remove_calls == 2u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_app", true, 716u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(h.remove_calls == 2u);

    /*
     * 7b. Watchdog-deferred gen1 in slot 0 -> hot-swapped to gen2 in slot 0 -> unload+forget:
     *     retire_with_ticket upgrades existing watchdog entry to free_obj=true;
     *     unloading gen2 MUST STILL block Flash deletion until gen1 is reclaimed!
     */
    mock_slot_t *wh1 = alloc_slot(&h, 0, "wdog_hs", true, true);
    fake_store_put(&h, "wdog_hs");
    assert(mdl_reclaim_retire(&mgr, wh1, wh1->inst, "wdog_hs", true, true, false, 720u)
           == MDL_RECLAIM_DEFERRED_PENDING);

    mdl_reclaim_ticket_t tk = MDL_RECLAIM_TICKET_INVALID;
    /* Note: when CAP=1, hot-swap cannot reserve a new ticket while wh1 holds the only entry;
     * when CAP>=2, reserve succeeds and retire_with_ticket cancels the redundant ticket! */
    bool reserved = mdl_reclaim_reserve(&mgr, &tk);
    mock_slot_t *wh2 = (mock_slot_t *)calloc(1u, sizeof(mock_slot_t));
    assert(wh2 != NULL);
    wh2->slot_id = 0;
    wh2->inst.slot_id = 0;
    wh2->inst.generation = s_next_gen++;
    snprintf(wh2->name, sizeof(wh2->name), "%s", "wdog_hs");
    wh2->holding_lock = false;
    wh2->persisted = true;
    h.slots[0] = wh2;
    assert(mdl_reclaim_retire_with_ticket(&mgr, reserved ? tk : MDL_RECLAIM_TICKET_INVALID,
                                          wh1, wh1->inst, "wdog_hs",
                                          false, false, true, 722u)
           == MDL_RECLAIM_DEFERRED_PENDING);
    assert(mdl_reclaim_pending_count(&mgr) == 1u);

    uint32_t rm_before = h.remove_calls;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_hs", true, 725u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == rm_before);
    assert(h.slots[0] == NULL && fake_store_exists(&h, "wdog_hs"));

    wh1->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 730u) == 1u);
    assert(mdl_reclaim_pending_count(&mgr) == 0u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_hs", true, 735u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && !fake_store_exists(&h, "wdog_hs") && h.remove_calls == rm_before + 1u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_hs", true, 736u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(h.remove_calls == rm_before + 1u);

    /*
     * 7c. Watchdog-deferred slot reclaimed by Supervisor FIRST (keep_fault_state=true,
     *     slot remains FAULTED in slot 0) -> unload+forget cleans slot & deletes ONCE.
     */
    mock_slot_t *wf = alloc_slot(&h, 0, "wdog_flt", true, true);
    fake_store_put(&h, "wdog_flt");
    assert(mdl_reclaim_retire(&mgr, wf, wf->inst, "wdog_flt", true, true, false, 740u)
           == MDL_RECLAIM_DEFERRED_PENDING);
    wf->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 745u) == 1u);
    assert(mdl_reclaim_pending_count(&mgr) == 0u && h.slots[0] == wf && wf->faulted_reclaimed);

    rm_before = h.remove_calls;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_flt", true, 750u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && rep.persist_erased && h.slots[0] == NULL);
    assert(!fake_store_exists(&h, "wdog_flt") && h.remove_calls == rm_before + 1u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_flt", true, 751u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(h.remove_calls == rm_before + 1u);

    /*
     * 7d. Watchdog TABLE_FULL: deferred table saturated -> watchdog returns TABLE_FULL ->
     *     unload+forget retains in-slot with 0 Flash writes -> stoppable neighbor still
     *     unloads+forgets cleanly -> Supervisor retry_in_slot frees wdog -> retry deletes ONCE!
     */
    uint32_t cap = MDL_DEFERRED_RECLAIM_CAP;
    for (uint32_t i = 0; i < cap; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "wfill_%u", (unsigned)i);
        mock_slot_t *fl = (mock_slot_t *)calloc(1u, sizeof(mock_slot_t));
        assert(fl != NULL);
        fl->slot_id = (int)i;
        fl->inst.slot_id = (int16_t)i;
        fl->inst.generation = s_next_gen++;
        snprintf(fl->name, sizeof(fl->name), "%s", nm);
        fl->holding_lock = true;
        assert(mdl_reclaim_retire(&mgr, fl, fl->inst, nm, false, false, true, 760u)
               == MDL_RECLAIM_DEFERRED_PENDING);
    }
    mock_slot_t *wt = alloc_slot(&h, 0, "wdog_full", true, true);
    alloc_slot(&h, 1, "ok_nb2", false, true);
    fake_store_put(&h, "wdog_full");
    fake_store_put(&h, "ok_nb2");

    assert(mdl_reclaim_retire(&mgr, wt, wt->inst, "wdog_full", true, true, false, 765u)
           == MDL_RECLAIM_TABLE_FULL);
    rm_before = h.remove_calls;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_full", true, 766u, &rep)
           == MDL_UF_ERR_RAM_RETAINED_TABLE_FULL);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == rm_before);
    assert(h.slots[0] == wt && wt->retire_pending && fake_store_exists(&h, "wdog_full"));

    /* Unrelated stoppable neighbor ok_nb2 succeeds even while deferred table is FULL! */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ok_nb2", true, 767u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && h.slots[1] == NULL && !fake_store_exists(&h, "ok_nb2"));
    assert(fake_store_exists(&h, "wdog_full") && h.remove_calls == rm_before + 1u);

    /* Release wt lock -> Supervisor retry_in_slot completes wt without needing deferred slot */
    wt->holding_lock = false;
    uint32_t prom = 0u, still = 0u;
    assert(mdl_reclaim_supervisor_retry_in_slot(&mgr, &tbl, 770u, &prom, &still) == 1u);
    assert(h.slots[0] == NULL && prom == 0u && still == 0u);

    /* Retry unload+forget deletes wdog_full ONCE (even while unrelated fillers stay deferred!) */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_full", true, 775u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && !fake_store_exists(&h, "wdog_full") && h.remove_calls == rm_before + 2u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "wdog_full", true, 776u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(h.remove_calls == rm_before + 2u);

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T07 watchdog-associated slots (direct / hot-swap / faulted / table-full)\n");
}

static void test_08_dual_slot_same_name_and_inflight_staging(void)
{
    harness_ctx_t h;
    mdl_reclaim_mgr_t mgr;
    mdl_slot_table_ops_t tbl;
    mdl_persist_ops_t pops;
    init_env(&h, &mgr, &tbl, &pops, true);

    mdl_unload_forget_report_t rep;

    /* 8a. Two slots in s_slots[] with same name: slot 0 stoppable, slot 1 holding lock */
    alloc_slot(&h, 0, "dup_app", false, true);
    mock_slot_t *d1 = alloc_slot(&h, 1, "dup_app", true, true);
    fake_store_put(&h, "dup_app");

    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "dup_app", true, 800u, &rep)
           == MDL_UF_ERR_RAM_DEFERRED_PENDING);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == 0u);
    assert(h.slots[0] == NULL && h.slots[1] == NULL && mdl_reclaim_pending_count(&mgr) == 1u);
    assert(fake_store_exists(&h, "dup_app"));

    d1->holding_lock = false;
    assert(mdl_reclaim_supervisor_tick(&mgr, 805u) == 1u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "dup_app", true, 810u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && !fake_store_exists(&h, "dup_app") && h.remove_calls == 1u);

    /* 8b. Concurrent in-flight staging instance with same name */
    alloc_slot(&h, 0, "stage_app", false, true);
    alloc_slot(&h, 2, "ok_nb3", false, true);
    h.staging_names[0] = "stage_app";
    fake_store_put(&h, "stage_app");
    fake_store_put(&h, "ok_nb3");

    /* Unload+forget stops slot 0, sees staging "stage_app" still active -> 0 Flash writes */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "stage_app", true, 820u, &rep)
           == MDL_UF_ERR_RAM_ALREADY_DEFERRED);
    assert(!rep.ok && !rep.persist_write_called && h.remove_calls == 1u);
    assert(h.slots[0] == NULL && fake_store_exists(&h, "stage_app"));

    /* Unrelated neighbor ok_nb3 is NOT blocked by staging "stage_app" */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "ok_nb3", true, 822u, &rep)
           == MDL_UF_OK);
    assert(rep.ok && !fake_store_exists(&h, "ok_nb3") && fake_store_exists(&h, "stage_app"));
    assert(h.remove_calls == 2u);

    /* Unload-all --forget while staging is active -> incomplete, 0 forget_all calls */
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "", true, 824u, &rep)
           == MDL_UF_ERR_RAM_ALL_INCOMPLETE);
    assert(!rep.ok && !rep.persist_write_called && h.forget_all_calls == 0u);
    assert(fake_store_exists(&h, "stage_app"));

    /* Staging finishes/clears -> retry deletes stage_app ONCE */
    h.staging_names[0] = NULL;
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "stage_app", true, 830u, &rep)
           == MDL_UF_OK_PERSIST_ONLY_FORGOTTEN);
    assert(rep.ok && !fake_store_exists(&h, "stage_app") && h.remove_calls == 3u);
    assert(mdl_reclaim_unload_and_forget(&mgr, &tbl, &pops, "stage_app", true, 831u, &rep)
           == MDL_UF_ERR_NOT_FOUND);
    assert(h.remove_calls == 3u);

    cleanup_remaining(&h, &mgr, &tbl);
    printf("[PASS] T08 dual-slot same-name & in-flight staging protection\n");
}

int main(void)
{
    printf("=== K5.9-A / K5.9-A1 Production Unload + Forget Decision Tests (CAP=%u) ===\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    test_01_named_normal_and_ram_only_and_not_found();
    test_02_named_deferred_already_deferred_and_persist_only_after_reclaim();
    test_03_table_full_retained_in_slot_never_erases_flash();
    test_04_safe_boot_zero_flash_writes();
    test_05_unload_all_success_and_persist_erase_failures();
    test_06_two_gen_same_name_review_counterexample_and_hotswap();
    test_07_watchdog_associated_slots_and_hotswap_and_table_full();
    test_08_dual_slot_same_name_and_inflight_staging();
    printf("ALL K5.9-A / K5.9-A1 UNLOAD+FORGET TESTS PASSED (CAP=%u)!\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    return 0;
}
