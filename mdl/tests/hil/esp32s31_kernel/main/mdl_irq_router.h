#ifndef MDL_IRQ_ROUTER_H
#define MDL_IRQ_ROUTER_H

#include <stdbool.h>
#include <stdint.h>

#include "mdl_format.h"
#include "mdl_irq_api.h"

#define MDL_IRQ_MAX_ROUTES    16
#define MDL_IRQ_RING_CAP      16

typedef struct {
    int  (*hw_arm_gpio)(int route_id, int pin_idx, uint8_t edge, void *ctx);
    void (*hw_disarm_gpio)(int route_id, int pin_idx, void *ctx);
    int  (*hw_arm_timer)(int route_id, uint32_t period_us, void *ctx);
    void (*hw_disarm_timer)(int route_id, void *ctx);
    int  (*hw_arm_dma)(int route_id, uint8_t dma_ch, void *ctx);
    void (*hw_disarm_dma)(int route_id, uint8_t dma_ch, void *ctx);
    /* Called from Top Half (ISR-safe) to wake Bottom Half dispatcher / module task. */
    void (*wake_bottom_half_isr)(int route_id, int owner_slot, void *ctx);
    void *ctx;
} mdl_irq_hw_ops_t;

typedef struct {
    bool                   active;
    int                    route_id;
    int                    owner_slot;
    mdl_irq_source_t       source;
    uint32_t               param; /* pin_idx / period_us / dma_ch */
    mdl_irq_backpressure_t policy;
    mdl_irq_stats_t        stats;
} mdl_irq_route_info_t;

void mdl_irq_router_init(const mdl_irq_hw_ops_t *hw_ops);

mdl_irq_handle_t mdl_irq_router_attach_gpio(int owner_slot, int pin_idx, uint8_t edge,
                                            mdl_irq_backpressure_t policy, uint16_t q_depth);
mdl_irq_handle_t mdl_irq_router_attach_timer(int owner_slot, uint32_t period_us,
                                             mdl_irq_backpressure_t policy, uint16_t q_depth);
mdl_irq_handle_t mdl_irq_router_attach_dma(int owner_slot, uint8_t dma_ch,
                                           mdl_irq_backpressure_t policy, uint16_t q_depth);
int mdl_irq_router_detach(int owner_slot, mdl_irq_handle_t handle);
int mdl_irq_router_get_stats(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats);

/* Top Half (ISR-safe, zero heap allocation, never runs module code). */
bool mdl_irq_router_top_half_isr(int route_id, uint32_t ts_us, uint32_t aux_val);

/* Bottom Half dequeue: pulls next pending event for a route into mdl_event_t. */
bool mdl_irq_router_pop_event(int route_id, int *out_owner_slot, mdl_event_t *out_evt);

/* Automatic full reclaim when a module unloads or crashes (K1 integration). */
void mdl_irq_router_on_slot_reclaim(int slot);

/* Diagnostics enumeration for `irqs` console command & JSON inspect. */
int mdl_irq_router_list(mdl_irq_route_info_t *out_arr, int max_out);

#endif /* MDL_IRQ_ROUTER_H */
