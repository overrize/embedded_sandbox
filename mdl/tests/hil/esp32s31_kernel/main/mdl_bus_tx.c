#include "mdl_bus_tx.h"

#include <string.h>

static void close_slot_hw(mdl_bus_tx_mgr_t *mgr, int idx)
{
    mdl_bus_chan_t *c = &mgr->chans[idx];
    if (c->hw_handle != NULL && mgr->hal.hw_close != NULL) {
        mgr->hal.hw_close(idx, c->hw_handle, mgr->hal.ctx);
        mgr->hw_closes++;
    }
    c->hw_handle = NULL;
    c->active_hw_resolution_hz = 0u;
}

static bool open_slot_hw(mdl_bus_tx_mgr_t *mgr, int idx, int pin_idx, uint32_t resolution_hz)
{
    mdl_bus_chan_t *c = &mgr->chans[idx];
    if (c->hw_handle != NULL && c->active_hw_resolution_hz == resolution_hz && c->pin_idx == pin_idx) {
        return true;
    }
    close_slot_hw(mgr, idx);
    if (mgr->hal.hw_open == NULL) return false;
    void *h = mgr->hal.hw_open(idx, pin_idx, resolution_hz, mgr->hal.ctx);
    if (h == NULL) return false;
    mgr->hw_opens++;
    c->hw_handle = h;
    c->active_hw_resolution_hz = resolution_hz;
    return true;
}

static void clear_slot(mdl_bus_tx_mgr_t *mgr, int idx)
{
    close_slot_hw(mgr, idx);
    memset(&mgr->chans[idx], 0, sizeof(mgr->chans[idx]));
    mgr->chans[idx].owner_inst = MDL_INST_INVALID;
    mgr->chans[idx].staging_inst = MDL_INST_INVALID;
}

void mdl_bus_tx_init(mdl_bus_tx_mgr_t *mgr, const mdl_bus_hal_ops_t *hal)
{
    if (mgr == NULL) return;
    memset(mgr, 0, sizeof(*mgr));
    if (hal != NULL) {
        mgr->hal = *hal;
    }
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        mgr->chans[i].owner_inst = MDL_INST_INVALID;
        mgr->chans[i].staging_inst = MDL_INST_INVALID;
    }
}

int mdl_bus_tx_pulse(mdl_bus_tx_mgr_t *mgr,
                     mdl_inst_id_t caller_inst,
                     bool is_staging,
                     int pin_idx,
                     uint32_t resolution_hz,
                     const mdl_pulse_item_t *items,
                     uint16_t count,
                     uint32_t post_low_us,
                     int8_t irq_ch)
{
    if (mgr == NULL || !mdl_inst_is_valid(caller_inst) ||
        items == NULL || count == 0u || count > MDL_PULSE_MAX_ITEMS ||
        resolution_hz < 100000u || resolution_hz > 40000000u || post_low_us > 2000u) {
        return -2;
    }

    int idx = -1;
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        if (mgr->chans[i].in_use && mgr->chans[i].pin_idx == pin_idx) {
            idx = i;
            break;
        }
    }

    if (idx >= 0) {
        mdl_bus_chan_t *c = &mgr->chans[idx];
        bool is_committed_owner = mdl_inst_is_valid(c->owner_inst) && mdl_inst_eq(c->owner_inst, caller_inst);

        if (is_committed_owner) {
            /* Live committed owner calling: ensure HW is at committed_resolution_hz
             * (or caller's new resolution_hz if owner itself intentionally changed it). */
            if (!open_slot_hw(mgr, idx, pin_idx, resolution_hz)) {
                return -3;
            }
            c->committed_resolution_hz = resolution_hz;
        } else if (is_staging) {
            /* Candidate instance in PREPARE/INITIALIZE: allow ONLY same-slot replacement! */
            if (mdl_inst_is_valid(c->owner_inst) && c->owner_inst.slot_id != caller_inst.slot_id) {
                mgr->cross_slot_rejects++;
                return -1;
            }
            if (c->has_staging && !mdl_inst_eq(c->staging_inst, caller_inst)) {
                mgr->cross_slot_rejects++;
                return -1;
            }
            /* Preserve c->owner_inst (V1) UNTOUCHED! Record staging overlay. */
            c->has_staging = true;
            c->staging_inst = caller_inst;
            c->staging_resolution_hz = resolution_hz;
            if (mdl_inst_is_valid(c->owner_inst) && resolution_hz != c->committed_resolution_hz) {
                c->needs_restore_on_rollback = true;
            }
            if (!open_slot_hw(mgr, idx, pin_idx, resolution_hz)) {
                /* Failed to open staging config -> immediately restore V1 config if needed! */
                if (mdl_inst_is_valid(c->owner_inst) && c->committed_resolution_hz > 0u) {
                    (void)open_slot_hw(mgr, idx, pin_idx, c->committed_resolution_hz);
                    mgr->config_restores++;
                }
                c->has_staging = false;
                c->staging_inst = MDL_INST_INVALID;
                c->staging_resolution_hz = 0u;
                c->needs_restore_on_rollback = false;
                return -3;
            }
        } else {
            /* Non-staging caller that is NOT the committed owner -> reject! */
            mgr->cross_slot_rejects++;
            return -1;
        }
    } else {
        /* Allocate a fresh channel slot */
        for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
            if (!mgr->chans[i].in_use) {
                idx = i;
                break;
            }
        }
        if (idx < 0) return -3;

        mdl_bus_chan_t *c = &mgr->chans[idx];
        memset(c, 0, sizeof(*c));
        c->owner_inst = MDL_INST_INVALID;
        c->staging_inst = MDL_INST_INVALID;
        c->pin_idx = pin_idx;
        if (!open_slot_hw(mgr, idx, pin_idx, resolution_hz)) {
            return -3;
        }
        c->in_use = true;
        if (is_staging) {
            /* Fresh slot under PREPARE/INITIALIZE: no committed owner yet! */
            c->has_staging = true;
            c->staging_inst = caller_inst;
            c->staging_resolution_hz = resolution_hz;
        } else {
            c->owner_inst = caller_inst;
            c->committed_resolution_hz = resolution_hz;
        }
    }

    if (mgr->hal.hw_transmit == NULL) return -4;
    int rc = mgr->hal.hw_transmit(idx, mgr->chans[idx].hw_handle,
                                  items, count, post_low_us, irq_ch, mgr->hal.ctx);
    if (rc == 0) {
        mgr->total_tx++;
    } else if (rc == MDL_BUS_ERR_TX_TIMEOUT) {
        mgr->tx_timeouts++;
        if (mgr->hal.hw_abort != NULL) {
            mgr->hal.hw_abort(idx, mgr->chans[idx].hw_handle, mgr->hal.ctx);
            mgr->hw_aborts++;
        }
    }
    return rc;
}

