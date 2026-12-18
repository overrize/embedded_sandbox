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

#include "mdl_rpc_pool.h"
#include "mdl_service.h"
#include "mdl_wq_lifecycle.h"

/*
 * K5.6-A Real Multi-Threaded Concurrency Test Suite:
 *   Provider Work-Queue Lifecycle Gate + RPC Pool + Safe Task-Kill Lock Guard.
 *
 * Uses REAL OS threads (Win32 threads / POSIX pthreads) with poisoned queue
 * sentinels (0x51554555 alive -> 0xDEADDEAD destroyed) to prove ZERO queue UAF
 * across concurrent send, timeout, provider unload, and hot-swap interleavings.
 */

/* ---- Minimal Portable OS Primitives for Real Multi-Thread Tests ---- */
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

/* ---- Bounded Thread-Safe Mock Queue with Poison-on-Destroy Sentinel ---- */
#define MOCK_Q_MAGIC_ALIVE 0x51554555u
#define MOCK_Q_MAGIC_DEAD  0xDEADDEADu
#define MOCK_Q_CAP         4u

typedef struct {
    volatile uint32_t magic;
    test_mtx_t        mtx;
    uint32_t          items[MOCK_Q_CAP];
    uint32_t          head;
    uint32_t          tail;
    uint32_t          count;
} mock_q_t;

static mock_q_t *mock_q_create(void)
{
    mock_q_t *q = (mock_q_t *)calloc(1, sizeof(mock_q_t));
    assert(q != NULL);
    q->magic = MOCK_Q_MAGIC_ALIVE;
    mtx_init(&q->mtx);
    return q;
}

static void mock_q_destroy(mock_q_t *q)
{
    assert(q != NULL);
    assert(q->magic == MOCK_Q_MAGIC_ALIVE);
    mtx_lock(&q->mtx);
    q->magic = MOCK_Q_MAGIC_DEAD;
    mtx_unlock(&q->mtx);
    mtx_destroy(&q->mtx);
    free(q);
}

static int mock_q_send_slice(void *q_raw, const void *msg, uint32_t slice_ms, void *ctx)
{
    (void)ctx;
    mock_q_t *q = (mock_q_t *)q_raw;
    /* HARD ASSERTION: touching a destroyed queue immediately aborts test! */
    assert(q != NULL && q->magic == MOCK_Q_MAGIC_ALIVE);
    uint32_t val = *(const uint32_t *)msg;

    mtx_lock(&q->mtx);
    assert(q->magic == MOCK_Q_MAGIC_ALIVE);
    if (q->count < MOCK_Q_CAP) {
        q->items[q->tail] = val;
        q->tail = (q->tail + 1u) % MOCK_Q_CAP;
        q->count++;
        mtx_unlock(&q->mtx);
        return 1;
    }
    mtx_unlock(&q->mtx);
    if (slice_ms > 0u) sleep_ms_os(slice_ms);
    return 0;
}

static bool mock_q_try_recv(mock_q_t *q, uint32_t *out_val)
{
    assert(q != NULL && q->magic == MOCK_Q_MAGIC_ALIVE);
    bool got = false;
    mtx_lock(&q->mtx);
    if (q->count > 0u) {
        *out_val = q->items[q->head];
        q->head = (q->head + 1u) % MOCK_Q_CAP;
        q->count--;
        got = true;
    }
    mtx_unlock(&q->mtx);
    return got;
}

static void wq_lock_cb(void *ctx)   { mtx_lock((test_mtx_t *)ctx); }
static void wq_unlock_cb(void *ctx) { mtx_unlock((test_mtx_t *)ctx); }
static void wq_sleep_cb(uint32_t ms, void *ctx) { (void)ctx; sleep_ms_os(ms); }

