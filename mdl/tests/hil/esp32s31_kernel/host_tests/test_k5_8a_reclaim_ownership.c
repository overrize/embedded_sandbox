#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#else
#include <pthread.h>
#include <unistd.h>
#endif

#include "mdl_k1_lifecycle.h"
#include "mdl_reclaim_mgr.h"
#include "mdl_rpc_pool.h"
#include "mdl_service.h"
#include "mdl_wq_lifecycle.h"

/*
 * K5.8-A Low-Capacity Reclaim Ownership & Unload State Machine Host Test.
 *
 * Compiled with low deferred table capacity (e.g. -DMDL_DEFERRED_RECLAIM_CAP=2
 * and -DMDL_DEFERRED_RECLAIM_CAP=1) to reproducibly saturate the deferred table
 * on PC and exercise REAL production caller decisions in mdl_reclaim_mgr.c:
 *   - mdl_reclaim_reserve / cancel / retire_with_ticket
 *   - mdl_reclaim_detach_and_retire_slot
 *   - mdl_reclaim_unload_named
 *   - mdl_reclaim_unload_all
 *   - mdl_reclaim_supervisor_tick + mdl_reclaim_supervisor_retry_in_slot
 *   - mdl_k1_supervisor_evaluate (watchdog & faulted reclaim retry)
 *
 * Enforces the P0 Ownership Invariant at EVERY transition:
 *   Every live instance ALWAYS has a unique, traceable, bounded owner;
 *   zero pointer loss, zero UAF, zero TABLE_FULL misreporting, zero premature
 *   unload-all success, and every resource/slot object is reclaimed & freed
 *   EXACTLY ONCE.
 */

#ifdef _WIN32
typedef CRITICAL_SECTION test_mtx_t;
typedef HANDLE           test_thr_t;
static void mtx_init(test_mtx_t *m)    { InitializeCriticalSection(m); }
static void mtx_destroy(test_mtx_t *m) { DeleteCriticalSection(m); }
static void mtx_lock(test_mtx_t *m)    { EnterCriticalSection(m); }
static void mtx_unlock(test_mtx_t *m)  { LeaveCriticalSection(m); }
static void sleep_ms_os(uint32_t ms)   { Sleep(ms); }
typedef DWORD (WINAPI *thr_entry_t)(LPVOID);
static test_thr_t thr_spawn(thr_entry_t fn, void *arg)
{
    test_thr_t h = CreateThread(NULL, 0, fn, arg, 0, NULL);
    assert(h != NULL);
    return h;
}
static void thr_join(test_thr_t h)
{
    WaitForSingleObject(h, INFINITE);
    CloseHandle(h);
}
#define THR_RET DWORD WINAPI
#define THR_OK  0u
#else
typedef pthread_mutex_t test_mtx_t;
typedef pthread_t       test_thr_t;
static void mtx_init(test_mtx_t *m)    { pthread_mutex_init(m, NULL); }
static void mtx_destroy(test_mtx_t *m) { pthread_mutex_destroy(m); }
static void mtx_lock(test_mtx_t *m)    { pthread_mutex_lock(m); }
static void mtx_unlock(test_mtx_t *m)  { pthread_mutex_unlock(m); }
static void sleep_ms_os(uint32_t ms)   { usleep(ms * 1000u); }
typedef void *(*thr_entry_t)(void *);
static test_thr_t thr_spawn(thr_entry_t fn, void *arg)
{
    test_thr_t t;
    assert(pthread_create(&t, NULL, fn, arg) == 0);
    return t;
}
static void thr_join(test_thr_t t) { pthread_join(t, NULL); }
#define THR_RET void *
#define THR_OK  NULL
#endif

#define TEST_MAX_SLOTS    8u
#define TEST_LEDGER_MAX   64u

#define MAGIC_EXEC_ALIVE  0xEC0DE111u
#define MAGIC_EXEC_FREED  0xDEAD0111u
#define MAGIC_HEAP_ALIVE  0xA110C222u
#define MAGIC_HEAP_FREED  0xDEAD0222u
#define MAGIC_Q_ALIVE     0x51554555u
#define MAGIC_Q_DESTROYED 0xDEAD0333u
#define MAGIC_STACK_ALIVE 0x57AC4444u
#define MAGIC_STACK_FREED 0xDEAD0444u

typedef enum {
    SLOT_EMPTY   = 0,
    SLOT_RUNNING = 1,
    SLOT_FAULTED = 2,
} sim_slot_state_t;

typedef struct {
    volatile uint32_t magic;
    size_t            size;
} mock_block_t;

typedef struct {
    volatile uint32_t magic;
} mock_queue_t;

typedef struct {
    void         *ptr;
    mdl_inst_id_t inst;
    uint32_t      reclaim_count;
    uint32_t      free_count;
    bool          freed;
} ledger_entry_t;

typedef struct {
    mdl_inst_id_t       inst;
    char                name[16];
    sim_slot_state_t    state;
    bool                is_staging;
    bool                retire_pending;
    mdl_k1_slot_guard_t guard;
    mdl_wq_gate_t       wq_gate;
    mock_queue_t       *work_q;
    mock_block_t       *exec_block;
    mock_block_t       *heap_alloc;
    mock_block_t       *task_stack;
    volatile bool       worker_alive;
    volatile bool       worker_started;
    volatile bool       release_lock_cmd;
    volatile bool       exit_worker_cmd;
    volatile uint32_t   worker_uaf_detected;
    test_thr_t          worker_thr;
    bool                has_thread;
    uint32_t            stop_wait_ms;
    uint32_t            ledger_idx;
} sim_slot_t;

typedef struct {
    test_mtx_t           os_mtx;
    mdl_rpc_pool_t       rpc_pool;
    mdl_reclaim_mgr_t    reclaim_mgr;
    sim_slot_t          *slots[TEST_MAX_SLOTS];
    sim_slot_t          *staging_slots[TEST_MAX_SLOTS];
    uint32_t             next_gen;
    size_t               live_exec_bytes;
    size_t               live_heap_bytes;
    size_t               live_stack_bytes;
    uint32_t             live_queues;
    uint32_t             live_slot_objs;
    uint32_t             persist_writes;
    uint32_t             wd_table_full_events;
    uint32_t             wd_deferred_events;
    uint32_t             wd_done_events;
    ledger_entry_t       ledger[TEST_LEDGER_MAX];
    uint32_t             ledger_count;
} sim_kernel_t;

static sim_kernel_t g_k;

static void wq_lock_cb(void *ctx)      { mtx_lock(&((sim_kernel_t *)ctx)->os_mtx); }
static void wq_unlock_cb(void *ctx)    { mtx_unlock(&((sim_kernel_t *)ctx)->os_mtx); }
static void wq_sleep_cb(uint32_t ms, void *ctx) { (void)ctx; sleep_ms_os(ms); }

static void rpc_lock_cb(void *ctx)     { mtx_lock(&((sim_kernel_t *)ctx)->os_mtx); }
static void rpc_unlock_cb(void *ctx)   { mtx_unlock(&((sim_kernel_t *)ctx)->os_mtx); }
static void rpc_reset_cb(uint32_t i, void *ctx)  { (void)i; (void)ctx; }
static void rpc_signal_cb(uint32_t i, void *ctx) { (void)i; (void)ctx; }

/* ---- Slot table adapter callbacks (mirrors mdl_kernel_rt.c s_slot_table_ops) ---- */

static void *tbl_get_slot(uint32_t idx, void *ctx)
{
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    return (idx < TEST_MAX_SLOTS) ? (void *)k->slots[idx] : NULL;
}