void mdl_bus_tx_commit(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t old_inst, mdl_inst_id_t new_inst)
{
    if (mgr == NULL || !mdl_inst_is_valid(new_inst)) return;
    (void)old_inst;
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        mdl_bus_chan_t *c = &mgr->chans[i];
        if (!c->in_use) continue;
        if (c->has_staging && mdl_inst_eq(c->staging_inst, new_inst)) {
            c->owner_inst = new_inst;
            c->committed_resolution_hz = c->staging_resolution_hz;
            c->has_staging = false;
            c->staging_inst = MDL_INST_INVALID;
            c->staging_resolution_hz = 0u;
            c->needs_restore_on_rollback = false;
            /* Ensure physical HW matches newly committed resolution_hz */
            if (c->active_hw_resolution_hz != c->committed_resolution_hz) {
                (void)open_slot_hw(mgr, i, c->pin_idx, c->committed_resolution_hz);
            }
            mgr->tx_commits++;
        }
    }
}

void mdl_bus_tx_rollback(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t failed_inst)
{
    if (mgr == NULL || !mdl_inst_is_valid(failed_inst)) return;
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        mdl_bus_chan_t *c = &mgr->chans[i];
        if (!c->in_use) continue;
        if (c->has_staging && mdl_inst_eq(c->staging_inst, failed_inst)) {
            mgr->tx_rollbacks++;
            if (mdl_inst_is_valid(c->owner_inst)) {
                /* Restore committed owner's HW config if staging altered it! */
                bool need_restore = c->needs_restore_on_rollback ||
                                    (c->active_hw_resolution_hz != c->committed_resolution_hz);
                c->has_staging = false;
                c->staging_inst = MDL_INST_INVALID;
                c->staging_resolution_hz = 0u;
                c->needs_restore_on_rollback = false;
                if (need_restore && c->committed_resolution_hz > 0u) {
                    (void)open_slot_hw(mgr, i, c->pin_idx, c->committed_resolution_hz);
                    mgr->config_restores++;
                }
            } else {
                /* Fresh slot with no prior committed owner: close & free cleanly. */
                clear_slot(mgr, i);
            }
        }
    }
}

void mdl_bus_tx_reclaim(mdl_bus_tx_mgr_t *mgr, mdl_inst_id_t inst)
{
    if (mgr == NULL || !mdl_inst_is_valid(inst)) return;
    /* First roll back any un-committed staging claim held by inst. */
    mdl_bus_tx_rollback(mgr, inst);
    /* Then release any channel whose COMMITTED owner is strictly `inst`
     * (NEVER touches a channel already committed to a newer generation!). */
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        mdl_bus_chan_t *c = &mgr->chans[i];
        if (!c->in_use) continue;
        if (mdl_inst_is_valid(c->owner_inst) && mdl_inst_eq(c->owner_inst, inst)) {
            clear_slot(mgr, i);
        }
    }
}

uint32_t mdl_bus_tx_active_count(const mdl_bus_tx_mgr_t *mgr)
{
    if (mgr == NULL) return 0u;
    uint32_t n = 0u;
    for (int i = 0; i < MDL_BUS_MAX_CHANS; i++) {
        if (mgr->chans[i].in_use && mgr->chans[i].hw_handle != NULL) n++;
    }
    return n;
}
