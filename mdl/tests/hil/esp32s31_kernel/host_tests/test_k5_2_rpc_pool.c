#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_rpc_pool.h"
#include "mdl_service.h"

/*
 * K5.2 Host Test Suite: Bounded Host-Managed Cross-Task RPC Request Pool.
 *
 * Covers ALL 10 mandatory scenarios:
 *   1. Normal RPC
 *   2. Queue timeout (both enqueue failure & timed-out-while-queued)
 *   3. Execution timeout
 *   4. Late response after timeout (proving zero stack-UAF & safe slot pinning)
 *   5. Caller unloaded mid-RPC
 *   6. Provider unloaded mid-RPC
 *   7. Provider hot-swapping mid-RPC (integrated with mdl_service.c)
 *   8. Provider faults mid-RPC
 *   9. Request pool exhausted (MDL_SVC_ERR_BUSY + recovery)
 *  10. 10,000 consecutive RPCs with zero resource leak
 */

typedef struct {
    uint32_t reset_calls[MDL_RPC_POOL_CAP];
    uint32_t signal_calls[MDL_RPC_POOL_CAP];
    bool     signaled[MDL_RPC_POOL_CAP];
    uint32_t lock_depth;
} mock_os_t;

static void mock_lock(void *ctx)
{
    mock_os_t *m = (mock_os_t *)ctx;
    assert(m->lock_depth == 0u);
    m->lock_depth++;
}

static void mock_unlock(void *ctx)
{
    mock_os_t *m = (mock_os_t *)ctx;
    assert(m->lock_depth == 1u);
    m->lock_depth--;
}

static void mock_reset_waiter(uint32_t idx, void *ctx)
{
    mock_os_t *m = (mock_os_t *)ctx;
    assert(idx < MDL_RPC_POOL_CAP);
    m->reset_calls[idx]++;
    m->signaled[idx] = false;
}

static void mock_signal_waiter(uint32_t idx, void *ctx)
{
    mock_os_t *m = (mock_os_t *)ctx;
    assert(idx < MDL_RPC_POOL_CAP);
    m->signal_calls[idx]++;
    m->signaled[idx] = true;
}

static int s_echo_handler_calls = 0;

static int echo_handler(uint32_t opcode,
                        const uint8_t *req, uint16_t req_len,
                        uint8_t *resp, uint16_t resp_cap,
                        uint16_t *out_resp_len,
                        void *ctx)
{
    (void)ctx;
    s_echo_handler_calls++;
    uint16_t n = (req_len < resp_cap) ? req_len : resp_cap;
    for (uint16_t i = 0; i < n; i++) {
        resp[i] = (uint8_t)(req[i] ^ (uint8_t)(opcode & 0xFFu));
    }
    if (out_resp_len) *out_resp_len = n;
    return MDL_SVC_OK;
}

static void init_pool(mdl_rpc_pool_t *pool, mock_os_t *os)
{
    memset(os, 0, sizeof(*os));
    mdl_rpc_os_ops_t ops = {
        .lock          = mock_lock,
        .unlock        = mock_unlock,
        .reset_waiter  = mock_reset_waiter,
        .signal_waiter = mock_signal_waiter,
        .os_ctx        = os,
    };
    mdl_rpc_pool_init(pool, &ops);
}

static void assert_pool_clean(mdl_rpc_pool_t *pool)
{
    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(pool, &st);
    assert(st.in_use == 0u);
    assert(st.queued == 0u);
    assert(st.executing == 0u);
    assert(st.awaiting_provider_drain == 0u);
}

