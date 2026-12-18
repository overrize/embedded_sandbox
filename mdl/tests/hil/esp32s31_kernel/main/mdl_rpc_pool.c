#include "mdl_rpc_pool.h"

#include <string.h>

static inline void pool_lock(mdl_rpc_pool_t *pool)
{
    if (pool != NULL && pool->ops.lock != NULL) {
        pool->ops.lock(pool->ops.os_ctx);
    }
}

static inline void pool_unlock(mdl_rpc_pool_t *pool)
{
    if (pool != NULL && pool->ops.unlock != NULL) {
        pool->ops.unlock(pool->ops.os_ctx);
    }
}

static inline void pool_reset_waiter(mdl_rpc_pool_t *pool, uint32_t idx)
{
    if (pool != NULL && pool->ops.reset_waiter != NULL) {
        pool->ops.reset_waiter(idx, pool->ops.os_ctx);
    }
}

static inline void pool_signal_waiter(mdl_rpc_pool_t *pool, uint32_t idx)
{
    if (pool != NULL && pool->ops.signal_waiter != NULL) {
        pool->ops.signal_waiter(idx, pool->ops.os_ctx);
    }
}

static mdl_rpc_slot_t *find_slot_by_req_id_locked(mdl_rpc_pool_t *pool, uint32_t req_id, uint32_t *out_idx)
{
    if (req_id == 0u) return NULL;
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        if (pool->slots[i].state != MDL_RPC_FREE && pool->slots[i].req_id == req_id) {
            if (out_idx != NULL) *out_idx = i;
            return &pool->slots[i];
        }
    }
    return NULL;
}

static void maybe_recycle_locked(mdl_rpc_pool_t *pool, mdl_rpc_slot_t *slot)
{
    if (slot->state == MDL_RPC_FREE) return;
    if (slot->caller_done && slot->provider_done) {
        memset(slot, 0, sizeof(*slot));
        slot->state = MDL_RPC_FREE;
        if (pool->stats.in_use > 0u) {
            pool->stats.in_use--;
        }
    }
}

void mdl_rpc_pool_init(mdl_rpc_pool_t *pool, const mdl_rpc_os_ops_t *ops)
{
    if (pool == NULL) return;
    memset(pool, 0, sizeof(*pool));
    if (ops != NULL) {
        pool->ops = *ops;
    }
    pool->stats.capacity = MDL_RPC_POOL_CAP;
}

void mdl_rpc_pool_reset(mdl_rpc_pool_t *pool)
{
    if (pool == NULL) return;
    mdl_rpc_os_ops_t saved = pool->ops;
    pool_lock(pool);
    memset(pool->slots, 0, sizeof(pool->slots));
    pool->next_req_id = 0u;
    memset(&pool->stats, 0, sizeof(pool->stats));
    pool->stats.capacity = MDL_RPC_POOL_CAP;
    pool->ops = saved;
    pool_unlock(pool);
}

