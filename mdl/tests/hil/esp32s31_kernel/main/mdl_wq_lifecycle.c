#include "mdl_wq_lifecycle.h"

#include <string.h>

static inline void gate_lock(mdl_wq_gate_t *g)
{
    if (g != NULL && g->ops.lock != NULL) {
        g->ops.lock(g->ops.os_ctx);
    }
}

static inline void gate_unlock(mdl_wq_gate_t *g)
{
    if (g != NULL && g->ops.unlock != NULL) {
        g->ops.unlock(g->ops.os_ctx);
    }
}

static inline void gate_sleep(mdl_wq_gate_t *g, uint32_t ms)
{
    if (g != NULL && g->ops.sleep_ms != NULL) {
        g->ops.sleep_ms(ms, g->ops.os_ctx);
    }
}

void mdl_wq_gate_init(mdl_wq_gate_t *g, void *queue_handle, const mdl_wq_os_ops_t *ops)
{
    if (g == NULL) return;
    memset(g, 0, sizeof(*g));
    if (ops != NULL) {
        g->ops = *ops;
    }
    g->queue_handle = queue_handle;
    g->state = (queue_handle != NULL) ? MDL_WQ_STATE_OPEN : MDL_WQ_STATE_UNINIT;
}

bool mdl_wq_sender_acquire(mdl_wq_gate_t *g, void **out_queue_handle)
{
    if (out_queue_handle != NULL) *out_queue_handle = NULL;
    if (g == NULL) return false;

    bool ok = false;
    gate_lock(g);
    if (g->state == MDL_WQ_STATE_OPEN && g->queue_handle != NULL) {
        g->in_flight_senders++;
        if (out_queue_handle != NULL) *out_queue_handle = g->queue_handle;
        ok = true;
    } else if (g->state == MDL_WQ_STATE_CLOSING || g->state == MDL_WQ_STATE_DESTROYED) {
        g->rejected_while_closing++;
    }
    gate_unlock(g);
    return ok;
}

void mdl_wq_sender_release(mdl_wq_gate_t *g)
{
    if (g == NULL) return;
    gate_lock(g);
    if (g->in_flight_senders > 0u) {
        g->in_flight_senders--;
    }
    gate_unlock(g);
}

bool mdl_wq_is_closing(mdl_wq_gate_t *g)
{
    if (g == NULL) return true;
    gate_lock(g);
    bool c = (g->state != MDL_WQ_STATE_OPEN);
    gate_unlock(g);
    return c;
}

int mdl_wq_send_guarded(mdl_wq_gate_t *g,
                        const void *msg,
                        uint32_t timeout_ms,
                        uint32_t slice_ms,
                        mdl_wq_send_slice_fn_t send_slice_fn,
                        void *send_ctx)
{
    if (g == NULL || msg == NULL || send_slice_fn == NULL) return -2;
    void *q = NULL;
    if (!mdl_wq_sender_acquire(g, &q)) {
        return -2;
    }

    uint32_t step = (slice_ms > 0u) ? slice_ms : 10u;
    uint32_t elapsed = 0u;
    int result = -1;

    for (;;) {
        if (mdl_wq_is_closing(g)) {
            gate_lock(g);
            g->aborted_by_close++;
            gate_unlock(g);
            result = -2;
            break;
        }

        uint32_t rem = (timeout_ms > elapsed) ? (timeout_ms - elapsed) : 0u;
        uint32_t cur_slice = (rem < step) ? rem : step;
        int s = send_slice_fn(q, msg, cur_slice, send_ctx);
        if (s > 0) {
            result = 0;
            break;
        }
        if (s < 0) {
            result = -2;
            break;
        }
        if (rem == 0u || elapsed >= timeout_ms) {
            result = -1;
            break;
        }
        elapsed += (cur_slice > 0u) ? cur_slice : 1u;
    }

    mdl_wq_sender_release(g);
    return result;
}

void mdl_wq_host_lock_enter(mdl_wq_gate_t *g)
{
    if (g == NULL) return;
    gate_lock(g);
    g->host_lock_depth++;
    gate_unlock(g);
}

void mdl_wq_host_lock_exit(mdl_wq_gate_t *g)
{
    if (g == NULL) return;
    gate_lock(g);
    if (g->host_lock_depth > 0u) {
        g->host_lock_depth--;
    }
    gate_unlock(g);
}

uint32_t mdl_wq_host_lock_depth(mdl_wq_gate_t *g)
{
    if (g == NULL) return 0u;
    gate_lock(g);
    uint32_t d = g->host_lock_depth;
    gate_unlock(g);
    return d;
}

void mdl_wq_begin_close(mdl_wq_gate_t *g)
{
    if (g == NULL) return;
    gate_lock(g);
    if (g->state == MDL_WQ_STATE_OPEN) {
        g->state = MDL_WQ_STATE_CLOSING;
    }
    gate_unlock(g);
}

bool mdl_wq_wait_senders_drained(mdl_wq_gate_t *g, uint32_t max_wait_ms)
{
    if (g == NULL) return true;
    uint32_t waited = 0u;
    for (;;) {
        gate_lock(g);
        uint32_t inflight = g->in_flight_senders;
        gate_unlock(g);
        if (inflight == 0u) {
            return true;
        }
        if (waited >= max_wait_ms) {
            return false;
        }
        gate_sleep(g, 2u);
        waited += 2u;
    }
}

mdl_wq_kill_check_t mdl_wq_wait_host_locks_released(mdl_wq_gate_t *g, uint32_t max_wait_ms)
{
    if (g == NULL) return MDL_WQ_KILL_OK_SAFE;
    uint32_t waited = 0u;
    for (;;) {
        gate_lock(g);
        uint32_t depth = g->host_lock_depth;
        if (depth > 0u && waited == 0u) {
            g->kill_lock_waits++;
        }
        gate_unlock(g);
        if (depth == 0u) {
            return MDL_WQ_KILL_OK_SAFE;
        }
        if (waited >= max_wait_ms) {
            gate_lock(g);
            g->kill_refused_lock_held++;
            gate_unlock(g);
            return MDL_WQ_KILL_DEFERRED_LOCK_HELD;
        }
        gate_sleep(g, 2u);
        waited += 2u;
    }
}

bool mdl_wq_try_destroy(mdl_wq_gate_t *g, void **out_queue_handle)
{
    if (out_queue_handle != NULL) *out_queue_handle = NULL;
    if (g == NULL) return false;

    bool ok = false;
    gate_lock(g);
    if (g->state == MDL_WQ_STATE_CLOSING && g->in_flight_senders == 0u) {
        if (out_queue_handle != NULL) *out_queue_handle = g->queue_handle;
        g->queue_handle = NULL;
        g->state = MDL_WQ_STATE_DESTROYED;
        ok = true;
    }
    gate_unlock(g);
    return ok;
}
