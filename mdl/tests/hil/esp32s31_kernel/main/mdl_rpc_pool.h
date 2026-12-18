#ifndef MDL_RPC_POOL_H
#define MDL_RPC_POOL_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_instance.h"
#include "mdl_service_api.h"

/*
 * K5.2 Host-Managed Bounded Cross-Task RPC Request Pool.
 *
 * Lifetime & Memory Safety Invariants:
 *   1. ZERO stack-allocated RPC packets or per-call dynamically deleted semaphores.
 *      Every in-flight RPC lives in a host-owned bounded slot inside mdl_rpc_pool_t,
 *      with caller request & response payloads value-copied into host-owned buffers.
 *   2. Every request receives a unique monotonic req_id (never 0).
 *   3. Dual-endpoint ownership (caller_done && provider_done):
 *      A pool slot returns to MDL_RPC_FREE ONLY when BOTH endpoints are finished.
 *      If a caller times out or unloads while the provider is still executing, the
 *      slot stays pinned (protecting req_buf/resp_buf) until the provider finishes
 *      or is stopped/reclaimed, at which point the late response is safely discarded
 *      and the slot is recycled.
 *   4. Pre-allocated persistent waiters (indexed 0..MDL_RPC_POOL_CAP-1) are NEVER
 *      deleted per RPC; reset_waiter() drains stale signals before slot reuse.
 */

#ifndef MDL_RPC_POOL_CAP
#define MDL_RPC_POOL_CAP 16u
#endif

typedef enum {
    MDL_RPC_FREE                    = 0,
    MDL_RPC_QUEUED                  = 1,
    MDL_RPC_EXECUTING               = 2,
    MDL_RPC_COMPLETED               = 3,
    MDL_RPC_CANCELLED_TIMEOUT       = 4,
    MDL_RPC_CANCELLED_CALLER_GONE   = 5,
    MDL_RPC_CANCELLED_PROVIDER_GONE = 6,
    MDL_RPC_PROVIDER_FAULTED        = 7,
} mdl_rpc_state_t;

typedef struct {
    void (*lock)(void *os_ctx);
    void (*unlock)(void *os_ctx);
    /* Drain any leftover signal on slot_idx before a new request owns it. */
    void (*reset_waiter)(uint32_t slot_idx, void *os_ctx);
    /* Wake caller waiting on slot_idx (called while caller_done == false). */
    void (*signal_waiter)(uint32_t slot_idx, void *os_ctx);
    void *os_ctx;
} mdl_rpc_os_ops_t;

typedef struct {
    uint32_t          req_id;
    mdl_rpc_state_t   state;
    mdl_inst_id_t     caller_inst;
    mdl_inst_id_t     provider_inst;
    bool              caller_done;
    bool              provider_done;

    mdl_svc_handler_t handler;
    void             *handler_ctx;
    uint32_t          opcode;
    uint16_t          req_len;
    uint16_t          resp_cap;
    uint16_t          resp_len;
    int               rc;

    uint8_t           req_buf[MDL_SVC_MAX_PAYLOAD];
    uint8_t           resp_buf[MDL_SVC_MAX_PAYLOAD];
} mdl_rpc_slot_t;

/* Safe view handed to provider worker between provider_begin() and provider_finish(). */
typedef struct {
    uint32_t          req_id;
    mdl_svc_handler_t handler;
    void             *handler_ctx;
    uint32_t          opcode;
    const uint8_t    *req;
    uint16_t          req_len;
    uint8_t          *resp;
    uint16_t          resp_cap;
} mdl_rpc_exec_view_t;

typedef struct {
    uint32_t capacity;
    uint32_t in_use;
    uint32_t queued;
    uint32_t executing;
    uint32_t awaiting_provider_drain;
    uint32_t high_watermark;
    uint32_t total_alloc;
    uint32_t total_completed;
    uint32_t queue_timeouts;
    uint32_t exec_timeouts;
    uint32_t late_responses;
    uint32_t cancelled_before_exec;
    uint32_t caller_cancels;
    uint32_t provider_cancels;
    uint32_t provider_faults;
    uint32_t pool_exhausted;
} mdl_rpc_pool_stats_t;

typedef struct {
    mdl_rpc_slot_t       slots[MDL_RPC_POOL_CAP];
    mdl_rpc_os_ops_t     ops;
    uint32_t             next_req_id;
    mdl_rpc_pool_stats_t stats;
} mdl_rpc_pool_t;

