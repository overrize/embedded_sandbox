#ifndef MDL_IRQ_API_H
#define MDL_IRQ_API_H

#include <stdbool.h>
#include <stdint.h>

/*
 * K3 Generic Two-Stage Dynamic Interrupt Router Contract.
 *
 * Isolation invariant:
 *   - Host exclusively owns all hardware ISR vectors (GPIO / Hardware Timer / DMA).
 *   - Untrusted module code NEVER executes in ISR context.
 *   - Top Half (host IRAM ISR): identifies IRQ source, captures timestamp, clears
 *     hardware status, pushes event with coalescing/backpressure, wakes module.
 *   - Bottom Half (module K1 worker task): executes module_event() under watchdog
 *     and synchronous trap recovery.
 */

typedef enum {
    MDL_IRQ_SRC_GPIO  = 1,
    MDL_IRQ_SRC_TIMER = 2,
    MDL_IRQ_SRC_DMA   = 3,
} mdl_irq_source_t;

typedef enum {
    MDL_IRQ_BP_DROP_NEWEST = 0, /* Reject incoming event when queue full */
    MDL_IRQ_BP_DROP_OLDEST = 1, /* Evict oldest queued event to keep freshest */
    MDL_IRQ_BP_COALESCE    = 2, /* Merge repeated events from same route into latest */
} mdl_irq_backpressure_t;

/* Extended mdl_event_t.source values aligned with mdl_format.h (GPIO=1, CONSOLE=2, UART=3) */
#define MDL_EVT_SRC_GPIO_IRQ  1u
#define MDL_EVT_SRC_TIMER_IRQ 4u
#define MDL_EVT_SRC_DMA_DONE  5u

typedef int32_t mdl_irq_handle_t;
#define MDL_IRQ_INVALID_HANDLE (-1)

typedef struct {
    uint32_t fired;       /* Total Top-Half ISR fires */
    uint32_t delivered;   /* Dispatched to Bottom-Half module_event() */
    uint32_t merged;      /* Coalesced events absorbed while pending */
    uint32_t dropped;     /* Dropped due to queue backpressure */
    uint32_t last_ts_us;  /* Timestamp (low 32-bit us) of most recent Top Half */
} mdl_irq_stats_t;

typedef struct mdl_irq_api {
    /* Attach whitelisted GPIO pin edge IRQ (requires MDL_RES_GPIO(pin) claim). */
    mdl_irq_handle_t (*attach_gpio)(int pin_idx, uint8_t edge,
                                    mdl_irq_backpressure_t policy, uint16_t queue_depth);

    /* Attach periodic hardware timer IRQ (period_us >= 1000 us to protect host). */
    mdl_irq_handle_t (*attach_timer)(uint32_t period_us,
                                     mdl_irq_backpressure_t policy, uint16_t queue_depth);

    /* Attach DMA / peripheral transfer completion channel (0..3). */
    mdl_irq_handle_t (*attach_dma)(uint8_t dma_channel,
                                   mdl_irq_backpressure_t policy, uint16_t queue_depth);

    int (*detach)(mdl_irq_handle_t handle);
    int (*get_stats)(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats);
} mdl_irq_api_t;

#endif /* MDL_IRQ_API_H */