/* ---- Test 1: Closing blocks new senders & destroy waits for refcount == 0 ---- */
static void test_01_closing_and_refcount_invariants(void)
{
    test_mtx_t gmtx;
    mtx_init(&gmtx);
    mock_q_t *q = mock_q_create();
    mdl_wq_os_ops_t ops = {.lock = wq_lock_cb, .unlock = wq_unlock_cb, .sleep_ms = wq_sleep_cb, .os_ctx = &gmtx};
    mdl_wq_gate_t gate;
    mdl_wq_gate_init(&gate, q, &ops);

    void *qh1 = NULL, *qh2 = NULL;
    assert(mdl_wq_sender_acquire(&gate, &qh1) && qh1 == q);

    /* Begin closing while sender #1 still holds refcount */
    mdl_wq_begin_close(&gate);

    /* New sender #2 MUST be rejected immediately */
    assert(!mdl_wq_sender_acquire(&gate, &qh2) && qh2 == NULL);
    assert(gate.rejected_while_closing == 1u);

    /* Premature destroy MUST fail while sender #1 is still in flight */
    void *dq = NULL;
    assert(!mdl_wq_try_destroy(&gate, &dq) && dq == NULL);
    assert(q->magic == MOCK_Q_MAGIC_ALIVE);

    /* Release sender #1 -> destroy now succeeds cleanly */
    mdl_wq_sender_release(&gate);
    assert(mdl_wq_try_destroy(&gate, &dq) && dq == q);
    mock_q_destroy((mock_q_t *)dq);

    /* Post-destroy acquire still rejected */
    assert(!mdl_wq_sender_acquire(&gate, &qh2));
    mtx_destroy(&gmtx);
}

/* ---- Test 2: Real 2-thread blocked sender aborted promptly by concurrent unload ---- */
typedef struct {
    mdl_wq_gate_t *gate;
    volatile int   send_rc;
    volatile bool  started;
} blocked_sender_arg_t;

static THR_RET blocked_sender_thread(void *p)
{
    blocked_sender_arg_t *a = (blocked_sender_arg_t *)p;
    uint32_t msg = 999u;
    a->started = true;
    a->send_rc = mdl_wq_send_guarded(a->gate, &msg, 2000u, 5u, mock_q_send_slice, NULL);
    return THR_OK;
}

static void test_02_blocked_sender_aborted_on_unload(void)
{
    test_mtx_t gmtx;
    mtx_init(&gmtx);
    mock_q_t *q = mock_q_create();
    mdl_wq_os_ops_t ops = {.lock = wq_lock_cb, .unlock = wq_unlock_cb, .sleep_ms = wq_sleep_cb, .os_ctx = &gmtx};
    mdl_wq_gate_t gate;
    mdl_wq_gate_init(&gate, q, &ops);

    /* Fill queue completely so next sender blocks */
    for (uint32_t i = 0; i < MOCK_Q_CAP; i++) {
        assert(mdl_wq_send_guarded(&gate, &i, 50u, 5u, mock_q_send_slice, NULL) == 0);
    }

    blocked_sender_arg_t arg = {.gate = &gate, .send_rc = 99, .started = false};
    test_thr_t th = thr_spawn(blocked_sender_thread, &arg);
    while (!arg.started) sleep_ms_os(1);
    sleep_ms_os(15);

    /* Unloader flips CLOSING, waits for sender drain, destroys queue */
    mdl_wq_begin_close(&gate);
    assert(mdl_wq_wait_senders_drained(&gate, 500u));
    void *dq = NULL;
    assert(mdl_wq_try_destroy(&gate, &dq) && dq == q);
    mock_q_destroy((mock_q_t *)dq);

    thr_join(th);
    assert(arg.send_rc == -2); /* Aborted cleanly by CLOSING, NOT 2000ms timeout & NOT UAF! */
    assert(gate.aborted_by_close >= 1u);
    mtx_destroy(&gmtx);
}

/* ---- Test 3: Safe task-kill waits for host mutex release / refuses blind kill ---- */
typedef struct {
    mdl_wq_gate_t *gate;
    uint32_t       hold_ms;
} lock_holder_arg_t;

