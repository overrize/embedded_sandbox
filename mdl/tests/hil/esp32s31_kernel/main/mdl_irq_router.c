#include "mdl_irq_router.h"

#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_attr.h"
#include "freertos/FreeRTOS.h"
#include "freertos/portmacro.h"
static portMUX_TYPE s_irq_mux = portMUX_INITIALIZER_UNLOCKED;
#define IRQ_LOCK_ISR()   portENTER_CRITICAL_ISR(&s_irq_mux)
#define IRQ_UNLOCK_ISR() portEXIT_CRITICAL_ISR(&s_irq_mux)
#define IRQ_LOCK()       portENTER_CRITICAL(&s_irq_mux)
#define IRQ_UNLOCK()     portEXIT_CRITICAL(&s_irq_mux)
#define IRQ_IRAM         IRAM_ATTR
#else
#define IRQ_LOCK_ISR()   do {} while (0)
#define IRQ_UNLOCK_ISR() do {} while (0)
#define IRQ_LOCK()       do {} while (0)
#define IRQ_UNLOCK()     do {} while (0)
#define IRQ_IRAM
#endif

typedef struct {
    bool                   active;
    bool                   disarming;
    mdl_inst_id_t          owner_inst;
    mdl_irq_source_t       source;
    uint32_t               param;
    uint8_t                edge;
    mdl_irq_backpressure_t policy;
    uint16_t               cap;
    mdl_event_t            ring[MDL_IRQ_RING_CAP];
    uint16_t               head;
    uint16_t               tail;
    uint16_t               count;
    mdl_irq_stats_t        stats;
} irq_route_t;

static irq_route_t      s_routes[MDL_IRQ_MAX_ROUTES];
static mdl_irq_hw_ops_t s_hw;

void mdl_irq_router_init(const mdl_irq_hw_ops_t *hw_ops)
{
    memset(s_routes, 0, sizeof(s_routes));
    memset(&s_hw, 0, sizeof(s_hw));
    if (hw_ops != NULL) {
        s_hw = *hw_ops;
    }
}

static uint16_t clamp_depth(uint16_t d)
{
    if (d == 0u) return 8u;
    if (d > MDL_IRQ_RING_CAP) return MDL_IRQ_RING_CAP;
    return d;
}

static int alloc_route_slot(void)
{
    for (int i = 0; i < MDL_IRQ_MAX_ROUTES; i++) {
        if (!s_routes[i].active && !s_routes[i].disarming) return i;
    }
    return -1;
}

static bool route_conflict(mdl_irq_source_t src, uint32_t param)
{
    if (src == MDL_IRQ_SRC_TIMER) return false;
    for (int i = 0; i < MDL_IRQ_MAX_ROUTES; i++) {
        if ((s_routes[i].active || s_routes[i].disarming) &&
            s_routes[i].source == src && s_routes[i].param == param) {
            return true;
        }
    }
    return false;
}

