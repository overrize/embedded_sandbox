#include "host_api.h"
#include "mdl_bus_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"

/*
 * K4 Protocol Hot-Swap Variant: ws2812_rgb_order_drv.mdl
 *
 * Demonstrates swapping LED wire protocol (RGB byte order + SK6812 300/900 & 600/600 ns
 * timings, exported as "led.rgb" v1.1) WITHOUT recompiling or reflashing the microkernel host.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("ws2812_drv"); /* Same module name enables atomic hot replacement */
MDL_MODULE_COMMAND("ws_rgb");
MDL_MODULE_RESOURCES(MDL_RES_GPIO(0));

#define LED_PIN_IDX   0
#define LED_RES_HZ    10000000u
#define SK_T0H_TICKS  3u
#define SK_T0L_TICKS  9u
#define SK_T1H_TICKS  6u
#define SK_T1L_TICKS  6u
#define SK_RESET_US   300u

static const mdl_bus_api_t *s_bus = NULL;
static mdl_led_rgb_t s_cur_rgb = {0, 0, 0, 0};

static void encode_byte_sk(uint8_t byte, mdl_pulse_item_t *out)
{
    for (int bit = 7; bit >= 0; bit--) {
        if ((byte & (uint8_t)(1u << bit)) != 0u) {
            out->lvl0 = 1; out->dur0 = SK_T1H_TICKS;
            out->lvl1 = 0; out->dur1 = SK_T1L_TICKS;
        } else {
            out->lvl0 = 1; out->dur0 = SK_T0H_TICKS;
            out->lvl1 = 0; out->dur1 = SK_T0L_TICKS;
        }
        out++;
    }
}

static int drive_rgb_order(uint8_t r, uint8_t g, uint8_t b)
{
    if (s_bus == NULL || s_bus->pulse_tx == NULL) return -1;
    mdl_pulse_item_t frame[24];
    encode_byte_sk(r, &frame[0]);  /* R first (swapped protocol without host rebuild!) */
    encode_byte_sk(g, &frame[8]);  /* G second */
    encode_byte_sk(b, &frame[16]); /* B third */
    int rc = s_bus->pulse_tx(LED_PIN_IDX, LED_RES_HZ, frame, 24u, SK_RESET_US, -1);
    if (rc == 0) {
        s_cur_rgb.r = r; s_cur_rgb.g = g; s_cur_rgb.b = b;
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
        if (req == NULL || req_len < sizeof(mdl_led_rgb_t)) return MDL_SVC_ERR_INVALID_ARG;
        const mdl_led_rgb_t *c = (const mdl_led_rgb_t *)req;
        return (drive_rgb_order(c->r, c->g, c->b) == 0) ? MDL_SVC_OK : MDL_SVC_ERR_BUSY;
    }
    if (opcode == MDL_LED_OP_GET_RGB) {
        if (resp == NULL || resp_cap < sizeof(mdl_led_rgb_t)) return MDL_SVC_ERR_INVALID_ARG;
        *(mdl_led_rgb_t *)resp = s_cur_rgb;
        *out_resp_len = (uint16_t)sizeof(mdl_led_rgb_t);
        return MDL_SVC_OK;
    }
    if (opcode == MDL_LED_OP_GET_PROTO) {
        if (resp == NULL || resp_cap < 4u) return MDL_SVC_ERR_INVALID_ARG;
        resp[0] = 'R'; resp[1] = 'G'; resp[2] = 'B'; resp[3] = 0;
        *out_resp_len = 4u;
        return MDL_SVC_OK;
    }
    return MDL_SVC_ERR_INVALID_ARG;
}

int module_init(const host_api_t *host)
{
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL || ext->bus == NULL) return -1;
    s_bus = ext->bus;
    if (ext->svc->register_svc(MDL_SVC_LED_RGB, 1u, 1u, led_svc_handler, NULL) != MDL_SVC_OK) {
        return -2;
    }
    host->log("[ws2812_rgb_order_drv] hot-swapped RGB/SK6812 protocol; `led.rgb` v1.1");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    if (argc < 4) return -1;
    return drive_rgb_order((uint8_t)host->atoi(argv[1]),
                           (uint8_t)host->atoi(argv[2]),
                           (uint8_t)host->atoi(argv[3]));
}
