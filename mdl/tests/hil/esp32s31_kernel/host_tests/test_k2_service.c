#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../main/mdl_service.h"

static uint32_t s_fake_now_ms = 100u;
static uint32_t fake_now_ms(void) { return s_fake_now_ms; }

static bool s_inject_timeout = false;
static const uint8_t *s_last_req_ptr_seen_by_provider = NULL;

static int echo_provider_v1(uint32_t opcode,
                            const uint8_t *req, uint16_t req_len,
                            uint8_t *resp, uint16_t resp_cap,
                            uint16_t *out_resp_len,
                            void *ctx)
{
    (void)ctx;
    s_last_req_ptr_seen_by_provider = req;
    if (opcode == 1u && req_len <= resp_cap) {
        for (uint16_t i = 0; i < req_len; i++) resp[i] = (uint8_t)(req[i] + 1u);
        *out_resp_len = req_len;
        return MDL_SVC_OK;
    }
    return MDL_SVC_ERR_INVALID_ARG;
}

static int echo_provider_v2(uint32_t opcode,
                            const uint8_t *req, uint16_t req_len,
                            uint8_t *resp, uint16_t resp_cap,
                            uint16_t *out_resp_len,
                            void *ctx)
{
    (void)ctx;
    if (opcode == 1u && req_len <= resp_cap) {
        for (uint16_t i = 0; i < req_len; i++) resp[i] = (uint8_t)(req[i] + 10u);
        *out_resp_len = req_len;
        return MDL_SVC_OK;
    }
    return MDL_SVC_ERR_INVALID_ARG;
}

static int mock_dispatch(int provider_slot,
                         mdl_svc_handler_t handler, void *handler_ctx,
                         uint32_t opcode,
                         const uint8_t *req, uint16_t req_len,
                         uint8_t *resp, uint16_t resp_cap,
                         uint16_t *out_resp_len,
                         uint32_t timeout_ms, void *user_ctx)
{
    (void)provider_slot; (void)user_ctx;
    if (s_inject_timeout && timeout_ms > 0u) {
        return MDL_SVC_ERR_TIMEOUT;
    }
    return handler(opcode, req, req_len, resp, resp_cap, out_resp_len, handler_ctx);
}

