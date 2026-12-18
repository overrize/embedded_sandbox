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

#include "mdl_reclaim_mgr.h"
#include "mdl_rpc_pool.h"
#include "mdl_service.h"
#include "mdl_wq_lifecycle.h"

/*
 * K5.7-C Real Call-Order Integration Test:
 *   Unified DEFERRED_RECLAIM Lifecycle Manager + Real OS Threads + Memory Baseline.
 *
 * Verifies the P0 memory-safety invariant across ALL retirement paths
 * (unload, watchdog, init_fail, hot-swap RETIRE_OLD):
 *   1. Module worker holds a host lock for > 250ms.
 *   2. stop_worker_task() times out waiting for host_lock_depth==0 and returns false.
 *   3. Code (exec_block), heap (allocs[]), task stack, work_q, and active RPCs
 *      remain 100% valid & untouched while worker is alive (zero UAF!).
 *   4. unload() refuses to report success early (returns false with DEFERRED_RECLAIM).
 *   5. Module releases host lock.
 *   6. Supervisor tick safely stops worker, destroys work_q, and reclaims all resources.
 *   7. Memory statistics (exec bytes, heap bytes, slot structs, RPC pool) return to 0 baseline.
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

#define MAGIC_EXEC_ALIVE  0xEC0DE111u
#define MAGIC_EXEC_FREED  0xDEAD0111u
#define MAGIC_HEAP_ALIVE  0xA110C222u
#define MAGIC_HEAP_FREED  0xDEAD0222u
#define MAGIC_Q_ALIVE     0x51554555u
#define MAGIC_Q_DESTROYED 0xDEAD0333u
#define MAGIC_STACK_ALIVE 0x57AC4444u
#define MAGIC_STACK_FREED 0xDEAD0444u

typedef struct {
    volatile uint32_t magic;
    size_t            size;
} mock_block_t;

typedef struct {
    volatile uint32_t magic;
} mock_queue_t;

typedef struct {
    mdl_inst_id_t     inst;
    char              name[16];
    mdl_wq_gate_t     wq_gate;
    mock_queue_t     *work_q;
    mock_block_t     *exec_block;
    mock_block_t     *heap_alloc;
    mock_block_t     *task_stack;
    bool              trap_bound;
    volatile bool     worker_alive;
    volatile bool     worker_started;
    volatile bool     release_lock_cmd;
    volatile bool     exit_worker_cmd;
    volatile uint32_t worker_uaf_detected;
    volatile uint32_t worker_checks_passed;
    test_thr_t        worker_thr;
    bool              has_thread;
    uint32_t          stop_wait_ms;
    uint32_t          reclaim_calls;
} sim_slot_t;

typedef struct {
    test_mtx_t        os_mtx;
    mdl_rpc_pool_t    rpc_pool;
    mdl_reclaim_mgr_t reclaim_mgr;
    size_t            live_exec_bytes;
    size_t            live_heap_bytes;
    size_t            live_stack_bytes;
    uint32_t          live_queues;
    uint32_t          live_slot_objs;
    uint32_t          reclaim_total_calls;
    uint32_t          free_slot_total_calls;
} sim_rt_t;

static sim_rt_t g_rt;

static void wq_lock_cb(void *ctx)      { mtx_lock(&((sim_rt_t *)ctx)->os_mtx); }
static void wq_unlock_cb(void *ctx)    { mtx_unlock(&((sim_rt_t *)ctx)->os_mtx); }
static void wq_sleep_cb(uint32_t ms, void *ctx) { (void)ctx; sleep_ms_os(ms); }

static void rpc_lock_cb(void *ctx)     { mtx_lock(&((sim_rt_t *)ctx)->os_mtx); }
static void rpc_unlock_cb(void *ctx)   { mtx_unlock(&((sim_rt_t *)ctx)->os_mtx); }
static void rpc_reset_cb(uint32_t i, void *ctx)  { (void)i; (void)ctx; }
static void rpc_signal_cb(uint32_t i, void *ctx) { (void)i; (void)ctx; }

static sim_slot_t *sim_slot_create(int16_t slot_id, uint32_t gen, const char *name,
                                   uint32_t stop_wait_ms)
{
    sim_slot_t *s = (sim_slot_t *)calloc(1, sizeof(sim_slot_t));
    assert(s != NULL);
    s->inst.slot_id = slot_id;
    s->inst.generation = gen;
    snprintf(s->name, sizeof(s->name), "%.15s", name);
    s->stop_wait_ms = stop_wait_ms;
    s->trap_bound = true;

    s->work_q = (mock_queue_t *)calloc(1, sizeof(mock_queue_t));
    assert(s->work_q != NULL);
    s->work_q->magic = MAGIC_Q_ALIVE;
    g_rt.live_queues++;

    s->exec_block = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->exec_block != NULL);
    s->exec_block->magic = MAGIC_EXEC_ALIVE;
    s->exec_block->size = 4096u;
    g_rt.live_exec_bytes += s->exec_block->size;

    s->heap_alloc = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->heap_alloc != NULL);
    s->heap_alloc->magic = MAGIC_HEAP_ALIVE;
    s->heap_alloc->size = 512u;
    g_rt.live_heap_bytes += s->heap_alloc->size;

    s->task_stack = (mock_block_t *)calloc(1, sizeof(mock_block_t));
    assert(s->task_stack != NULL);
    s->task_stack->magic = MAGIC_STACK_ALIVE;
    s->task_stack->size = 4096u;
    g_rt.live_stack_bytes += s->task_stack->size;

    mdl_wq_os_ops_t ops = {
        .lock = wq_lock_cb,
        .unlock = wq_unlock_cb,
        .sleep_ms = wq_sleep_cb,
        .os_ctx = &g_rt,
    };
    mdl_wq_gate_init(&s->wq_gate, (void *)s->work_q, &ops);
    g_rt.live_slot_objs++;
    return s;
}

/* Real OS thread simulating a module worker holding a host mutex for > 250ms. */
static THR_RET lock_holding_worker_fn(void *arg)
{
    sim_slot_t *s = (sim_slot_t *)arg;
    s->worker_alive = true;

    /* Acquire host lock before signaling readiness to caller. */
    mdl_wq_host_lock_enter(&s->wq_gate);
    s->worker_started = true;

    /* Hold lock while repeatedly touching code, heap, stack, and queue to prove ZERO UAF! */
    while (!s->release_lock_cmd) {
        if (s->exec_block == NULL || s->exec_block->magic != MAGIC_EXEC_ALIVE ||
            s->heap_alloc == NULL || s->heap_alloc->magic != MAGIC_HEAP_ALIVE ||
            s->task_stack == NULL || s->task_stack->magic != MAGIC_STACK_ALIVE ||
            s->work_q == NULL || s->work_q->magic != MAGIC_Q_ALIVE ||
            !s->trap_bound) {
            s->worker_uaf_detected++;
        } else {
            s->worker_checks_passed++;
        }
        sleep_ms_os(5u);
    }

    /* Release host lock so supervisor can now safely stop us. */
    mdl_wq_host_lock_exit(&s->wq_gate);

    while (!s->exit_worker_cmd) {
        sleep_ms_os(2u);
    }
    s->worker_alive = false;
    return THR_OK;
}

