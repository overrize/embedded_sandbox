#ifndef MDL_BUS_API_H
#define MDL_BUS_API_H

#include <stdint.h>

/*
 * K4 Device-Agnostic Hardware Bus Primitives.
 *
 * The microkernel host knows NOTHING about concrete external devices (LED strips,
 * touch controllers, sensors, displays). It exposes only bounded, resource-arbitrated
 * raw bus primitives so all device protocols, timings, registers, and init flows
 * live strictly inside dynamically loadable .mdl drivers.
 */

#define MDL_PULSE_MAX_ITEMS 256u

/* One raw two-phase digital pulse symbol (level0 for dur0 ticks, then level1 for dur1 ticks). */
typedef struct {
    uint16_t dur0 : 15;
    uint16_t lvl0 : 1;
    uint16_t dur1 : 15;
    uint16_t lvl1 : 1;
} mdl_pulse_item_t;

typedef struct mdl_bus_api {
    /*
     * Transmit raw timed pulses on a claimed GPIO pin using the SoC pulse/RMT engine.
     *   - pin_idx:       board whitelist GPIO index (caller MUST have claimed MDL_RES_GPIO(pin_idx))
     *   - resolution_hz: tick clock in Hz (e.g. 10000000 = 100 ns/tick)
     *   - items:         raw pulse symbols encoded by the driver module
     *   - count:         number of symbols (1 .. MDL_PULSE_MAX_ITEMS)
     *   - post_low_us:   optional idle-low latch delay after transmission (<= 2000 us)
     *   - dma_irq_ch:    >=0 to trigger K3 DMA completion IRQ on finish, or -1 for sync wait
     * Returns 0 on success, <0 on error/permission violation.
     */
    int (*pulse_tx)(int pin_idx,
                    uint32_t resolution_hz,
                    const mdl_pulse_item_t *items,
                    uint16_t count,
                    uint32_t post_low_us,
                    int8_t dma_irq_ch);
} mdl_bus_api_t;

#endif /* MDL_BUS_API_H */