static mdl_inst_id_t tbl_get_inst(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const sim_slot_t *)slot_obj)->inst;
}

static const char *tbl_get_name(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const sim_slot_t *)slot_obj)->name;
}

static bool tbl_is_empty(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const sim_slot_t *)slot_obj)->state == SLOT_EMPTY;
}

static bool tbl_is_retire_pending(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const sim_slot_t *)slot_obj)->retire_pending;
}

static void tbl_set_retire_pending(void *slot_obj, bool pending, void *ctx)
{
    (void)ctx;
    ((sim_slot_t *)slot_obj)->retire_pending = pending;
}

static void tbl_close_gate_only(void *slot_obj, void *ctx)
{
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;
    mtx_lock(&k->os_mtx);
    if (s != NULL && s->wq_gate.state == MDL_WQ_STATE_OPEN) {
        s->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }
    mtx_unlock(&k->os_mtx);
}

static void tbl_detach_slot(uint32_t idx, void *slot_obj, bool is_staging, void *ctx)
{
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;
    mtx_lock(&k->os_mtx);
    if (idx < TEST_MAX_SLOTS) {
        if (is_staging) {
            if (k->staging_slots[idx] == s) k->staging_slots[idx] = NULL;
        } else {
            if (k->slots[idx] == s) k->slots[idx] = NULL;
        }
    }
    if (s != NULL && s->wq_gate.state == MDL_WQ_STATE_OPEN) {
        s->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }
    mtx_unlock(&k->os_mtx);
}

static const mdl_slot_table_ops_t g_tbl_ops = {
    .max_slots          = TEST_MAX_SLOTS,
    .get_slot           = tbl_get_slot,
    .get_inst           = tbl_get_inst,
    .get_name           = tbl_get_name,
    .is_empty           = tbl_is_empty,
    .is_retire_pending  = tbl_is_retire_pending,
    .set_retire_pending = tbl_set_retire_pending,
    .close_gate_only    = tbl_close_gate_only,
    .detach_slot        = tbl_detach_slot,
    .ctx                = &g_k,
};

/* ---- Strict Ownership Invariant Checker ---- */
static void assert_ownership_invariant(const char *where)
{
    for (uint32_t i = 0; i < g_k.ledger_count; i++) {
        ledger_entry_t *le = &g_k.ledger[i];
        void *p = le->ptr;
        assert(le->free_count <= 1u);

        uint32_t in_slots = 0u;
        uint32_t in_staging = 0u;
        uint32_t in_deferred_free = 0u;
        uint32_t in_deferred_keep = 0u;

        for (uint32_t s = 0; s < TEST_MAX_SLOTS; s++) {
            if (g_k.slots[s] != NULL && mdl_inst_eq(g_k.slots[s]->inst, le->inst)) {
                assert((void *)g_k.slots[s] == p);
                in_slots++;
            }
            if (g_k.staging_slots[s] != NULL && mdl_inst_eq(g_k.staging_slots[s]->inst, le->inst)) {
                assert((void *)g_k.staging_slots[s] == p);
                in_staging++;
            }
        }
        for (uint32_t d = 0; d < MDL_DEFERRED_RECLAIM_CAP; d++) {
            const mdl_deferred_entry_t *e = &g_k.reclaim_mgr.entries[d];
            if (e->active && mdl_inst_eq(e->inst, le->inst)) {
                assert(e->slot_obj == p);
                if (e->free_obj) in_deferred_free++;
                else in_deferred_keep++;
            }
        }

        if (le->freed) {
            if (in_slots != 0u || in_staging != 0u || in_deferred_free != 0u || in_deferred_keep != 0u) {
                fprintf(stderr, "INVARIANT FAIL (%s): freed ptr still referenced!\n", where);
                assert(false);
            }
        } else {
            /* Never in two mutually exclusive primary owners */
            assert(in_slots + in_staging + in_deferred_free == 1u);
            /* Watchdog deferred (free_obj=false) may only co-exist with s_slots[] */
            if (in_deferred_keep > 0u) {
                assert(in_deferred_keep == 1u);
                assert(in_slots == 1u);
            }
            sim_slot_t *s = (sim_slot_t *)p;
            assert(s->worker_uaf_detected == 0u);
        }
    }

    /* Check table stats consistency */
    uint32_t cnt_active = 0u, cnt_reserved = 0u;
    for (uint32_t d = 0; d < MDL_DEFERRED_RECLAIM_CAP; d++) {
        const mdl_deferred_entry_t *e = &g_k.reclaim_mgr.entries[d];
        assert(!(e->active && e->reserved));
        if (e->active) cnt_active++;
        if (e->reserved) cnt_reserved++;
    }
    assert(g_k.reclaim_mgr.stats.pending == cnt_active);
    assert(g_k.reclaim_mgr.stats.reserved == cnt_reserved);
}

static void assert_all_freed_exactly_once(const char *where)
{
    assert_ownership_invariant(where);
    assert(g_k.reclaim_mgr.stats.pending == 0u);
    assert(g_k.reclaim_mgr.stats.reserved == 0u);
    assert(g_k.live_exec_bytes == 0u);
    assert(g_k.live_heap_bytes == 0u);
    assert(g_k.live_stack_bytes == 0u);
    assert(g_k.live_queues == 0u);
    assert(g_k.live_slot_objs == 0u);
    for (uint32_t s = 0; s < TEST_MAX_SLOTS; s++) {
        assert(g_k.slots[s] == NULL);
        assert(g_k.staging_slots[s] == NULL);
    }
    for (uint32_t i = 0; i < g_k.ledger_count; i++) {
        assert(g_k.ledger[i].freed);
        assert(g_k.ledger[i].free_count == 1u);
        assert(g_k.ledger[i].reclaim_count == 1u);
    }
}

/* ---- Worker Thread & Reclaim Ops ---- */

static THR_RET lock_holding_worker_fn(void *arg)
{
    sim_slot_t *s = (sim_slot_t *)arg;
    s->worker_alive = true;
    mdl_wq_host_lock_enter(&s->wq_gate);
    s->worker_started = true;

    while (!s->release_lock_cmd) {
        if (s->exec_block == NULL || s->exec_block->magic != MAGIC_EXEC_ALIVE ||
            s->heap_alloc == NULL || s->heap_alloc->magic != MAGIC_HEAP_ALIVE ||
            s->task_stack == NULL || s->task_stack->magic != MAGIC_STACK_ALIVE ||
            s->work_q == NULL || s->work_q->magic != MAGIC_Q_ALIVE) {
            s->worker_uaf_detected++;
        }
        sleep_ms_os(3u);
    }

    mdl_wq_host_lock_exit(&s->wq_gate);
    while (!s->exit_worker_cmd) {
        sleep_ms_os(2u);
    }
    s->worker_alive = false;
    return THR_OK;
}