/* Test 1: Normal RPC */
static void test_01_normal_rpc(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {1, 10};
    mdl_inst_id_t prov   = {0, 1};
    uint8_t req[4] = {0x11, 0x22, 0x33, 0x44};
    uint32_t req_id = 0, slot_idx = 99;

    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              0x5Au, req, sizeof(req), 8u, &req_id, &slot_idx) == MDL_SVC_OK);
    assert(req_id != 0u && slot_idx < MDL_RPC_POOL_CAP);

    /* Mutate caller request buffer right after alloc to prove value-copy */
    memset(req, 0x00, sizeof(req));

    mdl_rpc_exec_view_t view;
    assert(mdl_rpc_pool_provider_begin(&pool, req_id, prov, &view));
    uint16_t out_len = 0;
    int hrc = view.handler(view.opcode, view.req, view.req_len,
                           view.resp, view.resp_cap, &out_len, view.handler_ctx);
    assert(hrc == MDL_SVC_OK && out_len == 4u);
    mdl_rpc_pool_provider_finish(&pool, req_id, hrc, out_len);
    assert(os.signaled[slot_idx] == true);

    uint8_t resp[8] = {0};
    uint16_t resp_len = 0;
    int rc = mdl_rpc_pool_caller_finish(&pool, req_id, resp, sizeof(resp), &resp_len);
    assert(rc == MDL_SVC_OK && resp_len == 4u);
    assert(resp[0] == (0x11u ^ 0x5Au));
    assert(resp[1] == (0x22u ^ 0x5Au));
    assert(resp[2] == (0x33u ^ 0x5Au));
    assert(resp[3] == (0x44u ^ 0x5Au));

    assert_pool_clean(&pool);
}

/* Test 2: Queue timeout (both enqueue failure & timeout while sitting in queue) */
static void test_02_queue_timeout(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {1, 10};
    mdl_inst_id_t prov   = {0, 1};
    uint8_t req[2] = {0xAA, 0xBB};
    uint32_t req_id = 0, slot_idx = 0;

    /* 2a. Enqueue failed immediately (queue full / send timeout) */
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              1u, req, 2u, 4u, &req_id, &slot_idx) == MDL_SVC_OK);
    mdl_rpc_pool_abort_enqueue(&pool, req_id, true);
    assert_pool_clean(&pool);

    /* 2b. Enqueued, caller timed out BEFORE provider dequeued */
    s_echo_handler_calls = 0;
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              2u, req, 2u, 4u, &req_id, &slot_idx) == MDL_SVC_OK);
    uint8_t resp[4] = {0};
    int rc = mdl_rpc_pool_caller_finish(&pool, req_id, resp, sizeof(resp), NULL);
    assert(rc == MDL_SVC_ERR_TIMEOUT);

    /* Slot remains pinned until provider dequeues and sees cancelled state */
    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.in_use == 1u && st.awaiting_provider_drain == 1u);
    assert(st.queue_timeouts == 2u);

    /* Provider eventually dequeues: provider_begin MUST return false (skip handler) & recycle */
    mdl_rpc_exec_view_t view;
    assert(!mdl_rpc_pool_provider_begin(&pool, req_id, prov, &view));
    assert(s_echo_handler_calls == 0);

    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.cancelled_before_exec == 1u);
    assert_pool_clean(&pool);
}