int mdl_rpc_pool_alloc(mdl_rpc_pool_t *pool,
                       mdl_inst_id_t caller_inst,
                       mdl_inst_id_t provider_inst,
                       mdl_svc_handler_t handler,
                       void *handler_ctx,
                       uint32_t opcode,
                       const uint8_t *req, uint16_t req_len,
                       uint16_t resp_cap,
                       uint32_t *out_req_id,
                       uint32_t *out_slot_idx)
{
    if (pool == NULL || handler == NULL || out_req_id == NULL || out_slot_idx == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    if (req_len > MDL_SVC_MAX_PAYLOAD || (req_len > 0u && req == NULL)) {
        return MDL_SVC_ERR_PAYLOAD_TOO_BIG;
    }

    pool_lock(pool);

    uint32_t free_idx = MDL_RPC_POOL_CAP;
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        if (pool->slots[i].state == MDL_RPC_FREE) {
            free_idx = i;
            break;
        }
    }
    if (free_idx >= MDL_RPC_POOL_CAP) {
        pool->stats.pool_exhausted++;
        pool_unlock(pool);
        return MDL_SVC_ERR_BUSY;
    }

    pool->next_req_id++;
    if (pool->next_req_id == 0u) pool->next_req_id = 1u;

    mdl_rpc_slot_t *s = &pool->slots[free_idx];
    memset(s, 0, sizeof(*s));
    s->req_id        = pool->next_req_id;
    s->state         = MDL_RPC_QUEUED;
    s->caller_inst   = caller_inst;
    s->provider_inst = provider_inst;
    s->caller_done   = false;
    s->provider_done = false;
    s->handler       = handler;
    s->handler_ctx   = handler_ctx;
    s->opcode        = opcode;
    s->req_len       = req_len;
    s->resp_cap      = (resp_cap > MDL_SVC_MAX_PAYLOAD) ? (uint16_t)MDL_SVC_MAX_PAYLOAD : resp_cap;
    s->resp_len      = 0u;
    s->rc            = MDL_SVC_ERR_TIMEOUT;
    if (req_len > 0u) {
        memcpy(s->req_buf, req, req_len);
    }

    pool_reset_waiter(pool, free_idx);

    pool->stats.total_alloc++;
    pool->stats.in_use++;
    if (pool->stats.in_use > pool->stats.high_watermark) {
        pool->stats.high_watermark = pool->stats.in_use;
    }

    *out_req_id   = s->req_id;
    *out_slot_idx = free_idx;

    pool_unlock(pool);
    return MDL_SVC_OK;
}

void mdl_rpc_pool_abort_enqueue(mdl_rpc_pool_t *pool, uint32_t req_id, bool is_timeout)
{
    if (pool == NULL || req_id == 0u) return;

    pool_lock(pool);
    mdl_rpc_slot_t *s = find_slot_by_req_id_locked(pool, req_id, NULL);
    if (s != NULL) {
        if (is_timeout) {
            pool->stats.queue_timeouts++;
        }
        s->caller_done = true;
        s->provider_done = true;
        maybe_recycle_locked(pool, s);
    }
    pool_unlock(pool);
}

bool mdl_rpc_pool_provider_begin(mdl_rpc_pool_t *pool,
                                 uint32_t req_id,
                                 mdl_inst_id_t expected_provider_inst,
                                 mdl_rpc_exec_view_t *out_view)
{
    if (pool == NULL || req_id == 0u || out_view == NULL) return false;

    bool can_exec = false;
    pool_lock(pool);
    mdl_rpc_slot_t *s = find_slot_by_req_id_locked(pool, req_id, NULL);
    if (s != NULL && mdl_inst_eq(s->provider_inst, expected_provider_inst)) {
        if (s->state == MDL_RPC_QUEUED && !s->caller_done) {
            s->state = MDL_RPC_EXECUTING;
            out_view->req_id      = s->req_id;
            out_view->handler     = s->handler;
            out_view->handler_ctx = s->handler_ctx;
            out_view->opcode      = s->opcode;
            out_view->req         = s->req_buf;
            out_view->req_len     = s->req_len;
            out_view->resp        = s->resp_buf;
            out_view->resp_cap    = s->resp_cap;
            can_exec = true;
        } else {
            /* Request was cancelled or timed out while queued: do NOT execute handler! */
            pool->stats.cancelled_before_exec++;
            s->provider_done = true;
            maybe_recycle_locked(pool, s);
        }
    }
    pool_unlock(pool);
    return can_exec;
}