static sim_slot_t *sim_slot_create(int16_t slot_id, const char *name, bool hold_host_lock)
{
    sim_slot_t *s = (sim_slot_t *)calloc(1, sizeof(sim_slot_t));
    assert(s != NULL);
    g_k.next_gen++;
    s->inst.slot_id = slot_id;
    s->inst.generation = g_k.next_gen;
    snprintf(s->name, sizeof(s->name), "%.15s", name);
    s->state = SLOT_RUNNING;
    s->stop_wait_ms = 12u;
    mdl_k1_guard_reset(&s->guard, MDL_K1_EXEC_TIMEOUT_MS);

    s->work_q = (mock_queue_t *)calloc(1, sizeof(mock_queue_t));
    assert(s->work_q != NULL);
    s->work_q->magic = MAGIC_Q_ALIVE;
    g_k.live_queues++;

    s->exec_block = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->exec_block != NULL);
    s->exec_block->magic = MAGIC_EXEC_ALIVE;
    s->exec_block->size = 4096u;
    g_k.live_exec_bytes += s->exec_block->size;

    s->heap_alloc = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->heap_alloc != NULL);
    s->heap_alloc->magic = MAGIC_HEAP_ALIVE;
    s->heap_alloc->size = 512u;
    g_k.live_heap_bytes += s->heap_alloc->size;

    s->task_stack = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->task_stack != NULL);
    s->task_stack->magic = MAGIC_STACK_ALIVE;
    s->task_stack->size = 4096u;
    g_k.live_stack_bytes += s->task_stack->size;

    mdl_wq_os_ops_t ops = {
        .lock = wq_lock_cb,
        .unlock = wq_unlock_cb,
        .sleep_ms = wq_sleep_cb,
        .os_ctx = &g_k,
    };
    mdl_wq_gate_init(&s->wq_gate, (void *)s->work_q, &ops);

    assert(g_k.ledger_count < TEST_LEDGER_MAX);
    s->ledger_idx = g_k.ledger_count++;
    g_k.ledger[s->ledger_idx].ptr = (void *)s;
    g_k.ledger[s->ledger_idx].inst = s->inst;
    g_k.ledger[s->ledger_idx].reclaim_count = 0u;
    g_k.ledger[s->ledger_idx].free_count = 0u;
    g_k.ledger[s->ledger_idx].freed = false;
    g_k.live_slot_objs++;

    if (hold_host_lock) {
        s->has_thread = true;
        s->worker_thr = thr_spawn(lock_holding_worker_fn, s);
        while (!s->worker_started) sleep_ms_os(1u);
    }
    return s;
}

static bool sim_try_stop_and_drain(void *slot_obj, bool force_kill, void *ctx)
{
    (void)force_kill;
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;

    mdl_wq_begin_close(&s->wq_gate);
    (void)mdl_rpc_pool_cancel_provider(&k->rpc_pool, s->inst, s->guard.faulted, false);

    bool senders_drained = mdl_wq_wait_senders_drained(&s->wq_gate, s->stop_wait_ms);
    bool worker_stopped = true;

    if (s->worker_alive) {
        if (mdl_wq_wait_host_locks_released(&s->wq_gate, s->stop_wait_ms) == MDL_WQ_KILL_OK_SAFE) {
            s->exit_worker_cmd = true;
            if (s->has_thread) {
                thr_join(s->worker_thr);
                s->has_thread = false;
            }
            s->worker_alive = false;
        } else {
            worker_stopped = false;
        }
    }

    if (worker_stopped && senders_drained) {
        void *q_raw = NULL;
        if (mdl_wq_try_destroy(&s->wq_gate, &q_raw) && q_raw != NULL) {
            mock_queue_t *q = (mock_queue_t *)q_raw;
            assert(q->magic == MAGIC_Q_ALIVE);
            q->magic = MAGIC_Q_DESTROYED;
            free(q);
            k->live_queues--;
        }
        s->work_q = NULL;
        return true;
    }
    return false;
}

static void sim_reclaim_resources(void *slot_obj, bool keep_fault_state, void *ctx)
{
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;

    assert(!s->worker_alive);
    assert(s->work_q == NULL);

    /* Count actual live resource reclaim (if already reclaimed by watchdog earlier,
     * exec/heap/stack are already NULL so a subsequent faulted-shell unload is idempotent). */
    bool had_live_resources = (s->exec_block != NULL || s->heap_alloc != NULL || s->task_stack != NULL);
    if (s->exec_block != NULL) {
        assert(s->exec_block->magic == MAGIC_EXEC_ALIVE);
        k->live_exec_bytes -= s->exec_block->size;
        s->exec_block->magic = MAGIC_EXEC_FREED;
        free(s->exec_block);
        s->exec_block = NULL;
    }
    if (s->heap_alloc != NULL) {
        assert(s->heap_alloc->magic == MAGIC_HEAP_ALIVE);
        k->live_heap_bytes -= s->heap_alloc->size;
        s->heap_alloc->magic = MAGIC_HEAP_FREED;
        free(s->heap_alloc);
        s->heap_alloc = NULL;
    }
    if (s->task_stack != NULL) {
        assert(s->task_stack->magic == MAGIC_STACK_ALIVE);
        k->live_stack_bytes -= s->task_stack->size;
        s->task_stack->magic = MAGIC_STACK_FREED;
        free(s->task_stack);
        s->task_stack = NULL;
    }
    if (had_live_resources) {
        k->ledger[s->ledger_idx].reclaim_count++;
    }
    s->guard.reclaimed = true;
    s->state = keep_fault_state ? SLOT_FAULTED : SLOT_EMPTY;
}

