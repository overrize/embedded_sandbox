#include "arch_if.h"

#ifdef ESP_PLATFORM
#include "esp_cache.h"
#endif

/*
 * Make freshly written/relocated module code visible to the RV32 fetch unit.
 * On cached RISC-V SoCs like ESP32-S31, D-Cache must be written back and
 * I-Cache invalidated before fence.i so the CPU never fetches stale bytes
 * from an earlier module that occupied the same RAM block.
 */
void arch_code_sync(void *addr, size_t len)
{
#ifdef ESP_PLATFORM
    if (addr != NULL && len > 0u) {
        uintptr_t start = ((uintptr_t)addr) & ~(uintptr_t)63u;
        uintptr_t end = (((uintptr_t)addr + len) + 63u) & ~(uintptr_t)63u;
        size_t aligned_len = (size_t)(end - start);
        (void)esp_cache_msync((void *)start, aligned_len,
                              ESP_CACHE_MSYNC_FLAG_DIR_C2M |
                              ESP_CACHE_MSYNC_FLAG_TYPE_DATA);
        (void)esp_cache_msync((void *)start, aligned_len,
                              ESP_CACHE_MSYNC_FLAG_INVALIDATE |
                              ESP_CACHE_MSYNC_FLAG_TYPE_INST);
    }
#else
    (void)addr;
    (void)len;
#endif
    __asm__ volatile("fence rw, rw\n\t"
                     "fence.i" ::: "memory");
}

bool arch_pc_in_range(uintptr_t pc, uintptr_t lo, uintptr_t hi)
{
    return (pc >= lo) && (pc < hi);
}

void arch_setup_regions(const mdl_region_t *rs, size_t n)
{
    /* PMP region programming hook (ESP32-S31 Step 3 runs in internal SRAM
     * with PMP IDRAM split disabled; dedicated U-mode PMP isolation plugs
     * in here without changing mdl/core/). */
    (void)rs;
    (void)n;
}

void arch_enter_unprivileged(void *entry, void *stack, void *got_base)
{
    (void)entry;
    (void)stack;
    (void)got_base;
    for (;;) {
    }
}

/*
 * RV32 -fPIC -mno-relax uses PC-relative addressing and needs no dedicated
 * PIC base register, so calling a loaded module entry is a direct indirect
 * call once arch_code_sync() has completed.
 */
int arch_call_privileged(void *entry, void *got_base, const void *arg0)
{
    (void)got_base;
    typedef int (*init_fn_t)(const void *);
    return ((init_fn_t)entry)(arg0);
}

int arch_call_module2(void *entry, void *got_base,
                      const void *a0, const void *a1)
{
    (void)got_base;
    typedef int (*evt_fn_t)(const void *, const void *);
    return ((evt_fn_t)entry)(a0, a1);
}

int arch_call_module3(void *entry, void *got_base,
                      const void *a0, int a1, const void *a2)
{
    (void)got_base;
    typedef int (*cmd_fn_t)(const void *, int, const void *);
    return ((cmd_fn_t)entry)(a0, a1, a2);
}