void mdl_rpc_pool_provider_finish(mdl_rpc_pool_t *pool,
                                  uint32_t req_id,
                                  int handler_rc,
                                  uint16_t resp_len)
{
    if (pool == NULL || req_id == 0u) return;

    bool should_signal = false;
    uint32_t sig_idx = 0u;

    pool_lock(pool);
    uint32_t idx = 0u;
    mdl_rpc_slot_t *s = find_slot_by_req_id_locked(pool, req_id, &idx);
    if (s != NULL) {
        if (s->state == MDL_RPC_EXECUTING && !s->caller_done) {
            s->rc = handler_rc;
            s->resp_len = (resp_len > s->resp_cap) ? s->resp_cap : resp_len;
            s->state = MDL_RPC_COMPLETED;
            s->provider_done = true;
            pool->stats.total_completed++;
            should_signal = true;
            sig_idx = idx;
        } else {
            /*
             * Late response after caller timeout/unload, or provider was already marked
             * gone/faulted. Discard response safely without touching any caller memory!
             */
            if (s->state == MDL_RPC_CANCELLED_TIMEOUT ||
                s->state == MDL_RPC_CANCELLED_CALLER_GONE) {
                pool->stats.late_responses++;
            }
            s->provider_done = true;
            maybe_recycle_locked(pool, s);
        }
    }
    pool_unlock(pool);

    if (should_signal) {
        pool_signal_waiter(pool, sig_idx);
    }
}

int mdl_rpc_pool_caller_finish(mdl_rpc_pool_t *pool,
                               uint32_t req_id,
                               uint8_t *out_resp,
                               uint16_t resp_cap,
                               uint16_t *out_resp_len)
{
    if (pool == NULL || req_id == 0u) return MDL_SVC_ERR_INVALID_ARG;

    int rc = MDL_SVC_ERR_TIMEOUT;
    uint16_t copy_len = 0u;

    pool_lock(pool);
    mdl_rpc_slot_t *s = find_slot_by_req_id_locked(pool, req_id, NULL);
    if (s == NULL) {
        pool_unlock(pool);
        return MDL_SVC_ERR_PROVIDER_GONE;
    }

    switch (s->state) {
        case MDL_RPC_COMPLETED:
            rc = s->rc;
            copy_len = s->resp_len;
            if (copy_len > resp_cap) copy_len = resp_cap;
            if (copy_len > 0u && out_resp != NULL) {
                memcpy(out_resp, s->resp_buf, copy_len);
            }
            if (out_resp_len != NULL) *out_resp_len = copy_len;
            s->caller_done = true;
            maybe_recycle_locked(pool, s);
            break;

        case MDL_RPC_PROVIDER_FAULTED:
            rc = MDL_SVC_ERR_PROVIDER_CRASHED;
            s->caller_done = true;
            maybe_recycle_locked(pool, s);
            break;

        case MDL_RPC_CANCELLED_PROVIDER_GONE:
            rc = MDL_SVC_ERR_PROVIDER_GONE;
            s->caller_done = true;
            maybe_recycle_locked(pool, s);
            break;

        case MDL_RPC_CANCELLED_CALLER_GONE:
            rc = MDL_SVC_ERR_PERMISSION;
            s->caller_done = true;
            maybe_recycle_locked(pool, s);
            break;

        case MDL_RPC_QUEUED:
            /* Timed out while still waiting in provider queue. */
            pool->stats.queue_timeouts++;
            s->state = MDL_RPC_CANCELLED_TIMEOUT;
            s->caller_done = true;
            /* Keep slot pinned until provider_begin/cancel_provider drains it! */
            maybe_recycle_locked(pool, s);
            rc = MDL_SVC_ERR_TIMEOUT;
            break;

        case MDL_RPC_EXECUTING:
            /* Timed out while provider is actively executing handler. */
            pool->stats.exec_timeouts++;
            s->state = MDL_RPC_CANCELLED_TIMEOUT;
            s->caller_done = true;
            /* Keep slot pinned so provider's req_buf/resp_buf remain valid! */
            maybe_recycle_locked(pool, s);
            rc = MDL_SVC_ERR_TIMEOUT;
            break;

        case MDL_RPC_CANCELLED_TIMEOUT:
        default:
            s->caller_done = true;
            maybe_recycle_locked(pool, s);
            rc = MDL_SVC_ERR_TIMEOUT;
            break;
    }

    pool_unlock(pool);
    return rc;
}