/* Test 3 & 4: Execution timeout + Late response after timeout (zero stack UAF) */
static void test_03_04_exec_timeout_and_late_response(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {2, 20};
    mdl_inst_id_t prov   = {0, 1};
    uint8_t caller_stack_req[4]  = {1, 2, 3, 4};
    uint8_t caller_stack_resp[4] = {0xDE, 0xDE, 0xDE, 0xDE};
    uint32_t req_id1 = 0, slot1 = 0;

    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              0x0Fu, caller_stack_req, 4u, 4u, &req_id1, &slot1) == MDL_SVC_OK);

    /* Provider starts executing */
    mdl_rpc_exec_view_t view1;
    assert(mdl_rpc_pool_provider_begin(&pool, req_id1, prov, &view1));

    /* Caller times out while provider is actively executing! */
    int rc = mdl_rpc_pool_caller_finish(&pool, req_id1, caller_stack_resp, 4u, NULL);
    assert(rc == MDL_SVC_ERR_TIMEOUT);

    /* Simulate caller returning from stack frame & poisoning its old stack buffers */
    memset(caller_stack_req, 0xEE, sizeof(caller_stack_req));
    memset(caller_stack_resp, 0xDE, sizeof(caller_stack_resp));

    /* Pool MUST keep slot1 pinned so a concurrent new RPC allocates a DIFFERENT slot! */
    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.in_use == 1u && st.exec_timeouts == 1u && st.awaiting_provider_drain == 1u);

    uint32_t req_id2 = 0, slot2 = 0;
    uint8_t req2[2] = {0x55, 0x66};
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              0x00u, req2, 2u, 4u, &req_id2, &slot2) == MDL_SVC_OK);
    assert(slot2 != slot1);

    /* Provider now finishes the late RPC #1: req_buf is STILL intact (1,2,3,4), resp_buf safe! */
    assert(view1.req[0] == 1 && view1.req[3] == 4);
    uint16_t late_len = 0;
    int hrc = view1.handler(view1.opcode, view1.req, view1.req_len,
                            view1.resp, view1.resp_cap, &late_len, view1.handler_ctx);
    assert(hrc == MDL_SVC_OK && late_len == 4u);
    mdl_rpc_pool_provider_finish(&pool, req_id1, hrc, late_len);

    /* Caller's poisoned stack MUST remain completely untouched (0xDE)! */
    for (int i = 0; i < 4; i++) assert(caller_stack_resp[i] == 0xDE);

    /* Late response counted and slot1 cleanly recycled while slot2 still in use */
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.late_responses == 1u);
    assert(st.in_use == 1u);
    assert(st.awaiting_provider_drain == 0u);

    /* Finish RPC #2 normally */
    mdl_rpc_exec_view_t view2;
    assert(mdl_rpc_pool_provider_begin(&pool, req_id2, prov, &view2));
    uint16_t len2 = 0;
    hrc = view2.handler(view2.opcode, view2.req, view2.req_len,
                        view2.resp, view2.resp_cap, &len2, view2.handler_ctx);
    mdl_rpc_pool_provider_finish(&pool, req_id2, hrc, len2);
    uint8_t resp2[4] = {0};
    uint16_t rlen2 = 0;
    assert(mdl_rpc_pool_caller_finish(&pool, req_id2, resp2, 4u, &rlen2) == MDL_SVC_OK);
    assert(rlen2 == 2u && resp2[0] == 0x55 && resp2[1] == 0x66);

    assert_pool_clean(&pool);
}

/* Test 5: Caller unloaded mid-RPC (both queued and executing) */
static void test_05_caller_unloaded(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {3, 30};
    mdl_inst_id_t prov   = {0, 1};
    uint8_t req[2] = {0x10, 0x20};
    uint32_t id_q = 0, s_q = 0;
    uint32_t id_e = 0, s_e = 0;

    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              1u, req, 2u, 4u, &id_q, &s_q) == MDL_SVC_OK);
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              2u, req, 2u, 4u, &id_e, &s_e) == MDL_SVC_OK);

    mdl_rpc_exec_view_t view_e;
    assert(mdl_rpc_pool_provider_begin(&pool, id_e, prov, &view_e));

    /* Unload caller while id_q is QUEUED and id_e is EXECUTING */
    assert(mdl_rpc_pool_cancel_caller(&pool, caller) == 2u);
    assert(os.signaled[s_q] && os.signaled[s_e]);

    /* Provider sees id_q cancelled before exec, and id_e discarded on finish */
    mdl_rpc_exec_view_t view_q;
    assert(!mdl_rpc_pool_provider_begin(&pool, id_q, prov, &view_q));
    mdl_rpc_pool_provider_finish(&pool, id_e, MDL_SVC_OK, 2u);

    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.caller_cancels == 2u);
    assert(st.late_responses == 1u);
    assert_pool_clean(&pool);
}

