#ifndef MDL_BUS_TX_H
#define MDL_BUS_TX_H

#include <stdbool.h>
#include <stdint.h>

#include "mdl_bus_api.h"
#include "mdl_instance.h"

/*
 * K5.6-B Transactional Hardware Bus Channel Manager (PREPARE / COMMIT / ROLLBACK).
 *
 * Isolation & Rollback Guarantees:
 *   - During a hot-swap INITIALIZE phase (is_staging == true), a same-slot candidate
 *     instance (V2) NEVER destroys or steals the committed ownership of the live
 *     instance (V1).
 *   - If V2 temporarily changes peripheral configuration (e.g., RMT resolution_hz)
 *     during init and then FAILS, mdl_bus_tx_rollback(V2) automatically restores V1's
 *     committed hardware configuration so V1 continues serving without interruption.
 *   - On COMMIT, channel ownership atomically flips from V1 -> V2 so subsequent
 *     RETIRE_OLD(V1) reclaim NEVER closes V2's active hardware channel.
 *
 * Irreversible Physical Hardware Side-Effect Constraint (Documented Explicitly):
 *   - Host rollback restores SoC-side peripheral ownership, channel handles, and
 *     controller configuration (e.g. RMT resolution_hz, callbacks, GPIO ownership).
 *   - Electrical pulses already emitted onto physical wires or stateful register
 *     writes already committed inside external slave chips (e.g. WS2812 latched color,
 *     external I2C/SPI sensor registers, external EEPROM) are PHYSICALLY IRREVERSIBLE.
 *   - Therefore, dynamic drivers SHOULD keep module_init() side-effect minimal or
 *     idempotent, and defer destructive external state mutations until post-COMMIT
 *     service calls.
 */

#ifndef MDL_BUS_MAX_CHANS
#define MDL_BUS_MAX_CHANS 4
#endif

#define MDL_BUS_ERR_TX_TIMEOUT (-5)

typedef struct {
    /* Open/configure physical peripheral channel for pin_idx at resolution_hz. */
    void *(*hw_open)(int chan_idx, int pin_idx, uint32_t resolution_hz, void *ctx);
    /* Disable & release physical peripheral channel. */
    void  (*hw_close)(int chan_idx, void *hw_handle, void *ctx);
    /* Execute pulse transmission on an already-open hw_handle.
     * Return 0 on success, MDL_BUS_ERR_TX_TIMEOUT (-5) on wait timeout, <0 on other error. */
    int   (*hw_transmit)(int chan_idx, void *hw_handle,
                         const mdl_pulse_item_t *items, uint16_t count,
                         uint32_t post_low_us, int8_t irq_ch, void *ctx);
    /* K5.6-C: Hard-abort an in-progress hardware transfer (e.g. after timeout) so HW
     * stops reading the channel buffer before returning or releasing the bus mutex! */
    void  (*hw_abort)(int chan_idx, void *hw_handle, void *ctx);
    void  *ctx;
} mdl_bus_hal_ops_t;

typedef struct {
    bool          in_use;
    int           pin_idx;
    void         *hw_handle;
    uint32_t      active_hw_resolution_hz;

    /* Committed (live) owner state */
    mdl_inst_id_t owner_inst;
    uint32_t      committed_resolution_hz;

    /* Transactional staging state (valid ONLY between PREPARE/INIT and COMMIT/ROLLBACK) */
    bool          has_staging;
    mdl_inst_id_t staging_inst;
    uint32_t      staging_resolution_hz;
    bool          needs_restore_on_rollback;
} mdl_bus_chan_t;

typedef struct {
    mdl_bus_chan_t    chans[MDL_BUS_MAX_CHANS];
    mdl_bus_hal_ops_t hal;
    uint32_t          total_tx;
    uint32_t          hw_opens;
    uint32_t          hw_closes;
    uint32_t          tx_commits;
    uint32_t          tx_rollbacks;
    uint32_t          config_restores;
    uint32_t          cross_slot_rejects;
    uint32_t          tx_timeouts;
    uint32_t          hw_aborts;
} mdl_bus_tx_mgr_t;

void mdl_bus_tx_init(mdl_bus_tx_mgr_t *mgr, const mdl_bus_hal_ops_t *hal);

/*
 * Perform a transactional pulse_tx on behalf of caller_inst.
 * Caller MUST already hold the bus mutex and have verified GPIO resource claims.
 */
int mdl_bus_tx_pulse(mdl_bus_tx_mgr_t *mgr,
                     mdl_inst_id_t caller_inst,
                     bool is_staging,
                     int pin_idx,
                     uint32_t resolution_hz,
                     const mdl_pulse_item_t *items,
                     uint16_t count,
                     uint32_t post_low_us,
                     int8_t irq_ch);

/* TX Phase 3: Atomically transfer staged channels from old_inst -> new_inst. */
void mdl_bus_tx_commit(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t old_inst, mdl_inst_id_t new_inst);

/* TX ROLLBACK: Discard failed new_inst's staging claim & restore old_inst's HW config. */
void mdl_bus_tx_rollback(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t failed_inst);

/* Instance-scoped full reclaim (RETIRE_OLD / unload / crash). Never disturbs successor! */
void mdl_bus_tx_reclaim(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t inst);

/* Count currently open physical channels (for leak / baseline checks). */
uint32_t mdl_bus_tx_active_count(const mdl_bus_tx_mgr_t *mgr);

#endif /* MDL_BUS_TX_H */
