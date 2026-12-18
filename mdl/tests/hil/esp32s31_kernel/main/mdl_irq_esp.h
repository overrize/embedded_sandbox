#ifndef MDL_IRQ_ESP_H
#define MDL_IRQ_ESP_H

#include <stdbool.h>
#include <stdint.h>
#include "mdl_irq_api.h"

void mdl_irq_esp_init(void);
const mdl_irq_api_t *mdl_irq_esp_get_api(void);

/*
 * K5.6-C STRICT HARDWARE SOURCE SEPARATION:
 *   1. mdl_irq_esp_notify_rmt_tx_done_isr():
 *      Called ONLY from genuine RMT TX-done hardware ISR (`on_trans_done`).
 *      Routes ONLY to MDL_IRQ_SRC_RMT_TX_DONE (never counted as GDMA!).
 *   2. mdl_irq_esp_notify_gdma_done_isr():
 *      Called ONLY from genuine hardware GDMA completion ISR.
 *      NEVER called from non-DMA RMT channels!
 *   Both enforce xPortInIsrContext() at runtime and return high_priority_task_woken.
 */
bool mdl_irq_esp_notify_rmt_tx_done_isr(uint8_t rmt_ch, uint32_t num_symbols);
bool mdl_irq_esp_notify_gdma_done_isr(uint8_t gdma_ch, uint32_t bytes_done);

/*
 * NON-ISR task-context completion notification: uses task-context locking and
 * xTaskNotify() (ZERO *FromISR calls). Recorded strictly as MDL_IRQ_ORIGIN_TASK_NOTIFY.
 */
bool mdl_irq_esp_notify_task_done(uint8_t dma_ch, uint32_t bytes_done);

/* Diagnostics printout for `irqs` console command (shows source type + hw_isr/task/sim). */
void mdl_irq_esp_print(void);

#endif /* MDL_IRQ_ESP_H */
