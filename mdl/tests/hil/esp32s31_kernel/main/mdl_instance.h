#ifndef MDL_INSTANCE_H
#define MDL_INSTANCE_H

#include <stdbool.h>
#include <stdint.h>

/*
 * Global unified module instance identity (K5.1).
 *
 * Every runtime object owned by a loaded module MUST carry mdl_inst_id_t
 * (slot_id + monotonic generation), NEVER a bare slot_id:
 *   - Worker task & TLS identity
 *   - Trap binding
 *   - Service provider & service handles
 *   - Event subscriptions & dependencies
 *   - IRQ routes, hardware timers, DMA channels
 *   - Bus hardware resources (RMT/I2C/GPIO)
 *   - Heap allocations & pending RPC requests
 *
 * This guarantees that during transactional hot-swap (PREPARE -> INITIALIZE ->
 * COMMIT -> RETIRE_OLD / ROLLBACK), retiring an old instance NEVER tears down
 * resources belonging to the newly committed instance sharing the same slot_id.
 */

typedef struct {
    int16_t  slot_id;    /* 0..MDL_KERNEL_MAX_SLOTS-1, or -1 if invalid */
    uint32_t generation; /* Strictly monotonic non-zero global instance generation */
} mdl_inst_id_t;

#define MDL_INST_INVALID ((mdl_inst_id_t){ .slot_id = -1, .generation = 0u })

static inline bool mdl_inst_is_valid(mdl_inst_id_t id)
{
    return (id.slot_id >= 0 && id.generation != 0u);
}

static inline bool mdl_inst_eq(mdl_inst_id_t a, mdl_inst_id_t b)
{
    return (a.slot_id == b.slot_id && a.generation == b.generation);
}

/* Transactional hot-swap lifecycle phases */
typedef enum {
    MDL_TX_IDLE = 0,
    MDL_TX_PREPARE,
    MDL_TX_INITIALIZE,
    MDL_TX_COMMIT,
    MDL_TX_RETIRE_OLD,
    MDL_TX_ROLLBACK,
} mdl_tx_stage_t;

#endif /* MDL_INSTANCE_H */