void mdl_rpc_pool_init(mdl_rpc_pool_t *pool, const mdl_rpc_os_ops_t *ops);
void mdl_rpc_pool_reset(mdl_rpc_pool_t *pool);

/*
 * Allocate a host-managed RPC request slot and copy req payload by value.
 * Returns MDL_SVC_OK on success (setting *out_req_id and *out_slot_idx),
 * MDL_SVC_ERR_PAYLOAD_TOO_BIG if req_len > MDL_SVC_MAX_PAYLOAD,
 * or MDL_SVC_ERR_BUSY if pool is exhausted.
 */
int mdl_rpc_pool_alloc(mdl_rpc_pool_t *pool,
                       mdl_inst_id_t caller_inst,
                       mdl_inst_id_t provider_inst,
                       mdl_svc_handler_t handler,
                       void *handler_ctx,
                       uint32_t opcode,
                       const uint8_t *req, uint16_t req_len,
                       uint16_t resp_cap,
                       uint32_t *out_req_id,
                       uint32_t *out_slot_idx);

/*
 * Called by caller when enqueueing req_id to provider->work_q failed (queue full/timeout).
 * Immediately marks both sides done and recycles the slot.
 */
void mdl_rpc_pool_abort_enqueue(mdl_rpc_pool_t *pool, uint32_t req_id, bool is_timeout);

/*
 * Called by provider worker upon dequeuing WORK_SVC_CALL(req_id).
 * Returns true and fills out_view ONLY if request is still QUEUED and belongs to
 * expected_provider_inst. If the request was already cancelled/timed out while queued,
 * marks provider_done=true (recycling slot if caller_done) and returns false.
 */
bool mdl_rpc_pool_provider_begin(mdl_rpc_pool_t *pool,
                                 uint32_t req_id,
                                 mdl_inst_id_t expected_provider_inst,
                                 mdl_rpc_exec_view_t *out_view);

/*
 * Called by provider worker after handler() returns.
 * If caller is still waiting, records result, marks COMPLETED + provider_done=true,
 * and signals caller waiter.
 * If caller already timed out or unloaded, safely discards the late response,
 * increments late_responses, marks provider_done=true and recycles the slot.
 */
void mdl_rpc_pool_provider_finish(mdl_rpc_pool_t *pool,
                                  uint32_t req_id,
                                  int handler_rc,
                                  uint16_t resp_len);

/*
 * Called by caller after waiting on slot_idx's waiter (whether signaled or timed out).
 * Copies response into out_resp if COMPLETED, transitions active QUEUED/EXECUTING
 * requests to CANCELLED_TIMEOUT, marks caller_done=true, and recycles slot iff
 * provider_done is already true.
 */
int mdl_rpc_pool_caller_finish(mdl_rpc_pool_t *pool,
                               uint32_t req_id,
                               uint8_t *out_resp,
                               uint16_t resp_cap,
                               uint16_t *out_resp_len);

/*
 * Called when caller_inst is unloaded or crashes.
 * Marks caller_done=true on all matching slots (and cancels QUEUED/EXECUTING).
 * Returns number of affected requests.
 */
uint32_t mdl_rpc_pool_cancel_caller(mdl_rpc_pool_t *pool, mdl_inst_id_t caller_inst);

/*
 * Called when provider_inst is unloaded, retired after hot-swap, or faulted.
 *   faulted == true  -> state becomes MDL_RPC_PROVIDER_FAULTED (caller gets PROVIDER_CRASHED)
 *   faulted == false -> state becomes MDL_RPC_CANCELLED_PROVIDER_GONE (caller gets PROVIDER_GONE)
 *   worker_stopped == true  -> provider task is guaranteed stopped/suspended; marks
 *                              provider_done=true on ALL matching slots (including EXECUTING).
 *   worker_stopped == false -> cancels QUEUED slots (marking provider_done=true so worker
 *                              skips them cleanly) and wakes callers, while keeping EXECUTING
 *                              slots pinned until worker finishes or stops.
 * Returns number of affected requests.
 */
uint32_t mdl_rpc_pool_cancel_provider(mdl_rpc_pool_t *pool,
                                      mdl_inst_id_t provider_inst,
                                      bool faulted,
                                      bool worker_stopped);

/* Inspect pool state & leak counters safely. */
void mdl_rpc_pool_get_stats(mdl_rpc_pool_t *pool, mdl_rpc_pool_stats_t *out_stats);

#endif /* MDL_RPC_POOL_H */
