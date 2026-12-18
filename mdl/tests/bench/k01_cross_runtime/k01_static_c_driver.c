/*
 * P4 Static C Reference Benchmark Driver for K01 Cross-Runtime Comparison.
 *
 * Reuses the existing canonical kernel directly without copying:
 *   mdl/tests/hil/esp32s31_probe/main/workload.c -> int32_t bench_run(int seed, int n)
 *
 * Specification (aligned with mdl/tests/modules/k01_bench/module.c & docs/mdl_audit.md §31):
 *   - Batch size   : n = 4096
 *   - Seeds        : {0, 1, 17, 8191}
 *   - Expected     : {59650, 18762, 47994, 21952}
 *   - Warmup       : 10 batches (digest-verified, excluded from timed stats)
 *   - Timed trials : 100 batches (logging strictly excluded from timed brackets)
 *   - Arithmetic   : 32-bit signed int (no overflow; all / and % operands non-negative)
 *
 * NOTE: When compiled and executed on PC, this measures HOST_NATIVE_STATIC_C only
 * and MUST NOT be substituted for ESP32-S31 MCU board performance.
 */
#define _POSIX_C_SOURCE 200809L

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <time.h>
#endif

extern int32_t bench_run(int seed, int n);

#define K01_BATCH_N       4096
#define K01_WARMUP_RUNS   10
#define K01_DEFAULT_TRIALS 100

static const int     K01_SEEDS[4]    = {0, 1, 17, 8191};
static const int32_t K01_EXPECTED[4] = {59650, 18762, 47994, 21952};

static double now_us(void)
{
#if defined(_WIN32)
    static LARGE_INTEGER freq = {0};
    LARGE_INTEGER cnt;
    if (freq.QuadPart == 0) {
        QueryPerformanceFrequency(&freq);
    }
    QueryPerformanceCounter(&cnt);
    return ((double)cnt.QuadPart * 1000000.0) / (double)freq.QuadPart;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000000.0 + (double)ts.tv_nsec / 1000.0;
#endif
}

static int cmp_double(const void *a, const void *b)
{
    double da = *(const double *)a;
    double db = *(const double *)b;
    return (da > db) - (da < db);
}

static double percentile_linear(const double *sorted, int n, double pct)
{
    if (n <= 0) return 0.0;
    if (n == 1) return sorted[0];
    double idx = (pct / 100.0) * (double)(n - 1);
    int lo = (int)idx;
    int hi = (lo + 1 < n) ? (lo + 1) : lo;
    double frac = idx - (double)lo;
    return sorted[lo] + (sorted[hi] - sorted[lo]) * frac;
}

int main(int argc, char **argv)
{
    int trials = K01_DEFAULT_TRIALS;
    int warmup = K01_WARMUP_RUNS;
    int inject_bad_expected = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--trials") == 0 && i + 1 < argc) {
            trials = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--warmup") == 0 && i + 1 < argc) {
            warmup = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--inject-bad-expected") == 0) {
            inject_bad_expected = 1;
        }
    }
    if (trials < 1 || trials > 10000 || warmup < 0 || warmup > 1000) {
        fprintf(stderr, "invalid trials/warmup\n");
        return 2;
    }

    /* 1. Verify all 4 canonical seeds explicitly (outside timed loop) */
    int32_t seed_digests[4] = {0, 0, 0, 0};
    int seed_fail = 0;
    for (int i = 0; i < 4; i++) {
        int32_t d = bench_run(K01_SEEDS[i], K01_BATCH_N);
        int32_t exp = K01_EXPECTED[i] + (inject_bad_expected && i == 0 ? 1 : 0);
        seed_digests[i] = d;
        if (d != exp) {
            seed_fail++;
        }
    }

    /* 2. Warmup batches (excluded from timed stats) */
    int warmup_fail = 0;
    for (int w = 0; w < warmup; w++) {
        int idx = w & 3;
        int32_t d = bench_run(K01_SEEDS[idx], K01_BATCH_N);
        int32_t exp = K01_EXPECTED[idx] + (inject_bad_expected && idx == 0 ? 1 : 0);
        if (d != exp) {
            warmup_fail++;
        }
    }

    /* 3. Steady-state timed batches (ZERO logging inside timed window) */
    double *us_samples = (double *)calloc((size_t)trials, sizeof(double));
    if (us_samples == NULL) {
        fprintf(stderr, "oom\n");
        return 3;
    }

    int timed_fail = 0;
    volatile int32_t sink = 0;
    for (int t = 0; t < trials; t++) {
        int idx = t & 3;
        int seed = K01_SEEDS[idx];
        double t0 = now_us();
        int32_t d = bench_run(seed, K01_BATCH_N);
        double t1 = now_us();

        us_samples[t] = (t1 >= t0) ? (t1 - t0) : 0.0;
        sink = d;
        int32_t exp = K01_EXPECTED[idx] + (inject_bad_expected && idx == 0 ? 1 : 0);
        if (d != exp) {
            timed_fail++;
        }
    }
    (void)sink;

    qsort(us_samples, (size_t)trials, sizeof(double), cmp_double);
    double sum_us = 0.0;
    for (int t = 0; t < trials; t++) sum_us += us_samples[t];

    double min_us = us_samples[0];
    double avg_us = sum_us / (double)trials;
    double p50_us = percentile_linear(us_samples, trials, 50.0);
    double p95_us = percentile_linear(us_samples, trials, 95.0);
    double max_us = us_samples[trials - 1];
    double batches_s_p50 = (p50_us > 0.0) ? (1000000.0 / p50_us) : 0.0;
    double points_s_p50  = (p50_us > 0.0) ? ((double)K01_BATCH_N * 1000000.0 / p50_us) : 0.0;
    free(us_samples);

    int total_fail = seed_fail + warmup_fail + timed_fail;
    printf(
        "{"
        "\"runtime\":\"static_c\","
        "\"execution_env\":\"HOST_NATIVE_STATIC_C\","
        "\"is_board_mcu\":false,"
        "\"batch_n\":%d,"
        "\"warmup_batches\":%d,"
        "\"timed_batches\":%d,"
        "\"import_us\":null,"
        "\"logging_excluded_from_timing\":true,"
        "\"seeds\":[%d,%d,%d,%d],"
        "\"expected_digests\":[%d,%d,%d,%d],"
        "\"observed_digests\":[%d,%d,%d,%d],"
        "\"digest_ok\":%s,"
        "\"fail_count\":%d,"
        "\"steady_state_batch_us\":{\"min\":%.3f,\"avg\":%.3f,\"p50\":%.3f,\"p95\":%.3f,\"max\":%.3f},"
        "\"steady_state_throughput\":{\"batches_per_s_p50\":%.2f,\"points_per_s_p50\":%.2f}"
        "}\n",
        K01_BATCH_N,
        warmup,
        trials,
        K01_SEEDS[0], K01_SEEDS[1], K01_SEEDS[2], K01_SEEDS[3],
        (int)K01_EXPECTED[0], (int)K01_EXPECTED[1], (int)K01_EXPECTED[2], (int)K01_EXPECTED[3],
        (int)seed_digests[0], (int)seed_digests[1], (int)seed_digests[2], (int)seed_digests[3],
        (total_fail == 0) ? "true" : "false",
        total_fail,
        min_us, avg_us, p50_us, p95_us, max_us,
        batches_s_p50, points_s_p50
    );
    return (total_fail == 0) ? 0 : 1;
}