mdl_irq_handle_t mdl_irq_router_attach_gpio(mdl_inst_id_t owner_inst, int pin_idx, uint8_t edge,
                                            mdl_irq_backpressure_t policy, uint16_t q_depth)
{
    if (!mdl_inst_is_valid(owner_inst) || pin_idx < 0 || edge == 0u) return MDL_IRQ_INVALID_HANDLE;

    IRQ_LOCK();
    if (route_conflict(MDL_IRQ_SRC_GPIO, (uint32_t)pin_idx)) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    int idx = alloc_route_slot();
    if (idx < 0) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
    s_routes[idx].active     = true;
    s_routes[idx].owner_inst = owner_inst;
    s_routes[idx].source     = MDL_IRQ_SRC_GPIO;
    s_routes[idx].param      = (uint32_t)pin_idx;
    s_routes[idx].edge       = edge;
    s_routes[idx].policy     = policy;
    s_routes[idx].cap        = clamp_depth(q_depth);
    IRQ_UNLOCK();

    if (s_hw.hw_arm_gpio != NULL && s_hw.hw_arm_gpio(idx, pin_idx, edge, s_hw.ctx) != 0) {
        IRQ_LOCK();
        memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    return (mdl_irq_handle_t)idx;
}

mdl_irq_handle_t mdl_irq_router_attach_timer(mdl_inst_id_t owner_inst, uint32_t period_us,
                                             mdl_irq_backpressure_t policy, uint16_t q_depth)
{
    if (!mdl_inst_is_valid(owner_inst) || period_us < 1000u) return MDL_IRQ_INVALID_HANDLE;

    IRQ_LOCK();
    int idx = alloc_route_slot();
    if (idx < 0) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
    s_routes[idx].active     = true;
    s_routes[idx].owner_inst = owner_inst;
    s_routes[idx].source     = MDL_IRQ_SRC_TIMER;
    s_routes[idx].param      = period_us;
    s_routes[idx].policy     = policy;
    s_routes[idx].cap        = clamp_depth(q_depth);
    IRQ_UNLOCK();

    if (s_hw.hw_arm_timer != NULL && s_hw.hw_arm_timer(idx, period_us, s_hw.ctx) != 0) {
        IRQ_LOCK();
        memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    return (mdl_irq_handle_t)idx;
}

mdl_irq_handle_t mdl_irq_router_attach_dma(mdl_inst_id_t owner_inst, uint8_t dma_ch,
                                           mdl_irq_backpressure_t policy, uint16_t q_depth)
{
    if (!mdl_inst_is_valid(owner_inst) || dma_ch >= 4u) return MDL_IRQ_INVALID_HANDLE;

    IRQ_LOCK();
    if (route_conflict(MDL_IRQ_SRC_DMA, (uint32_t)dma_ch)) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    int idx = alloc_route_slot();
    if (idx < 0) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
    s_routes[idx].active     = true;
    s_routes[idx].owner_inst = owner_inst;
    s_routes[idx].source     = MDL_IRQ_SRC_DMA;
    s_routes[idx].param      = (uint32_t)dma_ch;
    s_routes[idx].policy     = policy;
    s_routes[idx].cap        = clamp_depth(q_depth);
    IRQ_UNLOCK();

    if (s_hw.hw_arm_dma != NULL && s_hw.hw_arm_dma(idx, dma_ch, s_hw.ctx) != 0) {
        IRQ_LOCK();
        memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    return (mdl_irq_handle_t)idx;
}

mdl_irq_handle_t mdl_irq_router_attach_rmt_tx(mdl_inst_id_t owner_inst, uint8_t rmt_ch,
                                              mdl_irq_backpressure_t policy, uint16_t q_depth)
{
    if (!mdl_inst_is_valid(owner_inst) || rmt_ch >= 4u) return MDL_IRQ_INVALID_HANDLE;

    IRQ_LOCK();
    if (route_conflict(MDL_IRQ_SRC_RMT_TX_DONE, (uint32_t)rmt_ch)) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    int idx = alloc_route_slot();
    if (idx < 0) {
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
    s_routes[idx].active     = true;
    s_routes[idx].owner_inst = owner_inst;
    s_routes[idx].source     = MDL_IRQ_SRC_RMT_TX_DONE;
    s_routes[idx].param      = (uint32_t)rmt_ch;
    s_routes[idx].policy     = policy;
    s_routes[idx].cap        = clamp_depth(q_depth);
    IRQ_UNLOCK();

    if (s_hw.hw_arm_rmt_tx != NULL && s_hw.hw_arm_rmt_tx(idx, rmt_ch, s_hw.ctx) != 0) {
        IRQ_LOCK();
        memset(&s_routes[idx], 0, sizeof(s_routes[idx]));
        IRQ_UNLOCK();
        return MDL_IRQ_INVALID_HANDLE;
    }
    return (mdl_irq_handle_t)idx;
}

static void disarm_route_hw(int idx, mdl_irq_source_t src, uint32_t param)
{
    if (src == MDL_IRQ_SRC_GPIO && s_hw.hw_disarm_gpio != NULL) {
        s_hw.hw_disarm_gpio(idx, (int)param, s_hw.ctx);
    } else if (src == MDL_IRQ_SRC_TIMER && s_hw.hw_disarm_timer != NULL) {
        s_hw.hw_disarm_timer(idx, s_hw.ctx);
    } else if (src == MDL_IRQ_SRC_GDMA && s_hw.hw_disarm_dma != NULL) {
        s_hw.hw_disarm_dma(idx, (uint8_t)param, s_hw.ctx);
    } else if (src == MDL_IRQ_SRC_RMT_TX_DONE && s_hw.hw_disarm_rmt_tx != NULL) {
        s_hw.hw_disarm_rmt_tx(idx, (uint8_t)param, s_hw.ctx);
    }
}

int mdl_irq_router_detach(mdl_inst_id_t owner_inst, mdl_irq_handle_t handle)
{
    if (!mdl_inst_is_valid(owner_inst) || handle < 0 || handle >= MDL_IRQ_MAX_ROUTES) return -1;
    IRQ_LOCK();
    if (!s_routes[handle].active) {
        IRQ_UNLOCK();
        return -2;
    }
    if (!mdl_inst_eq(s_routes[handle].owner_inst, owner_inst)) {
        IRQ_UNLOCK();
        return -3;
    }
    mdl_irq_source_t src = s_routes[handle].source;
    uint32_t param = s_routes[handle].param;
    s_routes[handle].active = false;
    s_routes[handle].disarming = true;
    IRQ_UNLOCK();

    disarm_route_hw(handle, src, param);
    IRQ_LOCK();
    memset(&s_routes[handle], 0, sizeof(s_routes[handle]));
    IRQ_UNLOCK();
    return 0;
}

int mdl_irq_router_get_stats(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats)
{
    if (handle < 0 || handle >= MDL_IRQ_MAX_ROUTES || out_stats == NULL) return -1;
    IRQ_LOCK();
    if (!s_routes[handle].active) {
        IRQ_UNLOCK();
        return -2;
    }
    *out_stats = s_routes[handle].stats;
    IRQ_UNLOCK();
    return 0;
}

/* Shared lock-held ring push helper (IRAM-safe, zero OS calls). */
static bool IRQ_IRAM push_event_locked(irq_route_t *r, int route_id,
                                       uint32_t ts_us, uint32_t aux_val,
                                       mdl_irq_origin_t origin,
                                       bool *out_should_wake,
                                       mdl_inst_id_t *out_owner_inst)
{
    if (!r->active) {
        return false;
    }

    r->stats.fired++;
    if (origin == MDL_IRQ_ORIGIN_HW_ISR) {
        r->stats.hw_isr_fired++;
    } else if (origin == MDL_IRQ_ORIGIN_TASK_NOTIFY) {
        r->stats.task_notify_fired++;
    } else if (origin == MDL_IRQ_ORIGIN_SIMULATED) {
        r->stats.sim_fired++;
    }
    r->stats.last_ts_us  = ts_us;
    r->stats.last_origin = (uint8_t)origin;
    *out_owner_inst = r->owner_inst;

    uint8_t evt_src = MDL_EVT_SRC_GPIO_IRQ;
    if (r->source == MDL_IRQ_SRC_TIMER) evt_src = MDL_EVT_SRC_TIMER_IRQ;
    else if (r->source == MDL_IRQ_SRC_GDMA) evt_src = MDL_EVT_SRC_GDMA_DONE;
    else if (r->source == MDL_IRQ_SRC_RMT_TX_DONE) evt_src = MDL_EVT_SRC_RMT_TX_DONE;

    if (r->policy == MDL_IRQ_BP_COALESCE && r->count > 0u) {
        uint16_t last = (uint16_t)((r->tail + r->cap - 1u) % r->cap);
        if (r->ring[last].coalesced < 0xFFFFu) r->ring[last].coalesced++;
        r->ring[last].cycles = ts_us;
        r->ring[last].payload = aux_val;
        r->stats.merged++;
        *out_should_wake = false;
        return true;
    }

    if (r->count >= r->cap) {
        if (r->policy == MDL_IRQ_BP_DROP_OLDEST) {
            r->head = (uint16_t)((r->head + 1u) % r->cap);
            r->count--;
            r->stats.dropped++;
        } else {
            r->stats.dropped++;
            *out_should_wake = false;
            return false;
        }
    }

    mdl_event_t *slot_ev = &r->ring[r->tail];
    slot_ev->source    = evt_src;
    slot_ev->id        = (uint8_t)(r->source == MDL_IRQ_SRC_TIMER ? (uint32_t)route_id : r->param);
    slot_ev->coalesced = 1u;
    slot_ev->payload   = aux_val;
    slot_ev->tick_ms   = ts_us / 1000u;
    slot_ev->cycles    = ts_us;
    r->tail = (uint16_t)((r->tail + 1u) % r->cap);
    r->count++;
    *out_should_wake = true;
    return true;
}

bool IRQ_IRAM mdl_irq_router_top_half_isr(int route_id, uint32_t ts_us, uint32_t aux_val, bool *out_hpw)
{
    if (out_hpw != NULL) *out_hpw = false;
    if (route_id < 0 || route_id >= MDL_IRQ_MAX_ROUTES) return false;

    bool should_wake = false;
    mdl_inst_id_t owner_inst = MDL_INST_INVALID;

    IRQ_LOCK_ISR();
    bool accepted = push_event_locked(&s_routes[route_id], route_id, ts_us, aux_val,
                                      MDL_IRQ_ORIGIN_HW_ISR, &should_wake, &owner_inst);
    IRQ_UNLOCK_ISR();

    if (accepted && should_wake && s_hw.wake_bottom_half_isr != NULL) {
        bool hpw = false;
        s_hw.wake_bottom_half_isr(route_id, owner_inst, &hpw, s_hw.ctx);
        if (out_hpw != NULL) *out_hpw = hpw;
    }
    return accepted;
}

static bool push_non_isr(int route_id, uint32_t ts_us, uint32_t aux_val, mdl_irq_origin_t origin)
{
    if (route_id < 0 || route_id >= MDL_IRQ_MAX_ROUTES) return false;

    bool should_wake = false;
    mdl_inst_id_t owner_inst = MDL_INST_INVALID;

    IRQ_LOCK();
    bool accepted = push_event_locked(&s_routes[route_id], route_id, ts_us, aux_val,
                                      origin, &should_wake, &owner_inst);
    IRQ_UNLOCK();

    if (accepted && should_wake && s_hw.wake_bottom_half_task != NULL) {
        s_hw.wake_bottom_half_task(route_id, owner_inst, s_hw.ctx);
    }
    return accepted;
}

bool mdl_irq_router_notify_from_task(int route_id, uint32_t ts_us, uint32_t aux_val)
{
    return push_non_isr(route_id, ts_us, aux_val, MDL_IRQ_ORIGIN_TASK_NOTIFY);
}

bool mdl_irq_router_inject_simulated(int route_id, uint32_t ts_us, uint32_t aux_val)
{
    return push_non_isr(route_id, ts_us, aux_val, MDL_IRQ_ORIGIN_SIMULATED);
}

bool mdl_irq_router_pop_event(int route_id, mdl_inst_id_t *out_owner_inst, mdl_event_t *out_evt)
{
    if (route_id < 0 || route_id >= MDL_IRQ_MAX_ROUTES || out_evt == NULL) return false;
    IRQ_LOCK();
    irq_route_t *r = &s_routes[route_id];
    if (!r->active || r->count == 0u) {
        IRQ_UNLOCK();
        return false;
    }
    *out_evt = r->ring[r->head];
    r->head = (uint16_t)((r->head + 1u) % r->cap);
    r->count--;
    r->stats.delivered++;
    if (out_owner_inst != NULL) *out_owner_inst = r->owner_inst;
    IRQ_UNLOCK();
    return true;
}

void mdl_irq_router_on_inst_reclaim(mdl_inst_id_t inst)
{
    if (!mdl_inst_is_valid(inst)) return;
    for (int i = 0; i < MDL_IRQ_MAX_ROUTES; i++) {
        IRQ_LOCK();
        bool match = (s_routes[i].active && mdl_inst_eq(s_routes[i].owner_inst, inst));
        mdl_irq_source_t src = s_routes[i].source;
        uint32_t param = s_routes[i].param;
        if (match) {
            /* Mark inactive immediately so any in-flight ISR rejects new pushes,
             * and keep slot reserved (`disarming=true`) until hardware disarm finishes. */
            s_routes[i].active    = false;
            s_routes[i].disarming = true;
            s_routes[i].count     = 0u;
            s_routes[i].head      = 0u;
            s_routes[i].tail      = 0u;
        }
        IRQ_UNLOCK();

        if (match) {
            disarm_route_hw(i, src, param);
            IRQ_LOCK();
            memset(&s_routes[i], 0, sizeof(s_routes[i]));
            IRQ_UNLOCK();
        }
    }
}

int mdl_irq_router_list(mdl_irq_route_info_t *out_arr, int max_out)
{
    if (out_arr == NULL || max_out <= 0) return 0;
    int n = 0;
    IRQ_LOCK();
    for (int i = 0; i < MDL_IRQ_MAX_ROUTES && n < max_out; i++) {
        if (s_routes[i].active) {
            out_arr[n].active     = true;
            out_arr[n].route_id   = i;
            out_arr[n].owner_inst = s_routes[i].owner_inst;
            out_arr[n].source     = s_routes[i].source;
            out_arr[n].param      = s_routes[i].param;
            out_arr[n].policy     = s_routes[i].policy;
            out_arr[n].stats      = s_routes[i].stats;
            n++;
        }
    }
    IRQ_UNLOCK();
    return n;
}
