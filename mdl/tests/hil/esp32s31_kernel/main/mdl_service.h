#ifndef MDL_SERVICE_BROKER_H
#define MDL_SERVICE_BROKER_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_service_api.h"

#define MDL_SVC_MAX_SERVICES   32
#define MDL_SVC_MAX_HANDLES    64
#define MDL_SVC_MAX_DEPS       64
#define MDL_SVC_MAX_SUBS       64
#define MDL_SVC_SUB_Q_DEPTH    8
#define MDL_SVC_MAX_SLOTS      32

/* Optional transport dispatch callback so the broker can execute a provider's
 * handler inside the provider's own FreeRTOS worker task with timeout_ms
 * enforcement (K1 integration), or invoke directly/with timeout in host tests. */
typedef int (*mdl_svc_dispatch_fn_t)(int provider_slot,
                                     mdl_svc_handler_t handler,
                                     void *handler_ctx,
                                     uint32_t opcode,
                                     const uint8_t *req, uint16_t req_len,
                                     uint8_t *resp, uint16_t resp_cap,
                                     uint16_t *out_resp_len,
                                     uint32_t timeout_ms,
                                     void *broker_user_ctx);

typedef void (*mdl_svc_notify_evt_fn_t)(int subscriber_slot,
                                        const mdl_svc_event_t *evt,
                                        void *broker_user_ctx);

typedef uint32_t (*mdl_svc_now_ms_fn_t)(void);

typedef struct {
    mdl_svc_dispatch_fn_t   dispatch_fn;
    mdl_svc_notify_evt_fn_t notify_evt_fn;
    mdl_svc_now_ms_fn_t     now_ms_fn;
    void                   *user_ctx;
} mdl_svc_broker_ops_t;

void mdl_svc_broker_init(const mdl_svc_broker_ops_t *ops);

/* Core slot-attributed broker operations (portable C, testable without RTOS). */
int mdl_svc_broker_register(int caller_slot, const char *name,
                            uint16_t ver_major, uint16_t ver_minor,
                            mdl_svc_handler_t handler, void *ctx);
int mdl_svc_broker_unregister(int caller_slot, const char *name);
int mdl_svc_broker_query(const char *name, mdl_svc_info_t *out_info);
int mdl_svc_broker_acquire(int caller_slot, const char *name,
                           uint16_t req_major, uint16_t min_minor,
                           mdl_svc_handle_t *out_handle);
int mdl_svc_broker_release(int caller_slot, mdl_svc_handle_t handle);
int mdl_svc_broker_call(int caller_slot, mdl_svc_handle_t handle, uint32_t opcode,
                        const void *req, uint16_t req_len,
                        void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                        uint32_t timeout_ms);
int mdl_svc_broker_declare_dep(int caller_slot, const char *service_name,
                               uint16_t req_major, uint16_t min_minor);
int mdl_svc_broker_subscribe(int caller_slot, const char *topic);
int mdl_svc_broker_unsubscribe(int caller_slot, const char *topic);
int mdl_svc_broker_publish(int caller_slot, const char *topic, uint32_t code,
                           const void *data, uint16_t data_len);
int mdl_svc_broker_poll_event(int caller_slot, mdl_svc_event_t *out_evt);

/* Lifecycle hooks called by K1 on module unload or crash. */
void mdl_svc_broker_on_slot_unload(int slot);
void mdl_svc_broker_on_slot_crash(int slot);

/* Enumeration for diagnostics / JSON inspect. */
int mdl_svc_broker_list(mdl_svc_info_t *out_arr, int max_out);

#endif /* MDL_SERVICE_BROKER_H */