static void test_01_register_query_acquire_value_copy_rpc(void)
{
    mdl_svc_broker_ops_t ops = {.dispatch_fn = mock_dispatch, .now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);

    assert(mdl_svc_broker_register(0, "led.rgb", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_info_t info;
    assert(mdl_svc_broker_query("led.rgb", &info) == MDL_SVC_OK);
    assert(info.ver_major == 1 && info.ver_minor == 0 && info.provider_slot == 0 && info.active);

    mdl_svc_handle_t h = MDL_SVC_INVALID_HANDLE;
    assert(mdl_svc_broker_acquire(1, "led.rgb", 1, 0, &h) == MDL_SVC_OK);
    assert(h != MDL_SVC_INVALID_HANDLE);

    uint8_t req[3] = {10, 20, 30};
    uint8_t resp[3] = {0};
    uint16_t rlen = 0;
    s_last_req_ptr_seen_by_provider = NULL;
    assert(mdl_svc_broker_call(1, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_OK);
    assert(rlen == 3 && resp[0] == 11 && resp[1] == 21 && resp[2] == 31);
    /* Verify strict value-copy isolation: provider must NOT receive caller's req pointer! */
    assert(s_last_req_ptr_seen_by_provider != NULL && s_last_req_ptr_seen_by_provider != req);

    /* Another slot cannot hijack slot 1's handle. */
    assert(mdl_svc_broker_call(2, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_ERR_PERMISSION);
    assert(mdl_svc_broker_release(1, h) == MDL_SVC_OK);
    assert(mdl_svc_broker_call(1, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_ERR_STALE_HANDLE);
}

static void test_02_version_mismatch_and_missing_dep(void)
{
    mdl_svc_broker_init(NULL);
    assert(mdl_svc_broker_register(0, "input.touch", 1, 2, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h = 0;
    /* Wrong major version -> reject */
    assert(mdl_svc_broker_acquire(1, "input.touch", 2, 0, &h) == MDL_SVC_ERR_VERSION_MISMATCH);
    /* Required minor too high -> reject */
    assert(mdl_svc_broker_acquire(1, "input.touch", 1, 3, &h) == MDL_SVC_ERR_VERSION_MISMATCH);
    /* Exact major + <= minor -> ok */
    assert(mdl_svc_broker_acquire(1, "input.touch", 1, 1, &h) == MDL_SVC_OK);

    /* Dependency missing -> reject */
    assert(mdl_svc_broker_declare_dep(1, "nonexistent.svc", 1, 0) == MDL_SVC_ERR_DEP_MISSING);
    /* Dependency version mismatch -> reject */
    assert(mdl_svc_broker_declare_dep(1, "input.touch", 2, 0) == MDL_SVC_ERR_VERSION_MISMATCH);
    /* Valid dependency -> ok */
    assert(mdl_svc_broker_declare_dep(1, "input.touch", 1, 2) == MDL_SVC_OK);
}

static void test_03_provider_unload_and_crash_invalidation(void)
{
    mdl_svc_broker_init(NULL);
    assert(mdl_svc_broker_register(0, "svc.unload", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(2, "svc.crash",  1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h_un = 0, h_cr = 0;
    assert(mdl_svc_broker_acquire(1, "svc.unload", 1, 0, &h_un) == MDL_SVC_OK);
    assert(mdl_svc_broker_acquire(1, "svc.crash",  1, 0, &h_cr) == MDL_SVC_OK);

    uint8_t req[1] = {5}, resp[1] = {0};
    uint16_t rlen = 0;

    /* Provider unload must immediately invalidate handle with PROVIDER_GONE. */
    mdl_svc_broker_on_slot_unload(0);
    assert(mdl_svc_broker_call(1, h_un, 1, req, 1, resp, 1, &rlen, 100) == MDL_SVC_ERR_PROVIDER_GONE);
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query("svc.unload", &info) == MDL_SVC_ERR_NOT_FOUND);

    /* Provider crash must immediately invalidate handle with PROVIDER_CRASHED. */
    mdl_svc_broker_on_slot_crash(2);
    assert(mdl_svc_broker_call(1, h_cr, 1, req, 1, resp, 1, &rlen, 100) == MDL_SVC_ERR_PROVIDER_CRASHED);
}

static void test_04_independent_upgrade_invalidates_stale_handles(void)
{
    mdl_svc_broker_init(NULL);
    assert(mdl_svc_broker_register(0, "led.rgb", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h_old = 0;
    assert(mdl_svc_broker_acquire(1, "led.rgb", 1, 0, &h_old) == MDL_SVC_OK);

    /* Upgrade service to v1.1 (new implementation & bumped generation). */
    assert(mdl_svc_broker_register(0, "led.rgb", 1, 1, echo_provider_v2, NULL) == MDL_SVC_OK);

    uint8_t req[2] = {1, 2}, resp[2] = {0};
    uint16_t rlen = 0;
    /* Pre-upgrade handle MUST fail with STALE_HANDLE! */
    assert(mdl_svc_broker_call(1, h_old, 1, req, 2, resp, 2, &rlen, 100) == MDL_SVC_ERR_STALE_HANDLE);

    /* Re-acquire gets new generation handle -> routes to v2 handler (+10). */
    mdl_svc_handle_t h_new = 0;
    assert(mdl_svc_broker_acquire(1, "led.rgb", 1, 1, &h_new) == MDL_SVC_OK);
    assert(mdl_svc_broker_call(1, h_new, 1, req, 2, resp, 2, &rlen, 100) == MDL_SVC_OK);
    assert(rlen == 2 && resp[0] == 11 && resp[1] == 12);
}

static void test_05_circular_dependency_rejected_by_dfs(void)
{
    mdl_svc_broker_init(NULL);
    assert(mdl_svc_broker_register(0, "svc.a", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(1, "svc.b", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(2, "svc.c", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    /* Self dependency -> cycle */
    assert(mdl_svc_broker_declare_dep(0, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);

    /* Chain 0 -> 1 -> 2 is valid */
    assert(mdl_svc_broker_declare_dep(0, "svc.b", 1, 0) == MDL_SVC_OK);
    assert(mdl_svc_broker_declare_dep(1, "svc.c", 1, 0) == MDL_SVC_OK);

    /* Closing 2-node or 3-node loop MUST be rejected! */
    assert(mdl_svc_broker_declare_dep(1, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);
    assert(mdl_svc_broker_declare_dep(2, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);
}

static void test_06_timeout_and_payload_bounds(void)
{
    mdl_svc_broker_ops_t ops = {.dispatch_fn = mock_dispatch, .now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);
    assert(mdl_svc_broker_register(0, "slow.svc", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    mdl_svc_handle_t h = 0;
    assert(mdl_svc_broker_acquire(1, "slow.svc", 1, 0, &h) == MDL_SVC_OK);

    uint8_t req[4] = {1, 2, 3, 4}, resp[4] = {0};
    uint16_t rlen = 0;
    s_inject_timeout = true;
    assert(mdl_svc_broker_call(1, h, 1, req, 4, resp, 4, &rlen, 50) == MDL_SVC_ERR_TIMEOUT);
    s_inject_timeout = false;

    /* Oversized payload must be rejected before copying. */
    assert(mdl_svc_broker_call(1, h, 1, req, MDL_SVC_MAX_PAYLOAD + 1u, resp, 4, &rlen, 50)
           == MDL_SVC_ERR_PAYLOAD_TOO_BIG);
}

static void test_07_pubsub_and_backpressure_and_cleanup(void)
{
    mdl_svc_broker_ops_t ops = {.now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);

    assert(mdl_svc_broker_subscribe(3, "touch.point") == MDL_SVC_OK);
    for (uint32_t i = 0; i < MDL_SVC_SUB_Q_DEPTH + 3u; i++) {
        uint8_t b = (uint8_t)i;
        s_fake_now_ms = 1000u + i;
        assert(mdl_svc_broker_publish(0, "touch.point", i, &b, 1) == 1);
    }
    /* Oldest 3 dropped; next polled event must be code=3. */
    mdl_svc_event_t ev;
    assert(mdl_svc_broker_poll_event(3, &ev) == MDL_SVC_OK);
    assert(ev.code == 3u && ev.data_len == 1u && ev.data[0] == 3u);

    /* Unloading subscriber clears its subscription completely. */
    mdl_svc_broker_on_slot_unload(3);
    assert(mdl_svc_broker_publish(0, "touch.point", 99, NULL, 0) == 0);
}

int main(void)
{
    test_01_register_query_acquire_value_copy_rpc();
    test_02_version_mismatch_and_missing_dep();
    test_03_provider_unload_and_crash_invalidation();
    test_04_independent_upgrade_invalidates_stale_handles();
    test_05_circular_dependency_rejected_by_dfs();
    test_06_timeout_and_payload_bounds();
    test_07_pubsub_and_backpressure_and_cleanup();
    printf("K2 dynamic service broker host unit tests: 7/7 PASS\n");
    return 0;
}
