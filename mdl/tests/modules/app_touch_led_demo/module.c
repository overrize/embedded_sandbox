#include "host_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"

/*
 * K4 Business Consumer App: app_touch_led_demo.mdl
 *
 * Declares ZERO hardware resources (knows NOTHING about GPIO, RMT, I2C, WS2812,
 * or GT1151). Consumes ONLY standardized K2 services "input.touch" and "led.rgb"
 * via opaque versioned handles, seamlessly re-acquiring if a driver is hot-swapped.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("app_touch_led");
MDL_MODULE_COMMAND("touch_led");

static const mdl_service_api_t *s_svc = NULL;
static mdl_svc_handle_t s_led_h = MDL_SVC_INVALID_HANDLE;
static mdl_svc_handle_t s_touch_h = MDL_SVC_INVALID_HANDLE;

static int ensure_handles(void)
{
    if (s_svc == NULL) return -1;
    if (s_led_h == MDL_SVC_INVALID_HANDLE) {
        if (s_svc->acquire(MDL_SVC_LED_RGB, 1u, 0u, &s_led_h) != MDL_SVC_OK) {
            return -2;
        }
    }
    if (s_touch_h == MDL_SVC_INVALID_HANDLE) {
        if (s_svc->acquire(MDL_SVC_INPUT_TOUCH, 1u, 0u, &s_touch_h) != MDL_SVC_OK) {
            return -3;
        }
    }
    return 0;
}

int module_init(const host_api_t *host)
{
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL) {
        host->log("[app_touch_led] kernel service broker unavailable");
        return -1;
    }
    s_svc = ext->svc;
    if (s_svc->declare_dep(MDL_SVC_LED_RGB, 1u, 0u) != MDL_SVC_OK ||
        s_svc->declare_dep(MDL_SVC_INPUT_TOUCH, 1u, 0u) != MDL_SVC_OK) {
        host->log("[app_touch_led] missing required services (led.rgb / input.touch)");
        return -2;
    }
    if (ensure_handles() != 0) {
        return -3;
    }
    (void)s_svc->subscribe(MDL_TOPIC_TOUCH_EVT);
    host->log("[app_touch_led] bound to standardized services `input.touch` + `led.rgb`");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)argc; (void)argv;
    if (ensure_handles() != 0) return -1;

    mdl_touch_sample_t sample = {0};
    uint16_t rlen = 0;
    int rc = s_svc->call(s_touch_h, MDL_TOUCH_OP_READ, NULL, 0u,
                         &sample, (uint16_t)sizeof(sample), &rlen, 200u);
    if (rc == MDL_SVC_ERR_STALE_HANDLE) {
        s_touch_h = MDL_SVC_INVALID_HANDLE;
        if (ensure_handles() != 0) return -2;
        rc = s_svc->call(s_touch_h, MDL_TOUCH_OP_READ, NULL, 0u,
                         &sample, (uint16_t)sizeof(sample), &rlen, 200u);
    }
    if (rc != MDL_SVC_OK) return rc;

    mdl_led_rgb_t color = {
        .r = (uint8_t)((sample.x * 255) / 800),
        .g = (uint8_t)((sample.y * 255) / 480),
        .b = sample.pressed ? 180u : 16u,
        .reserved = 0u,
    };
    rc = s_svc->call(s_led_h, MDL_LED_OP_SET_RGB, &color, (uint16_t)sizeof(color),
                     NULL, 0u, NULL, 200u);
    if (rc == MDL_SVC_ERR_STALE_HANDLE) {
        /* Hot-swapped LED driver! Re-acquire new generation handle transparently. */
        s_led_h = MDL_SVC_INVALID_HANDLE;
        if (ensure_handles() != 0) return -3;
        rc = s_svc->call(s_led_h, MDL_LED_OP_SET_RGB, &color, (uint16_t)sizeof(color),
                         NULL, 0u, NULL, 200u);
    }
    host->log(rc == MDL_SVC_OK ? "[app_touch_led] synced touch -> led.rgb ok"
                               : "[app_touch_led] led.rgb call failed");
    return rc;
}