static void sim_free_slot_obj(void *slot_obj, void *ctx)
{
    sim_kernel_t *k = (sim_kernel_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;
    assert(!s->worker_alive);
    assert(s->exec_block == NULL && s->heap_alloc == NULL && s->task_stack == NULL);
    uint32_t lidx = s->ledger_idx;
    k->ledger[lidx].free_count++;
    k->ledger[lidx].freed = true;
    free(s);
    k->live_slot_objs--;
}

static void sim_kernel_reset(void)
{
    memset(&g_k, 0, sizeof(g_k));
    mtx_init(&g_k.os_mtx);
    mdl_rpc_os_ops_t rpc_ops = {
        .lock = rpc_lock_cb,
        .unlock = rpc_unlock_cb,
        .reset_waiter = rpc_reset_cb,
        .signal_waiter = rpc_signal_cb,
        .os_ctx = &g_k,
    };
    mdl_rpc_pool_init(&g_k.rpc_pool, &rpc_ops);
    mdl_svc_broker_ops_t svc_ops = {0};
    mdl_svc_broker_init(&svc_ops);

    mdl_reclaim_ops_t rops = {
        .try_stop_and_drain = sim_try_stop_and_drain,
        .reclaim_resources  = sim_reclaim_resources,
        .free_slot_obj      = sim_free_slot_obj,
        .ctx                = &g_k,
    };
    mdl_reclaim_mgr_init(&g_k.reclaim_mgr, &rops);
}

static void sim_kernel_teardown(void)
{
    mtx_destroy(&g_k.os_mtx);
}

/* ---- Mirrors mdl_kernel_rt.c mdl_kernel_load_image() exact ownership & ticket flow ---- */

typedef enum {
    LOAD_SIM_OK = 0,
    LOAD_SIM_INIT_FAIL = 1,
    LOAD_SIM_PERSIST_FAIL = 2,
} load_sim_mode_t;

typedef void (*mid_init_hook_t)(void *ctx);

static bool sim_load_image(const char *name,
                           bool persist,
                           bool staging_holds_lock,
                           bool staging_has_sender,
                           load_sim_mode_t mode,
                           mid_init_hook_t mid_init_hook,
                           void *mid_init_ctx,
                           uint32_t now_ms,
                           sim_slot_t **out_staging_created,
                           char *err_buf,
                           size_t err_cap)
{
    if (out_staging_created != NULL) *out_staging_created = NULL;

    int target_idx = -1;
    bool replacing = false;
    for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
        if (g_k.slots[i] != NULL && g_k.slots[i]->state != SLOT_EMPTY &&
            strncmp(g_k.slots[i]->name, name, 16u) == 0) {
            if (g_k.slots[i]->retire_pending) {
                snprintf(err_buf, err_cap, "module `%s` is currently unloading (retire_pending)", name);
                return false;
            }
            target_idx = (int)i;
            replacing = true;
            break;
        }
    }
    if (target_idx < 0) {
        for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
            if (g_k.slots[i] == NULL && g_k.staging_slots[i] == NULL) {
                target_idx = (int)i;
                break;
            }
        }
    }
    if (target_idx < 0) {
        snprintf(err_buf, err_cap, "registry full");
        return false;
    }
    if (g_k.staging_slots[target_idx] != NULL) {
        snprintf(err_buf, err_cap, "slot hot-swap already in progress");
        return false;
    }

    /* K5.8-A Ownership Gate: Pre-reserve BEFORE any worker creation or irreversible change! */
    mdl_reclaim_ticket_t ticket = MDL_RECLAIM_TICKET_INVALID;
    if (!mdl_reclaim_reserve(&g_k.reclaim_mgr, &ticket)) {
        mdl_reclaim_note_overflow(&g_k.reclaim_mgr);
        snprintf(err_buf, err_cap, "load rejected (DEFERRED_RECLAIM table full)");
        return false;
    }

    sim_slot_t *staging = sim_slot_create((int16_t)target_idx, name, staging_holds_lock);
    staging->is_staging = true;
    void *sender_q = NULL;
    if (staging_has_sender) {
        assert(mdl_wq_sender_acquire(&staging->wq_gate, &sender_q));
    }
    if (out_staging_created != NULL) *out_staging_created = staging;

    sim_slot_t *backup = replacing ? g_k.slots[target_idx] : NULL;
    g_k.staging_slots[target_idx] = staging;
    assert_ownership_invariant("load:after_staging_attach");

    /* Simulate module_init() running while rt_lock is released (concurrent events may happen!). */
    if (mid_init_hook != NULL) {
        mid_init_hook(mid_init_ctx);
    }

    /* Re-validate backup after reacquiring rt_lock. */
    sim_slot_t *cur_backup = (replacing && backup != NULL && g_k.slots[target_idx] == backup)
                                 ? backup
                                 : NULL;

    if (mode == LOAD_SIM_INIT_FAIL) {
        tbl_detach_slot((uint32_t)target_idx, staging, true, &g_k);
        mdl_reclaim_outcome_t ro = mdl_reclaim_retire_with_ticket(
            &g_k.reclaim_mgr, ticket, staging, staging->inst, staging->name,
            true, false, true, now_ms);
        assert(ro != MDL_RECLAIM_TABLE_FULL); /* Ticket mathematically forbids TABLE_FULL! */
        snprintf(err_buf, err_cap, "module_init() failed; rolled back (%s)",
                 (ro == MDL_RECLAIM_DONE_NOW) ? "DONE_NOW" : "DEFERRED_PENDING");
        assert_ownership_invariant("load:after_init_fail");
        return false;
    }

    if (persist) {
        if (mode == LOAD_SIM_PERSIST_FAIL) {
            tbl_detach_slot((uint32_t)target_idx, staging, true, &g_k);
            mdl_reclaim_outcome_t ro = mdl_reclaim_retire_with_ticket(
                &g_k.reclaim_mgr, ticket, staging, staging->inst, staging->name,
                false, false, true, now_ms);
            assert(ro != MDL_RECLAIM_TABLE_FULL);
            snprintf(err_buf, err_cap, "flash persist save failed (%s)",
                     (ro == MDL_RECLAIM_DONE_NOW) ? "rolled back" : "staging in DEFERRED_RECLAIM");
            assert_ownership_invariant("load:after_persist_fail");
            return false;
        }
        g_k.persist_writes++;
    }

    /* TX Phase 3: COMMIT */
    g_k.slots[target_idx] = staging;
    g_k.staging_slots[target_idx] = NULL;
    staging->is_staging = false;
    if (cur_backup != NULL && cur_backup->wq_gate.state == MDL_WQ_STATE_OPEN) {
        cur_backup->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }

    /* TX Phase 4: RETIRE_OLD */
    if (cur_backup != NULL) {
        mdl_reclaim_outcome_t ro = mdl_reclaim_retire_with_ticket(
            &g_k.reclaim_mgr, ticket, cur_backup, cur_backup->inst, cur_backup->name,
            false, false, true, now_ms);
        assert(ro != MDL_RECLAIM_TABLE_FULL);
    } else {
        mdl_reclaim_cancel_reserve(&g_k.reclaim_mgr, ticket);
    }

    assert_ownership_invariant("load:after_commit");
    return true;
}

/* ---- Mirrors mdl_kernel_rt.c supervisor_watchdog_task() tick ---- */
static void sim_supervisor_tick(uint32_t now_ms)
{
    (void)mdl_reclaim_supervisor_tick(&g_k.reclaim_mgr, now_ms);
    uint32_t promoted = 0u, retained = 0u;
    (void)mdl_reclaim_supervisor_retry_in_slot(&g_k.reclaim_mgr, &g_tbl_ops, now_ms,
                                               &promoted, &retained);

    for (uint32_t i = 0; i < TEST_MAX_SLOTS; i++) {
        sim_slot_t *s = g_k.slots[i];
        if (s == NULL || s->state == SLOT_EMPTY || s->retire_pending) continue;
        if (mdl_reclaim_is_deferred(&g_k.reclaim_mgr, s->inst)) continue;

        mdl_k1_action_t act = mdl_k1_supervisor_evaluate(&s->guard, now_ms);
        if (act == MDL_K1_ACT_KILL_WATCHDOG) {
            mdl_k1_guard_mark_fault(&s->guard, 0xFFFF0001u, 0u, 0u, 0x1000u, 0x2000u, "watchdog_timeout");
            mdl_reclaim_outcome_t ro = mdl_reclaim_retire(
                &g_k.reclaim_mgr, s, s->inst, s->name, true, true, false, now_ms);
            if (ro == MDL_RECLAIM_DONE_NOW) g_k.wd_done_events++;
            else if (ro == MDL_RECLAIM_DEFERRED_PENDING) g_k.wd_deferred_events++;
            else g_k.wd_table_full_events++;
        } else if (act == MDL_K1_ACT_RECLAIM_FAULTED) {
            mdl_reclaim_outcome_t ro = mdl_reclaim_retire(
                &g_k.reclaim_mgr, s, s->inst, s->name, true, true, false, now_ms);
            if (ro == MDL_RECLAIM_DONE_NOW) g_k.wd_done_events++;
            else if (ro == MDL_RECLAIM_DEFERRED_PENDING) g_k.wd_deferred_events++;
            else g_k.wd_table_full_events++;
        }
    }
    assert_ownership_invariant("supervisor_tick");
}

/* Helper: saturate all MDL_DEFERRED_RECLAIM_CAP entries with lock-holding instances. */
static void saturate_deferred_table(sim_slot_t *out_fillers[MDL_DEFERRED_RECLAIM_CAP], uint32_t now_ms)
{
    char err[128] = {0};
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "fill_%u", (unsigned)i);
        sim_slot_t *s = NULL;
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, now_ms + i, &s, err, sizeof(err)));
        out_fillers[i] = s;
        mdl_unload_result_t ur = mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, nm, now_ms + 100u + i);
        assert(ur == MDL_UNLOAD_DEFERRED_PENDING);
        assert_ownership_invariant("saturate");
    }
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == MDL_DEFERRED_RECLAIM_CAP);
    assert(mdl_reclaim_free_slots(&g_k.reclaim_mgr) == 0u);
}

