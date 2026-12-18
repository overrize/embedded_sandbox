#ifndef MDL_WQ_LIFECYCLE_H
#define MDL_WQ_LIFECYCLE_H

#include <stdbool.h>
#include <stdint.h>

/*
 * K5.6-A Provider Work-Queue Lifecycle Gate & Safe Task-Kill Lock Guard.
 *
 * Solves two critical concurrency hazards:
 *   1. Queue Use-After-Free during unload/hot-swap:
 *      A caller that snapshots prov->work_q and releases svc_lock could call
 *      xQueueSend() concurrently with stop_worker_task() calling vQueueDelete().
 *      mdl_wq_gate_t enforces:
 *        OPEN -> CLOSING (reject all new senders immediately)
 *             -> DRAINED (in_flight_senders == 0, every blocked sender wakes within slice)
 *             -> DESTROYED (safe to vQueueDelete() & free slot object).
 *   2. Host mutex leak on forced vTaskDelete():
 *      Tracks per-worker host_lock_depth across all host mutexes (svc/rpc/bus/tx).
 *      Before force-deleting a worker task, waits for host_lock_depth == 0 so a
 *      killed module task NEVER leaves a host mutex permanently locked.
 */

typedef struct {
    void (*lock)(void *os_ctx);
    void (*unlock)(void *os_ctx);
    void (*sleep_ms)(uint32_t ms, void *os_ctx);
    void *os_ctx;
} mdl_wq_os_ops_t;

typedef enum {
    MDL_WQ_STATE_UNINIT    = 0,
    MDL_WQ_STATE_OPEN      = 1,
    MDL_WQ_STATE_CLOSING   = 2,
    MDL_WQ_STATE_DESTROYED = 3,
} mdl_wq_state_t;

typedef enum {
    MDL_WQ_KILL_OK_SAFE           = 0, /* host_lock_depth == 0; safe to delete task */
    MDL_WQ_KILL_DEFERRED_LOCK_HELD = -1, /* host_lock_depth stayed > 0 past timeout; refuse blind delete! */
} mdl_wq_kill_check_t;

typedef struct {
    mdl_wq_state_t  state;
    void           *queue_handle;
    uint32_t        in_flight_senders;
    uint32_t        host_lock_depth;
    uint32_t        rejected_while_closing;
    uint32_t        aborted_by_close;
    uint32_t        kill_lock_waits;
    uint32_t        kill_refused_lock_held;
    mdl_wq_os_ops_t ops;
} mdl_wq_gate_t;

/* Non-blocking or short-slice send callback invoked while holding sender refcount.
 * Return:  1 = sent OK, 0 = queue full (retry next slice), -1 = fatal error. */
typedef int (*mdl_wq_send_slice_fn_t)(void *queue_handle, const void *msg,
                                      uint32_t slice_ms, void *send_ctx);

void mdl_wq_gate_init(mdl_wq_gate_t *g, void *queue_handle, const mdl_wq_os_ops_t *ops);

/* Sender reference acquisition & release (guarantees queue cannot be deleted while acquired). */
bool mdl_wq_sender_acquire(mdl_wq_gate_t *g, void **out_queue_handle);
void mdl_wq_sender_release(mdl_wq_gate_t *g);
bool mdl_wq_is_closing(mdl_wq_gate_t *g);

/*
 * Bounded, close-aware send helper:
 *   - Acquires sender refcount (returns -2 if CLOSING/DESTROYED).
 *   - Calls send_slice_fn in short slices (slice_ms, e.g. 10 ms) up to timeout_ms.
 *   - Immediately aborts with -2 if gate enters CLOSING mid-wait!
 *   - Always releases sender refcount before returning.
 * Returns:
 *    0 : sent OK
 *   -1 : timed out (queue remained full)
 *   -2 : provider closing / gone
 */
int mdl_wq_send_guarded(mdl_wq_gate_t *g,
                        const void *msg,
                        uint32_t timeout_ms,
                        uint32_t slice_ms,
                        mdl_wq_send_slice_fn_t send_slice_fn,
                        void *send_ctx);

/* Host mutex tracking for safe task termination */
void     mdl_wq_host_lock_enter(mdl_wq_gate_t *g);
void     mdl_wq_host_lock_exit(mdl_wq_gate_t *g);
uint32_t mdl_wq_host_lock_depth(mdl_wq_gate_t *g);

/*
 * Shutdown protocol:
 *   1. mdl_wq_begin_close(g): flips OPEN -> CLOSING; rejects all new senders.
 *   2. mdl_wq_wait_senders_drained(g, max_wait_ms): waits until in_flight_senders == 0.
 *   3. mdl_wq_wait_host_locks_released(g, max_wait_ms): ensures host_lock_depth == 0
 *      before force-deleting the worker task.
 *   4. mdl_wq_try_destroy(g, &out_queue): returns true & hands back queue handle ONLY
 *      when state == CLOSING && in_flight_senders == 0, then transitions to DESTROYED.
 */
void                mdl_wq_begin_close(mdl_wq_gate_t *g);
bool                mdl_wq_wait_senders_drained(mdl_wq_gate_t *g, uint32_t max_wait_ms);
mdl_wq_kill_check_t mdl_wq_wait_host_locks_released(mdl_wq_gate_t *g, uint32_t max_wait_ms);
bool                mdl_wq_try_destroy(mdl_wq_gate_t *g, void **out_queue_handle);

#endif /* MDL_WQ_LIFECYCLE_H */
