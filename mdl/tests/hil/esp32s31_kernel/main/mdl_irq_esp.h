#ifndef MDL_IRQ_ESP_H
#define MDL_IRQ_ESP_H

#include <stdbool.h>
#include <stdint.h>
#include "mdl_irq_api.h"

void mdl_irq_esp_init(void);
const mdl_irq_api_t *mdl_irq_esp_get_api(void);

/*
 * STRICT ISR-ONLY entry: called ONLY from genuine hardware peripheral/DMA IRAM ISR
 * completion callbacks (e.g., RMT on_trans_done / SPI DMA ISR).
 * Enforces xPortInIsrContext() at runtime and returns high_priority_task_woken.
 * NEVER call from task context!
 */
bool mdl_irq_esp_notify_hw_dma_done_isr(uint8_t dma_ch, uint32_t bytes_done);

/*
 * NON-ISR task-context completion notification: uses task-context locking and
 * xTaskNotify() (ZERO *FromISR calls). Recorded strictly as MDL_IRQ_ORIGIN_TASK_NOTIFY
 * and NEVER counted as a verified hardware DMA IRQ!
 */
bool mdl_irq_esp_notify_task_done(uint8_t dma_ch, uint32_t bytes_done);

/* Diagnostics printout for `irqs` console command (shows hw_isr / task / sim breakdown). */
void mdl_irq_esp_print(void);

#endif /* MDL_IRQ_ESP_H */
