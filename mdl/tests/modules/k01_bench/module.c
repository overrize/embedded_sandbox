#include <stdint.h>
#include "host_api.h"
#include "mdl_dict_v1.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("k01_bench");
MDL_MODULE_COMMAND("k01");

/* Compact dictionary self-description (46 bytes total, shared ARM & RV32):
 *   category = DIAG, role = LATENCY_BENCH(100 samples),
 *   param = BATCH_SIZE (default 4096, range [64, 16384]), tag = "k01_v1" */
typedef struct __attribute__((packed)) {
    mdl_dict_meta_hdr_t  hdr;
    int32_t              tpl_args[1];
    mdl_dict_param_def_t params[1];
    char                 tag[6];
} k01_dict_meta_t;

__attribute__((used, section(".mdl_dict_meta")))
const k01_dict_meta_t __mdl_dict_meta = {
    .hdr = {
        .magic          = MDL_DICT_META_MAGIC,
        .dict_ver       = MDL_DICT_VERSION,
        .dict_hash      = MDL_DICT_CRC32,
        .category_id    = MDL_DICT_CAT_DIAG,
        .tpl_arg_count  = 1u,
        .role_id        = MDL_DICT_ROLE_DIAG_LATENCY_BENCH,
        .cap_bits       = MDL_DICT_CAP_BENCHMARK | MDL_DICT_CAP_CONSOLE_CMD | MDL_DICT_CAP_RUNTIME_PARAMS,
        .param_count    = 1u,
        .custom_tag_len = 6u,
        .module_ver     = MDL_DICT_MOD_VER(1, 0),
    },
    .tpl_args = { 100 },
    .params = {
        {
            .key_id      = MDL_DICT_PARAM_BATCH_SIZE,
            .value_type  = MDL_DICT_PTYPE_U32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .default_val = 4096,
            .min_val     = 64,
            .max_val     = 16384,
        },
    },
    .tag = { 'k', '0', '1', '_', 'v', '1' },
};

/* Exact B01/K01 workload kernel (overrize/mdl/bench/workload.c) */
static int clip(int x, int limit)
{
    return x > limit ? limit : (x < -limit ? -limit : x);
}

static int32_t bench_run(int seed, int n)
{
    int a = 0, b = 0, prev = 0, sum = 0, h = 0;
    for (int i = 0; i < n; ++i) {
        seed = (seed * 109 + 89) % 8192;
        int x = seed - 4096;
        int e = (((i / 128) % 2) * 2 - 1) * 2048 - (x + 2 * a + b);
        b = a;
        a = x;
        sum = clip(sum + e, 32767);
        int y = clip(3 * e + sum + 2 * (e - prev), 30000);
        prev = e;
        h = (h * 31 + y + 30000) % 65521;
    }
    return h;
}

typedef int32_t (*kernel_fn_t)(int, int);
/* Mutable function pointer & string pointers exercise R_RISCV_RELATIVE / R_ARM_RELATIVE */
kernel_fn_t g_kernel = bench_run;
static uint32_t g_invocations = 0;
static int32_t  g_last_digest = 0;
static const char g_banner[] = "k01_bench v1 ready";

static void u32_to_str(uint32_t v, char *out)
{
    char tmp[12];
    int n = 0;
    if (v == 0) {
        out[0] = '0';
        out[1] = '\0';
        return;
    }
    while (v > 0 && n < 11) {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    for (int i = 0; i < n; i++) {
        out[i] = tmp[n - 1 - i];
    }
    out[n] = '\0';
}

static void append_str(char *dst, int *pos, int cap, const char *s)
{
    while (*s && *pos < cap - 1) {
        dst[(*pos)++] = *s++;
    }
    dst[*pos] = '\0';
}

static void sort_u32(uint32_t *a, int n)
{
    for (int i = 1; i < n; i++) {
        uint32_t key = a[i];
        int j = i - 1;
        while (j >= 0 && a[j] > key) {
            a[j + 1] = a[j];
            j--;
        }
        a[j + 1] = key;
    }
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    int trials = 100;
    if (argc >= 2) {
        int req = host->atoi(argv[1]);
        if (req >= 4 && req <= 200) {
            trials = req;
        }
    }

    static const int seeds[4] = {0, 1, 17, 8191};
    static const int32_t expected[4] = {59650, 18762, 47994, 21952};

    uint32_t *cyc = (uint32_t *)host->alloc((size_t)trials * sizeof(uint32_t));
    if (cyc == (uint32_t *)0) {
        host->log("K01_DYN_ERR: host->alloc failed");
        return -1;
    }

    /* Warmup 10 batches */
    uint32_t fail = 0;
    for (int w = 0; w < 10; w++) {
        int idx = w & 3;
        if (g_kernel(seeds[idx], 4096) != expected[idx]) {
            fail++;
        }
    }

    /* Measure `trials` batches using exact CPU cycle counter */
    for (int t = 0; t < trials; t++) {
        int idx = t & 3;
        uint32_t c0 = host->cycles();
        int32_t d = g_kernel(seeds[idx], 4096);
        uint32_t c1 = host->cycles();
        cyc[t] = c1 - c0;
        g_last_digest = d;
        if (d != expected[idx]) {
            fail++;
        }
    }

    sort_u32(cyc, trials);
    uint32_t c_min = cyc[0];
    uint32_t c_p50 = cyc[trials / 2];
    uint32_t c_p95 = cyc[(trials * 95) / 100];
    uint32_t c_max = cyc[trials - 1];

    host->free(cyc);
    g_invocations++;

    char line[128];
    char num[16];
    int pos = 0;
    append_str(line, &pos, 128, "K01_DYN: trials=");
    u32_to_str((uint32_t)trials, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, " fail=");
    u32_to_str(fail, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, " cyc(min=");
    u32_to_str(c_min, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, " p50=");
    u32_to_str(c_p50, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, " p95=");
    u32_to_str(c_p95, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, " max=");
    u32_to_str(c_max, num); append_str(line, &pos, 128, num);
    append_str(line, &pos, 128, ") runs=");
    u32_to_str(g_invocations, num); append_str(line, &pos, 128, num);
    host->log(line);

    return (fail == 0) ? (int)c_p50 : -1;
}

int module_init(const host_api_t *host)
{
    g_last_digest = g_kernel(0, 4096);
    if (g_last_digest != 59650) {
        return -1;
    }
    host->log(g_banner);
    return 0;
}
