#include "host_api.h"
#include "mdl_bus_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"

/*
 * K5.1 Fault-Injection Driver V3: ws2812_fail_v3.mdl
 *
 * Deliberately registers "led.rgb" v1.2 during module_init() (STAGING phase)
 * and then fails with -42 to verify that transactional hot-swap ROLLBACK
 * cleans ONLY V3's staging registration while leaving V2's active "led.rgb" v1.1
 * service 100% intact and callable by consumers!
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("ws2812_drv");
MDL_MODULE_COMMAND("ws_rgb");
MDL_MODULE_RESOURCES(MDL_RES_GPIO(0));

static int fail_v3_handler(uint32_t opcode,
                           const uint8_t *req, uint16_t req_len,
                           uint8_t *resp, uint16_t resp_cap,
                           uint16_t *out_resp_len,
                           void *ctx)
{
    (void)opcode; (void)req; (void)req_len; (void)resp; (void)resp_cap; (void)out_resp_len; (void)ctx;
    return MDL_SVC_ERR_BUSY;
}

int module_init(const host_api_t *host)
{
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL) return -1;
    /* Register STAGING service first, then deliberately fail initialization! */
    (void)ext->svc->register_svc(MDL_SVC_LED_RGB, 1u, 2u, fail_v3_handler, NULL);
    host->log("[ws2812_fail_v3] registered staging v1.2, now failing with -42");
    return -42;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)host; (void)argc; (void)argv;
    return -42;
}
