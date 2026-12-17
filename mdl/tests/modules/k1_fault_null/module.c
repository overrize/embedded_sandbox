#include "host_api.h"

/* K1 fault test module: triggers PMA Store Access Fault (mcause=7) on command.
 * Expected on esp32s31_kernel: caught by __wrap_xt_unhandled_exception,
 * slot marked FAULTED & reclaimed, host loader & sibling modules survive. */
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k1_fault_null");
MDL_MODULE_COMMAND("k1_null");

int module_init(const host_api_t *host)
{
    host->log("[k1_fault_null] armed; run `k1_null` to trigger PMA access fault");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)argc; (void)argv;
    host->log("[k1_fault_null] writing 0x00000000...");
    volatile uint32_t *bad = (volatile uint32_t *)0x00000000u;
    *bad = 0xDEADBEEFu;
    return 0;
}