/* Test 6: Provider unloaded mid-RPC */
static void test_06_provider_unloaded(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {1, 10};
    mdl_inst_id_t prov   = {0, 5};
    uint8_t req[2] = {0x01, 0x02};
    uint32_t id_q = 0, s_q = 0, id_e = 0, s_e = 0;

    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              1u, req, 2u, 4u, &id_q, &s_q) == MDL_SVC_OK);
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              2u, req, 2u, 4u, &id_e, &s_e) == MDL_SVC_OK);

    mdl_rpc_exec_view_t view_e;
    assert(mdl_rpc_pool_provider_begin(&pool, id_e, prov, &view_e));

    /* Provider is stopped & unloaded */
    assert(mdl_rpc_pool_cancel_provider(&pool, prov, false, true) == 2u);
    assert(os.signaled[s_q] && os.signaled[s_e]);

    /* Both woken callers receive MDL_SVC_ERR_PROVIDER_GONE and recycle slots */
    assert(mdl_rpc_pool_caller_finish(&pool, id_q, NULL, 0u, NULL) == MDL_SVC_ERR_PROVIDER_GONE);
    assert(mdl_rpc_pool_caller_finish(&pool, id_e, NULL, 0u, NULL) == MDL_SVC_ERR_PROVIDER_GONE);
    assert_pool_clean(&pool);
}

/* Test 7: Provider hot-swapping mid-RPC (integrated with mdl_service.c) */
static void test_07_provider_hotswap_mid_rpc(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_svc_broker_ops_t bops = {0};
    mdl_svc_broker_init(&bops);

    mdl_inst_id_t prov_v1 = {0, 100};
    mdl_inst_id_t prov_v2 = {0, 101}; /* Same slot 0, newer generation! */
    mdl_inst_id_t caller  = {1, 200};

    /* Register V1 active service */
    assert(mdl_svc_broker_register(prov_v1, false, "led.rgb", 1, 0, echo_handler, NULL) == MDL_SVC_OK);
    mdl_svc_handle_t h_v1 = MDL_SVC_INVALID_HANDLE;
    assert(mdl_svc_broker_acquire(caller, "led.rgb", 1, 0, &h_v1) == MDL_SVC_OK);

    /* Start an in-flight RPC to V1 */
    uint8_t req[2] = {0xAA, 0xBB};
    uint32_t id_v1 = 0, s_v1 = 0;
    assert(mdl_rpc_pool_alloc(&pool, caller, prov_v1, echo_handler, NULL,
                              0x11u, req, 2u, 4u, &id_v1, &s_v1) == MDL_SVC_OK);
    mdl_rpc_exec_view_t view_v1;
    assert(mdl_rpc_pool_provider_begin(&pool, id_v1, prov_v1, &view_v1));

    /* Hot-swap: V2 initializes in staging & commits while V1 RPC is in-flight! */
    assert(mdl_svc_broker_register(prov_v2, true, "led.rgb", 1, 1, echo_handler, NULL) == MDL_SVC_OK);
    mdl_svc_broker_commit_instance(prov_v1, prov_v2);

    /* New caller acquires V2 handle and starts an RPC to V2 */
    mdl_svc_handle_t h_v2 = MDL_SVC_INVALID_HANDLE;
    assert(mdl_svc_broker_acquire(caller, "led.rgb", 1, 1, &h_v2) == MDL_SVC_OK);
    uint32_t id_v2 = 0, s_v2 = 0;
    assert(mdl_rpc_pool_alloc(&pool, caller, prov_v2, echo_handler, NULL,
                              0x22u, req, 2u, 4u, &id_v2, &s_v2) == MDL_SVC_OK);

    /* Retire V1: cancels ONLY prov_v1's RPC & service; MUST NOT touch prov_v2! */
    assert(mdl_rpc_pool_cancel_provider(&pool, prov_v1, false, true) == 1u);
    mdl_svc_broker_on_inst_unload(prov_v1);

    /* V1 caller gets PROVIDER_GONE; V2's RPC executes & succeeds cleanly! */
    assert(mdl_rpc_pool_caller_finish(&pool, id_v1, NULL, 0u, NULL) == MDL_SVC_ERR_PROVIDER_GONE);

    mdl_rpc_exec_view_t view_v2;
    assert(mdl_rpc_pool_provider_begin(&pool, id_v2, prov_v2, &view_v2));
    uint16_t out_len = 0;
    int hrc = view_v2.handler(view_v2.opcode, view_v2.req, view_v2.req_len,
                              view_v2.resp, view_v2.resp_cap, &out_len, view_v2.handler_ctx);
    mdl_rpc_pool_provider_finish(&pool, id_v2, hrc, out_len);
    uint8_t resp[4] = {0};
    uint16_t rlen = 0;
    assert(mdl_rpc_pool_caller_finish(&pool, id_v2, resp, 4u, &rlen) == MDL_SVC_OK);
    assert(rlen == 2u && resp[0] == (0xAAu ^ 0x22u) && resp[1] == (0xBBu ^ 0x22u));

    /* Verify V2 service is still active in broker */
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query("led.rgb", &info) == MDL_SVC_OK);
    assert(info.ver_minor == 1u);

    assert_pool_clean(&pool);
}

