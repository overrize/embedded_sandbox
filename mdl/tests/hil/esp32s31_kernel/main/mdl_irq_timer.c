#include "mdl_irq_timer.h"

#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#define TIMER_IRAM IRAM_ATTR
#else
#define TIMER_IRAM
#endif

void mdl_irq_timer_mgr_init(mdl_irq_timer_mgr_t *mgr,
                            mdl_irq_timer_ctx_t *dram_ctxs,
                            const mdl_irq_timer_hal_t *hal)
{
    if (mgr == NULL) return;
    memset(mgr, 0, sizeof(*mgr));
    mgr->ctxs = dram_ctxs;
    if (hal != NULL) {
        mgr->hal = *hal;
    }
    if (dram_ctxs != NULL) {
        for (int i = 0; i < MDL_IRQ_MAX_ROUTES; i++) {
            dram_ctxs[i].magic = MDL_IRQ_TIMER_CTX_MAGIC;
            dram_ctxs[i].route_id = i;
            dram_ctxs[i].generation = 0u;
            dram_ctxs[i].active = false;
        }
    }
}

bool TIMER_IRAM mdl_irq_timer_isr_extract_route(const void *user_ctx, int *out_route_id)
{
    if (user_ctx == NULL || out_route_id == NULL) {
        return false;
    }
    const mdl_irq_timer_ctx_t *tctx = (const mdl_irq_timer_ctx_t *)user_ctx;
    if (tctx->magic != MDL_IRQ_TIMER_CTX_MAGIC || !tctx->active) {
        return false;
    }
    int rid = tctx->route_id;
    if (rid < 0 || rid >= MDL_IRQ_MAX_ROUTES) {
        return false;
    }
    *out_route_id = rid;
    return true;
}

static void cleanup_timer_reverse(const mdl_irq_timer_hal_t *hal,
                                  void *t,
                                  bool started,
                                  bool enabled,
                                  bool cb_registered)
{
    if (hal == NULL || t == NULL) return;
    if (started && hal->stop != NULL) {
        (void)hal->stop(t, hal->hal_ctx);
    }
    if (enabled && hal->disable != NULL) {
        (void)hal->disable(t, hal->hal_ctx);
    }
    if (cb_registered && hal->unregister_cb != NULL) {
        (void)hal->unregister_cb(t, hal->hal_ctx);
    }
    if (hal->del_timer != NULL) {
        (void)hal->del_timer(t, hal->hal_ctx);
    }
}

int mdl_irq_timer_arm(mdl_irq_timer_mgr_t *mgr, int route_id, uint32_t period_us)
{
    if (mgr == NULL || mgr->ctxs == NULL || period_us == 0u) return -1;
    if (route_id < 0 || route_id >= MDL_IRQ_MAX_ROUTES) return -1;
    if (mgr->handles[route_id] != NULL) return -1;

    const mdl_irq_timer_hal_t *hal = &mgr->hal;
    if (hal->new_timer == NULL || hal->register_cb == NULL ||
        hal->set_alarm == NULL || hal->enable == NULL ||
        hal->start == NULL || hal->del_timer == NULL) {
        return -1;
    }

    mdl_irq_timer_ctx_t *tctx = &mgr->ctxs[route_id];
    tctx->magic = MDL_IRQ_TIMER_CTX_MAGIC;
    tctx->route_id = route_id;
    tctx->generation++;
    tctx->active = false;

    void *t = hal->new_timer(1000000u, hal->hal_ctx);
    if (t == NULL) {
        return -1;
    }

    bool cb_registered = false;
    bool enabled = false;

    /* Pass stable, non-NULL, per-route internal-DRAM context (NEVER cast route_id!). */
    if (hal->register_cb(t, (void *)tctx, hal->hal_ctx) != 0) {
        cleanup_timer_reverse(hal, t, false, false, false);
        return -1;
    }
    cb_registered = true;

    if (hal->set_alarm(t, period_us, hal->hal_ctx) != 0) {
        cleanup_timer_reverse(hal, t, false, false, cb_registered);
        return -1;
    }

    if (hal->enable(t, hal->hal_ctx) != 0) {
        cleanup_timer_reverse(hal, t, false, false, cb_registered);
        return -1;
    }
    enabled = true;

    /* Mark active right before start so an immediate alarm ISR observes valid state. */
    tctx->active = true;
    mgr->handles[route_id] = t;

    if (hal->start(t, hal->hal_ctx) != 0) {
        tctx->active = false;
        tctx->generation++;
        mgr->handles[route_id] = NULL;
        cleanup_timer_reverse(hal, t, false, enabled, cb_registered);
        return -1;
    }

    return 0;
}

void mdl_irq_timer_disarm(mdl_irq_timer_mgr_t *mgr, int route_id)
{
    if (mgr == NULL || mgr->ctxs == NULL) return;
    if (route_id < 0 || route_id >= MDL_IRQ_MAX_ROUTES) return;

    void *t = mgr->handles[route_id];
    mdl_irq_timer_ctx_t *tctx = &mgr->ctxs[route_id];

    /* Disarm ISR context before stopping hardware so late/in-flight callbacks become no-ops. */
    tctx->active = false;
    tctx->generation++;
    mgr->handles[route_id] = NULL;

    if (t == NULL) return;
    cleanup_timer_reverse(&mgr->hal, t, true, true, true);
}
