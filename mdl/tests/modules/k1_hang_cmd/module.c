#include "host_api.h"

/* K1 hang test module: infinite loop inside module_cmd().
 * Expected on esp32s31_kernel: killed by Supervisor Watchdog after
 * MDL_K1_EXEC_TIMEOUT_MS (3000ms) and all resources reclaimed. */
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k1_hang_cmd");
MDL_MODULE_COMMAND("k1_hang");

int module_init(const host_api_t *host)
{
    host->log("[k1_hang_cmd] ready; run `k1_hang` to test supervisor watchdog kill");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)argc; (void)argv;
    host->log("[k1_hang_cmd] entering deliberate infinite loop (no watchdog_feed)");
    volatile uint32_t spin = 0;
    for (;;) {
        spin++;
    }
    return 0;
}