/* ============================================================================
 * T1: Table full -> load (new, init_fail, persist_fail, hot-swap) rejected
 *     BEFORE irreversible transition; old instance stays 100% live & untouched.
 * ============================================================================ */
static void test_t1_table_full_rejects_loads_before_irreversible_switch(void)
{
    printf("[T1] CAP=%u: Table full rejects new load & hot-swap before irreversible switch...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();

    char err[128] = {0};
    sim_slot_t *old_v1 = NULL;
    assert(sim_load_image("app", false, false, false, LOAD_SIM_OK, NULL, NULL, 100u, &old_v1, err, sizeof(err)));
    assert(g_k.slots[0] == old_v1);

    sim_slot_t *fillers[MDL_DEFERRED_RECLAIM_CAP];
    saturate_deferred_table(fillers, 200u);

    uint32_t ledger_before = g_k.ledger_count;
    uint32_t persist_before = g_k.persist_writes;
    mdl_reclaim_stats_t st0;
    mdl_reclaim_get_stats(&g_k.reclaim_mgr, &st0);

    /* New load rejected before creating worker/staging */
    assert(!sim_load_image("new_mod", false, true, false, LOAD_SIM_INIT_FAIL, NULL, NULL, 400u, NULL, err, sizeof(err)));
    assert(strstr(err, "table full") != NULL);
    assert(g_k.ledger_count == ledger_before);

    /* Persist load rejected before flash write */
    assert(!sim_load_image("new_p", true, false, false, LOAD_SIM_PERSIST_FAIL, NULL, NULL, 410u, NULL, err, sizeof(err)));
    assert(strstr(err, "table full") != NULL);
    assert(g_k.persist_writes == persist_before);
    assert(g_k.ledger_count == ledger_before);

    /* Hot-swap of live old_v1 rejected; old_v1 remains untouched and running! */
    assert(!sim_load_image("app", true, false, false, LOAD_SIM_OK, NULL, NULL, 420u, NULL, err, sizeof(err)));
    assert(strstr(err, "table full") != NULL);
    assert(g_k.slots[0] == old_v1);
    assert(old_v1->state == SLOT_RUNNING);
    assert(old_v1->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(old_v1->wq_gate.state == MDL_WQ_STATE_OPEN);
    assert(g_k.ledger_count == ledger_before);

    mdl_reclaim_stats_t st1;
    mdl_reclaim_get_stats(&g_k.reclaim_mgr, &st1);
    assert(st1.table_overflows == st0.table_overflows + 3u);
    assert(st1.reserved == 0u);

    /* Release fillers & clean up everything -> exact once-only release! */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        fillers[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(500u);
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == 0u);
    assert(g_k.slots[0] == old_v1); /* old_v1 still alive! */

    mdl_unload_all_report_t rep;
    assert(mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 600u, &rep));
    assert_all_freed_exactly_once("T1");
    sim_kernel_teardown();
    printf("[T1] PASS\n");
}

/* ============================================================================
 * T2: Mid-init contention + staging init_fail while holding host lock:
 *     Reserved ticket guarantees staging ownership & old_v1 rollback intact!
 * ============================================================================ */
typedef struct {
    const char *bystander_name;
    mdl_unload_result_t bystander_res;
} mid_init_contention_ctx_t;

static void mid_init_unload_bystander(void *ctx)
{
    mid_init_contention_ctx_t *c = (mid_init_contention_ctx_t *)ctx;
    /* While staging holds the LAST reserved ticket during module_init(),
     * another lock-holding module tries to unload -> MUST NOT steal ticket,
     * MUST be retained in-slot with retire_pending=true! */
    c->bystander_res = mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops,
                                                c->bystander_name, 1050u);
}

static void test_t2_staging_init_fail_with_mid_init_contention(void)
{
    printf("[T2] CAP=%u: Mid-init contention + lock-holding staging init_fail + rollback...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    /* Fill CAP-1 deferred entries so exactly 1 entry remains free. */
    sim_slot_t *pre_fillers[MDL_DEFERRED_RECLAIM_CAP];
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "pre_%u", (unsigned)i);
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, 100u + i, &pre_fillers[i], err, sizeof(err)));
        assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, nm, 150u + i) == MDL_UNLOAD_DEFERRED_PENDING);
    }

    /* Load live old_v1 and a lock-holding bystander. */
    sim_slot_t *old_v1 = NULL;
    sim_slot_t *bystander = NULL;
    assert(sim_load_image("app", false, false, false, LOAD_SIM_OK, NULL, NULL, 200u, &old_v1, err, sizeof(err)));
    assert(sim_load_image("bystander", false, true, false, LOAD_SIM_OK, NULL, NULL, 210u, &bystander, err, sizeof(err)));

    /* Hot-swap app -> staging takes the LAST free slot via reserve(), then fails init while holding lock! */
    mid_init_contention_ctx_t mctx = {.bystander_name = "bystander", .bystander_res = MDL_UNLOAD_OK};
    sim_slot_t *staging_v2 = NULL;
    bool ok = sim_load_image("app", false, true, false, LOAD_SIM_INIT_FAIL,
                             mid_init_unload_bystander, &mctx, 1100u, &staging_v2, err, sizeof(err));
    assert(!ok);
    assert(strstr(err, "DEFERRED_PENDING") != NULL);
    assert(mctx.bystander_res == MDL_UNLOAD_RETAINED_TABLE_FULL);
    assert(bystander->retire_pending);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, staging_v2));

    /* Old instance MUST remain 100% live & untouched (rollback semantics preserved)! */
    assert(g_k.slots[old_v1->inst.slot_id] == old_v1);
    assert(old_v1->state == SLOT_RUNNING);
    assert(old_v1->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(old_v1->wq_gate.state == MDL_WQ_STATE_OPEN);

    /* Release locks; supervisor must recover pre_fillers, staging_v2, and in-slot bystander! */
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        pre_fillers[i]->release_lock_cmd = true;
    }
    staging_v2->release_lock_cmd = true;
    bystander->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(1200u);

    /* old_v1 still alive; all others reclaimed & freed exactly once */
    assert(g_k.slots[old_v1->inst.slot_id] == old_v1);
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == 0u);
    assert(g_k.live_slot_objs == 1u);

    mdl_unload_all_report_t rep;
    assert(mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 1300u, &rep));
    assert_all_freed_exactly_once("T2");
    sim_kernel_teardown();
    printf("[T2] PASS\n");
}

/* ============================================================================
 * T3: Staging persist_fail with undrained in-flight sender + rollback intact.
 * ============================================================================ */
