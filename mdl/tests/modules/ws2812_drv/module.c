#include "host_api.h"
#include "mdl_bus_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"

/*
 * K4 Dynamic Device Driver: ws2812_drv.mdl
 *
 * ALL WS2812B protocol knowledge lives strictly inside this dynamically loaded
 * module (ZERO WS2812 code in the microkernel host ELF):
 *   - GRB byte order (G, R, B, MSB first)
 *   - 10 MHz (100 ns/tick) pulse timings:
 *       bit 0 = 300 ns HIGH + 900 ns LOW
 *       bit 1 = 900 ns HIGH + 300 ns LOW
 *   - >= 320 us LOW reset latch after frame
 *   - Exports standardized K2 service "led.rgb" v1.0
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("ws2812_drv");
MDL_MODULE_COMMAND("ws_rgb");
MDL_MODULE_RESOURCES(MDL_RES_GPIO(0)); /* Whitelist index 0 = GPIO37 */

#define WS2812_PIN_IDX   0
#define WS2812_RES_HZ    10000000u
#define WS2812_T0H_TICKS 3u
#define WS2812_T0L_TICKS 9u
#define WS2812_T1H_TICKS 9u
#define WS2812_T1L_TICKS 3u
#define WS2812_RESET_US  320u

static const host_api_t *s_host = NULL;
static const mdl_bus_api_t *s_bus = NULL;
static mdl_led_rgb_t s_cur_rgb = {0, 0, 0, 0};

static void encode_byte_msb(uint8_t byte, mdl_pulse_item_t *out)
{
    for (int bit = 7; bit >= 0; bit--) {
        if ((byte & (uint8_t)(1u << bit)) != 0u) {
            out->lvl0 = 1; out->dur0 = WS2812_T1H_TICKS;
            out->lvl1 = 0; out->dur1 = WS2812_T1L_TICKS;
        } else {
            out->lvl0 = 1; out->dur0 = WS2812_T0H_TICKS;
            out->lvl1 = 0; out->dur1 = WS2812_T0L_TICKS;
        }
        out++;
    }
}

static int drive_ws2812_grb(uint8_t r, uint8_t g, uint8_t b)
{
    if (s_bus == NULL || s_bus->pulse_tx == NULL) return -1;
    mdl_pulse_item_t frame[24];
    encode_byte_msb(g, &frame[0]);  /* G first (WS2812B GRB order) */
    encode_byte_msb(r, &frame[8]);  /* R second */
    encode_byte_msb(b, &frame[16]); /* B third */

    int rc = s_bus->pulse_tx(WS2812_PIN_IDX, WS2812_RES_HZ, frame, 24u, WS2812_RESET_US, -1);
    if (rc == 0) {
        s_cur_rgb.r = r;
        s_cur_rgb.g = g;
        s_cur_rgb.b = b;
    }
    return rc;
}

static int led_svc_handler(uint32_t opcode,
                           const uint8_t *req, uint16_t req_len,
                           uint8_t *resp, uint16_t resp_cap,
                           uint16_t *out_resp_len,
                           void *ctx)
{
    (void)ctx;
    if (opcode == MDL_LED_OP_SET_RGB) {
        if (req == NULL || req_len < sizeof(mdl_led_rgb_t)) {
            return MDL_SVC_ERR_INVALID_ARG;
        }
        const mdl_led_rgb_t *c = (const mdl_led_rgb_t *)req;
        int rc = drive_ws2812_grb(c->r, c->g, c->b);
        return (rc == 0) ? MDL_SVC_OK : MDL_SVC_ERR_BUSY;
    }
    if (opcode == MDL_LED_OP_GET_RGB) {
        if (resp == NULL || resp_cap < sizeof(mdl_led_rgb_t)) {
            return MDL_SVC_ERR_INVALID_ARG;
        }
        mdl_led_rgb_t *out = (mdl_led_rgb_t *)resp;
        *out = s_cur_rgb;
        *out_resp_len = (uint16_t)sizeof(mdl_led_rgb_t);
        return MDL_SVC_OK;
    }
    if (opcode == MDL_LED_OP_GET_PROTO) {
        if (resp == NULL || resp_cap < 4u) return MDL_SVC_ERR_INVALID_ARG;
        resp[0] = 'G'; resp[1] = 'R'; resp[2] = 'B'; resp[3] = 0;
        *out_resp_len = 4u;
        return MDL_SVC_OK;
    }
    return MDL_SVC_ERR_INVALID_ARG;
}

int module_init(const host_api_t *host)
{
    s_host = host;
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL || ext->bus == NULL) {
        host->log("[ws2812_drv] kernel extension (svc/bus) unavailable");
        return -1;
    }
    s_bus = ext->bus;
    if (ext->svc->register_svc(MDL_SVC_LED_RGB, 1u, 0u, led_svc_handler, NULL) != MDL_SVC_OK) {
        host->log("[ws2812_drv] failed to register led.rgb service");
        return -2;
    }
    (void)drive_ws2812_grb(0, 16, 32);
    host->log("[ws2812_drv] dynamic GRB driver ready; registered service `led.rgb` v1.0");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    if (argc < 4) {
        host->log("usage: ws_rgb <r> <g> <b>");
        return -1;
    }
    uint8_t r = (uint8_t)host->atoi(argv[1]);
    uint8_t g = (uint8_t)host->atoi(argv[2]);
    uint8_t b = (uint8_t)host->atoi(argv[3]);
    return drive_ws2812_grb(r, g, b);
}
