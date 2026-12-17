#include <stdint.h>
#include "host_api.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k01_bench");
MDL_MODULE_COMMAND("k01");

/* Deliberately fails module_init() to prove atomic hot replacement rolls
 * back cleanly and leaves the previous k01_bench instance running untouched. */
int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)host; (void)argc; (void)argv;
    return -99;
}

int module_init(const host_api_t *host)
{
    host->log("k01_fail_init: simulating init failure (-42)");
    return -42;
}
