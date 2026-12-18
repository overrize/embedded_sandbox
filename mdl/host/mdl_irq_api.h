#ifndef MDL_IRQ_API_H
#define MDL_IRQ_API_H

#include <stdbool.h>
#include <stdint.h>

/*
 * K3/K5.4/K5.6-C Generic Two-Stage Dynamic Interrupt Router Contract.
 *
 * Isolation & Provenance Invariants:
 *   - Host exclusively owns all hardware ISR vectors (GPIO / GPTimer / RMT TX-Done / GDMA).
 *   - Untrusted module code NEVER executes in ISR context.
 *   - Hardware source types are strictly separated:
 *       * MDL_IRQ_SRC_RMT_TX_DONE : RMT peripheral TX-done HW ISR (non-DMA when with_dma=0)
 *       * MDL_IRQ_SRC_GDMA        : Genuine GDMA channel completion HW ISR (NEVER triggered by non-DMA RMT!)
 *   - Event origins are strictly separated:
 *       1. MDL_IRQ_ORIGIN_HW_ISR      : Verified hardware ISR context
 *       2. MDL_IRQ_ORIGIN_TASK_NOTIFY : Non-ISR task-context notification (NEVER labeled HW IRQ!)
 *       3. MDL_IRQ_ORIGIN_SIMULATED   : Host test / diagnostic event injection
 */

typedef enum {
    MDL_IRQ_SRC_GPIO        = 1,
    MDL_IRQ_SRC_TIMER       = 2,
    MDL_IRQ_SRC_GDMA        = 3, /* Genuine hardware GDMA completion IRQ */
    MDL_IRQ_SRC_DMA         = 3, /* Legacy alias for MDL_IRQ_SRC_GDMA */
    MDL_IRQ_SRC_RMT_TX_DONE = 4, /* RMT peripheral TX-done HW IRQ (NOT GDMA!) */
} mdl_irq_source_t;

typedef enum {
    MDL_IRQ_ORIGIN_NONE        = 0,
    MDL_IRQ_ORIGIN_HW_ISR      = 1, /* Real hardware ISR top-half */
    MDL_IRQ_ORIGIN_TASK_NOTIFY = 2, /* Task-context completion notify (NO *FromISR API!) */
    MDL_IRQ_ORIGIN_SIMULATED   = 3, /* Simulated injection (host mock / test harness) */
} mdl_irq_origin_t;

typedef enum {
    MDL_IRQ_BP_DROP_NEWEST = 0, /* Reject incoming event when queue full */
    MDL_IRQ_BP_DROP_OLDEST = 1, /* Evict oldest queued event to keep freshest */
    MDL_IRQ_BP_COALESCE    = 2, /* Merge repeated events from same route into latest */
} mdl_irq_backpressure_t;

/* Extended mdl_event_t.source values aligned with mdl_format.h (GPIO=1, CONSOLE=2, UART=3) */
#define MDL_EVT_SRC_GPIO_IRQ     1u
#define MDL_EVT_SRC_TIMER_IRQ    4u
#define MDL_EVT_SRC_DMA_DONE     5u /* Genuine GDMA completion event */
#define MDL_EVT_SRC_GDMA_DONE    5u
#define MDL_EVT_SRC_RMT_TX_DONE  6u /* RMT peripheral TX-done HW ISR event (distinct from GDMA!) */

typedef int32_t mdl_irq_handle_t;
#define MDL_IRQ_INVALID_HANDLE (-1)

typedef struct {
    uint32_t fired;             /* Total events accepted across all origins */
    uint32_t hw_isr_fired;      /* Verified hardware ISR fires ONLY */
    uint32_t task_notify_fired; /* Non-ISR task-context completion notifications */
    uint32_t sim_fired;         /* Simulated test injections */
    uint32_t delivered;         /* Dispatched to Bottom-Half module_event() */
    uint32_t merged;            /* Coalesced events absorbed while pending */
    uint32_t dropped;           /* Dropped due to queue backpressure */
    uint32_t last_ts_us;        /* Timestamp (low 32-bit us) of most recent event */
    uint8_t  last_origin;       /* mdl_irq_origin_t of most recent event */
} mdl_irq_stats_t;

typedef struct mdl_irq_api {
    /* Attach whitelisted GPIO pin edge IRQ (requires MDL_RES_GPIO(pin) claim). */
    mdl_irq_handle_t (*attach_gpio)(int pin_idx, uint8_t edge,
                                    mdl_irq_backpressure_t policy, uint16_t queue_depth);

    /* Attach periodic hardware timer IRQ (period_us >= 1000 us to protect host). */
    mdl_irq_handle_t (*attach_timer)(uint32_t period_us,
                                     mdl_irq_backpressure_t policy, uint16_t queue_depth);

    /* Attach genuine GDMA completion channel (0..3). NOT fed by non-DMA RMT! */
    mdl_irq_handle_t (*attach_dma)(uint8_t dma_channel,
                                   mdl_irq_backpressure_t policy, uint16_t queue_depth);

    int (*detach)(mdl_irq_handle_t handle);
    int (*get_stats)(mdl_irq_handle_t handle, mdl_irq_stats_t *out_stats);

    /* K5.6-C: Attach RMT peripheral TX-done hardware IRQ channel (0..3, distinct from GDMA). */
    mdl_irq_handle_t (*attach_rmt_tx_done)(uint8_t rmt_ch,
                                           mdl_irq_backpressure_t policy, uint16_t queue_depth);
} mdl_irq_api_t;

#endif /* MDL_IRQ_API_H */
