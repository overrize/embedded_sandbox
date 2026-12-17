#ifndef MDL_SERVICE_API_H
#define MDL_SERVICE_API_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/*
 * K2 Dynamic Service Registry & Safe Inter-Module IPC Contract.
 *
 * Security / isolation rule:
 *   - Consumers NEVER receive raw provider function pointers or raw pointers
 *     into provider memory.
 *   - Every acquired service reference is an opaque versioned handle
 *     (slot + generation). Any provider unload, crash, or upgrade bumps the
 *     generation and immediately invalidates all stale handles.
 *   - Every RPC request/response and pub/sub event payload is strictly
 *     bounds-checked and copied by value across the kernel broker.
 */

#define MDL_SVC_NAME_MAX     24u
#define MDL_SVC_MAX_PAYLOAD  128u
#define MDL_SVC_INVALID_HANDLE 0u

typedef uint32_t mdl_svc_handle_t;

typedef enum {
    MDL_SVC_OK                  =  0,
    MDL_SVC_ERR_INVALID_ARG     = -1,
    MDL_SVC_ERR_NOT_FOUND       = -2,
    MDL_SVC_ERR_ALREADY_EXISTS  = -3,
    MDL_SVC_ERR_TABLE_FULL      = -4,
    MDL_SVC_ERR_VERSION_MISMATCH= -5,
    MDL_SVC_ERR_STALE_HANDLE    = -6,
    MDL_SVC_ERR_PROVIDER_GONE   = -7,
    MDL_SVC_ERR_PROVIDER_CRASHED= -8,
    MDL_SVC_ERR_DEP_MISSING     = -9,
    MDL_SVC_ERR_CYCLE           = -10,
    MDL_SVC_ERR_TIMEOUT         = -11,
    MDL_SVC_ERR_PAYLOAD_TOO_BIG = -12,
    MDL_SVC_ERR_PERMISSION      = -13,
    MDL_SVC_ERR_BUSY            = -14,
} mdl_svc_err_t;

typedef struct {
    char     name[MDL_SVC_NAME_MAX];
    uint16_t ver_major;
    uint16_t ver_minor;
    uint16_t generation;
    int16_t  provider_slot;
    bool     active;
} mdl_svc_info_t;

typedef struct {
    char     topic[MDL_SVC_NAME_MAX];
    uint32_t code;
    uint32_t timestamp_ms;
    uint16_t data_len;
    uint8_t  data[MDL_SVC_MAX_PAYLOAD];
} mdl_svc_event_t;

/* Provider-side dispatch callback registered privately with the kernel broker.
 * NEVER exposed to consumers; invoked ONLY by the kernel inside the provider's
 * own execution context with kernel-copied request/response buffers. */
typedef int (*mdl_svc_handler_t)(uint32_t opcode,
                                 const uint8_t *req, uint16_t req_len,
                                 uint8_t *resp, uint16_t resp_cap,
                                 uint16_t *out_resp_len,
                                 void *ctx);

/* Consumer/provider kernel broker vtable (part of mdl_kernel_ext_t). */
typedef struct {
    /* Register or atomically upgrade a named service owned by caller slot. */
    int (*register_svc)(const char *name, uint16_t ver_major, uint16_t ver_minor,
                        mdl_svc_handler_t handler, void *ctx);
    int (*unregister_svc)(const char *name);

    /* Discover service metadata (name, version, generation, active). */
    int (*query)(const char *name, mdl_svc_info_t *out_info);

    /* Acquire an opaque versioned handle requiring exact ver_major and >= min_minor. */
    int (*acquire)(const char *name, uint16_t req_major, uint16_t min_minor,
                   mdl_svc_handle_t *out_handle);
    int (*release)(mdl_svc_handle_t handle);

    /* Bounded value-copied RPC call with timeout_ms protection. */
    int (*call)(mdl_svc_handle_t handle, uint32_t opcode,
                const void *req, uint16_t req_len,
                void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                uint32_t timeout_ms);

    /* Explicit dependency declaration with version check & DFS cycle rejection. */
    int (*declare_dep)(const char *service_name, uint16_t req_major, uint16_t min_minor);

    /* Topic-based pub/sub (value-copied, delivered to subscriber module_event or poll queue). */
    int (*subscribe)(const char *topic);
    int (*unsubscribe)(const char *topic);
    int (*publish)(const char *topic, uint32_t code, const void *data, uint16_t data_len);
    int (*poll_event)(mdl_svc_event_t *out_evt);
} mdl_service_api_t;

#endif /* MDL_SERVICE_API_H */
