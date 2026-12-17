#include "host_api.h"

/* K1 fault test module: executes illegal RV32 instruction (mcause=2) on command. */
MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k1_fault_ill");
MDL_MODULE_COMMAND("k1_ill");

int module_init(const host_api_t *host)
{
    host->log("[k1_fault_ill] armed; run `k1_ill` to trigger illegal instruction");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)argc; (void)argv;
    host->log("[k1_fault_ill] executing .word 0x00000000...");
    __asm__ volatile(".word 0x00000000");
    return 0;
}
