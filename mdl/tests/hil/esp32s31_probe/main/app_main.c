#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/gptimer.h"
#include "driver/i2c_master.h"
#include "esp_chip_info.h"
#include "esp_clk_tree.h"
#include "esp_cpu.h"
#include "esp_flash.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_psram.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

extern int32_t bench_run(int seed, int n);

static const char *TAG = "s31_probe";

/* ESP32-S31-Korvo-1 V1.0/V1.1 official I2C bus (shared by ES8389 & SUB3 GT1151) */
#define KORVO_I2C_SDA_GPIO 0
#define KORVO_I2C_SCL_GPIO 1

typedef struct {
    volatile uint32_t count;
    volatile int64_t last_us;
    volatile int64_t min_dt_us;
    volatile int64_t max_dt_us;
    volatile int64_t sum_dt_us;
    volatile uint32_t over_1100us;
} hb_stats_t;

static hb_stats_t s_hb;

static bool IRAM_ATTR hb_on_alarm(gptimer_handle_t timer,
                                  const gptimer_alarm_event_data_t *edata,
                                  void *user_ctx)
{
    (void)timer;
    (void)edata;
    (void)user_ctx;
    int64_t now = esp_timer_get_time();
    if (s_hb.count > 0) {
        int64_t dt = now - s_hb.last_us;
        if (dt < s_hb.min_dt_us) s_hb.min_dt_us = dt;
        if (dt > s_hb.max_dt_us) s_hb.max_dt_us = dt;
        s_hb.sum_dt_us += dt;
        if (dt > 1100) s_hb.over_1100us++;
    }
    s_hb.last_us = now;
    s_hb.count++;
    return false;
}

static int cmp_double(const void *a, const void *b)
{
    double da = *(const double *)a;
    double db = *(const double *)b;
    return (da > db) - (da < db);
}

