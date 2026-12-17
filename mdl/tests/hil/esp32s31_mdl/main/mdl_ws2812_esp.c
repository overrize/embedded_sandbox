#include "mdl_ws2812_esp.h"

#include "driver/rmt_encoder.h"
#include "driver/rmt_tx.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"

#define WS2812_RES_HZ   10000000u /* 10 MHz -> 100 ns per tick */
#define WS2812_RESET_US 320u      /* WS2812B/WS2812B-V5 requires >= 280 us LOW reset latch */

static rmt_channel_handle_t s_chan = NULL;
static rmt_encoder_handle_t s_enc = NULL;
static uint8_t s_r = 0, s_g = 0, s_b = 0;

bool esp_ws2812_init(int gpio_num)
{
    if (s_chan != NULL) return true;

    rmt_tx_channel_config_t tx_cfg = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .gpio_num = gpio_num,
        .mem_block_symbols = 64,
        .resolution_hz = WS2812_RES_HZ,
        .trans_queue_depth = 4,
    };
    if (rmt_new_tx_channel(&tx_cfg, &s_chan) != ESP_OK) {
        s_chan = NULL;
        return false;
    }

    rmt_bytes_encoder_config_t enc_cfg = {
        .bit0 = {
            .level0 = 1, .duration0 = 3, /* 300 ns */
            .level1 = 0, .duration1 = 9, /* 900 ns */
        },
        .bit1 = {
            .level0 = 1, .duration0 = 9, /* 900 ns */
            .level1 = 0, .duration1 = 3, /* 300 ns */
        },
        .flags.msb_first = 1,
    };
    if (rmt_new_bytes_encoder(&enc_cfg, &s_enc) != ESP_OK) {
        rmt_del_channel(s_chan);
        s_chan = NULL;
        return false;
    }

    if (rmt_enable(s_chan) != ESP_OK) {
        rmt_del_encoder(s_enc);
        rmt_del_channel(s_chan);
        s_enc = NULL;
        s_chan = NULL;
        return false;
    }

    /* Guarantee idle LOW >= 320 us after RMT enable before first RGB frame */
    esp_rom_delay_us(WS2812_RESET_US);
    return true;
}

int esp_ws2812_set_rgb(uint8_t r, uint8_t g, uint8_t b)
{
    s_r = r;
    s_g = g;
    s_b = b;
    if (s_chan == NULL || s_enc == NULL) return -1;

    uint8_t grb[3] = {g, r, b};
    rmt_transmit_config_t tcfg = {.loop_count = 0};
    if (rmt_transmit(s_chan, s_enc, grb, sizeof(grb), &tcfg) != ESP_OK) {
        return -1;
    }
    rmt_tx_wait_all_done(s_chan, pdMS_TO_TICKS(20));
    /* Hold LOW >= 320 us so the WS2812 latches this frame immediately and
     * consecutive calls never merge into a daisy-chain shift frame! */
    esp_rom_delay_us(WS2812_RESET_US);
    return 0;
}

void esp_ws2812_get_rgb(uint8_t *r, uint8_t *g, uint8_t *b)
{
    if (r) *r = s_r;
    if (g) *g = s_g;
    if (b) *b = s_b;
}
