#ifndef MDL_IRQ_ESP_H
#define MDL_IRQ_ESP_H

#include <stdint.h>
#include "mdl_irq_api.h"

void mdl_irq_esp_init(void);
const mdl_irq_api_t *mdl_irq_esp_get_api(void);

/* Called from host-owned peripheral/DMA IRAM ISR completion callbacks (e.g., RMT/SPI DMA). */
void mdl_irq_esp_notify_dma_done_isr(uint8_t dma_ch, uint32_t bytes_done);

/* Diagnostics printout for `irqs` console command. */
void mdl_irq_esp_print(void);

#endif /* MDL_IRQ_ESP_H */