static void test_t3_staging_persist_fail_deferred_and_rollback(void)
{
    printf("[T3] CAP=%u: Staging persist_fail with in-flight sender + old_v1 rollback...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    sim_slot_t *pre_fillers[MDL_DEFERRED_RECLAIM_CAP];
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "pf_%u", (unsigned)i);
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, 100u + i, &pre_fillers[i], err, sizeof(err)));
        assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, nm, 150u + i) == MDL_UNLOAD_DEFERRED_PENDING);
    }

    sim_slot_t *old_v1 = NULL;
    assert(sim_load_image("drv", true, false, false, LOAD_SIM_OK, NULL, NULL, 200u, &old_v1, err, sizeof(err)));
    uint32_t pwrites = g_k.persist_writes;

    sim_slot_t *staging_v2 = NULL;
    bool ok = sim_load_image("drv", true, false, true, LOAD_SIM_PERSIST_FAIL,
                             NULL, NULL, 300u, &staging_v2, err, sizeof(err));
    assert(!ok);
    assert(strstr(err, "DEFERRED_RECLAIM") != NULL);
    assert(g_k.persist_writes == pwrites);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, staging_v2));
    assert(g_k.slots[old_v1->inst.slot_id] == old_v1);
    assert(old_v1->state == SLOT_RUNNING);

    /* Supervisor tick while sender still active -> keeps staging_v2 intact! */
    sim_supervisor_tick(350u);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, staging_v2));
    assert(staging_v2->exec_block->magic == MAGIC_EXEC_ALIVE);

    /* Release sender & pre_fillers -> supervisor recovers all! */
    mdl_wq_sender_release(&staging_v2->wq_gate);
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        pre_fillers[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(400u);
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == 0u);
    assert(g_k.slots[old_v1->inst.slot_id] == old_v1);

    mdl_unload_all_report_t rep;
    assert(mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 500u, &rep));
    assert_all_freed_exactly_once("T3");
    sim_kernel_teardown();
    printf("[T3] PASS\n");
}

/* ============================================================================
 * T4: Hot-swap COMMIT + RETIRE_OLD under mid-init contention:
 *     Reserved ticket guarantees old lock-holding instance enters DEFERRED_RECLAIM
 *     with zero TABLE_FULL, zero pointer loss, and V2 stays live.
 * ============================================================================ */
static void test_t4_hotswap_retire_old_guaranteed_by_ticket(void)
{
    printf("[T4] CAP=%u: Hot-swap COMMIT + RETIRE_OLD guaranteed by reserved ticket...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    sim_slot_t *pre_fillers[MDL_DEFERRED_RECLAIM_CAP];
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "hs_%u", (unsigned)i);
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, 100u + i, &pre_fillers[i], err, sizeof(err)));
        assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, nm, 150u + i) == MDL_UNLOAD_DEFERRED_PENDING);
    }

    sim_slot_t *svc_v1 = NULL;
    sim_slot_t *bystander = NULL;
    assert(sim_load_image("svc", false, true, false, LOAD_SIM_OK, NULL, NULL, 200u, &svc_v1, err, sizeof(err)));
    assert(sim_load_image("by2", false, true, false, LOAD_SIM_OK, NULL, NULL, 210u, &bystander, err, sizeof(err)));

    mid_init_contention_ctx_t mctx = {.bystander_name = "by2", .bystander_res = MDL_UNLOAD_OK};
    sim_slot_t *svc_v2 = NULL;
    assert(sim_load_image("svc", false, false, false, LOAD_SIM_OK,
                          mid_init_unload_bystander, &mctx, 300u, &svc_v2, err, sizeof(err)));
    assert(mctx.bystander_res == MDL_UNLOAD_RETAINED_TABLE_FULL);
    assert(bystander->retire_pending);
    assert(g_k.slots[svc_v2->inst.slot_id] == svc_v2);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, svc_v1));
    assert(svc_v2->state == SLOT_RUNNING && svc_v2->exec_block->magic == MAGIC_EXEC_ALIVE);

    /* Release svc_v1 lock -> supervisor frees svc_v1, promotes/recovers bystander, V2 stays alive! */
    svc_v1->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(400u);
    assert(g_k.slots[svc_v2->inst.slot_id] == svc_v2);
    assert(svc_v2->exec_block->magic == MAGIC_EXEC_ALIVE);
    /* Because svc_v1 freed a deferred entry, bystander (still holding lock) should be promoted! */
    assert(!bystander->retire_pending);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, bystander));

    /* Now release remaining locks and unload svc_v2. */
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        pre_fillers[i]->release_lock_cmd = true;
    }
    bystander->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(500u);

    mdl_unload_all_report_t rep;
    assert(mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 600u, &rep));
    assert_all_freed_exactly_once("T4");
    sim_kernel_teardown();
    printf("[T4] PASS\n");
}

/* ============================================================================
 * T5: Watchdog timeout when deferred table is FULL:
 *     - Reports TABLE_FULL (never misreports DEFERRED_PENDING).
 *     - Retains ownership in s_slots[] and retries every supervisor tick.
 *     - Once capacity opens, enters DEFERRED_RECLAIM (free_obj=false) and
 *       reclaims resources once while keeping SLOT_FAULTED until unloaded.
 * ============================================================================ */
static void test_t5_watchdog_table_full_retains_and_retries(void)
{
    printf("[T5] CAP=%u: Watchdog TABLE_FULL retains in-slot, no false queue, retries to recovery...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    sim_slot_t *wd_mod = NULL;
    assert(sim_load_image("wd_mod", false, true, false, LOAD_SIM_OK, NULL, NULL, 100u, &wd_mod, err, sizeof(err)));
    mdl_k1_guard_work_begin(&wd_mod->guard, 100u);

    sim_slot_t *fillers[MDL_DEFERRED_RECLAIM_CAP];
    saturate_deferred_table(fillers, 200u);

    /* Trigger watchdog timeout (> 3000ms) while table is FULL. */
    sim_supervisor_tick(4000u);
    assert(g_k.wd_table_full_events == 1u);
    assert(g_k.wd_deferred_events == 0u);
    assert(g_k.slots[wd_mod->inst.slot_id] == wd_mod);
    assert(wd_mod->guard.faulted && !wd_mod->guard.reclaimed);

    /* Next tick still full -> retries via MDL_K1_ACT_RECLAIM_FAULTED, still retained! */
    sim_supervisor_tick(4100u);
    assert(g_k.wd_table_full_events == 2u);
    assert(g_k.slots[wd_mod->inst.slot_id] == wd_mod);
    assert(!wd_mod->guard.reclaimed);

    /* Free 1 filler -> next tick recovers filler AND queues wd_mod into DEFERRED_RECLAIM! */
    fillers[0]->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(4200u);
    assert(g_k.wd_deferred_events == 1u);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, wd_mod));
    assert(g_k.slots[wd_mod->inst.slot_id] == wd_mod); /* keep_fault_state=true, free_obj=false */

    /* Release wd_mod lock -> resources reclaimed once, shell stays SLOT_FAULTED in s_slots[]! */
    wd_mod->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(4300u);
    assert(g_k.slots[wd_mod->inst.slot_id] == wd_mod);
    assert(wd_mod->state == SLOT_FAULTED);
    assert(wd_mod->guard.reclaimed);
    assert(g_k.ledger[wd_mod->ledger_idx].reclaim_count == 1u);
    assert(g_k.ledger[wd_mod->ledger_idx].free_count == 0u);

    /* Unload remaining fillers + faulted wd_mod shell -> everything freed exactly once! */
    for (uint32_t i = 1; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        fillers[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(4400u);

    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "wd_mod", 4500u) == MDL_UNLOAD_OK);
    assert_all_freed_exactly_once("T5");
    sim_kernel_teardown();
    printf("[T5] PASS\n");
}

/* ============================================================================
 * T6: Named unload when deferred table is FULL:
 *     (a) unlocked module still unloads immediately (MDL_UNLOAD_OK)
 *     (b) locked module retained in-slot (MDL_UNLOAD_RETAINED_TABLE_FULL),
 *         retried & freed once by supervisor even while table stays full!
 *     (c) already-deferred watchdog slot upgrades to free_obj=true even when full,
 *         and repeated named unload reports MDL_UNLOAD_ALREADY_DEFERRED.
 * ============================================================================ */