/* Test 8: Provider faults mid-RPC */
static void test_08_provider_faults(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {2, 20};
    mdl_inst_id_t prov   = {0, 9};
    uint8_t req[2] = {0x77, 0x88};
    uint32_t id = 0, slot = 0;

    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              0x01u, req, 2u, 4u, &id, &slot) == MDL_SVC_OK);
    mdl_rpc_exec_view_t view;
    assert(mdl_rpc_pool_provider_begin(&pool, id, prov, &view));

    /* Provider hits illegal instruction / null deref -> trampoline cancels with faulted=true */
    assert(mdl_rpc_pool_cancel_provider(&pool, prov, true, true) == 1u);
    assert(os.signaled[slot] == true);

    /* Caller wakes up immediately with MDL_SVC_ERR_PROVIDER_CRASHED */
    assert(mdl_rpc_pool_caller_finish(&pool, id, NULL, 0u, NULL) == MDL_SVC_ERR_PROVIDER_CRASHED);

    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.provider_faults == 1u);
    assert_pool_clean(&pool);
}

/* Test 9: Request pool exhausted */
static void test_09_pool_exhausted(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {1, 1};
    mdl_inst_id_t prov   = {0, 1};
    uint32_t ids[MDL_RPC_POOL_CAP];
    uint32_t slots[MDL_RPC_POOL_CAP];
    uint8_t req[1] = {0x42};

    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                                  i, req, 1u, 4u, &ids[i], &slots[i]) == MDL_SVC_OK);
    }

    /* Next alloc MUST fail cleanly with MDL_SVC_ERR_BUSY */
    uint32_t extra_id = 0, extra_slot = 0;
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              99u, req, 1u, 4u, &extra_id, &extra_slot) == MDL_SVC_ERR_BUSY);

    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.pool_exhausted == 1u);
    assert(st.high_watermark == MDL_RPC_POOL_CAP);

    /* Drain one slot -> subsequent alloc MUST succeed */
    mdl_rpc_pool_abort_enqueue(&pool, ids[0], false);
    assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                              100u, req, 1u, 4u, &extra_id, &extra_slot) == MDL_SVC_OK);

    /* Drain remaining */
    mdl_rpc_pool_abort_enqueue(&pool, extra_id, false);
    for (uint32_t i = 1; i < MDL_RPC_POOL_CAP; i++) {
        mdl_rpc_pool_abort_enqueue(&pool, ids[i], false);
    }
    assert_pool_clean(&pool);
}

