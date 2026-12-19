#ifndef MDL_IRQ_TIMER_H
#define MDL_IRQ_TIMER_H

#include <stdbool.h>
#include <stdint.h>

#include "mdl_irq_router.h"

/*
 * K5.9-Q1: Per-route stable internal-DRAM GPTimer callback context & lifecycle manager.
 *
 * Background (ESP32-S31 SAFE_BOOT real-board finding, CONFIG_GPTIMER_ISR_CACHE_SAFE=1):
 *   Passing `(void *)(intptr_t)route_id` as `user_data` to `gptimer_register_event_callbacks()`
 *   silently skipped `esp_ptr_internal(user_data)` for route 0 (NULL), then failed on route 1
 *   (`(void *)0x1`) with `gptimer_register_event_callbacks(276): user context not in internal RAM`.
 *
 * Design invariants:
 *   1. Every route_id in [0, MDL_IRQ_MAX_ROUTES) gets its own stable, non-NULL,
 *      independent internal-DRAM `mdl_irq_timer_ctx_t` (including route_id == 0).
 *   2. ISR extracts `route_id` strictly via `mdl_irq_timer_isr_extract_route()` after
 *      verifying non-NULL pointer, magic, `active == true`, and bounds.
 *   3. Partial startup failures unwind every acquired step in reverse IDF GPTimer FSM
 *      order (`stop` -> `disable` -> `unregister_cb` -> `del_timer`) so `del_timer` is
 *      ONLY called in `INIT` state and hardware timers are never leaked.
 *   4. Teardown disarms `active` immediately, increments `generation`, stops/disables/
 *      unregisters/deletes the timer, and leaves the route slot clean for reuse.
 */

#define MDL_IRQ_TIMER_CTX_MAGIC 0x4D544358u /* "MTCX" */

typedef struct {
    uint32_t      magic;
    int           route_id;
    uint32_t      generation;
    volatile bool active;
} mdl_irq_timer_ctx_t;

typedef struct {
    void *(*new_timer)(uint32_t resolution_hz, void *hal_ctx);
    int   (*register_cb)(void *timer_handle, void *user_ctx, void *hal_ctx);
    int   (*unregister_cb)(void *timer_handle, void *hal_ctx);
    int   (*set_alarm)(void *timer_handle, uint32_t period_us, void *hal_ctx);
    int   (*enable)(void *timer_handle, void *hal_ctx);
    int   (*start)(void *timer_handle, void *hal_ctx);
    int   (*stop)(void *timer_handle, void *hal_ctx);
    int   (*disable)(void *timer_handle, void *hal_ctx);
    int   (*del_timer)(void *timer_handle, void *hal_ctx);
    void  *hal_ctx;
} mdl_irq_timer_hal_t;

typedef struct {
    void                *handles[MDL_IRQ_MAX_ROUTES];
    mdl_irq_timer_ctx_t *ctxs; /* Caller-provided stable DRAM array [MDL_IRQ_MAX_ROUTES] */
    mdl_irq_timer_hal_t  hal;
} mdl_irq_timer_mgr_t;

void mdl_irq_timer_mgr_init(mdl_irq_timer_mgr_t *mgr,
                            mdl_irq_timer_ctx_t *dram_ctxs,
                            const mdl_irq_timer_hal_t *hal);

int  mdl_irq_timer_arm(mdl_irq_timer_mgr_t *mgr, int route_id, uint32_t period_us);
void mdl_irq_timer_disarm(mdl_irq_timer_mgr_t *mgr, int route_id);

/* IRAM-safe ISR helper: safely validates context and extracts route_id. */
bool mdl_irq_timer_isr_extract_route(const void *user_ctx, int *out_route_id);

#endif /* MDL_IRQ_TIMER_H */
