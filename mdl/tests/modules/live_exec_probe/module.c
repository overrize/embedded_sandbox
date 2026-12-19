#include <stdint.h>
#include "host_api.h"

/*
 * K5.9-N Dedicated Zero-Peripheral RV32 Behavioral Hot-Swap Verification Module.
 *
 * - Declares ZERO hardware peripherals (no GPIO, I2C, RMT, Timer, DMA, Flash).
 * - Computes a genuine per-revision deterministic function of a runtime challenge
 *   passed via `exec_probe <challenge>` and returns the positive 31-bit answer
 *   both in the structured log line and as `cmd_ret`.
 * - The watch-exec E2E harness mutates ONLY a temporary copy of this file's
 *   LIVE_EXEC_LOGIC block on each cycle, never modifying the repository source.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("live_exec_probe");
MDL_MODULE_COMMAND("exec_probe");

static uint32_t s_calls = 0u;

/* LIVE_EXEC_LOGIC_BEGIN */
#define LIVE_EXEC_REV_ID  1u
#define LIVE_EXEC_MULT    17u
#define LIVE_EXEC_ADD     31u
#define LIVE_EXEC_XOR     0x5A3Cu

static uint32_t live_exec_compute(uint32_t challenge)
{
    uint32_t x = challenge & 0xFFFFu;
    uint32_t v = ((x * LIVE_EXEC_MULT) + LIVE_EXEC_ADD) ^ LIVE_EXEC_XOR;
    v = ((v + ((x >> 2) * 13u)) & 0x3FFFFFFFu) + 1u;
    return v;
}
/* LIVE_EXEC_LOGIC_END */

static void append_str(char *dst, int *pos, int cap, const char *s)
{
    while (*s != '\0' && *pos < cap - 1) {
        dst[(*pos)++] = *s++;
    }
    dst[*pos] = '\0';
}

static void append_u32(char *dst, int *pos, int cap, uint32_t v)
{
    char tmp[12];
    int n = 0;
    if (v == 0u) {
        append_str(dst, pos, cap, "0");
        return;
    }
    while (v > 0u && n < 11) {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    while (n > 0 && *pos < cap - 1) {
        dst[(*pos)++] = tmp[--n];
    }
    dst[*pos] = '\0';
}

int module_init(const host_api_t *host)
{
    s_calls = 0u;
    /* Self-check computation during init (exercised by mock_host before push). */
    uint32_t probe = live_exec_compute(7u);
    if (probe == 0u || probe > 0x7FFFFFFFu) {
        host->log("LIVE_EXEC_ERR: init self-check failed");
        return -1;
    }
    host->log("[live_exec_probe] ready");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    if (argc < 2) {
        host->log("LIVE_EXEC_ERR: usage: exec_probe <pos_int>");
        return -1;
    }
    int raw_ch = host->atoi(argv[1]);
    if (raw_ch <= 0 || raw_ch > 65535) {
        host->log("LIVE_EXEC_ERR: challenge out of range [1..65535]");
        return -2;
    }

    uint32_t ch = (uint32_t)raw_ch;
    uint32_t ans = live_exec_compute(ch);
    if (ans == 0u || ans > 0x7FFFFFFFu) {
        host->log("LIVE_EXEC_ERR: computed answer out of positive int32 range");
        return -3;
    }
    s_calls++;

    char line[112];
    int pos = 0;
    append_str(line, &pos, (int)sizeof(line), "LIVE_EXEC_OK: rev=");
    append_u32(line, &pos, (int)sizeof(line), LIVE_EXEC_REV_ID);
    append_str(line, &pos, (int)sizeof(line), " ch=");
    append_u32(line, &pos, (int)sizeof(line), ch);
    append_str(line, &pos, (int)sizeof(line), " ans=");
    append_u32(line, &pos, (int)sizeof(line), ans);
    append_str(line, &pos, (int)sizeof(line), " calls=");
    append_u32(line, &pos, (int)sizeof(line), s_calls);
    host->log(line);
    return (int)ans;
}