/* Mirrors mdl_kernel_rt.c stop_worker_task() exact semantics. */
static bool sim_try_stop_and_drain(void *slot_obj, bool force_kill, void *ctx)
{
    (void)force_kill;
    sim_rt_t *rt = (sim_rt_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;

    mdl_wq_begin_close(&s->wq_gate);
    (void)mdl_rpc_pool_cancel_provider(&rt->rpc_pool, s->inst, false, false);

    bool senders_drained = mdl_wq_wait_senders_drained(&s->wq_gate, s->stop_wait_ms);
    bool worker_stopped = true;

    if (s->worker_alive) {
        if (mdl_wq_wait_host_locks_released(&s->wq_gate, s->stop_wait_ms) == MDL_WQ_KILL_OK_SAFE) {
            /* Safe to stop worker now (host_lock_depth == 0). */
            s->exit_worker_cmd = true;
            if (s->has_thread) {
                thr_join(s->worker_thr);
                s->has_thread = false;
            }
            s->worker_alive = false;
        } else {
            /* Worker STILL holds host lock: MUST return false and leave resources intact! */
            worker_stopped = false;
        }
    }

    if (worker_stopped) {
        s->trap_bound = false;
    }

    if (worker_stopped && senders_drained) {
        void *q_raw = NULL;
        if (mdl_wq_try_destroy(&s->wq_gate, &q_raw) && q_raw != NULL) {
            mock_queue_t *q = (mock_queue_t *)q_raw;
            assert(q->magic == MAGIC_Q_ALIVE);
            q->magic = MAGIC_Q_DESTROYED;
            free(q);
            rt->live_queues--;
        }
        s->work_q = NULL;
        return true;
    }
    return false;
}

/* Mirrors mdl_kernel_rt.c reclaim_slot_resources(): called ONLY after stop==true! */
static void sim_reclaim_resources(void *slot_obj, bool keep_fault_state, void *ctx)
{
    (void)keep_fault_state;
    sim_rt_t *rt = (sim_rt_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;

    /* P0 invariant: worker MUST be dead and work_q MUST be destroyed before reclaim! */
    assert(!s->worker_alive);
    assert(s->work_q == NULL);
    assert(!s->trap_bound);

    (void)mdl_rpc_pool_cancel_caller(&rt->rpc_pool, s->inst);
    (void)mdl_rpc_pool_cancel_provider(&rt->rpc_pool, s->inst, false, true);
    mdl_svc_broker_on_inst_unload(s->inst);

    if (s->exec_block != NULL) {
        assert(s->exec_block->magic == MAGIC_EXEC_ALIVE);
        rt->live_exec_bytes -= s->exec_block->size;
        s->exec_block->magic = MAGIC_EXEC_FREED;
        free(s->exec_block);
        s->exec_block = NULL;
    }
    if (s->heap_alloc != NULL) {
        assert(s->heap_alloc->magic == MAGIC_HEAP_ALIVE);
        rt->live_heap_bytes -= s->heap_alloc->size;
        s->heap_alloc->magic = MAGIC_HEAP_FREED;
        free(s->heap_alloc);
        s->heap_alloc = NULL;
    }
    if (s->task_stack != NULL) {
        assert(s->task_stack->magic == MAGIC_STACK_ALIVE);
        rt->live_stack_bytes -= s->task_stack->size;
        s->task_stack->magic = MAGIC_STACK_FREED;
        free(s->task_stack);
        s->task_stack = NULL;
    }
    s->reclaim_calls++;
    rt->reclaim_total_calls++;
}

static void sim_free_slot_obj(void *slot_obj, void *ctx)
{
    sim_rt_t *rt = (sim_rt_t *)ctx;
    sim_slot_t *s = (sim_slot_t *)slot_obj;
    assert(!s->worker_alive);
    assert(s->exec_block == NULL && s->heap_alloc == NULL && s->task_stack == NULL);
    free(s);
    rt->live_slot_objs--;
    rt->free_slot_total_calls++;
}

static void sim_rt_reset(void)
{
    memset(&g_rt, 0, sizeof(g_rt));
    mtx_init(&g_rt.os_mtx);
    mdl_rpc_os_ops_t rpc_ops = {
        .lock = rpc_lock_cb,
        .unlock = rpc_unlock_cb,
        .reset_waiter = rpc_reset_cb,
        .signal_waiter = rpc_signal_cb,
        .os_ctx = &g_rt,
    };
    mdl_rpc_pool_init(&g_rt.rpc_pool, &rpc_ops);
    mdl_svc_broker_ops_t svc_ops = {0};
    mdl_svc_broker_init(&svc_ops);

    mdl_reclaim_ops_t rops = {
        .try_stop_and_drain = sim_try_stop_and_drain,
        .reclaim_resources  = sim_reclaim_resources,
        .free_slot_obj      = sim_free_slot_obj,
        .ctx                = &g_rt,
    };
    mdl_reclaim_mgr_init(&g_rt.reclaim_mgr, &rops);
}

static void sim_rt_teardown(void)
{
    mtx_destroy(&g_rt.os_mtx);
}

static bool sim_unload(sim_slot_t *s, char *err_buf, size_t err_cap)
{
    mdl_reclaim_outcome_t ro = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                  s, s->inst, s->name,
                                                  false, false, true, 1000u);
    if (ro == MDL_RECLAIM_DONE_NOW) {
        return true;
    }
    snprintf(err_buf, err_cap, "unload deferred (DEFERRED_RECLAIM): `%s`", s->name);
    return false;
}

/* ============================================================================
 * T1: Exact 7-step K5.7-C integration test with REAL >250ms host lock hold.
 * ============================================================================ */
static void test_t1_seven_step_host_lock_deferred_reclaim(void)
{
    printf("[T1] 7-step real call order: host lock > 250ms -> DEFERRED_RECLAIM -> supervisor recovery...\n");
    sim_rt_reset();

    /* Step 1: Start real worker thread holding a host lock (>250ms). */
    sim_slot_t *s = sim_slot_create(0, 1u, "slow_drv", 260u);
    s->has_thread = true;
    s->worker_thr = thr_spawn(lock_holding_worker_fn, s);
    while (!s->worker_started) {
        sleep_ms_os(2u);
    }

    /* Also attach an active RPC slot so we prove RPCs aren't leaked or prematurely corrupted. */
    mdl_inst_id_t caller_inst = {.slot_id = 1, .generation = 2u};
    uint32_t req_id = 0u;
    uint32_t wait_idx = 0u;
    int ar = mdl_rpc_pool_alloc(&g_rt.rpc_pool, caller_inst, s->inst,
                                (mdl_svc_handler_t)(uintptr_t)0x1234, NULL,
                                1u, NULL, 0u, 256u, &req_id, &wait_idx);
    assert(ar == 0);
    mdl_rpc_exec_view_t view;
    assert(mdl_rpc_pool_provider_begin(&g_rt.rpc_pool, req_id, s->inst, &view));

    /* Step 2: unload() triggers stop_worker_task() which waits 260ms and returns false. */
    char err[128] = {0};
    bool unload_ok = sim_unload(s, err, sizeof(err));
    assert(!unload_ok); /* MUST NOT report unload success early! */
    assert(strstr(err, "DEFERRED_RECLAIM") != NULL);

    /* Step 3: Verify code, heap, stack, queue, trap, and task are ALL still valid & intact! */
    assert(s->worker_alive);
    assert(s->trap_bound);
    assert(s->exec_block != NULL && s->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(s->heap_alloc != NULL && s->heap_alloc->magic == MAGIC_HEAP_ALIVE);
    assert(s->task_stack != NULL && s->task_stack->magic == MAGIC_STACK_ALIVE);
    assert(s->work_q != NULL && s->work_q->magic == MAGIC_Q_ALIVE);
    assert(s->reclaim_calls == 0u);
    assert(g_rt.reclaim_total_calls == 0u);
    assert(g_rt.free_slot_total_calls == 0u);
    assert(g_rt.live_exec_bytes == 4096u);
    assert(g_rt.live_heap_bytes == 512u);
    assert(g_rt.live_stack_bytes == 4096u);
    assert(g_rt.live_queues == 1u);
    assert(g_rt.live_slot_objs == 1u);

    mdl_reclaim_stats_t st;
    mdl_reclaim_get_stats(&g_rt.reclaim_mgr, &st);
    assert(st.pending == 1u);
    assert(st.total_deferred == 1u);
    assert(st.total_recovered == 0u);
    assert(mdl_reclaim_is_deferred(&g_rt.reclaim_mgr, s->inst));

    /* Supervisor tick while lock is STILL held must keep it deferred (0 recovered). */
    s->stop_wait_ms = 20u; /* short tick retry window */
    uint32_t rec0 = mdl_reclaim_supervisor_tick(&g_rt.reclaim_mgr, 1300u);
    assert(rec0 == 0u);
    assert(s->worker_alive);
    assert(s->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(s->worker_uaf_detected == 0u);
    assert(s->worker_checks_passed > 10u);

    /* Step 4: Module releases host lock and completes in-flight RPC. */
    mdl_rpc_pool_provider_finish(&g_rt.rpc_pool, req_id, 0, 0u);
    uint16_t out_len = 0u;
    int rpc_rc = mdl_rpc_pool_caller_finish(&g_rt.rpc_pool, req_id, NULL, 0u, &out_len);
    assert(rpc_rc == 0 || rpc_rc == MDL_SVC_ERR_PROVIDER_GONE);
    s->release_lock_cmd = true;
    /* Give worker a moment to execute mdl_wq_host_lock_exit(). */
    sleep_ms_os(30u);

    /* Step 5 & 6: Supervisor safely stops worker and reclaims ALL resources. */
    uint32_t rec1 = mdl_reclaim_supervisor_tick(&g_rt.reclaim_mgr, 1400u);
    assert(rec1 == 1u);

    /* Step 7: Memory baseline 100% restored to 0! */
    mdl_reclaim_get_stats(&g_rt.reclaim_mgr, &st);
    assert(st.pending == 0u);
    assert(st.total_deferred == 1u);
    assert(st.total_recovered == 1u);
    assert(st.table_overflows == 0u);
    assert(g_rt.reclaim_total_calls == 1u);
    assert(g_rt.free_slot_total_calls == 1u);
    assert(g_rt.live_exec_bytes == 0u);
    assert(g_rt.live_heap_bytes == 0u);
    assert(g_rt.live_stack_bytes == 0u);
    assert(g_rt.live_queues == 0u);
    assert(g_rt.live_slot_objs == 0u);

    mdl_rpc_pool_stats_t rstat;
    mdl_rpc_pool_get_stats(&g_rt.rpc_pool, &rstat);
    assert(rstat.in_use == 0u);

    sim_rt_teardown();
    printf("[T1] PASS (all 7 steps verified, zero UAF, memory baseline restored to 0)\n");
}

/* ============================================================================
 * T2: Watchdog DEFERRED_RECLAIM (free_obj=false) upgraded by hot-swap RETIRE_OLD
 *     (free_obj=true) without duplicating entry or harming V2.
 * ============================================================================ */
static void test_t2_watchdog_then_hotswap_upgrade(void)
{
    printf("[T2] Watchdog DEFERRED_RECLAIM -> hot-swap RETIRE_OLD ownership upgrade...\n");
    sim_rt_reset();

    sim_slot_t *v1 = sim_slot_create(0, 10u, "drv_v1", 25u);
    v1->has_thread = true;
    v1->worker_thr = thr_spawn(lock_holding_worker_fn, v1);
    while (!v1->worker_started) sleep_ms_os(2u);

    /* Watchdog fires while V1 holds host lock: keeps slot in s_slots[0] (free_obj=false). */
    mdl_reclaim_outcome_t ro1 = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                   v1, v1->inst, v1->name,
                                                   true, true, false, 2000u);
    assert(ro1 == MDL_RECLAIM_DEFERRED_PENDING);

    /* V2 commits into slot[0] and invokes RETIRE_OLD on V1 with free_obj=true! */
    sim_slot_t *v2 = sim_slot_create(0, 11u, "drv_v2", 25u);
    mdl_reclaim_outcome_t ro2 = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                   v1, v1->inst, v1->name,
                                                   false, false, true, 2050u);
    assert(ro2 == MDL_RECLAIM_DEFERRED_PENDING);

    mdl_reclaim_stats_t st;
    mdl_reclaim_get_stats(&g_rt.reclaim_mgr, &st);
    assert(st.pending == 1u); /* Must NOT duplicate! */

    /* V1 releases lock; Supervisor reclaims AND frees V1 slot object, leaving V2 untouched! */
    v1->release_lock_cmd = true;
    sleep_ms_os(25u);
    uint32_t rec = mdl_reclaim_supervisor_tick(&g_rt.reclaim_mgr, 2100u);
    assert(rec == 1u);
    assert(g_rt.free_slot_total_calls == 1u);
    assert(g_rt.live_slot_objs == 1u); /* Only V2 remains */
    assert(v2->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(v2->work_q->magic == MAGIC_Q_ALIVE);

    /* Now cleanly retire V2 immediately. */
    mdl_reclaim_outcome_t ro3 = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                   v2, v2->inst, v2->name,
                                                   false, false, true, 2200u);
    assert(ro3 == MDL_RECLAIM_DONE_NOW);
    assert(g_rt.live_slot_objs == 0u);
    assert(g_rt.live_exec_bytes == 0u);
    assert(g_rt.live_heap_bytes == 0u);
    assert(g_rt.live_queues == 0u);

    sim_rt_teardown();
    printf("[T2] PASS\n");
}

/* ============================================================================
 * T3: In-flight sender not drained (init_fail path) defers queue & code free.
 * ============================================================================ */
static void test_t3_in_flight_sender_defers_reclaim(void)
{
    printf("[T3] In-flight sender blocks queue destroy -> DEFERRED_RECLAIM -> drain -> reclaim...\n");
    sim_rt_reset();

    sim_slot_t *s = sim_slot_create(2, 20u, "staging_mod", 20u);
    /* Simulate an active RPC/event sender holding a work_q reference. */
    void *q_ref = NULL;
    assert(mdl_wq_sender_acquire(&s->wq_gate, &q_ref));
    assert(q_ref == (void *)s->work_q);

    mdl_reclaim_outcome_t ro = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                  s, s->inst, s->name,
                                                  true, false, true, 3000u);
    assert(ro == MDL_RECLAIM_DEFERRED_PENDING);
    assert(s->work_q != NULL && s->work_q->magic == MAGIC_Q_ALIVE);
    assert(s->exec_block != NULL && s->exec_block->magic == MAGIC_EXEC_ALIVE);
    assert(g_rt.live_queues == 1u);

    /* Sender finishes and releases its reference. */
    mdl_wq_sender_release(&s->wq_gate);

    uint32_t rec = mdl_reclaim_supervisor_tick(&g_rt.reclaim_mgr, 3100u);
    assert(rec == 1u);
    assert(g_rt.live_queues == 0u);
    assert(g_rt.live_exec_bytes == 0u);
    assert(g_rt.live_slot_objs == 0u);

    sim_rt_teardown();
    printf("[T3] PASS\n");
}

