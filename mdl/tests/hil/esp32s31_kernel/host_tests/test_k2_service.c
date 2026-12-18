#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../main/mdl_service.h"

static uint32_t s_fake_now_ms = 100u;
static uint32_t fake_now_ms(void) { return s_fake_now_ms; }

static bool s_inject_timeout = false;
static const uint8_t *s_last_req_ptr_seen_by_provider = NULL;

static mdl_inst_id_t mk(int16_t slot, uint32_t gen)
{
    mdl_inst_id_t id = {.slot_id = slot, .generation = gen};
    return id;
}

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

static int mock_dispatch(mdl_inst_id_t caller_inst,
                         mdl_inst_id_t provider_inst,
                         mdl_svc_handler_t handler, void *handler_ctx,
                         uint32_t opcode,
                         const uint8_t *req, uint16_t req_len,
                         uint8_t *resp, uint16_t resp_cap,
                         uint16_t *out_resp_len,
                         uint32_t timeout_ms, void *user_ctx)
{
    (void)caller_inst; (void)provider_inst; (void)user_ctx;
    if (s_inject_timeout && timeout_ms > 0u) {
        return MDL_SVC_ERR_TIMEOUT;
    }
    return handler(opcode, req, req_len, resp, resp_cap, out_resp_len, handler_ctx);
}