static THR_RET lock_holder_thread(void *p)
{
    lock_holder_arg_t *a = (lock_holder_arg_t *)p;
    sleep_ms_os(a->hold_ms);
    mdl_wq_host_lock_exit(a->gate);
    return THR_OK;
}

static void test_03_host_lock_safe_kill_guard(void)
{
    test_mtx_t gmtx;
    mtx_init(&gmtx);
    mock_q_t *q = mock_q_create();
    mdl_wq_os_ops_t ops = {.lock = wq_lock_cb, .unlock = wq_unlock_cb, .sleep_ms = wq_sleep_cb, .os_ctx = &gmtx};
    mdl_wq_gate_t gate;
    mdl_wq_gate_init(&gate, q, &ops);

    /* 3a. Worker holds host lock for 25 ms then releases -> safe kill succeeds after drain */
    mdl_wq_host_lock_enter(&gate);
    lock_holder_arg_t a = {.gate = &gate, .hold_ms = 25u};
    test_thr_t th = thr_spawn(lock_holder_thread, &a);
    assert(mdl_wq_wait_host_locks_released(&gate, 300u) == MDL_WQ_KILL_OK_SAFE);
    assert(gate.kill_lock_waits == 1u && mdl_wq_host_lock_depth(&gate) == 0u);
    thr_join(th);

    /* 3b. Worker stuck holding host lock beyond window -> refuses blind kill! */
    mdl_wq_host_lock_enter(&gate);
    assert(mdl_wq_wait_host_locks_released(&gate, 20u) == MDL_WQ_KILL_DEFERRED_LOCK_HELD);
    assert(gate.kill_refused_lock_held == 1u);
    mdl_wq_host_lock_exit(&gate);

    mdl_wq_begin_close(&gate);
    void *dq = NULL;
    assert(mdl_wq_try_destroy(&gate, &dq) && dq == q);
    mock_q_destroy((mock_q_t *)dq);
    mtx_destroy(&gmtx);
}

/* ---- Test 4: Real 4-thread stress: Send + Timeout + Unload + Hot-Swap Interleaving ---- */
typedef struct {
    mdl_inst_id_t inst;
    mock_q_t     *q;
    mdl_wq_gate_t gate;
    volatile bool stop;
    test_thr_t    worker_thr;
} sim_provider_t;

typedef struct {
    test_mtx_t      table_mtx;
    test_mtx_t      rpc_mtx;
    sim_provider_t *active_slot0;
    mdl_rpc_pool_t  pool;
    volatile bool   done;
    volatile uint32_t rpc_ok;
    volatile uint32_t rpc_gone;
    volatile uint32_t rpc_timeout_or_busy;
} stress_env_t;

static void rpc_lock_cb(void *ctx)   { mtx_lock((test_mtx_t *)ctx); }
static void rpc_unlock_cb(void *ctx) { mtx_unlock((test_mtx_t *)ctx); }

static int sim_handler(uint32_t op, const uint8_t *req, uint16_t rlen,
                       uint8_t *resp, uint16_t rcap, uint16_t *olen, void *ctx)
{
    (void)ctx;
    uint16_t n = (rlen < rcap) ? rlen : rcap;
    for (uint16_t i = 0; i < n; i++) resp[i] = (uint8_t)(req[i] ^ (uint8_t)op);
    if (olen) *olen = n;
    return MDL_SVC_OK;
}

typedef struct {
    stress_env_t   *env;
    sim_provider_t *prov;
} worker_ctx_t;

static THR_RET sim_provider_worker(void *p)
{
    worker_ctx_t *wc = (worker_ctx_t *)p;
    stress_env_t *env = wc->env;
    sim_provider_t *prov = wc->prov;
    free(wc);

    while (!prov->stop) {
        uint32_t req_id = 0u;
        if (mock_q_try_recv(prov->q, &req_id)) {
            mdl_rpc_exec_view_t view;
            if (mdl_rpc_pool_provider_begin(&env->pool, req_id, prov->inst, &view)) {
                uint16_t out_len = 0u;
                int hrc = view.handler(view.opcode, view.req, view.req_len,
                                       view.resp, view.resp_cap, &out_len, view.handler_ctx);
                mdl_rpc_pool_provider_finish(&env->pool, req_id, hrc, out_len);
            }
        } else {
            sleep_ms_os(1);
        }
    }
    return THR_OK;
}

