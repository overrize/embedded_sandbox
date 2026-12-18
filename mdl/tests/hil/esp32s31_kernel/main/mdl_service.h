#ifndef MDL_SERVICE_BROKER_H
#define MDL_SERVICE_BROKER_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_instance.h"
#include "mdl_service_api.h"

#define MDL_SVC_MAX_SERVICES   32
#define MDL_SVC_MAX_HANDLES    64
#define MDL_SVC_MAX_DEPS       64
#define MDL_SVC_MAX_SUBS       64
#define MDL_SVC_SUB_Q_DEPTH    8
#define MDL_SVC_MAX_SLOTS      32

typedef int (*mdl_svc_dispatch_fn_t)(mdl_inst_id_t caller_inst,
                                     mdl_inst_id_t provider_inst,
                                     mdl_svc_handler_t handler,
                                     void *handler_ctx,
                                     uint32_t opcode,
                                     const uint8_t *req, uint16_t req_len,
                                     uint8_t *resp, uint16_t resp_cap,
                                     uint16_t *out_resp_len,
                                     uint32_t timeout_ms,
                                     void *broker_user_ctx);

typedef void (*mdl_svc_notify_evt_fn_t)(mdl_inst_id_t subscriber_inst,
                                        const mdl_svc_event_t *evt,
                                        void *broker_user_ctx);

typedef uint32_t (*mdl_svc_now_ms_fn_t)(void);

typedef struct {
    mdl_svc_dispatch_fn_t   dispatch_fn;
    mdl_svc_notify_evt_fn_t notify_evt_fn;
    mdl_svc_now_ms_fn_t     now_ms_fn;
    void                   *user_ctx;
} mdl_svc_broker_ops_t;

typedef struct {
    int active_services;
    int staging_services;
    int active_handles;
    int active_deps;
    int active_subs;
} mdl_svc_resource_counts_t;

void mdl_svc_broker_init(const mdl_svc_broker_ops_t *ops);

/*
 * Instance-attributed broker operations (slot_id + generation).
 * If `is_staging` is true (during transactional hot-swap INITIALIZE phase),
 * register creates a STAGING candidate entry without modifying or disturbing
 * any currently ACTIVE service owned by the old instance in the same slot!
 */
int mdl_svc_broker_register(mdl_inst_id_t caller_inst, bool is_staging,
                            const char *name,
                            uint16_t ver_major, uint16_t ver_minor,
                            mdl_svc_handler_t handler, void *ctx);
int mdl_svc_broker_unregister(mdl_inst_id_t caller_inst, const char *name);
int mdl_svc_broker_query(const char *name, mdl_svc_info_t *out_info);
int mdl_svc_broker_acquire(mdl_inst_id_t caller_inst, const char *name,
                           uint16_t req_major, uint16_t min_minor,
                           mdl_svc_handle_t *out_handle);
int mdl_svc_broker_release(mdl_inst_id_t caller_inst, mdl_svc_handle_t handle);
int mdl_svc_broker_call(mdl_inst_id_t caller_inst, mdl_svc_handle_t handle, uint32_t opcode,
                        const void *req, uint16_t req_len,
                        void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                        uint32_t timeout_ms);
int mdl_svc_broker_declare_dep(mdl_inst_id_t caller_inst, const char *service_name,
                               uint16_t req_major, uint16_t min_minor);
int mdl_svc_broker_subscribe(mdl_inst_id_t caller_inst, const char *topic);
int mdl_svc_broker_unsubscribe(mdl_inst_id_t caller_inst, const char *topic);
int mdl_svc_broker_publish(mdl_inst_id_t caller_inst, const char *topic, uint32_t code,
                           const void *data, uint16_t data_len);
int mdl_svc_broker_poll_event(mdl_inst_id_t caller_inst, mdl_svc_event_t *out_evt);

/* Transactional hot-swap commit/rollback (K5.1) */
void mdl_svc_broker_commit_instance(mdl_inst_id_t old_inst, mdl_inst_id_t new_inst);
void mdl_svc_broker_rollback_instance(mdl_inst_id_t new_inst);

/* Instance-scoped lifecycle cleanup: NEVER disturbs another generation in the same slot! */
void mdl_svc_broker_on_inst_unload(mdl_inst_id_t inst);
void mdl_svc_broker_on_inst_crash(mdl_inst_id_t inst);

/* Diagnostics & baseline leak verification */
int  mdl_svc_broker_list(mdl_svc_info_t *out_arr, int max_out);
void mdl_svc_broker_get_counts(mdl_svc_resource_counts_t *out);

#endif /* MDL_SERVICE_BROKER_H */