static void test_t6_named_unload_table_full_all_branches(void)
{
    printf("[T6] CAP=%u: Named unload under TABLE_FULL (clean / locked-retained / wd-upgrade)...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    /* Put 1 watchdog-deferred slot into table (occupies 1 entry with free_obj=false). */
    sim_slot_t *wd_in_tbl = NULL;
    assert(sim_load_image("wd_slot", false, true, false, LOAD_SIM_OK, NULL, NULL, 100u, &wd_in_tbl, err, sizeof(err)));
    mdl_k1_guard_work_begin(&wd_in_tbl->guard, 100u);

    /* Fill remaining CAP-1 entries with detached deferred modules. */
    sim_slot_t *fillers[MDL_DEFERRED_RECLAIM_CAP];
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "tf_%u", (unsigned)i);
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, 120u + i, &fillers[i], err, sizeof(err)));
        assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, nm, 150u + i) == MDL_UNLOAD_DEFERRED_PENDING);
    }

    /* Also load an unlocked clean module and a locked module BEFORE saturating the last slot. */
    sim_slot_t *clean_mod = NULL;
    sim_slot_t *locked_mod = NULL;
    assert(sim_load_image("clean_mod", false, false, false, LOAD_SIM_OK, NULL, NULL, 200u, &clean_mod, err, sizeof(err)));
    assert(sim_load_image("locked_mod", false, true, false, LOAD_SIM_OK, NULL, NULL, 210u, &locked_mod, err, sizeof(err)));

    /* Now watchdog pushes wd_in_tbl into the LAST deferred slot -> table is 100% FULL! */
    sim_supervisor_tick(4000u);
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == MDL_DEFERRED_RECLAIM_CAP);
    assert(mdl_reclaim_is_deferred_obj(&g_k.reclaim_mgr, wd_in_tbl));
    assert(g_k.slots[wd_in_tbl->inst.slot_id] == wd_in_tbl);

    /* (a) Clean unlocked module unloads immediately even while table is FULL! */
    mdl_reclaim_stats_t st_before_clean;
    mdl_reclaim_get_stats(&g_k.reclaim_mgr, &st_before_clean);
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "clean_mod", 4100u) == MDL_UNLOAD_OK);
    mdl_reclaim_stats_t st_after_clean;
    mdl_reclaim_get_stats(&g_k.reclaim_mgr, &st_after_clean);
    assert(st_after_clean.table_overflows == st_before_clean.table_overflows); /* No false overflow! */
    assert_ownership_invariant("T6:after_clean");

    /* (b) Locked module cannot enter full table -> retained in s_slots[] with retire_pending! */
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "locked_mod", 4110u) == MDL_UNLOAD_RETAINED_TABLE_FULL);
    assert(g_k.slots[locked_mod->inst.slot_id] == locked_mod);
    assert(locked_mod->retire_pending);
    assert(locked_mod->wq_gate.state == MDL_WQ_STATE_CLOSING);
    /* Repeated named unload still sees it in-slot and returns RETAINED_TABLE_FULL */
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "locked_mod", 4120u) == MDL_UNLOAD_RETAINED_TABLE_FULL);
    /* Attempting to hot-swap a retire_pending module is cleanly rejected */
    assert(!sim_load_image("locked_mod", false, false, false, LOAD_SIM_OK, NULL, NULL, 4125u, NULL, err, sizeof(err)));
    assert(strstr(err, "retire_pending") != NULL);

    /* (c) Already-deferred wd_slot detaches & upgrades free_obj=true with ZERO extra slots! */
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "wd_slot", 4130u) == MDL_UNLOAD_DEFERRED_PENDING);
    assert(g_k.slots[wd_in_tbl->inst.slot_id] == NULL);
    /* Repeated named unload reports ALREADY_DEFERRED (never NOT_FOUND or OK!) */
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "wd_slot", 4140u) == MDL_UNLOAD_ALREADY_DEFERRED);
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "absent_mod", 4150u) == MDL_UNLOAD_NOT_FOUND);
    assert_ownership_invariant("T6:after_wd_upgrade");

    /* (d) Release locked_mod while table is STILL 100% full -> supervisor frees it in-slot! */
    locked_mod->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(4200u);
    assert(g_k.slots[locked_mod->inst.slot_id] == NULL);
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == MDL_DEFERRED_RECLAIM_CAP);

    /* Release remaining deferred entries -> all freed exactly once! */
    wd_in_tbl->release_lock_cmd = true;
    for (uint32_t i = 0; i + 1u < MDL_DEFERRED_RECLAIM_CAP; i++) {
        fillers[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(4300u);
    assert_all_freed_exactly_once("T6");
    sim_kernel_teardown();
    printf("[T6] PASS\n");
}

/* ============================================================================
 * T7: Unload-all with CAP overflow + SECOND unload-all while pending > 0
 *     MUST NOT falsely report success!
 * ============================================================================ */
static void test_t7_unload_all_and_second_call_while_pending(void)
{
    printf("[T7] CAP=%u: Unload-all overflow + second unload-all while pending > 0...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    /* Load 1 clean + (CAP + 1) lock-holding modules */
    sim_slot_t *clean = NULL;
    assert(sim_load_image("m_clean", false, false, false, LOAD_SIM_OK, NULL, NULL, 100u, &clean, err, sizeof(err)));

    sim_slot_t *locked[MDL_DEFERRED_RECLAIM_CAP + 1u];
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP + 1u; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "m_lock_%u", (unsigned)i);
        assert(sim_load_image(nm, false, true, false, LOAD_SIM_OK, NULL, NULL, 110u + i, &locked[i], err, sizeof(err)));
    }

    /* 1st unload-all: clean stops now, CAP go to deferred, 1 stays retained in-slot -> MUST return false! */
    mdl_unload_all_report_t rep1;
    bool ok1 = mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 200u, &rep1);
    assert(!ok1);
    assert(rep1.stopped_now == 1u);
    assert(rep1.queued_deferred == MDL_DEFERRED_RECLAIM_CAP);
    assert(rep1.retained_in_slot == 1u);
    assert(rep1.total_pending == MDL_DEFERRED_RECLAIM_CAP);
    assert(rep1.total_retained == 1u);
    assert_ownership_invariant("T7:after_unload1");

    /* Release ONLY the retained in-slot module and tick supervisor -> s_slots[] becomes 100% EMPTY,
     * while deferred table STILL has CAP pending instances! */
    locked[MDL_DEFERRED_RECLAIM_CAP]->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(300u);
    for (uint32_t s = 0; s < TEST_MAX_SLOTS; s++) {
        assert(g_k.slots[s] == NULL);
    }
    assert(mdl_reclaim_pending_count(&g_k.reclaim_mgr) == MDL_DEFERRED_RECLAIM_CAP);

    /* 2nd unload-all while s_slots[] is EMPTY but pending > 0 -> MUST STILL RETURN FALSE! */
    mdl_unload_all_report_t rep2;
    bool ok2 = mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 350u, &rep2);
    assert(!ok2);
    assert(rep2.stopped_now == 0u);
    assert(rep2.queued_deferred == 0u);
    assert(rep2.retained_in_slot == 0u);
    assert(rep2.total_pending == MDL_DEFERRED_RECLAIM_CAP);
    assert(rep2.total_retained == 0u);

    /* Release all remaining pending instances -> supervisor reclaims them all! */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        locked[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(400u);

    /* 3rd unload-all now that everything is genuinely reclaimed -> returns true! */
    mdl_unload_all_report_t rep3;
    bool ok3 = mdl_reclaim_unload_all(&g_k.reclaim_mgr, &g_tbl_ops, 450u, &rep3);
    assert(ok3);
    assert(rep3.total_pending == 0u && rep3.total_retained == 0u);

    assert_all_freed_exactly_once("T7");
    sim_kernel_teardown();
    printf("[T7] PASS\n");
}