/* ============================================================================
 * T4: Diagnostic listing & table-full overflow visibility (never silent drop).
 * ============================================================================ */
static void test_t4_diagnostics_and_table_overflow(void)
{
    printf("[T4] Diagnostics list & MDL_RECLAIM_TABLE_FULL visibility...\n");
    sim_rt_reset();

    sim_slot_t *slots[MDL_DEFERRED_RECLAIM_CAP + 1u];
    void *q_refs[MDL_DEFERRED_RECLAIM_CAP + 1u];

    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        char nm[16];
        snprintf(nm, sizeof(nm), "stuck_%02u", (unsigned)i);
        slots[i] = sim_slot_create((int16_t)(i % 8u), 100u + i, nm, 1u);
        assert(mdl_wq_sender_acquire(&slots[i]->wq_gate, &q_refs[i]));
        mdl_reclaim_outcome_t ro = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                      slots[i], slots[i]->inst, slots[i]->name,
                                                      true, false, true, 4000u + i);
        assert(ro == MDL_RECLAIM_DEFERRED_PENDING);
    }

    /* Listing diagnostic snapshot must expose active entries. */
    mdl_deferred_entry_t listed[4];
    uint32_t n = mdl_reclaim_list_deferred(&g_rt.reclaim_mgr, listed, 4u);
    assert(n == 4u);
    assert(strcmp(listed[0].mod_name, "stuck_00") == 0);

    /* One more entry must loudly report MDL_RECLAIM_TABLE_FULL & increment overflows. */
    uint32_t extra = MDL_DEFERRED_RECLAIM_CAP;
    slots[extra] = sim_slot_create(0, 999u, "overflow_mod", 1u);
    assert(mdl_wq_sender_acquire(&slots[extra]->wq_gate, &q_refs[extra]));
    mdl_reclaim_outcome_t ro_full = mdl_reclaim_retire(&g_rt.reclaim_mgr,
                                                       slots[extra], slots[extra]->inst,
                                                       slots[extra]->name,
                                                       true, false, true, 5000u);
    assert(ro_full == MDL_RECLAIM_TABLE_FULL);
    mdl_reclaim_stats_t st;
    mdl_reclaim_get_stats(&g_rt.reclaim_mgr, &st);
    assert(st.pending == MDL_DEFERRED_RECLAIM_CAP);
    assert(st.table_overflows == 1u);

    /* Release all senders and clean up everything to 0 baseline. */
    for (uint32_t i = 0; i < MDL_DEFERRED_RECLAIM_CAP; i++) {
        mdl_wq_sender_release(&slots[i]->wq_gate);
    }
    uint32_t rec = mdl_reclaim_supervisor_tick(&g_rt.reclaim_mgr, 5100u);
    assert(rec == MDL_DEFERRED_RECLAIM_CAP);

    mdl_wq_sender_release(&slots[extra]->wq_gate);
    assert(mdl_reclaim_retire(&g_rt.reclaim_mgr,
                              slots[extra], slots[extra]->inst, slots[extra]->name,
                              true, false, true, 5200u) == MDL_RECLAIM_DONE_NOW);
    assert(g_rt.live_slot_objs == 0u);
    assert(g_rt.live_exec_bytes == 0u);
    assert(g_rt.live_queues == 0u);

    sim_rt_teardown();
    printf("[T4] PASS\n");
}

int main(void)
{
    printf("=== K5.7-C Unified DEFERRED_RECLAIM Host Integration Test ===\n");
    test_t1_seven_step_host_lock_deferred_reclaim();
    test_t2_watchdog_then_hotswap_upgrade();
    test_t3_in_flight_sender_defers_reclaim();
    test_t4_diagnostics_and_table_overflow();
    printf("=== ALL K5.7-C DEFERRED_RECLAIM TESTS PASSED ===\n");
    return 0;
}
