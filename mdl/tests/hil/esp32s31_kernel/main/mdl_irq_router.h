#ifndef MDL_IRQ_ROUTER_H
#define MDL_IRQ_ROUTER_H

#include <stdbool.h>
#include <stdint.h>

#include "mdl_format.h"
#include "mdl_instance.h"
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
    void (*wake_bottom_half_isr)(int route_id, mdl_inst_id_t owner_inst, void *ctx);
    void *ctx;
} mdl_irq_hw_ops_t;

typedef struct {
    bool                   active;
    int                    route_id;
    mdl_inst_id_t          owner_inst;
    mdl_irq_source_t       source;
    uint32_t               param; /* pin_idx / period_us / dma_ch */
    mdl_irq_backpressure_t policy;
    mdl_irq_stats_t        stats;
} mdl_irq_route_info_t;

void mdl_irq_router_init(const mdl_irq_hw_ops_t *hw_ops);

mdl_irq_handle_t mdl_irq_router_attach_gpio(mdl_inst_id_t owner_inst, int pin_idx, uint8_t edge,
                                            mdl_irq_backpressure_t policy, uint16_t q_depth);
mdl_irq_handle_t mdl_irq_router_attach_timer(mdl_inst_id_t owner_inst, uint32_t period_us,
                                             mdl_irq_backpressure_t policy, uint16_t q_depth);
mdl_irq_handle_t mdl_irq_router_attach_dma(mdl_inst_id_t owner_inst, uint8_t dma_ch,
                                           mdl_irq_backpressure_t policy, uint16_t q_depth);
int mdl_irq_router_detach(mdl_inst_id_t owner_inst, mdl_irq_handle_t handle);
int mdl_irq_router_get_stats(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats);

/* Top Half (ISR-safe, zero heap allocation, never runs module code). */
bool mdl_irq_router_top_half_isr(int route_id, uint32_t ts_us, uint32_t aux_val);

/* Bottom Half dequeue: pulls next pending event + exact owning instance identity. */
bool mdl_irq_router_pop_event(int route_id, mdl_inst_id_t *out_owner_inst, mdl_event_t *out_evt);

/* Instance-scoped full hardware reclaim: NEVER disturbs another generation in the same slot! */
void mdl_irq_router_on_inst_reclaim(mdl_inst_id_t inst);

/* Diagnostics enumeration for `irqs` console command & leak baseline checks. */
int mdl_irq_router_list(mdl_irq_route_info_t *out_arr, int max_out);

#endif /* MDL_IRQ_ROUTER_H */
