#ifndef MDL_WS2812_ESP_H
#define MDL_WS2812_ESP_H

#include <stdbool.h>
#include <stdint.h>

/* Hardware-timed RMT driver for Korvo-1 onboard WS2812 RGB LED (GPIO37). */
bool esp_ws2812_init(int gpio_num);
int  esp_ws2812_set_rgb(uint8_t r, uint8_t g, uint8_t b);
void esp_ws2812_get_rgb(uint8_t *r, uint8_t *g, uint8_t *b);

#endif /* MDL_WS2812_ESP_H */