static void probe_hardware(void)
{
    esp_chip_info_t info;
    esp_chip_info(&info);

    uint32_t cpu_hz = 0;
    esp_clk_tree_src_get_freq_hz(SOC_MOD_CLK_CPU, ESP_CLK_TREE_SRC_FREQ_PRECISION_CACHED, &cpu_hz);

    uint32_t flash_bytes = 0;
    esp_flash_get_size(NULL, &flash_bytes);

    printf("\n=== [1/4] CHIP & MEMORY PROBE ===\n");
    printf("chip: model=%d cores=%d rev=v%d.%d cpu_hz=%" PRIu32 "\n",
           (int)info.model, info.cores, info.revision / 100, info.revision % 100, cpu_hz);
    printf("flash_bytes: %" PRIu32 " (%.2f MiB)\n", flash_bytes, (double)flash_bytes / (1024.0 * 1024.0));

    printf("ram_internal: free=%u largest=%u\n",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
           (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    printf("ram_dma:      free=%u largest=%u\n",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_DMA),
           (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DMA));
#ifdef MALLOC_CAP_EXEC
    printf("ram_exec:     free=%u largest=%u\n",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_EXEC),
           (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_EXEC));
#else
    printf("ram_exec:     disabled_by_pmp_idram_split (CONFIG_ESP_SYSTEM_PMP_IDRAM_SPLIT=y)\n");
#endif

    bool psram_ok = esp_psram_is_initialized();
    size_t psram_size = psram_ok ? esp_psram_get_size() : 0;
    printf("psram: init=%d size=%u (%.2f MiB) free=%u largest=%u\n",
           (int)psram_ok,
           (unsigned)psram_size,
           (double)psram_size / (1024.0 * 1024.0),
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
           (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM));

    if (psram_ok && psram_size >= (1024u * 1024u)) {
        const size_t test_bytes = 768u * 1024u; /* 1 full 800x480 RGB565 frame */
        uint8_t *buf = (uint8_t *)heap_caps_malloc(test_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (buf != NULL) {
            int64_t t0 = esp_timer_get_time();
            memset(buf, 0xA5, test_bytes);
            int64_t t1 = esp_timer_get_time();
            volatile uint32_t acc = 0;
            const uint32_t *w = (const uint32_t *)buf;
            for (size_t i = 0; i < test_bytes / 4u; i++) {
                acc += w[i];
            }
            int64_t t2 = esp_timer_get_time();
            double wr_mbps = (double)test_bytes / (double)(t1 - t0);
            double rd_mbps = (double)test_bytes / (double)(t2 - t1);
            printf("psram_768k_frame_test: write=%" PRId64 "us (%.1f MB/s) read=%" PRId64 "us (%.1f MB/s) sum=0x%" PRIx32 "\n",
                   (t1 - t0), wr_mbps, (t2 - t1), rd_mbps, (uint32_t)acc);
            heap_caps_free(buf);
        }
    }
}

static void probe_i2c(void)
{
    printf("\n=== [2/4] I2C0 READ-ONLY SCAN (SDA=GPIO%d, SCL=GPIO%d) ===\n",
           KORVO_I2C_SDA_GPIO, KORVO_I2C_SCL_GPIO);
    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = KORVO_I2C_SDA_GPIO,
        .scl_io_num = KORVO_I2C_SCL_GPIO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    i2c_master_bus_handle_t bus = NULL;
    esp_err_t err = i2c_new_master_bus(&bus_cfg, &bus);
    if (err != ESP_OK) {
        printf("i2c_new_master_bus failed: %s\n", esp_err_to_name(err));
        return;
    }
    int found = 0;
    for (uint16_t addr = 0x08; addr <= 0x77; addr++) {
        if (i2c_master_probe(bus, addr, 30) == ESP_OK) {
            printf("i2c_found: 0x%02X\n", (unsigned)addr);
            found++;
        }
    }
    printf("i2c_total_found: %d\n", found);
    i2c_del_master_bus(bus);
}

static void probe_1khz_heartbeat(void)
{
    printf("\n=== [3/4] 1 kHz HARDWARE TIMER HEARTBEAT BASELINE (1000 ticks) ===\n");
    memset(&s_hb, 0, sizeof(s_hb));
    s_hb.min_dt_us = INT64_MAX;

    gptimer_handle_t timer = NULL;
    gptimer_config_t cfg = {
        .clk_src = GPTIMER_CLK_SRC_DEFAULT,
        .direction = GPTIMER_COUNT_UP,
        .resolution_hz = 1000000, /* 1 MHz = 1 us */
    };
    ESP_ERROR_CHECK(gptimer_new_timer(&cfg, &timer));
    gptimer_event_callbacks_t cbs = {
        .on_alarm = hb_on_alarm,
    };
    ESP_ERROR_CHECK(gptimer_register_event_callbacks(timer, &cbs, NULL));
    gptimer_alarm_config_t alarm = {
        .alarm_count = 1000, /* 1000 us = 1 kHz */
        .reload_count = 0,
        .flags.auto_reload_on_alarm = true,
    };
    ESP_ERROR_CHECK(gptimer_set_alarm_action(timer, &alarm));
    ESP_ERROR_CHECK(gptimer_enable(timer));
    ESP_ERROR_CHECK(gptimer_start(timer));

    vTaskDelay(pdMS_TO_TICKS(1050));

    ESP_ERROR_CHECK(gptimer_stop(timer));
    ESP_ERROR_CHECK(gptimer_disable(timer));
    ESP_ERROR_CHECK(gptimer_del_timer(timer));

    uint32_t samples = (s_hb.count > 1) ? (s_hb.count - 1) : 0;
    double avg_us = (samples > 0) ? ((double)s_hb.sum_dt_us / (double)samples) : 0.0;
    printf("hb_1khz: ticks=%" PRIu32 " min_dt=%" PRId64 "us avg_dt=%.2fus max_dt=%" PRId64 "us over_1100us=%" PRIu32 "\n",
           s_hb.count, s_hb.min_dt_us, avg_us, s_hb.max_dt_us, s_hb.over_1100us);
}

static void run_k01_baseline(void)
{
    printf("\n=== [4/4] B01/K01 STATIC RTOS BASELINE (n=4096, 10 warmup + 100 trials) ===\n");
    static const int seeds[4] = {0, 1, 17, 8191};
    static const int32_t expected[4] = {59650, 18762, 47994, 21952};

    /* Empty timer overhead probe */
    int64_t o0 = esp_timer_get_time();
    int64_t o1 = esp_timer_get_time();
    uint32_t c0 = esp_cpu_get_cycle_count();
    uint32_t c1 = esp_cpu_get_cycle_count();
    printf("timer_overhead: esp_timer=%" PRId64 "us cycles=%" PRIu32 "\n", (o1 - o0), (c1 - c0));

    /* Verify digests & warmup 10 batches */
    bool digest_ok = true;
    for (int w = 0; w < 10; w++) {
        int idx = w % 4;
        int32_t d = bench_run(seeds[idx], 4096);
        if (d != expected[idx]) {
            printf("DIGEST MISMATCH warmup=%d seed=%d got=%" PRId32 " exp=%" PRId32 "\n",
                   w, seeds[idx], d, expected[idx]);
            digest_ok = false;
        }
    }
    printf("warmup_digest_ok: %d\n", (int)digest_ok);

    static double pts_arr[100];
    static double us_arr[100];
    int fail_cnt = 0;

    for (int t = 0; t < 100; t++) {
        int idx = t % 4;
        uint32_t cyc_start = esp_cpu_get_cycle_count();
        int64_t t_start = esp_timer_get_time();
        int32_t d = bench_run(seeds[idx], 4096);
        int64_t t_end = esp_timer_get_time();
        uint32_t cyc_end = esp_cpu_get_cycle_count();

        int64_t dt_us = t_end - t_start;
        uint32_t dcyc = cyc_end - cyc_start;
        double pts_s = (dt_us > 0) ? (4096.0 * 1000000.0 / (double)dt_us) : 0.0;
        bool ok = (d == expected[idx]) && (dt_us > 0);
        if (!ok) fail_cnt++;
        pts_arr[t] = pts_s;
        us_arr[t] = (double)dt_us;

        if (t < 8 || !ok) {
            printf("K01_SAMPLE trial=%d seed=%d digest=%" PRId32 " dt_us=%" PRId64 " cycles=%" PRIu32 " points_s=%.2f status=%s\n",
                   t + 1, seeds[idx], d, dt_us, dcyc, pts_s, ok ? "ok" : "fail");
        }
    }

    qsort(pts_arr, 100, sizeof(double), cmp_double);
    qsort(us_arr, 100, sizeof(double), cmp_double);
    double med_pts = (pts_arr[49] + pts_arr[50]) * 0.5;
    double p05_pts = pts_arr[4];
    double max_pts = pts_arr[99];
    double med_us = (us_arr[49] + us_arr[50]) * 0.5;
    double p95_us = us_arr[94];
    double max_us = us_arr[99];

    printf("K01_SUMMARY: trials=100 fail=%d elapsed_us(p50=%.1f p95=%.1f max=%.1f) points_s(p50=%.1f p05=%.1f max=%.1f)\n",
           fail_cnt, med_us, p95_us, max_us, med_pts, p05_pts, max_pts);
    printf("=== PROBE_DONE ===\n");
}

void app_main(void)
{
    vTaskDelay(pdMS_TO_TICKS(200));
    ESP_LOGI(TAG, "Starting ESP32-S31-Korvo-1 V1.0 probe + K01 static baseline");
    probe_hardware();
    probe_i2c();
    probe_1khz_heartbeat();
    run_k01_baseline();

    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(5000));
    }
}