uint32_t mdl_rpc_pool_cancel_caller(mdl_rpc_pool_t *pool, mdl_inst_id_t caller_inst)
{
    if (pool == NULL || !mdl_inst_is_valid(caller_inst)) return 0u;

    uint32_t affected = 0u;
    uint32_t wake_idxs[MDL_RPC_POOL_CAP];
    uint32_t wake_count = 0u;

    pool_lock(pool);
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        mdl_rpc_slot_t *s = &pool->slots[i];
        if (s->state == MDL_RPC_FREE) continue;
        if (!mdl_inst_eq(s->caller_inst, caller_inst)) continue;

        if (!s->caller_done) {
            if (s->state == MDL_RPC_QUEUED || s->state == MDL_RPC_EXECUTING) {
                s->state = MDL_RPC_CANCELLED_CALLER_GONE;
            }
            s->caller_done = true;
            pool->stats.caller_cancels++;
            affected++;
            wake_idxs[wake_count++] = i;
            maybe_recycle_locked(pool, s);
        }
    }
    pool_unlock(pool);

    for (uint32_t k = 0; k < wake_count; k++) {
        pool_signal_waiter(pool, wake_idxs[k]);
    }
    return affected;
}

uint32_t mdl_rpc_pool_cancel_provider(mdl_rpc_pool_t *pool,
                                      mdl_inst_id_t provider_inst,
                                      bool faulted,
                                      bool worker_stopped)
{
    if (pool == NULL || !mdl_inst_is_valid(provider_inst)) return 0u;

    uint32_t affected = 0u;
    uint32_t wake_idxs[MDL_RPC_POOL_CAP];
    uint32_t wake_count = 0u;

    pool_lock(pool);
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        mdl_rpc_slot_t *s = &pool->slots[i];
        if (s->state == MDL_RPC_FREE) continue;
        if (!mdl_inst_eq(s->provider_inst, provider_inst)) continue;

        bool wake = false;
        if (s->state == MDL_RPC_QUEUED || s->state == MDL_RPC_EXECUTING) {
            bool was_queued = (s->state == MDL_RPC_QUEUED);
            s->state = faulted ? MDL_RPC_PROVIDER_FAULTED : MDL_RPC_CANCELLED_PROVIDER_GONE;
            if (faulted) {
                pool->stats.provider_faults++;
            } else {
                pool->stats.provider_cancels++;
            }
            if (!s->caller_done) {
                wake = true;
            }
            if (worker_stopped || was_queued) {
                /*
                 * If worker is stopped/suspended, it can never touch the buffer again.
                 * If the request was still QUEUED and worker is still alive, setting
                 * provider_done=true only if worker_stopped; if worker is alive we let
                 * provider_begin see non-QUEUED state and mark provider_done=true, OR
                 * if worker_stopped we finish it right now.
                 */
                if (worker_stopped) {
                    s->provider_done = true;
                }
            }
            affected++;
        } else if (worker_stopped && !s->provider_done) {
            /* Drain zombie slot (e.g. caller timed out earlier, now provider died/unloaded). */
            s->provider_done = true;
            affected++;
        }

        if (wake) {
            wake_idxs[wake_count++] = i;
        }
        maybe_recycle_locked(pool, s);
    }
    pool_unlock(pool);

    for (uint32_t k = 0; k < wake_count; k++) {
        pool_signal_waiter(pool, wake_idxs[k]);
    }
    return affected;
}

void mdl_rpc_pool_get_stats(mdl_rpc_pool_t *pool, mdl_rpc_pool_stats_t *out_stats)
{
    if (pool == NULL || out_stats == NULL) return;

    pool_lock(pool);
    *out_stats = pool->stats;
    out_stats->queued = 0u;
    out_stats->executing = 0u;
    out_stats->awaiting_provider_drain = 0u;
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        const mdl_rpc_slot_t *s = &pool->slots[i];
        if (s->state == MDL_RPC_FREE) continue;
        if (s->state == MDL_RPC_QUEUED) out_stats->queued++;
        else if (s->state == MDL_RPC_EXECUTING) out_stats->executing++;
        else if (s->caller_done && !s->provider_done) out_stats->awaiting_provider_drain++;
    }
    pool_unlock(pool);
}