static void test_01_register_query_acquire_value_copy_rpc(void)
{
    mdl_svc_broker_ops_t ops = {.dispatch_fn = mock_dispatch, .now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);

    mdl_inst_id_t p0 = mk(0, 1), c1 = mk(1, 2), c2 = mk(2, 3);
    assert(mdl_svc_broker_register(p0, false, "led.rgb", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_info_t info;
    assert(mdl_svc_broker_query("led.rgb", &info) == MDL_SVC_OK);
    assert(info.ver_major == 1 && info.ver_minor == 0 && info.provider_slot == 0 && info.active);

    mdl_svc_handle_t h = MDL_SVC_INVALID_HANDLE;
    assert(mdl_svc_broker_acquire(c1, "led.rgb", 1, 0, &h) == MDL_SVC_OK);
    assert(h != MDL_SVC_INVALID_HANDLE);

    uint8_t req[3] = {10, 20, 30}, resp[3] = {0};
    uint16_t rlen = 0;
    s_last_req_ptr_seen_by_provider = NULL;
    assert(mdl_svc_broker_call(c1, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_OK);
    assert(rlen == 3 && resp[0] == 11 && resp[1] == 21 && resp[2] == 31);
    assert(s_last_req_ptr_seen_by_provider != NULL && s_last_req_ptr_seen_by_provider != req);

    /* Another slot OR another generation of same slot cannot hijack c1's handle! */
    assert(mdl_svc_broker_call(c2, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_ERR_PERMISSION);
    assert(mdl_svc_broker_call(mk(1, 99), h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_ERR_PERMISSION);
    assert(mdl_svc_broker_release(c1, h) == MDL_SVC_OK);
    assert(mdl_svc_broker_call(c1, h, 1, req, 3, resp, 3, &rlen, 100) == MDL_SVC_ERR_STALE_HANDLE);
}

static void test_02_version_mismatch_and_missing_dep(void)
{
    mdl_svc_broker_init(NULL);
    mdl_inst_id_t p0 = mk(0, 1), c1 = mk(1, 2);
    assert(mdl_svc_broker_register(p0, false, "input.touch", 1, 2, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h = 0;
    assert(mdl_svc_broker_acquire(c1, "input.touch", 2, 0, &h) == MDL_SVC_ERR_VERSION_MISMATCH);
    assert(mdl_svc_broker_acquire(c1, "input.touch", 1, 3, &h) == MDL_SVC_ERR_VERSION_MISMATCH);
    assert(mdl_svc_broker_acquire(c1, "input.touch", 1, 1, &h) == MDL_SVC_OK);

    assert(mdl_svc_broker_declare_dep(c1, "nonexistent.svc", 1, 0) == MDL_SVC_ERR_DEP_MISSING);
    assert(mdl_svc_broker_declare_dep(c1, "input.touch", 2, 0) == MDL_SVC_ERR_VERSION_MISMATCH);
    assert(mdl_svc_broker_declare_dep(c1, "input.touch", 1, 2) == MDL_SVC_OK);
}

static void test_03_provider_unload_and_crash_invalidation(void)
{
    mdl_svc_broker_init(NULL);
    mdl_inst_id_t p0 = mk(0, 1), c1 = mk(1, 2), p2 = mk(2, 3);
    assert(mdl_svc_broker_register(p0, false, "svc.unload", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(p2, false, "svc.crash",  1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h_un = 0, h_cr = 0;
    assert(mdl_svc_broker_acquire(c1, "svc.unload", 1, 0, &h_un) == MDL_SVC_OK);
    assert(mdl_svc_broker_acquire(c1, "svc.crash",  1, 0, &h_cr) == MDL_SVC_OK);

    uint8_t req[1] = {5}, resp[1] = {0};
    uint16_t rlen = 0;

    mdl_svc_broker_on_inst_unload(p0);
    assert(mdl_svc_broker_call(c1, h_un, 1, req, 1, resp, 1, &rlen, 100) == MDL_SVC_ERR_PROVIDER_GONE);
    mdl_svc_info_t info;
    assert(mdl_svc_broker_query("svc.unload", &info) == MDL_SVC_ERR_NOT_FOUND);

    mdl_svc_broker_on_inst_crash(p2);
    assert(mdl_svc_broker_call(c1, h_cr, 1, req, 1, resp, 1, &rlen, 100) == MDL_SVC_ERR_PROVIDER_CRASHED);
}

static void test_04_transactional_upgrade_and_retire_old_preserves_new(void)
{
    mdl_svc_broker_init(NULL);
    mdl_inst_id_t v1 = mk(0, 10), v2 = mk(0, 11), c1 = mk(1, 20);
    assert(mdl_svc_broker_register(v1, false, "led.rgb", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    mdl_svc_handle_t h_old = 0;
    assert(mdl_svc_broker_acquire(c1, "led.rgb", 1, 0, &h_old) == MDL_SVC_OK);

    /* V2 registers STAGING -> V1 stays active until COMMIT! */
    assert(mdl_svc_broker_register(v2, true, "led.rgb", 1, 1, echo_provider_v2, NULL) == MDL_SVC_OK);
    uint8_t req[2] = {1, 2}, resp[2] = {0};
    uint16_t rlen = 0;
    assert(mdl_svc_broker_call(c1, h_old, 1, req, 2, resp, 2, &rlen, 100) == MDL_SVC_OK);
    assert(resp[0] == 2 && resp[1] == 3); /* Still V1 */

    /* COMMIT + RETIRE_OLD(v1) */
    mdl_svc_broker_commit_instance(v1, v2);
    mdl_svc_broker_on_inst_unload(v1);

    /* Old handle is stale; V2 service MUST remain active! */
    assert(mdl_svc_broker_call(c1, h_old, 1, req, 2, resp, 2, &rlen, 100) == MDL_SVC_ERR_STALE_HANDLE);
    mdl_svc_handle_t h_new = 0;
    assert(mdl_svc_broker_acquire(c1, "led.rgb", 1, 1, &h_new) == MDL_SVC_OK);
    assert(mdl_svc_broker_call(c1, h_new, 1, req, 2, resp, 2, &rlen, 100) == MDL_SVC_OK);
    assert(rlen == 2 && resp[0] == 11 && resp[1] == 12);
}

static void test_05_circular_dependency_rejected_by_dfs(void)
{
    mdl_svc_broker_init(NULL);
    mdl_inst_id_t a = mk(0, 1), b = mk(1, 2), c = mk(2, 3);
    assert(mdl_svc_broker_register(a, false, "svc.a", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(b, false, "svc.b", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    assert(mdl_svc_broker_register(c, false, "svc.c", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);

    assert(mdl_svc_broker_declare_dep(a, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);
    assert(mdl_svc_broker_declare_dep(a, "svc.b", 1, 0) == MDL_SVC_OK);
    assert(mdl_svc_broker_declare_dep(b, "svc.c", 1, 0) == MDL_SVC_OK);
    assert(mdl_svc_broker_declare_dep(b, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);
    assert(mdl_svc_broker_declare_dep(c, "svc.a", 1, 0) == MDL_SVC_ERR_CYCLE);
}

static void test_06_timeout_and_payload_bounds(void)
{
    mdl_svc_broker_ops_t ops = {.dispatch_fn = mock_dispatch, .now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);
    mdl_inst_id_t p0 = mk(0, 1), c1 = mk(1, 2);
    assert(mdl_svc_broker_register(p0, false, "slow.svc", 1, 0, echo_provider_v1, NULL) == MDL_SVC_OK);
    mdl_svc_handle_t h = 0;
    assert(mdl_svc_broker_acquire(c1, "slow.svc", 1, 0, &h) == MDL_SVC_OK);

    uint8_t req[4] = {1, 2, 3, 4}, resp[4] = {0};
    uint16_t rlen = 0;
    s_inject_timeout = true;
    assert(mdl_svc_broker_call(c1, h, 1, req, 4, resp, 4, &rlen, 50) == MDL_SVC_ERR_TIMEOUT);
    s_inject_timeout = false;
    assert(mdl_svc_broker_call(c1, h, 1, req, MDL_SVC_MAX_PAYLOAD + 1u, resp, 4, &rlen, 50)
           == MDL_SVC_ERR_PAYLOAD_TOO_BIG);
}

static void test_07_pubsub_and_backpressure_and_cleanup(void)
{
    mdl_svc_broker_ops_t ops = {.now_ms_fn = fake_now_ms};
    mdl_svc_broker_init(&ops);
    mdl_inst_id_t pub = mk(0, 1), sub = mk(3, 5);

    assert(mdl_svc_broker_subscribe(sub, "touch.point") == MDL_SVC_OK);
    for (uint32_t i = 0; i < MDL_SVC_SUB_Q_DEPTH + 3u; i++) {
        uint8_t b = (uint8_t)i;
        s_fake_now_ms = 1000u + i;
        assert(mdl_svc_broker_publish(pub, "touch.point", i, &b, 1) == 1);
    }
    mdl_svc_event_t ev;
    assert(mdl_svc_broker_poll_event(sub, &ev) == MDL_SVC_OK);
    assert(ev.code == 3u && ev.data_len == 1u && ev.data[0] == 3u);

    /* Retiring a DIFFERENT generation of slot 3 must NOT erase sub's subscription! */
    mdl_svc_broker_on_inst_unload(mk(3, 4));
    assert(mdl_svc_broker_publish(pub, "touch.point", 77, NULL, 0) == 1);

    mdl_svc_broker_on_inst_unload(sub);
    assert(mdl_svc_broker_publish(pub, "touch.point", 99, NULL, 0) == 0);
}

int main(void)
{
    test_01_register_query_acquire_value_copy_rpc();
    test_02_version_mismatch_and_missing_dep();
    test_03_provider_unload_and_crash_invalidation();
    test_04_transactional_upgrade_and_retire_old_preserves_new();
    test_05_circular_dependency_rejected_by_dfs();
    test_06_timeout_and_payload_bounds();
    test_07_pubsub_and_backpressure_and_cleanup();
    printf("K2 dynamic service broker host unit tests: 7/7 PASS\n");
    return 0;
}