static sim_provider_t *spawn_provider(stress_env_t *env, uint32_t gen)
{
    sim_provider_t *p = (sim_provider_t *)calloc(1, sizeof(sim_provider_t));
    assert(p != NULL);
    p->inst.slot_id = 0;
    p->inst.generation = gen;
    p->q = mock_q_create();
    mdl_wq_os_ops_t ops = {
        .lock = wq_lock_cb, .unlock = wq_unlock_cb, .sleep_ms = wq_sleep_cb,
        .os_ctx = &env->table_mtx,
    };
    mdl_wq_gate_init(&p->gate, p->q, &ops);

    worker_ctx_t *wc = (worker_ctx_t *)malloc(sizeof(worker_ctx_t));
    assert(wc != NULL);
    wc->env = env;
    wc->prov = p;
    p->worker_thr = thr_spawn(sim_provider_worker, wc);
    return p;
}

static void retire_provider(stress_env_t *env, sim_provider_t *p)
{
    mdl_wq_begin_close(&p->gate);
    (void)mdl_rpc_pool_cancel_provider(&env->pool, p->inst, false, false);
    assert(mdl_wq_wait_senders_drained(&p->gate, 1000u));
    p->stop = true;
    thr_join(p->worker_thr);
    (void)mdl_rpc_pool_cancel_provider(&env->pool, p->inst, false, true);
    void *dq = NULL;
    assert(mdl_wq_try_destroy(&p->gate, &dq) && dq == p->q);
    mock_q_destroy((mock_q_t *)dq);
    free(p);
}

static THR_RET stress_caller_thread(void *arg)
{
    stress_env_t *env = (stress_env_t *)arg;
    mdl_inst_id_t caller = {1, 777};
    uint32_t iter = 0;

    while (!env->done) {
        iter++;
        /* Atomically lookup active provider & acquire sender refcount under table_mtx */
        mtx_lock(&env->table_mtx);
        sim_provider_t *p = env->active_slot0;
        mdl_inst_id_t p_inst = MDL_INST_INVALID;
        void *qh = NULL;
        bool acquired = false;
        if (p != NULL && p->gate.state == MDL_WQ_STATE_OPEN && p->gate.queue_handle != NULL) {
            p->gate.in_flight_senders++;
            p_inst = p->inst;
            qh = p->gate.queue_handle;
            acquired = true;
        }
        mtx_unlock(&env->table_mtx);

        if (!acquired) {
            sleep_ms_os(1);
            continue;
        }

        uint8_t req[4] = {(uint8_t)iter, 0x5A, 0xA5, 0x11};
        uint32_t req_id = 0, slot_idx = 0;
        int arc = mdl_rpc_pool_alloc(&env->pool, caller, p_inst, sim_handler, NULL,
                                     0x33u, req, 4u, 4u, &req_id, &slot_idx);
        if (arc != MDL_SVC_OK) {
            mdl_wq_sender_release(&p->gate);
            env->rpc_timeout_or_busy++;
            continue;
        }

        /* Bounded close-aware send while holding sender refcount */
        int send_res = -1;
        for (uint32_t elapsed = 0; elapsed < 20u; elapsed += 2u) {
            if (mdl_wq_is_closing(&p->gate)) {
                send_res = -2;
                break;
            }
            int s = mock_q_send_slice(qh, &req_id, 2u, NULL);
            if (s > 0) { send_res = 0; break; }
        }
        mdl_wq_sender_release(&p->gate);

        if (send_res == 0) {
            /* Brief wait for worker completion, then caller_finish (covers normal + timeout + gone) */
            sleep_ms_os((iter % 7u == 0u) ? 0u : 2u);
            uint8_t resp[4] = {0};
            uint16_t rlen = 0;
            int rc = mdl_rpc_pool_caller_finish(&env->pool, req_id, resp, 4u, &rlen);
            if (rc == MDL_SVC_OK) {
                assert(rlen == 4u && resp[0] == (uint8_t)(req[0] ^ 0x33u));
                env->rpc_ok++;
            } else if (rc == MDL_SVC_ERR_PROVIDER_GONE) {
                env->rpc_gone++;
            } else {
                env->rpc_timeout_or_busy++;
            }
        } else if (send_res == -2) {
            mdl_rpc_pool_abort_enqueue(&env->pool, req_id, false);
            env->rpc_gone++;
        } else {
            mdl_rpc_pool_abort_enqueue(&env->pool, req_id, true);
            env->rpc_timeout_or_busy++;
        }
    }
    return THR_OK;
}