/* ============================================================================
 * T8: Normal-path regression & rollback loop (20 cycles, zero ticket/mem leak).
 * ============================================================================ */
static void test_t8_normal_paths_and_rollback_regression(void)
{
    printf("[T8] CAP=%u: Normal load/hot-swap/rollback/unload regression (12 cycles)...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    for (uint32_t c = 0; c < 12u; c++) {
        sim_slot_t *v1 = NULL;
        assert(sim_load_image("norm", false, false, false, LOAD_SIM_OK, NULL, NULL, 1000u + c * 10u, &v1, err, sizeof(err)));
        /* Failed init rollback preserves v1 */
        assert(!sim_load_image("norm", false, false, false, LOAD_SIM_INIT_FAIL, NULL, NULL, 1001u + c * 10u, NULL, err, sizeof(err)));
        assert(g_k.slots[v1->inst.slot_id] == v1);
        /* Failed persist rollback preserves v1 */
        assert(!sim_load_image("norm", true, false, false, LOAD_SIM_PERSIST_FAIL, NULL, NULL, 1002u + c * 10u, NULL, err, sizeof(err)));
        assert(g_k.slots[v1->inst.slot_id] == v1);
        /* Successful hot-swap replaces v1 with v2 */
        sim_slot_t *v2 = NULL;
        assert(sim_load_image("norm", true, false, false, LOAD_SIM_OK, NULL, NULL, 1003u + c * 10u, &v2, err, sizeof(err)));
        assert(g_k.slots[v2->inst.slot_id] == v2);
        /* Unload v2 */
        assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "norm", 1004u + c * 10u) == MDL_UNLOAD_OK);
        assert(g_k.reclaim_mgr.stats.reserved == 0u);
        assert(g_k.reclaim_mgr.stats.pending == 0u);
    }

    assert_all_freed_exactly_once("T8");
    sim_kernel_teardown();
    printf("[T8] PASS\n");
}

/* ============================================================================
 * T9: Watchdog TABLE_FULL retained in-slot, then named unload while STILL full:
 *     Must transition ownership intent to retire_pending (free_obj=true),
 *     keep unique owner in s_slots[], and recover+free exactly once on retry.
 * ============================================================================ */
static void test_t9_watchdog_table_full_then_unload_upgrade(void)
{
    printf("[T9] CAP=%u: Watchdog TABLE_FULL -> unload while still full -> supervisor frees once...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    sim_slot_t *wd = NULL;
    assert(sim_load_image("wd_u", false, true, false, LOAD_SIM_OK, NULL, NULL, 100u, &wd, err, sizeof(err)));
    mdl_k1_guard_work_begin(&wd->guard, 100u);

    sim_slot_t *fillers[MDL_DEFERRED_RECLAIM_CAP];
    saturate_deferred_table(fillers, 200u);

    /* Watchdog fires while table is FULL -> stays in s_slots[], faulted=true, reclaimed=false. */
    sim_supervisor_tick(4000u);
    assert(g_k.wd_table_full_events == 1u);
    assert(g_k.slots[wd->inst.slot_id] == wd);
    assert(wd->guard.faulted && !wd->guard.reclaimed && !wd->retire_pending);

    /* User calls named unload while table is STILL FULL -> marks retire_pending=true! */
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "wd_u", 4050u) == MDL_UNLOAD_RETAINED_TABLE_FULL);
    assert(g_k.slots[wd->inst.slot_id] == wd);
    assert(wd->retire_pending);

    /* Supervisor tick while still full & locked -> does NOT re-run watchdog, keeps retained. */
    uint32_t wd_tf_before = g_k.wd_table_full_events;
    sim_supervisor_tick(4100u);
    assert(g_k.wd_table_full_events == wd_tf_before);
    assert(g_k.slots[wd->inst.slot_id] == wd);

    /* Release wd lock while table is STILL FULL -> supervisor_retry_in_slot reclaims & frees wd! */
    wd->release_lock_cmd = true;
    sleep_ms_os(20u);
    sim_supervisor_tick(4200u);
    assert(g_k.slots[0] == NULL);
    assert(g_k.ledger[wd->ledger_idx].reclaim_count == 1u);
    assert(g_k.ledger[wd->ledger_idx].free_count == 1u);

    /* Release fillers -> all freed exactly once. */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        fillers[i]->release_lock_cmd = true;
    }
    sleep_ms_os(20u);
    sim_supervisor_tick(4300u);
    assert_all_freed_exactly_once("T9");
    sim_kernel_teardown();
    printf("[T9] PASS\n");
}

/* ============================================================================
 * T10: Concurrent unload of backup during hot-swap module_init() window:
 *      Must re-validate cur_backup, NEVER double-retire freed backup, and
 *      cleanly cancel unused reserved ticket.
 * ============================================================================ */
static void mid_init_unload_backup_clean(void *ctx)
{
    const char *name = (const char *)ctx;
    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, name, 2050u) == MDL_UNLOAD_OK);
}

static void test_t10_concurrent_unload_of_backup_during_init(void)
{
    printf("[T10] CAP=%u: Concurrent unload of backup during hot-swap init window...\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    sim_kernel_reset();
    char err[128] = {0};

    sim_slot_t *v1 = NULL;
    assert(sim_load_image("swap_m", false, false, false, LOAD_SIM_OK, NULL, NULL, 100u, &v1, err, sizeof(err)));

    sim_slot_t *v2 = NULL;
    assert(sim_load_image("swap_m", false, false, false, LOAD_SIM_OK,
                          mid_init_unload_backup_clean, (void *)"swap_m", 2100u, &v2, err, sizeof(err)));
    assert(g_k.slots[v2->inst.slot_id] == v2);
    assert(g_k.reclaim_mgr.stats.reserved == 0u);
    assert(g_k.reclaim_mgr.stats.pending == 0u);

    assert(mdl_reclaim_unload_named(&g_k.reclaim_mgr, &g_tbl_ops, "swap_m", 2200u) == MDL_UNLOAD_OK);
    assert_all_freed_exactly_once("T10");
    sim_kernel_teardown();
    printf("[T10] PASS\n");
}

int main(void)
{
    setvbuf(stdout, NULL, _IONBF, 0);
    printf("=== K5.8-A Low-Capacity Reclaim Ownership & Unload Tests (CAP=%u) ===\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    test_t1_table_full_rejects_loads_before_irreversible_switch();
    test_t2_staging_init_fail_with_mid_init_contention();
    test_t3_staging_persist_fail_deferred_and_rollback();
    test_t4_hotswap_retire_old_guaranteed_by_ticket();
    test_t5_watchdog_table_full_retains_and_retries();
    test_t6_named_unload_table_full_all_branches();
    test_t7_unload_all_and_second_call_while_pending();
    test_t8_normal_paths_and_rollback_regression();
    test_t9_watchdog_table_full_then_unload_upgrade();
    test_t10_concurrent_unload_of_backup_during_init();
    printf("=== ALL K5.8-A OWNERSHIP TESTS PASSED (CAP=%u) ===\n",
           (unsigned)MDL_DEFERRED_RECLAIM_CAP);
    return 0;
}
