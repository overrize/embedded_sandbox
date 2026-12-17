#include "host_api.h"

/* K1 hang test module: infinite loop inside module_init().
 * Expected on esp32s31_kernel: aborted after MDL_K1_INIT_TIMEOUT_MS (2000ms)
 * and rolled back cleanly without blocking host loader channel. */
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k1_hang_init");

int module_init(const host_api_t *host)
{
    host->log("[k1_hang_init] entering deliberate infinite loop in module_init()");
    volatile uint32_t spin = 0;
    for (;;) {
        spin++;
    }
    return 0;
}