static void test_04_real_multithread_hotswap_and_unload_stress(void)
{
    stress_env_t env;
    memset(&env, 0, sizeof(env));
    mtx_init(&env.table_mtx);
    mtx_init(&env.rpc_mtx);

    mdl_rpc_os_ops_t rops = {.lock = rpc_lock_cb, .unlock = rpc_unlock_cb, .os_ctx = &env.rpc_mtx};
    mdl_rpc_pool_init(&env.pool, &rops);

    uint32_t gen = 1u;
    sim_provider_t *cur = spawn_provider(&env, gen++);
    mtx_lock(&env.table_mtx);
    env.active_slot0 = cur;
    mtx_unlock(&env.table_mtx);

    test_thr_t c1 = thr_spawn(stress_caller_thread, &env);
    test_thr_t c2 = thr_spawn(stress_caller_thread, &env);

    /* 60 real concurrent hot-swap & unload/reload cycles under active dual-caller fire */
    for (int round = 0; round < 60; round++) {
        sleep_ms_os(2);
        sim_provider_t *next = (round % 5 == 4) ? NULL : spawn_provider(&env, gen++);

        mtx_lock(&env.table_mtx);
        sim_provider_t *old = env.active_slot0;
        env.active_slot0 = next;
        if (old != NULL && old->gate.state == MDL_WQ_STATE_OPEN) {
            old->gate.state = MDL_WQ_STATE_CLOSING;
        }
        mtx_unlock(&env.table_mtx);

        if (old != NULL) {
            retire_provider(&env, old);
        }
    }

    env.done = true;
    thr_join(c1);
    thr_join(c2);

    mtx_lock(&env.table_mtx);
    sim_provider_t *last = env.active_slot0;
    env.active_slot0 = NULL;
    mtx_unlock(&env.table_mtx);
    if (last != NULL) {
        retire_provider(&env, last);
    }

    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&env.pool, &st);
    assert(st.in_use == 0u);
    assert(st.queued == 0u);
    assert(st.executing == 0u);
    assert(st.awaiting_provider_drain == 0u);
    assert(env.rpc_ok > 0u);

    mtx_destroy(&env.rpc_mtx);
    mtx_destroy(&env.table_mtx);
    printf("  [stress] 60 hot-swap/unload cycles: rpc_ok=%u rpc_gone=%u timeout_or_busy=%u pool_in_use=%u\n",
           (unsigned)env.rpc_ok, (unsigned)env.rpc_gone, (unsigned)env.rpc_timeout_or_busy,
           (unsigned)st.in_use);
}

int main(void)
{
    test_01_closing_and_refcount_invariants();
    test_02_blocked_sender_aborted_on_unload();
    test_03_host_lock_safe_kill_guard();
    test_04_real_multithread_hotswap_and_unload_stress();
    printf("K5.6-A real multi-thread WQ lifecycle & lock-safe kill tests (4/4 suites): ALL PASS\n");
    return 0;
}