/* Test 10: 10,000 consecutive mixed RPCs with zero resource leak */
static void test_10_soak_10000_rpcs(void)
{
    mdl_rpc_pool_t pool;
    mock_os_t os;
    init_pool(&pool, &os);

    mdl_inst_id_t caller = {1, 50};
    mdl_inst_id_t prov   = {0, 60};

    for (uint32_t i = 0; i < 10000u; i++) {
        uint8_t req[4] = {(uint8_t)i, (uint8_t)(i >> 8), 0xA5, 0x5A};
        uint32_t id = 0, slot = 0;
        assert(mdl_rpc_pool_alloc(&pool, caller, prov, echo_handler, NULL,
                                  i & 0xFFu, req, 4u, 4u, &id, &slot) == MDL_SVC_OK);

        uint32_t mode = i % 20u;
        if (mode == 17u) {
            /* Queue timeout + skipped by provider */
            assert(mdl_rpc_pool_caller_finish(&pool, id, NULL, 0u, NULL) == MDL_SVC_ERR_TIMEOUT);
            mdl_rpc_exec_view_t v;
            assert(!mdl_rpc_pool_provider_begin(&pool, id, prov, &v));
        } else if (mode == 18u) {
            /* Exec timeout + late response */
            mdl_rpc_exec_view_t v;
            assert(mdl_rpc_pool_provider_begin(&pool, id, prov, &v));
            assert(mdl_rpc_pool_caller_finish(&pool, id, NULL, 0u, NULL) == MDL_SVC_ERR_TIMEOUT);
            mdl_rpc_pool_provider_finish(&pool, id, MDL_SVC_OK, 0u);
        } else if (mode == 19u) {
            /* Provider fault mid-exec */
            mdl_rpc_exec_view_t v;
            assert(mdl_rpc_pool_provider_begin(&pool, id, prov, &v));
            assert(mdl_rpc_pool_cancel_provider(&pool, prov, true, true) == 1u);
            assert(mdl_rpc_pool_caller_finish(&pool, id, NULL, 0u, NULL) == MDL_SVC_ERR_PROVIDER_CRASHED);
        } else {
            /* Normal completion */
            mdl_rpc_exec_view_t v;
            assert(mdl_rpc_pool_provider_begin(&pool, id, prov, &v));
            uint16_t out_len = 0;
            int hrc = v.handler(v.opcode, v.req, v.req_len,
                                v.resp, v.resp_cap, &out_len, v.handler_ctx);
            mdl_rpc_pool_provider_finish(&pool, id, hrc, out_len);
            uint8_t resp[4] = {0};
            uint16_t rlen = 0;
            assert(mdl_rpc_pool_caller_finish(&pool, id, resp, 4u, &rlen) == MDL_SVC_OK);
            assert(rlen == 4u && resp[0] == (uint8_t)(req[0] ^ (uint8_t)(i & 0xFFu)));
        }
    }

    mdl_rpc_pool_stats_t st;
    mdl_rpc_pool_get_stats(&pool, &st);
    assert(st.total_alloc == 10000u);
    assert(st.total_completed == 8500u);
    assert(st.queue_timeouts == 500u);
    assert(st.exec_timeouts == 500u);
    assert(st.late_responses == 500u);
    assert(st.provider_faults == 500u);
    assert(st.high_watermark == 1u);
    assert_pool_clean(&pool);
}

int main(void)
{
    test_01_normal_rpc();
    test_02_queue_timeout();
    test_03_04_exec_timeout_and_late_response();
    test_05_caller_unloaded();
    test_06_provider_unloaded();
    test_07_provider_hotswap_mid_rpc();
    test_08_provider_faults();
    test_09_pool_exhausted();
    test_10_soak_10000_rpcs();
    printf("K5.2 bounded RPC request pool host tests (10/10 scenarios incl. 10,000-RPC soak): ALL PASS\n");
    return 0;
}
