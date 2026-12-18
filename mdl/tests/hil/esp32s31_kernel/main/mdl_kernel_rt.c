#include "mdl_kernel_rt.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "arch_if.h"
#include "crc32.h"
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_app_desc.h"
#include "esp_cpu.h"
#include "esp_heap_caps.h"
#include "esp_psram.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host_api.h"
#include "mdl_app_id.h"
#include "mdl_dict_v1.h"
#include "mdl_k1_lifecycle.h"
#include "mdl_k1_trap.h"
#include "mdl_bus_esp.h"
#include "mdl_irq_esp.h"
#include "mdl_kernel_ext.h"
#include "mdl_persist_esp.h"
#include "mdl_reclaim_mgr.h"
#include "mdl_rpc_pool.h"
#include "mdl_service.h"
#include "mdl_wq_lifecycle.h"
#include "registry.h"
#include "sdkconfig.h"

#ifdef CONFIG_MDL_SAFE_BOOT
#define MDL_IS_SAFE_BOOT 1
#else
#define MDL_IS_SAFE_BOOT 0
#endif

#if defined(CONFIG_MDL_AUTO_RESTORE) && !MDL_IS_SAFE_BOOT
#define MDL_ALLOW_AUTO_RESTORE 1
#else
#define MDL_ALLOW_AUTO_RESTORE 0
#endif

#if defined(CONFIG_MDL_PERSIST_WRITE) && !MDL_IS_SAFE_BOOT
#define MDL_ALLOW_PERSIST_WRITE 1
#else
#define MDL_ALLOW_PERSIST_WRITE 0
#endif

#define KERNEL_MAX_ALLOCS_PER_SLOT 16
#define KERNEL_WORKER_STACK_BYTES  4096u
#define KERNEL_WORKER_PRIO         3
#define KERNEL_SUPERVISOR_PRIO     6
#define KERNEL_WORK_Q_DEPTH        16
#define KERNEL_MAX_RECLAIM_HOOKS   8
#define KERNEL_CMD_ARGC_MAX        8
#define KERNEL_CMD_ARG_LEN         48

typedef struct {
    uint16_t key_id;
    uint8_t  value_type;
    uint8_t  flags;
    int32_t  min_val;
    int32_t  max_val;
    int32_t  value;
} kernel_param_entry_t;

typedef enum {
    WORK_INIT     = 1,
    WORK_CMD      = 2,
    WORK_EVT      = 3,
    WORK_SVC_CALL = 4,
    WORK_STOP     = 5,
} work_kind_t;

typedef struct {
    work_kind_t     kind;
    int             argc;
    char            argv_copy[KERNEL_CMD_ARGC_MAX][KERNEL_CMD_ARG_LEN];
    mdl_event_t     evt;
    uint32_t        rpc_req_id;
} work_msg_t;

typedef struct {
    mdl_inst_id_t        inst;           /* Global unique instance identity: slot_id + generation */
    bool                 is_staging;     /* True during PREPARE/INITIALIZE before COMMIT */
    bool                 retire_pending; /* K5.8-A: Retained in s_slots[] when deferred table is full */
    module_t             core;
    void                *exec_block;
    size_t               exec_block_size;
    uint32_t             image_crc32;
    bool                 persisted;
    uint32_t             load_us;
    uint8_t              dict_meta[MDL_KERNEL_MAX_DICT_BYTES];
    uint16_t             dict_meta_len;
    kernel_param_entry_t params[MDL_KERNEL_MAX_PARAMS];
    uint8_t              param_count;
    void                *allocs[KERNEL_MAX_ALLOCS_PER_SLOT];

    /* K1 independent per-module execution context & watchdog guard */
    TaskHandle_t         worker_task;
    QueueHandle_t        work_q;
    SemaphoreHandle_t    done_sem;
    mdl_wq_gate_t        wq_gate;    /* K5.6-A: CLOSING + in-flight sender refcount + host lock depth */
    volatile int         last_rc;
    volatile bool        stop_requested;
    mdl_k1_slot_guard_t  guard;
    uint32_t             events_delivered;
    uint32_t             events_dropped;
} kernel_slot_t;

typedef struct {
    int         gpio_num;
    const char *label;
    bool        hard_owned;
} kernel_gpio_wl_t;

static const kernel_gpio_wl_t s_gpio_wl[] = {
    {37, "GPIO37 (EXT_OUT0)", false},
    {46, "GPIO46 (EXT_IO0)",  false},
    {47, "GPIO47 (EXT_IO1)",  false},
    {0,  "GPIO0 (I2C0_SDA)",  false},
    {1,  "GPIO1 (I2C0_SCL)",  false},
    {58, "GPIO58 (UART0_TX)", true},
    {59, "GPIO59 (UART0_RX)", true},
};
#define KERNEL_GPIO_WL_COUNT ((int)(sizeof(s_gpio_wl) / sizeof(s_gpio_wl[0])))

static kernel_slot_t *s_slots[MDL_KERNEL_MAX_SLOTS];
static kernel_slot_t *s_staging_slots[MDL_KERNEL_MAX_SLOTS];
static uint32_t s_next_inst_gen = 0u;
static SemaphoreHandle_t s_rt_mtx = NULL;
static SemaphoreHandle_t s_svc_mtx = NULL;
static SemaphoreHandle_t s_rpc_mtx = NULL;
static portMUX_TYPE      s_wq_mux  = portMUX_INITIALIZER_UNLOCKED;
static SemaphoreHandle_t s_rpc_wait_sems[MDL_RPC_POOL_CAP];
static mdl_rpc_pool_t    s_rpc_pool;
static mdl_reclaim_mgr_t s_reclaim_mgr;
static void (*s_console_writer)(const char *data, size_t len) = NULL;
static i2c_master_bus_handle_t s_i2c0_bus = NULL;
static mdl_mem_snapshot_t s_boot_mem = {0};
static mdl_fault_record_t s_last_fault = {0};
static mdl_inst_reclaim_hook_t s_reclaim_hooks[KERNEL_MAX_RECLAIM_HOOKS];
static int s_reclaim_hook_count = 0;
static TaskHandle_t s_supervisor_task = NULL;

static uint32_t alloc_inst_generation(void)
{
    s_next_inst_gen++;
    if (s_next_inst_gen == 0u) s_next_inst_gen = 1u;
    return s_next_inst_gen;
}

static inline void rt_lock(void)   { if (s_rt_mtx) xSemaphoreTake(s_rt_mtx, portMAX_DELAY); }
static inline void rt_unlock(void) { if (s_rt_mtx) xSemaphoreGive(s_rt_mtx); }

static uint32_t now_uptime_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000LL);
}

static kernel_slot_t *alloc_slot_obj(void)
{
    kernel_slot_t *p = (kernel_slot_t *)heap_caps_calloc(1, sizeof(kernel_slot_t),
                                                         MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p != NULL) return p;
    return (kernel_slot_t *)calloc(1, sizeof(kernel_slot_t));
}

void mdl_kernel_set_console_writer(void (*writer)(const char *data, size_t len))
{
    s_console_writer = writer;
}

void mdl_kernel_puts(const char *s)
{
    if (s == NULL) return;
    size_t n = strlen(s);
    if (s_console_writer != NULL) {
        s_console_writer(s, n);
    } else {
        fwrite(s, 1, n, stdout);
    }
}

void mdl_kernel_register_reclaim_hook(mdl_inst_reclaim_hook_t hook)
{
    if (hook == NULL || s_reclaim_hook_count >= KERNEL_MAX_RECLAIM_HOOKS) return;
    s_reclaim_hooks[s_reclaim_hook_count++] = hook;
}

static kernel_slot_t *find_inst_obj(mdl_inst_id_t inst)
{
    if (!mdl_inst_is_valid(inst) || inst.slot_id >= MDL_KERNEL_MAX_SLOTS) return NULL;
    kernel_slot_t *a = s_slots[inst.slot_id];
    if (a != NULL && mdl_inst_eq(a->inst, inst)) return a;
    kernel_slot_t *b = s_staging_slots[inst.slot_id];
    if (b != NULL && mdl_inst_eq(b->inst, inst)) return b;
    return NULL;
}

/* Thread-local instance lookup: points directly to the owning kernel_slot_t* */
static kernel_slot_t *current_slot_obj(void)
{
    return (kernel_slot_t *)pvTaskGetThreadLocalStoragePointer(NULL, 0);
}

mdl_inst_id_t mdl_kernel_current_inst(void)
{
    kernel_slot_t *s = current_slot_obj();
    return (s != NULL) ? s->inst : MDL_INST_INVALID;
}

bool mdl_kernel_current_is_staging(void)
{
    kernel_slot_t *s = current_slot_obj();
    return (s != NULL) ? s->is_staging : false;
}

bool mdl_kernel_inst_has_resource(mdl_inst_id_t inst, uint8_t kind, uint8_t id)
{
    kernel_slot_t *s = find_inst_obj(inst);
    if (s == NULL) return false;
    const module_t *m = &s->core;
    for (uint8_t i = 0; i < m->res_count; i++) {
        if (m->res[i].kind == kind && m->res[i].id == id) return true;
    }
    return false;
}

bool mdl_kernel_inst_is_running(mdl_inst_id_t inst)
{
    kernel_slot_t *s = find_inst_obj(inst);
    return (s != NULL && s->core.state == MDL_SLOT_RUNNING);
}

static void wq_os_lock(void *ctx)   { (void)ctx; portENTER_CRITICAL(&s_wq_mux); }
static void wq_os_unlock(void *ctx) { (void)ctx; portEXIT_CRITICAL(&s_wq_mux); }
static void wq_os_sleep(uint32_t ms, void *ctx)
{
    (void)ctx;
    vTaskDelay(pdMS_TO_TICKS(ms > 0u ? ms : 1u));
}

static int wq_send_slice_freertos(void *q_raw, const void *msg, uint32_t slice_ms, void *ctx)
{
    (void)ctx;
    if (q_raw == NULL) return -1;
    TickType_t ticks = (slice_ms > 0u) ? pdMS_TO_TICKS(slice_ms) : 0;
    return (xQueueSend((QueueHandle_t)q_raw, msg, ticks) == pdTRUE) ? 1 : 0;
}

/* Atomically look up an active instance AND acquire a work-queue sender reference
 * under s_wq_mux so concurrent unload/hot-swap CANNOT delete work_q or free the slot! */
static bool find_and_acquire_inst_wq(mdl_inst_id_t inst, kernel_slot_t **out_slot)
{
    if (out_slot != NULL) *out_slot = NULL;
    if (!mdl_inst_is_valid(inst) || inst.slot_id >= MDL_KERNEL_MAX_SLOTS) return false;

    bool ok = false;
    portENTER_CRITICAL(&s_wq_mux);
    kernel_slot_t *cand = s_slots[inst.slot_id];
    if (cand == NULL || !mdl_inst_eq(cand->inst, inst)) {
        cand = s_staging_slots[inst.slot_id];
        if (cand == NULL || !mdl_inst_eq(cand->inst, inst)) {
            cand = NULL;
        }
    }
    if (cand != NULL &&
        cand->core.state == MDL_SLOT_RUNNING &&
        cand->wq_gate.state == MDL_WQ_STATE_OPEN &&
        cand->wq_gate.queue_handle != NULL) {
        cand->wq_gate.in_flight_senders++;
        if (out_slot != NULL) *out_slot = cand;
        ok = true;
    } else if (cand != NULL &&
               (cand->wq_gate.state == MDL_WQ_STATE_CLOSING ||
                cand->wq_gate.state == MDL_WQ_STATE_DESTROYED)) {
        cand->wq_gate.rejected_while_closing++;
    }
    portEXIT_CRITICAL(&s_wq_mux);
    return ok;
}

static void close_slot_gate_only(kernel_slot_t *s)
{
    portENTER_CRITICAL(&s_wq_mux);
    if (s != NULL && s->wq_gate.state == MDL_WQ_STATE_OPEN) {
        s->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }
    portEXIT_CRITICAL(&s_wq_mux);
}

static void detach_slot_and_close_gate(int idx, kernel_slot_t *s, bool is_staging)
{
    portENTER_CRITICAL(&s_wq_mux);
    if (idx >= 0 && idx < MDL_KERNEL_MAX_SLOTS) {
        if (is_staging) {
            if (s_staging_slots[idx] == s) s_staging_slots[idx] = NULL;
        } else {
            if (s_slots[idx] == s) s_slots[idx] = NULL;
        }
    }
    if (s != NULL && s->wq_gate.state == MDL_WQ_STATE_OPEN) {
        s->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }
    portEXIT_CRITICAL(&s_wq_mux);
}

void mdl_kernel_host_lock_enter(void)
{
    kernel_slot_t *s = current_slot_obj();
    if (s != NULL) {
        mdl_wq_host_lock_enter(&s->wq_gate);
        mdl_k1_trap_critical_enter(s->inst);
    }
}

void mdl_kernel_host_lock_exit(void)
{
    kernel_slot_t *s = current_slot_obj();
    if (s != NULL) {
        mdl_k1_trap_critical_exit(s->inst);
        mdl_wq_host_lock_exit(&s->wq_gate);
    }
}

static inline void trap_phase_syscall_enter(mdl_inst_id_t inst)
{
    if (mdl_inst_is_valid(inst)) {
        mdl_k1_trap_set_phase(inst, MDL_PHASE_HOST_SYSCALL);
    }
}

static inline void trap_phase_syscall_exit(mdl_inst_id_t inst)
{
    if (mdl_inst_is_valid(inst)) {
        mdl_k1_trap_set_phase(inst, MDL_PHASE_MODULE_CODE);
    }
}

static uint32_t IRAM_ATTR k1_current_task_gen_iram(void)
{
    TaskHandle_t cur = xTaskGetCurrentTaskHandle();
    if (cur == NULL) return 0u;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->worker_task == cur) {
            return s_slots[i]->inst.generation;
        }
        if (s_staging_slots[i] != NULL && s_staging_slots[i]->worker_task == cur) {
            return s_staging_slots[i]->inst.generation;
        }
    }
    return 0u;
}

/* ---- Device-agnostic host_api_t v10 primitives (concurrency-safe via TLS) ---- */

static void host_log_impl(const char *msg)
{
    if (msg == NULL) return;
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    mdl_kernel_puts(msg);
    size_t n = strlen(msg);
    if (n == 0 || msg[n - 1] != '\n') {
        mdl_kernel_puts("\r\n");
    }
    trap_phase_syscall_exit(inst);
}

static int host_gpio_set_impl(int pin, int level)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    int rc = -1;
    if (pin >= 0 && pin < KERNEL_GPIO_WL_COUNT && !s_gpio_wl[pin].hard_owned &&
        mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_GPIO, (uint8_t)pin)) {
        gpio_num_t g = (gpio_num_t)s_gpio_wl[pin].gpio_num;
        gpio_set_direction(g, GPIO_MODE_OUTPUT);
        gpio_set_level(g, level ? 1 : 0);
        rc = 0;
    }
    trap_phase_syscall_exit(inst);
    return rc;
}

static int host_gpio_get_impl(int pin)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    int rc = -1;
    if (pin >= 0 && pin < KERNEL_GPIO_WL_COUNT && !s_gpio_wl[pin].hard_owned &&
        mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_GPIO, (uint8_t)pin)) {
        gpio_num_t g = (gpio_num_t)s_gpio_wl[pin].gpio_num;
        gpio_set_direction(g, GPIO_MODE_INPUT);
        rc = gpio_get_level(g);
    }
    trap_phase_syscall_exit(inst);
    return rc;
}

static void host_delay_ms_impl(uint32_t ms)
{
    kernel_slot_t *s = current_slot_obj();
    mdl_inst_id_t inst = (s != NULL) ? s->inst : MDL_INST_INVALID;
    trap_phase_syscall_enter(inst);
    if (s != NULL) {
        mdl_k1_guard_park(&s->guard, now_uptime_ms(), ms);
    }
    vTaskDelay(pdMS_TO_TICKS(ms));
    if (s != NULL) {
        mdl_k1_guard_unpark(&s->guard, now_uptime_ms());
    }
    trap_phase_syscall_exit(inst);
}

static void *host_alloc_impl(size_t n)
{
    kernel_slot_t *s = current_slot_obj();
    if (n == 0 || s == NULL) return NULL;
    trap_phase_syscall_enter(s->inst);
    mdl_k1_trap_critical_enter(s->inst);
    void *res = NULL;
    for (int i = 0; i < KERNEL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] == NULL) {
            void *p = heap_caps_malloc(n, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
            if (p != NULL) s->allocs[i] = p;
            res = p;
            break;
        }
    }
    mdl_k1_trap_critical_exit(s->inst);
    trap_phase_syscall_exit(s->inst);
    return res;
}

static void host_free_impl(void *p)
{
    kernel_slot_t *s = current_slot_obj();
    if (p == NULL || s == NULL) return;
    trap_phase_syscall_enter(s->inst);
    mdl_k1_trap_critical_enter(s->inst);
    for (int i = 0; i < KERNEL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] == p) {
            heap_caps_free(p);
            s->allocs[i] = NULL;
            break;
        }
    }
    mdl_k1_trap_critical_exit(s->inst);
    trap_phase_syscall_exit(s->inst);
}

static uint32_t host_uptime_ms_impl(void)
{
    return now_uptime_ms();
}

static int host_atoi_impl(const char *s)
{
    if (s == NULL) return 0;
    return (int)strtol(s, NULL, 10);
}

static void host_watchdog_feed_impl(void)
{
    kernel_slot_t *s = current_slot_obj();
    if (s != NULL) {
        uint32_t now = now_uptime_ms();
        s->core.last_active_tick = now;
        mdl_k1_guard_feed(&s->guard, now);
    }
}

static uint32_t host_cycles_impl(void)
{
    return esp_cpu_get_cycle_count();
}

static bool ensure_i2c0(void)
{
    if (s_i2c0_bus != NULL) return true;
    i2c_master_bus_config_t cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = 0,
        .scl_io_num = 1,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    return (i2c_new_master_bus(&cfg, &s_i2c0_bus) == ESP_OK);
}

static int host_i2c_write_impl(int bus, int addr7, const void *data, uint32_t len)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    int rc = -1;
    if (bus == 0 && addr7 >= 0x08 && addr7 <= 0x77 && data != NULL && len > 0 && len <= 256 &&
        mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_I2C, (uint8_t)bus) && ensure_i2c0()) {
        i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 400000};
        i2c_master_dev_handle_t dev = NULL;
        if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) {
            rc = -3;
        } else {
            esp_err_t err = i2c_master_transmit(dev, (const uint8_t *)data, len, 50);
            i2c_master_bus_rm_device(dev);
            rc = (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
        }
    }
    trap_phase_syscall_exit(inst);
    return rc;
}

static int host_i2c_read_impl(int bus, int addr7, void *data, uint32_t len)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    int rc = -1;
    if (bus == 0 && addr7 >= 0x08 && addr7 <= 0x77 && data != NULL && len > 0 && len <= 256 &&
        mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_I2C, (uint8_t)bus) && ensure_i2c0()) {
        i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 400000};
        i2c_master_dev_handle_t dev = NULL;
        if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) {
            rc = -3;
        } else {
            esp_err_t err = i2c_master_receive(dev, (uint8_t *)data, len, 50);
            i2c_master_bus_rm_device(dev);
            rc = (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
        }
    }
    trap_phase_syscall_exit(inst);
    return rc;
}

static int host_i2c_write_read_impl(int bus, int addr7, const void *tx, uint32_t txlen, void *rx, uint32_t rxlen)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    trap_phase_syscall_enter(inst);
    int rc = -1;
    if (bus == 0 && addr7 >= 0x08 && addr7 <= 0x77 && tx != NULL && rx != NULL &&
        txlen > 0 && rxlen > 0 && txlen <= 256 && rxlen <= 256 &&
        mdl_kernel_inst_has_resource(inst, MDL_RES_KIND_I2C, (uint8_t)bus) && ensure_i2c0()) {
        i2c_device_config_t dcfg = {.dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = (uint16_t)addr7, .scl_speed_hz = 400000};
        i2c_master_dev_handle_t dev = NULL;
        if (i2c_master_bus_add_device(s_i2c0_bus, &dcfg, &dev) != ESP_OK) {
            rc = -3;
        } else {
            esp_err_t err = i2c_master_transmit_receive(dev, (const uint8_t *)tx, txlen, (uint8_t *)rx, rxlen, 50);
            i2c_master_bus_rm_device(dev);
            rc = (err == ESP_OK) ? 0 : ((err == ESP_ERR_TIMEOUT) ? -2 : -3);
        }
    }
    trap_phase_syscall_exit(inst);
    return rc;
}

static int host_uart_config_stub(int b, uint32_t r) { (void)b; (void)r; return -1; }
static int host_uart_write_stub(int b, const void *d, uint32_t l) { (void)b; (void)d; (void)l; return -1; }
static int host_uart_read_stub(int b, void *d, uint32_t l) { (void)b; (void)d; (void)l; return -1; }
static int host_uart_loop_stub(int b, int e) { (void)b; (void)e; return -1; }
static int host_adc_stub(int ch) { (void)ch; return -1; }
static int host_spi_cfg_stub(int b, int m, uint32_t h) { (void)b; (void)m; (void)h; return -1; }
static int host_spi_xfer_stub(int b, const void *t, void *r, uint32_t l) { (void)b; (void)t; (void)r; (void)l; return -1; }

/* ---- K2 Service Broker Host API Bridge (zero raw provider pointers exposed!) ---- */

static inline void svc_lock(void)
{
    mdl_kernel_host_lock_enter();
    if (s_svc_mtx) xSemaphoreTake(s_svc_mtx, portMAX_DELAY);
}
static inline void svc_unlock(void)
{
    if (s_svc_mtx) xSemaphoreGive(s_svc_mtx);
    mdl_kernel_host_lock_exit();
}

static int k2_register_svc(const char *name, uint16_t ver_major, uint16_t ver_minor,
                           mdl_svc_handler_t handler, void *ctx)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    bool is_staging = mdl_kernel_current_is_staging();
    svc_lock();
    int rc = mdl_svc_broker_register(inst, is_staging, name, ver_major, ver_minor, handler, ctx);
    svc_unlock();
    return rc;
}

static int k2_unregister_svc(const char *name)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_unregister(inst, name);
    svc_unlock();
    return rc;
}

static int k2_query_svc(const char *name, mdl_svc_info_t *out_info)
{
    svc_lock();
    int rc = mdl_svc_broker_query(name, out_info);
    svc_unlock();
    return rc;
}

static int k2_acquire_svc(const char *name, uint16_t req_major, uint16_t min_minor,
                          mdl_svc_handle_t *out_handle)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_acquire(inst, name, req_major, min_minor, out_handle);
    svc_unlock();
    return rc;
}

static int k2_release_svc(mdl_svc_handle_t handle)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_release(inst, handle);
    svc_unlock();
    return rc;
}

static void rpc_os_lock(void *ctx)
{
    (void)ctx;
    mdl_kernel_host_lock_enter();
    if (s_rpc_mtx) xSemaphoreTake(s_rpc_mtx, portMAX_DELAY);
}
static void rpc_os_unlock(void *ctx)
{
    (void)ctx;
    if (s_rpc_mtx) xSemaphoreGive(s_rpc_mtx);
    mdl_kernel_host_lock_exit();
}
static void rpc_os_reset_waiter(uint32_t slot_idx, void *ctx)
{
    (void)ctx;
    if (slot_idx < MDL_RPC_POOL_CAP && s_rpc_wait_sems[slot_idx] != NULL) {
        (void)xSemaphoreTake(s_rpc_wait_sems[slot_idx], 0);
    }
}
static void rpc_os_signal_waiter(uint32_t slot_idx, void *ctx)
{
    (void)ctx;
    if (slot_idx < MDL_RPC_POOL_CAP && s_rpc_wait_sems[slot_idx] != NULL) {
        xSemaphoreGive(s_rpc_wait_sems[slot_idx]);
    }
}

static int k2_dispatch_to_provider(mdl_inst_id_t caller_inst,
                                   mdl_inst_id_t provider_inst,
                                   mdl_svc_handler_t handler, void *handler_ctx,
                                   uint32_t opcode,
                                   const uint8_t *req, uint16_t req_len,
                                   uint8_t *resp, uint16_t resp_cap,
                                   uint16_t *out_resp_len,
                                   uint32_t timeout_ms, void *user_ctx)
{
    (void)user_ctx;
    if (!mdl_inst_is_valid(provider_inst)) {
        return MDL_SVC_ERR_PROVIDER_GONE;
    }
    if (mdl_inst_eq(caller_inst, provider_inst)) {
        return handler(opcode, req, req_len, resp, resp_cap, out_resp_len, handler_ctx);
    }

    kernel_slot_t *prov = NULL;
    if (!find_and_acquire_inst_wq(provider_inst, &prov)) {
        return MDL_SVC_ERR_PROVIDER_GONE;
    }

    uint32_t req_id = 0u;
    uint32_t pool_idx = 0u;
    int alloc_rc = mdl_rpc_pool_alloc(&s_rpc_pool, caller_inst, provider_inst,
                                      handler, handler_ctx, opcode,
                                      req, req_len, resp_cap,
                                      &req_id, &pool_idx);
    if (alloc_rc != MDL_SVC_OK) {
        mdl_wq_sender_release(&prov->wq_gate);
        return alloc_rc;
    }

    work_msg_t wmsg;
    memset(&wmsg, 0, sizeof(wmsg));
    wmsg.kind = WORK_SVC_CALL;
    wmsg.rpc_req_id = req_id;
    uint32_t wait_ms = (timeout_ms > 0u) ? timeout_ms : 1000u;

    /* Sender refcount is already pinned on prov->wq_gate before releasing svc_lock,
     * so prov & prov->work_q CANNOT be deleted until we release our refcount! */
    svc_unlock();

    kernel_slot_t *caller = current_slot_obj();
    if (caller != NULL) mdl_k1_guard_park(&caller->guard, now_uptime_ms(), wait_ms);

    /* Short-slice close-aware send loop (max 10 ms per slice): aborts promptly if CLOSING. */
    int send_res = -1;
    uint32_t elapsed = 0u;
    for (;;) {
        if (mdl_wq_is_closing(&prov->wq_gate)) {
            send_res = -2;
            break;
        }
        uint32_t rem = (wait_ms > elapsed) ? (wait_ms - elapsed) : 0u;
        uint32_t slice = (rem < 10u) ? rem : 10u;
        int s = wq_send_slice_freertos(prov->wq_gate.queue_handle, &wmsg, slice, NULL);
        if (s > 0) {
            send_res = 0;
            break;
        }
        if (s < 0) {
            send_res = -2;
            break;
        }
        if (rem == 0u || elapsed >= wait_ms) {
            send_res = -1;
            break;
        }
        elapsed += (slice > 0u) ? slice : 1u;
    }

    /* Release sender refcount BEFORE waiting for RPC reply so provider teardown is never blocked. */
    mdl_wq_sender_release(&prov->wq_gate);

    int rc = MDL_SVC_ERR_TIMEOUT;
    if (send_res == 0) {
        (void)xSemaphoreTake(s_rpc_wait_sems[pool_idx], pdMS_TO_TICKS(wait_ms));
        rc = mdl_rpc_pool_caller_finish(&s_rpc_pool, req_id, resp, resp_cap, out_resp_len);
    } else if (send_res == -2) {
        mdl_rpc_pool_abort_enqueue(&s_rpc_pool, req_id, false);
        rc = MDL_SVC_ERR_PROVIDER_GONE;
    } else {
        mdl_rpc_pool_abort_enqueue(&s_rpc_pool, req_id, true);
        rc = MDL_SVC_ERR_BUSY;
    }

    if (caller != NULL) mdl_k1_guard_unpark(&caller->guard, now_uptime_ms());
    svc_lock();
    return rc;
}

static int k2_call_svc(mdl_svc_handle_t handle, uint32_t opcode,
                       const void *req, uint16_t req_len,
                       void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                       uint32_t timeout_ms)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_call(inst, handle, opcode, req, req_len,
                                 resp, resp_cap, out_resp_len, timeout_ms);
    svc_unlock();
    return rc;
}

static int k2_declare_dep(const char *service_name, uint16_t req_major, uint16_t min_minor)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_declare_dep(inst, service_name, req_major, min_minor);
    svc_unlock();
    return rc;
}

static int k2_subscribe(const char *topic)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_subscribe(inst, topic);
    svc_unlock();
    return rc;
}

static int k2_unsubscribe(const char *topic)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_unsubscribe(inst, topic);
    svc_unlock();
    return rc;
}

static int k2_publish(const char *topic, uint32_t code, const void *data, uint16_t data_len)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_publish(inst, topic, code, data, data_len);
    svc_unlock();
    return rc;
}

static int k2_poll_event(mdl_svc_event_t *out_evt)
{
    mdl_inst_id_t inst = mdl_kernel_current_inst();
    svc_lock();
    int rc = mdl_svc_broker_poll_event(inst, out_evt);
    svc_unlock();
    return rc;
}

static const mdl_service_api_t s_svc_api = {
    .register_svc   = k2_register_svc,
    .unregister_svc = k2_unregister_svc,
    .query          = k2_query_svc,
    .acquire        = k2_acquire_svc,
    .release        = k2_release_svc,
    .call           = k2_call_svc,
    .declare_dep    = k2_declare_dep,
    .subscribe      = k2_subscribe,
    .unsubscribe    = k2_unsubscribe,
    .publish        = k2_publish,
    .poll_event     = k2_poll_event,
};

static mdl_host_kernel_ext_t s_host_api_ext = {
    .base = {
        .abi_ver        = HOST_API_ABI_VERSION,
        .log            = host_log_impl,
        .gpio_set       = host_gpio_set_impl,
        .gpio_get       = host_gpio_get_impl,
        .delay_ms       = host_delay_ms_impl,
        .alloc          = host_alloc_impl,
        .free           = host_free_impl,
        .uptime_ms      = host_uptime_ms_impl,
        .atoi           = host_atoi_impl,
        .watchdog_feed  = host_watchdog_feed_impl,
        .cycles         = host_cycles_impl,
        .i2c_write      = host_i2c_write_impl,
        .i2c_read       = host_i2c_read_impl,
        .i2c_write_read = host_i2c_write_read_impl,
        .uart_config    = host_uart_config_stub,
        .uart_write     = host_uart_write_stub,
        .uart_read      = host_uart_read_stub,
        .uart_loopback  = host_uart_loop_stub,
        .adc_read       = host_adc_stub,
        .adc_read_mv    = host_adc_stub,
        .spi_config     = host_spi_cfg_stub,
        .spi_transfer   = host_spi_xfer_stub,
    },
    .ext_magic   = MDL_KERNEL_EXT_MAGIC,
    .ext_version = MDL_KERNEL_EXT_VERSION,
    .svc         = &s_svc_api,
    .irq         = NULL,
    .bus         = NULL,
};
#define s_host_api (s_host_api_ext.base)

/* ---- Helpers & Per-Slot Resource Reclaim ---- */

static void set_err(char *buf, size_t cap, const char *msg)
{
    if (buf != NULL && cap > 0) {
        snprintf(buf, cap, "%s", msg ? msg : "error");
    }
}

static void record_fault_locked(int slot, const kernel_slot_t *s,
                                uint32_t mcause, uint32_t mepc, uint32_t mtval,
                                const char *reason)
{
    memset(&s_last_fault, 0, sizeof(s_last_fault));
    s_last_fault.valid = true;
    s_last_fault.slot = slot;
    if (s != NULL) {
        s_last_fault.generation = s->inst.generation;
        memcpy(s_last_fault.mod_name, s->core.name, sizeof(s_last_fault.mod_name) - 1u);
        if ((uintptr_t)mepc >= s->core.text_lo && (uintptr_t)mepc < s->core.text_hi) {
            s_last_fault.text_offset = (uint32_t)((uintptr_t)mepc - s->core.text_lo);
        } else {
            s_last_fault.text_offset = 0xFFFFFFFFu;
        }
    } else {
        s_last_fault.text_offset = 0xFFFFFFFFu;
    }
    s_last_fault.mcause = mcause;
    s_last_fault.mepc = mepc;
    s_last_fault.mtval = mtval;
    s_last_fault.uptime_ms = now_uptime_ms();
    snprintf(s_last_fault.reason, sizeof(s_last_fault.reason), "%s",
             (reason != NULL && reason[0] != '\0') ? reason : mdl_k1_mcause_name(mcause));
}

/*
 * K5.6-A Safe Worker & Work-Queue Shutdown Sequence:
 *   1. Flip wq_gate -> CLOSING (no new senders can enter).
 *   2. Wake queued RPC callers so they abort immediately.
 *   3. Wait until all in-flight senders drain to 0 (bounded by 10 ms send slice).
 *   4. Stop worker gracefully; if force_kill needed, wait until host_lock_depth == 0
 *      so we NEVER vTaskDelete() a task while it holds a host mutex!
 *   5. Destroy work_q ONLY after worker is stopped AND in_flight_senders == 0.
 * Returns true iff it is safe for the caller to free(s).
 */
static bool stop_worker_task(kernel_slot_t *s, bool force_kill)
{
    if (s == NULL) return true;

    mdl_wq_begin_close(&s->wq_gate);
    /* Wake queued RPC callers immediately while worker drains or stops. */
    (void)mdl_rpc_pool_cancel_provider(&s_rpc_pool, s->inst, s->guard.faulted, false);

    /* Wait for all in-flight senders holding a reference to work_q to exit cleanly. */
    bool senders_drained = mdl_wq_wait_senders_drained(&s->wq_gate, 250u);

    bool worker_stopped = true;
    TaskHandle_t dead_th = s->worker_task;
    if (s->worker_task != NULL) {
        if (!force_kill && s->work_q != NULL) {
            work_msg_t stop_msg = {.kind = WORK_STOP};
            s->stop_requested = true;
            (void)xQueueSend(s->work_q, &stop_msg, 0);
            for (int t = 0; t < 15 && s->worker_task != NULL; t++) {
                vTaskDelay(pdMS_TO_TICKS(5));
            }
        }
        if (s->worker_task != NULL) {
            /* NEVER delete a task while it still holds a host mutex! */
            if (mdl_wq_wait_host_locks_released(&s->wq_gate, 250u) == MDL_WQ_KILL_OK_SAFE) {
                TaskHandle_t th = s->worker_task;
                dead_th = th;
                s->worker_task = NULL;
                s->core.task_handle = NULL;
                vTaskDelete(th);
            } else {
                /* K5.7-C P0 safety: refuse blind vTaskDelete to prevent permanent
                 * host deadlock; keep trap binding, code, heap, queue, and slot pinned
                 * for DEFERRED_RECLAIM by Supervisor. */
                worker_stopped = false;
                record_fault_locked(s->inst.slot_id, s, 0xFFFF0003u, 0u, 0u,
                                    "host_lock_held_at_kill");
                mdl_kernel_puts("[kernel][DEFERRED_RECLAIM] worker still holds host lock; keeping code/heap/queue intact\r\n");
            }
        }
    }

    if (worker_stopped) {
        mdl_k1_trap_unbind_inst(s->inst, (void *)dead_th);
    }

    if (worker_stopped && senders_drained) {
        void *q_raw = NULL;
        if (mdl_wq_try_destroy(&s->wq_gate, &q_raw) && q_raw != NULL) {
            vQueueDelete((QueueHandle_t)q_raw);
        } else if (s->work_q != NULL && s->wq_gate.state == MDL_WQ_STATE_UNINIT) {
            vQueueDelete(s->work_q);
        }
        s->work_q = NULL;
        if (s->done_sem != NULL) {
            vSemaphoreDelete(s->done_sem);
            s->done_sem = NULL;
        }
        return true;
    }
    return false;
}

static void reclaim_slot_resources(kernel_slot_t *s, bool keep_fault_state);

static bool reclaim_op_try_stop(void *slot_obj, bool force_kill, void *ctx)
{
    (void)ctx;
    return stop_worker_task((kernel_slot_t *)slot_obj, force_kill);
}

static void reclaim_op_resources(void *slot_obj, bool keep_fault_state, void *ctx)
{
    (void)ctx;
    reclaim_slot_resources((kernel_slot_t *)slot_obj, keep_fault_state);
}

static void reclaim_op_free_slot(void *slot_obj, void *ctx)
{
    (void)ctx;
    free(slot_obj);
}

static mdl_reclaim_outcome_t retire_slot_with_ticket(kernel_slot_t *s,
                                                     mdl_reclaim_ticket_t ticket,
                                                     bool force_kill,
                                                     bool keep_fault_state,
                                                     bool free_obj)
{
    if (s == NULL) {
        mdl_reclaim_cancel_reserve(&s_reclaim_mgr, ticket);
        return MDL_RECLAIM_DONE_NOW;
    }
    return mdl_reclaim_retire_with_ticket(&s_reclaim_mgr,
                                          ticket,
                                          (void *)s,
                                          s->inst,
                                          s->core.name,
                                          force_kill,
                                          keep_fault_state,
                                          free_obj,
                                          now_uptime_ms());
}

static mdl_reclaim_outcome_t retire_slot_unified(kernel_slot_t *s,
                                                 bool force_kill,
                                                 bool keep_fault_state,
                                                 bool free_obj)
{
    return retire_slot_with_ticket(s, MDL_RECLAIM_TICKET_INVALID,
                                   force_kill, keep_fault_state, free_obj);
}

static void *slot_tbl_get_slot(uint32_t idx, void *ctx)
{
    (void)ctx;
    return (idx < MDL_KERNEL_MAX_SLOTS) ? (void *)s_slots[idx] : NULL;
}

static mdl_inst_id_t slot_tbl_get_inst(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const kernel_slot_t *)slot_obj)->inst;
}

static const char *slot_tbl_get_name(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const kernel_slot_t *)slot_obj)->core.name;
}

static bool slot_tbl_is_empty(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const kernel_slot_t *)slot_obj)->core.state == MDL_SLOT_EMPTY;
}

static bool slot_tbl_is_retire_pending(void *slot_obj, void *ctx)
{
    (void)ctx;
    return ((const kernel_slot_t *)slot_obj)->retire_pending;
}

static void slot_tbl_set_retire_pending(void *slot_obj, bool pending, void *ctx)
{
    (void)ctx;
    ((kernel_slot_t *)slot_obj)->retire_pending = pending;
}

static void slot_tbl_close_gate_only(void *slot_obj, void *ctx)
{
    (void)ctx;
    close_slot_gate_only((kernel_slot_t *)slot_obj);
}

static void slot_tbl_detach_slot(uint32_t idx, void *slot_obj, bool is_staging, void *ctx)
{
    (void)ctx;
    detach_slot_and_close_gate((int)idx, (kernel_slot_t *)slot_obj, is_staging);
}

static bool slot_tbl_has_staging_name(const char *name, void *ctx)
{
    (void)ctx;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        kernel_slot_t *s = s_staging_slots[i];
        if (s == NULL) continue;
        if (name == NULL || name[0] == '\0') return true;
        if (strncmp(s->core.name, name, MDL_NAME_MAX) == 0) return true;
    }
    return false;
}

static const mdl_slot_table_ops_t s_slot_table_ops = {
    .max_slots          = MDL_KERNEL_MAX_SLOTS,
    .get_slot           = slot_tbl_get_slot,
    .get_inst           = slot_tbl_get_inst,
    .get_name           = slot_tbl_get_name,
    .is_empty           = slot_tbl_is_empty,
    .is_retire_pending  = slot_tbl_is_retire_pending,
    .set_retire_pending = slot_tbl_set_retire_pending,
    .close_gate_only    = slot_tbl_close_gate_only,
    .detach_slot        = slot_tbl_detach_slot,
    .has_staging_name   = slot_tbl_has_staging_name,
    .ctx                = NULL,
};

static void reclaim_slot_resources(kernel_slot_t *s, bool keep_fault_state)
{
    if (s == NULL) return;
    mdl_inst_id_t inst = s->inst;

    /* K5.2: Cancel all in-flight RPCs involving this retired/faulted instance.
     * Note: stop_worker_task() has already completed before reclaim_slot_resources(),
     * so worker_stopped=true is guaranteed safe here. */
    (void)mdl_rpc_pool_cancel_caller(&s_rpc_pool, inst);
    (void)mdl_rpc_pool_cancel_provider(&s_rpc_pool, inst,
                                       keep_fault_state || s->guard.faulted, true);

    for (int i = 0; i < s_reclaim_hook_count; i++) {
        if (s_reclaim_hooks[i] != NULL) {
            s_reclaim_hooks[i](inst);
        }
    }
    if (s->is_staging) {
        mdl_bus_esp_rollback(inst);
    }

    svc_lock();
    if (s->is_staging) {
        mdl_svc_broker_rollback_instance(inst);
    } else if (keep_fault_state || s->guard.faulted) {
        mdl_svc_broker_on_inst_crash(inst);
    } else {
        mdl_svc_broker_on_inst_unload(inst);
    }
    svc_unlock();

    for (int i = 0; i < KERNEL_MAX_ALLOCS_PER_SLOT; i++) {
        if (s->allocs[i] != NULL) {
            heap_caps_free(s->allocs[i]);
            s->allocs[i] = NULL;
        }
    }
    /* Only reset a GPIO if NO newer committed instance in this slot now owns it! */
    kernel_slot_t *successor = (inst.slot_id >= 0 && inst.slot_id < MDL_KERNEL_MAX_SLOTS)
                                   ? s_slots[inst.slot_id]
                                   : NULL;
    for (uint8_t i = 0; i < s->core.res_count; i++) {
        if (s->core.res[i].kind == MDL_RES_KIND_GPIO) {
            int idx = (int)s->core.res[i].id;
            bool held_by_successor = false;
            if (successor != NULL && successor != s && successor->core.state == MDL_SLOT_RUNNING) {
                for (uint8_t j = 0; j < successor->core.res_count; j++) {
                    if (successor->core.res[j].kind == MDL_RES_KIND_GPIO &&
                        successor->core.res[j].id == (uint8_t)idx) {
                        held_by_successor = true;
                        break;
                    }
                }
            }
            if (!held_by_successor && idx >= 0 && idx < KERNEL_GPIO_WL_COUNT && !s_gpio_wl[idx].hard_owned) {
                gpio_reset_pin((gpio_num_t)s_gpio_wl[idx].gpio_num);
            }
        }
    }
    if (s->exec_block != NULL) {
        heap_caps_free(s->exec_block);
        s->exec_block = NULL;
        s->exec_block_size = 0;
    }
    s->core.res_count = 0;
    s->core.entry = NULL;
    s->core.cmd_entry = NULL;
    s->core.evt_entry = NULL;
    s->core.text_lo = 0;
    s->core.text_hi = 0;
    s->core.data_lo = 0;
    s->core.data_hi = 0;
    s->guard.reclaimed = true;

    if (!keep_fault_state) {
        memset(&s->core, 0, sizeof(s->core));
        s->core.state = MDL_SLOT_EMPTY;
        s->image_crc32 = 0;
        s->persisted = false;
        s->load_us = 0;
        s->dict_meta_len = 0;
        s->param_count = 0;
    } else {
        s->core.state = MDL_SLOT_FAULTED;
    }
}

/* ---- K1 Per-Module Worker Task & Fault Trampoline ---- */

static void k1_fault_trampoline(int slot, uint32_t generation,
                                uint32_t mcause, uint32_t mepc, uint32_t mtval)
{
    mdl_inst_id_t inst = {.slot_id = (int16_t)slot, .generation = generation};
    kernel_slot_t *s = find_inst_obj(inst);
    if (s != NULL) {
        mdl_k1_guard_mark_fault(&s->guard, mcause, mepc, mtval,
                                s->core.text_lo, s->core.text_hi, NULL);
        s->last_rc = -128;
        if (s->done_sem != NULL) {
            xSemaphoreGive(s->done_sem);
        }
        /* K5.2: Worker is immediately suspending in trampoline (will never touch RPC buffers again). */
        (void)mdl_rpc_pool_cancel_provider(&s_rpc_pool, inst, true, true);
        (void)mdl_rpc_pool_cancel_caller(&s_rpc_pool, inst);
    }
    for (;;) {
        vTaskSuspend(NULL);
    }
}

static void module_worker_task(void *arg)
{
    kernel_slot_t *s = (kernel_slot_t *)arg;
    vTaskSetThreadLocalStoragePointer(NULL, 0, (void *)s);
    mdl_k1_trap_bind_inst(s->inst, xTaskGetCurrentTaskHandle(),
                          s->core.text_lo, s->core.text_hi);

    work_msg_t msg;
    for (;;) {
        mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
        if (xQueueReceive(s->work_q, &msg, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        if (msg.kind == WORK_STOP || s->stop_requested) {
            break;
        }
        mdl_k1_guard_work_begin(&s->guard, now_uptime_ms());
        if (msg.kind == WORK_INIT) {
            mdl_k1_trap_set_phase(s->inst, MDL_PHASE_MODULE_CODE);
            s->last_rc = arch_call_privileged(s->core.entry, (void *)s->core.data_lo, &s_host_api);
            mdl_k1_trap_set_phase(s->inst, MDL_PHASE_IDLE);
            mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
            if (s->done_sem != NULL) xSemaphoreGive(s->done_sem);
        } else if (msg.kind == WORK_CMD) {
            const char *ptrs[KERNEL_CMD_ARGC_MAX];
            int n = (msg.argc < KERNEL_CMD_ARGC_MAX) ? msg.argc : KERNEL_CMD_ARGC_MAX;
            for (int i = 0; i < n; i++) ptrs[i] = msg.argv_copy[i];
            mdl_k1_trap_set_phase(s->inst, MDL_PHASE_MODULE_CODE);
            s->last_rc = arch_call_module3(s->core.cmd_entry, (void *)s->core.data_lo,
                                           &s_host_api, n, (const void *)ptrs);
            mdl_k1_trap_set_phase(s->inst, MDL_PHASE_IDLE);
            mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
            if (s->done_sem != NULL) xSemaphoreGive(s->done_sem);
        } else if (msg.kind == WORK_EVT) {
            if (s->core.evt_entry != NULL) {
                mdl_k1_trap_set_phase(s->inst, MDL_PHASE_MODULE_CODE);
                (void)arch_call_module2(s->core.evt_entry, (void *)s->core.data_lo,
                                        &s_host_api, &msg.evt);
                mdl_k1_trap_set_phase(s->inst, MDL_PHASE_IDLE);
                s->events_delivered++;
            }
            mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
        } else if (msg.kind == WORK_SVC_CALL && msg.rpc_req_id != 0u) {
            mdl_rpc_exec_view_t view;
            if (mdl_rpc_pool_provider_begin(&s_rpc_pool, msg.rpc_req_id, s->inst, &view)) {
                uint16_t out_len = 0u;
                mdl_k1_trap_set_phase(s->inst, MDL_PHASE_MODULE_CODE);
                int hrc = view.handler(view.opcode, view.req, view.req_len,
                                       view.resp, view.resp_cap, &out_len, view.handler_ctx);
                mdl_k1_trap_set_phase(s->inst, MDL_PHASE_IDLE);
                mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
                mdl_rpc_pool_provider_finish(&s_rpc_pool, view.req_id, hrc, out_len);
            } else {
                mdl_k1_guard_work_end(&s->guard, now_uptime_ms());
            }
        }
    }

    mdl_k1_trap_unbind_inst(s->inst, (void *)xTaskGetCurrentTaskHandle());
    s->worker_task = NULL;
    s->core.task_handle = NULL;
    vTaskDelete(NULL);
}

static bool start_worker_task(kernel_slot_t *s)
{
    s->work_q = xQueueCreate(KERNEL_WORK_Q_DEPTH, sizeof(work_msg_t));
    s->done_sem = xSemaphoreCreateBinary();
    if (s->work_q == NULL || s->done_sem == NULL) {
        (void)stop_worker_task(s, true);
        return false;
    }
    mdl_wq_os_ops_t wq_ops = {
        .lock     = wq_os_lock,
        .unlock   = wq_os_unlock,
        .sleep_ms = wq_os_sleep,
        .os_ctx   = NULL,
    };
    mdl_wq_gate_init(&s->wq_gate, (void *)s->work_q, &wq_ops);
    mdl_k1_guard_reset(&s->guard, MDL_K1_EXEC_TIMEOUT_MS);
    char tname[24];
    snprintf(tname, sizeof(tname), "mdl_s%u_g%u",
             (unsigned)((uint16_t)s->inst.slot_id & 0xFFu),
             (unsigned)(s->inst.generation & 0xFFu));
    BaseType_t ok = xTaskCreatePinnedToCore(
        module_worker_task,
        tname,
        KERNEL_WORKER_STACK_BYTES,
        s,
        KERNEL_WORKER_PRIO,
        &s->worker_task,
        (portNUM_PROCESSORS > 1) ? 1 : 0);
    if (ok != pdPASS || s->worker_task == NULL) {
        (void)stop_worker_task(s, true);
        return false;
    }
    s->core.task_handle = (void *)s->worker_task;
    return true;
}

static void supervisor_watchdog_task(void *arg)
{
    (void)arg;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(MDL_K1_SUPERVISOR_TICK_MS));
        uint32_t now = now_uptime_ms();
        rt_lock();
        /* K5.7-C / K5.8-A: Retry DEFERRED_RECLAIM entries first (may free capacity),
         * then retry any table-full in-slot retire_pending instances before watchdog checks. */
        uint32_t rec_n = mdl_reclaim_supervisor_tick(&s_reclaim_mgr, now);
        uint32_t in_slot_promoted = 0u;
        uint32_t in_slot_retained = 0u;
        uint32_t in_slot_done = mdl_reclaim_supervisor_retry_in_slot(
            &s_reclaim_mgr, &s_slot_table_ops, now, &in_slot_promoted, &in_slot_retained);
        if (rec_n > 0u || in_slot_done > 0u || in_slot_promoted > 0u) {
            char msg[128];
            snprintf(msg, sizeof(msg),
                     "[supervisor] deferred_reclaim: recovered=%" PRIu32
                     " in_slot_done=%" PRIu32 " promoted=%" PRIu32 " retained=%" PRIu32 "\r\n",
                     rec_n, in_slot_done, in_slot_promoted, in_slot_retained);
            mdl_kernel_puts(msg);
        }

        for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
            kernel_slot_t *s = s_slots[i];
            if (s == NULL || s->core.state == MDL_SLOT_EMPTY || s->retire_pending) continue;
            if (mdl_reclaim_is_deferred(&s_reclaim_mgr, s->inst)) continue;
            mdl_k1_action_t act = mdl_k1_supervisor_evaluate(&s->guard, now);
            if (act == MDL_K1_ACT_KILL_WATCHDOG) {
                mdl_k1_guard_mark_fault(&s->guard, 0xFFFF0001u, 0u, 0u,
                                        s->core.text_lo, s->core.text_hi, "watchdog_timeout");
                record_fault_locked(i, s, 0xFFFF0001u, 0u, 0u, "watchdog_timeout");
                s->last_rc = -129;
                if (s->done_sem != NULL) xSemaphoreGive(s->done_sem);
                mdl_reclaim_outcome_t ro = retire_slot_unified(s, true, true, false);
                char msg[144];
                if (ro == MDL_RECLAIM_DONE_NOW) {
                    snprintf(msg, sizeof(msg), "[supervisor] killed slot[%d] `%s` (watchdog_timeout)\r\n",
                             i, s->core.name);
                } else if (ro == MDL_RECLAIM_DEFERRED_PENDING) {
                    snprintf(msg, sizeof(msg),
                             "[supervisor] DEFERRED_RECLAIM slot[%d] `%s` (watchdog_timeout; worker alive)\r\n",
                             i, s->core.name);
                } else {
                    snprintf(msg, sizeof(msg),
                             "[supervisor] TABLE_FULL slot[%d] `%s` (watchdog_timeout; retained in slot for retry)\r\n",
                             i, s->core.name);
                }
                mdl_kernel_puts(msg);
            } else if (act == MDL_K1_ACT_RECLAIM_FAULTED) {
                record_fault_locked(i, s, s->guard.fault_mcause, s->guard.fault_mepc,
                                    s->guard.fault_mtval, s->guard.fault_reason);
                mdl_reclaim_outcome_t ro = retire_slot_unified(s, true, true, false);
                char msg[160];
                if (ro == MDL_RECLAIM_DONE_NOW) {
                    snprintf(msg, sizeof(msg),
                             "[supervisor] reclaimed faulted slot[%d] `%s` (%s mepc=0x%08" PRIX32 ")\r\n",
                             i, s->core.name, s->guard.fault_reason, s->guard.fault_mepc);
                } else if (ro == MDL_RECLAIM_DEFERRED_PENDING) {
                    snprintf(msg, sizeof(msg),
                             "[supervisor] DEFERRED_RECLAIM faulted slot[%d] `%s` (%s mepc=0x%08" PRIX32 ")\r\n",
                             i, s->core.name, s->guard.fault_reason, s->guard.fault_mepc);
                } else {
                    snprintf(msg, sizeof(msg),
                             "[supervisor] TABLE_FULL faulted slot[%d] `%s` (%s mepc=0x%08" PRIX32 "; retained in slot)\r\n",
                             i, s->core.name, s->guard.fault_reason, s->guard.fault_mepc);
                }
                mdl_kernel_puts(msg);
            }
        }
        rt_unlock();
    }
}

bool mdl_kernel_post_event(mdl_inst_id_t inst, const mdl_event_t *evt)
{
    if (evt == NULL || !mdl_inst_is_valid(inst)) return false;
    kernel_slot_t *s = NULL;
    if (!find_and_acquire_inst_wq(inst, &s)) {
        return false;
    }
    bool ok = false;
    if (s->core.evt_entry != NULL && !mdl_wq_is_closing(&s->wq_gate)) {
        work_msg_t msg = {.kind = WORK_EVT, .evt = *evt};
        if (xQueueSend((QueueHandle_t)s->wq_gate.queue_handle, &msg, 0) == pdTRUE) {
            ok = true;
        } else {
            s->events_dropped++;
        }
    }
    mdl_wq_sender_release(&s->wq_gate);
    return ok;
}

static void parse_dict_params(kernel_slot_t *s, const uint8_t *meta, uint16_t meta_len)
{
    s->dict_meta_len = 0;
    s->param_count = 0;
    if (meta == NULL || meta_len < sizeof(mdl_dict_meta_hdr_t) || meta_len > MDL_KERNEL_MAX_DICT_BYTES) {
        return;
    }
    mdl_dict_meta_hdr_t hdr;
    memcpy(&hdr, meta, sizeof(hdr));
    if (hdr.magic != MDL_DICT_META_MAGIC) return;
    memcpy(s->dict_meta, meta, meta_len);
    s->dict_meta_len = meta_len;

    size_t off = sizeof(mdl_dict_meta_hdr_t) + (size_t)hdr.tpl_arg_count * sizeof(int32_t);
    uint8_t pcnt = hdr.param_count;
    if (pcnt > MDL_KERNEL_MAX_PARAMS) pcnt = MDL_KERNEL_MAX_PARAMS;
    for (uint8_t i = 0; i < pcnt; i++) {
        if (off + sizeof(mdl_dict_param_def_t) > meta_len) break;
        mdl_dict_param_def_t pd;
        memcpy(&pd, meta + off, sizeof(pd));
        off += sizeof(mdl_dict_param_def_t);
        s->params[s->param_count].key_id     = pd.key_id;
        s->params[s->param_count].value_type = pd.value_type;
        s->params[s->param_count].flags      = pd.flags;
        s->params[s->param_count].min_val    = pd.min_val;
        s->params[s->param_count].max_val    = pd.max_val;
        s->params[s->param_count].value      = pd.default_val;
        s->param_count++;
    }
}

static bool check_resources(const mdl_res_t *res, uint32_t count, int exclude_slot,
                            char *err_buf, size_t err_cap)
{
    if (count > MDL_MAX_RES) {
        set_err(err_buf, err_cap, "resource claim count exceeds MDL_MAX_RES");
        return false;
    }
    for (uint32_t i = 0; i < count; i++) {
        if (res[i].kind == MDL_RES_KIND_NONE || res[i].kind > MDL_RES_KIND_MAX) {
            set_err(err_buf, err_cap, "malformed resource kind");
            return false;
        }
        if (res[i].kind == MDL_RES_KIND_GPIO) {
            int idx = (int)res[i].id;
            if (idx >= KERNEL_GPIO_WL_COUNT) {
                snprintf(err_buf, err_cap, "resource conflict: GPIO index %d not in whitelist", idx);
                return false;
            }
            if (s_gpio_wl[idx].hard_owned) {
                snprintf(err_buf, err_cap, "resource conflict: %s is HARD-owned by host", s_gpio_wl[idx].label);
                return false;
            }
        }
        for (int s = 0; s < MDL_KERNEL_MAX_SLOTS; s++) {
            if (s == exclude_slot || s_slots[s] == NULL || s_slots[s]->core.state != MDL_SLOT_RUNNING) continue;
            const module_t *other = &s_slots[s]->core;
            for (uint8_t j = 0; j < other->res_count; j++) {
                if (other->res[j].kind == res[i].kind && other->res[j].id == res[i].id) {
                    snprintf(err_buf, err_cap, "resource conflict: kind=%u id=%u already held by %s",
                             (unsigned)res[i].kind, (unsigned)res[i].id, other->name);
                    return false;
                }
            }
        }
    }
    return true;
}

void mdl_kernel_get_mem_snapshot(mdl_mem_snapshot_t *out)
{
    if (out == NULL) return;
    memset(out, 0, sizeof(*out));
    out->iram_exec_total   = heap_caps_get_total_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    out->iram_exec_free    = heap_caps_get_free_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    out->iram_exec_largest = heap_caps_get_largest_free_block(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    out->dram_total        = heap_caps_get_total_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    out->dram_free         = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    out->dram_largest      = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    out->dma_total         = heap_caps_get_total_size(MALLOC_CAP_DMA);
    out->dma_free          = heap_caps_get_free_size(MALLOC_CAP_DMA);
    out->dma_largest       = heap_caps_get_largest_free_block(MALLOC_CAP_DMA);
    out->psram_total       = esp_psram_is_initialized() ? esp_psram_get_size() : 0u;
    out->psram_free        = heap_caps_get_free_size(MALLOC_CAP_SPIRAM);
    out->psram_largest     = heap_caps_get_largest_free_block(MALLOC_CAP_SPIRAM);
    mdl_persist_stats(&out->flash_persist_total, &out->flash_persist_used);
    out->flash_persist_free = (out->flash_persist_total > out->flash_persist_used)
                                  ? (out->flash_persist_total - out->flash_persist_used)
                                  : 0u;
}

void mdl_kernel_get_boot_mem_snapshot(mdl_mem_snapshot_t *out)
{
    if (out != NULL) *out = s_boot_mem;
}

void mdl_kernel_get_last_fault(mdl_fault_record_t *out)
{
    if (out != NULL) *out = s_last_fault;
}

void mdl_kernel_clear_fault(void)
{
    memset(&s_last_fault, 0, sizeof(s_last_fault));
}

void mdl_kernel_init(void)
{
    if (s_rt_mtx == NULL) {
        s_rt_mtx = xSemaphoreCreateMutex();
    }
    if (s_svc_mtx == NULL) {
        s_svc_mtx = xSemaphoreCreateMutex();
    }
    if (s_rpc_mtx == NULL) {
        s_rpc_mtx = xSemaphoreCreateMutex();
    }
    for (uint32_t i = 0; i < MDL_RPC_POOL_CAP; i++) {
        if (s_rpc_wait_sems[i] == NULL) {
            s_rpc_wait_sems[i] = xSemaphoreCreateBinary();
        }
    }
    mdl_rpc_os_ops_t rpc_ops = {
        .lock          = rpc_os_lock,
        .unlock        = rpc_os_unlock,
        .reset_waiter  = rpc_os_reset_waiter,
        .signal_waiter = rpc_os_signal_waiter,
        .os_ctx        = NULL,
    };
    mdl_rpc_pool_init(&s_rpc_pool, &rpc_ops);
    mdl_reclaim_ops_t reclaim_ops = {
        .try_stop_and_drain = reclaim_op_try_stop,
        .reclaim_resources  = reclaim_op_resources,
        .free_slot_obj      = reclaim_op_free_slot,
        .ctx                = NULL,
    };
    mdl_reclaim_mgr_init(&s_reclaim_mgr, &reclaim_ops);
    memset(s_slots, 0, sizeof(s_slots));
    memset(s_staging_slots, 0, sizeof(s_staging_slots));
    s_next_inst_gen = 0u;
    memset(&s_last_fault, 0, sizeof(s_last_fault));
    mdl_svc_broker_ops_t svc_ops = {
        .dispatch_fn   = k2_dispatch_to_provider,
        .notify_evt_fn = NULL,
        .now_ms_fn     = now_uptime_ms,
        .user_ctx      = NULL,
    };
    mdl_svc_broker_init(&svc_ops);
    mdl_irq_esp_init();
    mdl_bus_esp_init();
    s_host_api_ext.irq = mdl_irq_esp_get_api();
    s_host_api_ext.bus = mdl_bus_esp_get_api();
    mdl_k1_trap_init(k1_fault_trampoline, k1_current_task_gen_iram);
    mdl_persist_init();
    if (s_supervisor_task == NULL) {
        xTaskCreatePinnedToCore(supervisor_watchdog_task, "mdl_sup", 3072, NULL,
                                KERNEL_SUPERVISOR_PRIO, &s_supervisor_task, 0);
    }
    mdl_kernel_get_mem_snapshot(&s_boot_mem);
}

bool mdl_kernel_load_image(const uint8_t *image, size_t len, bool persist,
                           char *err_buf, size_t err_cap)
{
    int64_t t0 = esp_timer_get_time();

    if (persist && !MDL_ALLOW_PERSIST_WRITE) {
        set_err(err_buf, err_cap, "persist write disabled in safe-boot mode (mdl_store is read-only)");
        return false;
    }

    if (image == NULL || len < sizeof(mdl_header_t)) {
        set_err(err_buf, err_cap, "image smaller than header");
        return false;
    }
    const mdl_header_t *hdr = (const mdl_header_t *)image;
    if (hdr->magic != MDL_MAGIC) {
        set_err(err_buf, err_cap, "bad magic (not an MDL0 image)");
        return false;
    }
    const uint8_t *payload = image + sizeof(mdl_header_t);
    size_t payload_len = len - sizeof(mdl_header_t);
    if (mdl_crc32(payload, payload_len) != hdr->crc32) {
        set_err(err_buf, err_cap, "crc32 mismatch");
        return false;
    }
    if (hdr->abi_ver != HOST_API_ABI_VERSION) {
        snprintf(err_buf, err_cap, "abi_ver mismatch: image v%u, host expects v%u",
                 (unsigned)hdr->abi_ver, (unsigned)HOST_API_ABI_VERSION);
        return false;
    }
    if (hdr->arch != (uint16_t)MDL_ARCH_RV32) {
        snprintf(err_buf, err_cap, "arch mismatch: image arch=%u, host expects RV32 (%u)",
                 (unsigned)hdr->arch, (unsigned)MDL_ARCH_RV32);
        return false;
    }

    size_t got_bytes = (size_t)hdr->got_count * 4u;
    size_t reloc_bytes = (size_t)hdr->reloc_count * sizeof(mdl_reloc_t);
    size_t res_bytes = (size_t)hdr->res_count * sizeof(mdl_res_t);
    if ((size_t)hdr->text_size + (size_t)hdr->data_size > payload_len ||
        (size_t)hdr->got_off + got_bytes > payload_len ||
        (size_t)hdr->reloc_off + reloc_bytes > payload_len ||
        (size_t)hdr->res_off + res_bytes > payload_len ||
        hdr->init_off >= hdr->text_size) {
        set_err(err_buf, err_cap, "malformed payload offsets");
        return false;
    }

    rt_lock();
    int target_idx = -1;
    bool replacing = false;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
            strncmp(s_slots[i]->core.name, hdr->name, MDL_NAME_MAX) == 0) {
            if (s_slots[i]->retire_pending) {
                snprintf(err_buf, err_cap,
                         "module `%s` is currently unloading (retire_pending); retry later",
                         hdr->name);
                rt_unlock();
                return false;
            }
            target_idx = i;
            replacing = true;
            break;
        }
    }
    if (target_idx < 0) {
        for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
            if (s_slots[i] == NULL && s_staging_slots[i] == NULL) {
                target_idx = i;
                break;
            }
        }
    }
    if (target_idx < 0) {
        rt_unlock();
        set_err(err_buf, err_cap, "registry full");
        return false;
    }

    if (hdr->cmd_off != 0u && hdr->cmd_name[0] != '\0') {
        for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
            if (i == target_idx || s_slots[i] == NULL || s_slots[i]->core.state != MDL_SLOT_RUNNING) continue;
            if (s_slots[i]->core.cmd_name[0] != '\0' &&
                strncmp(s_slots[i]->core.cmd_name, hdr->cmd_name, MDL_CMD_NAME_MAX) == 0) {
                snprintf(err_buf, err_cap, "command conflict: `%s` already owned by %s",
                         hdr->cmd_name, s_slots[i]->core.name);
                rt_unlock();
                return false;
            }
        }
    }

    const mdl_res_t *res_src = (const mdl_res_t *)(payload + hdr->res_off);
    if (!check_resources(res_src, hdr->res_count, target_idx, err_buf, err_cap)) {
        rt_unlock();
        return false;
    }

    size_t data_region_needed = got_bytes + (size_t)hdr->data_size + (size_t)hdr->bss_size;
    const mdl_reloc_t *reloc_src = (const mdl_reloc_t *)(payload + hdr->reloc_off);
    for (uint32_t i = 0; i < hdr->reloc_count; i++) {
        if ((size_t)reloc_src[i].got_offset + 4u > got_bytes + (size_t)hdr->data_size) {
            rt_unlock();
            set_err(err_buf, err_cap, "reloc out of bounds");
            return false;
        }
    }

    if (persist && !mdl_persist_can_fit(hdr->name, (uint32_t)len)) {
        uint32_t fp_tot = 0, fp_used = 0;
        mdl_persist_stats(&fp_tot, &fp_used);
        snprintf(err_buf, err_cap, "flash persist full: `%s` (%uB) does not fit (%u/%uB)",
                 hdr->name, (unsigned)len, (unsigned)fp_used, (unsigned)fp_tot);
        rt_unlock();
        return false;
    }

    if (s_staging_slots[target_idx] != NULL) {
        rt_unlock();
        set_err(err_buf, err_cap, "slot hot-swap already in progress");
        return false;
    }

    /*
     * K5.8-A Ownership Gate: Pre-reserve 1 DEFERRED_RECLAIM entry BEFORE any
     * irreversible state transition (worker creation, flash write, or commit).
     * Guarantees bounded, retryable ownership for staging (init_fail/persist_fail)
     * OR old_inst (hot-swap RETIRE_OLD) even if other slots fill the table while
     * module_init() runs with rt_lock released.
     */
    mdl_reclaim_ticket_t reclaim_ticket = MDL_RECLAIM_TICKET_INVALID;
    if (!mdl_reclaim_reserve(&s_reclaim_mgr, &reclaim_ticket)) {
        mdl_reclaim_note_overflow(&s_reclaim_mgr);
        rt_unlock();
        set_err(err_buf, err_cap,
                "load rejected (DEFERRED_RECLAIM table full): cannot guarantee rollback/retire ownership");
        return false;
    }

    size_t total_mem = (size_t)hdr->text_size + data_region_needed;
    size_t alloc_sz = (total_mem + 63u) & ~(size_t)63u;
    if (alloc_sz < 64u) alloc_sz = 64u;

    void *new_block = heap_caps_aligned_alloc(64, alloc_sz, MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL);
    if (new_block == NULL) {
        mdl_reclaim_cancel_reserve(&s_reclaim_mgr, reclaim_ticket);
        snprintf(err_buf, err_cap, "OOM: need %uB exec SRAM (largest=%uB)",
                 (unsigned)alloc_sz,
                 (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL));
        rt_unlock();
        return false;
    }

    kernel_slot_t *staging = alloc_slot_obj();
    if (staging == NULL) {
        heap_caps_free(new_block);
        mdl_reclaim_cancel_reserve(&s_reclaim_mgr, reclaim_ticket);
        rt_unlock();
        set_err(err_buf, err_cap, "OOM allocating descriptor");
        return false;
    }
    /* ---- TX Phase 1: PREPARE (old instance stays 100% live in s_slots[target_idx]) ---- */
    staging->inst.slot_id    = (int16_t)target_idx;
    staging->inst.generation = alloc_inst_generation();
    staging->is_staging      = true;
    staging->exec_block      = new_block;
    staging->exec_block_size = alloc_sz;
    staging->image_crc32     = hdr->crc32;
    staging->core.state      = MDL_SLOT_LOADED;
    staging->core.text_lo    = (uintptr_t)new_block;
    staging->core.text_hi    = staging->core.text_lo + hdr->text_size;
    staging->core.data_lo    = staging->core.text_hi;
    staging->core.data_hi    = staging->core.data_lo + data_region_needed;
    staging->core.entry      = (void *)(staging->core.text_lo + hdr->init_off);
    if (hdr->cmd_off != 0u && hdr->cmd_off < hdr->text_size) {
        staging->core.cmd_entry = (void *)(staging->core.text_lo + hdr->cmd_off);
        memcpy(staging->core.cmd_name, hdr->cmd_name, MDL_CMD_NAME_MAX);
        staging->core.cmd_name[MDL_CMD_NAME_MAX - 1] = '\0';
    }
    if (hdr->evt_off != 0u && hdr->evt_off < hdr->text_size) {
        staging->core.evt_entry = (void *)(staging->core.text_lo + hdr->evt_off);
    }
    memcpy(staging->core.name, hdr->name, MDL_NAME_MAX);
    staging->core.name[MDL_NAME_MAX - 1] = '\0';
    staging->core.res_count = (uint8_t)hdr->res_count;
    for (uint8_t i = 0; i < staging->core.res_count; i++) {
        staging->core.res[i] = res_src[i];
    }

    memcpy((void *)staging->core.text_lo, payload, hdr->text_size);
    if (got_bytes > 0) {
        memcpy((void *)staging->core.data_lo, payload + hdr->got_off, got_bytes);
    }
    if (hdr->data_size > 0) {
        memcpy((void *)(staging->core.data_lo + got_bytes),
               payload + hdr->text_size, hdr->data_size);
    }
    if (hdr->bss_size > 0) {
        memset((void *)(staging->core.data_lo + got_bytes + hdr->data_size), 0, hdr->bss_size);
    }

    arch_apply_relocs(&staging->core, reloc_src, hdr->reloc_count);
    arch_code_sync(new_block, alloc_sz);

    size_t tail_off = (size_t)hdr->res_off + res_bytes;
    if (tail_off + sizeof(mdl_dict_meta_hdr_t) <= payload_len) {
        uint16_t dm_magic = 0;
        memcpy(&dm_magic, payload + tail_off, 2);
        if (dm_magic == MDL_DICT_META_MAGIC) {
            size_t dm_len = payload_len - tail_off;
            if (dm_len <= MDL_KERNEL_MAX_DICT_BYTES) {
                parse_dict_params(staging, payload + tail_off, (uint16_t)dm_len);
            }
        }
    }

    if (!start_worker_task(staging)) {
        reclaim_slot_resources(staging, false);
        free(staging);
        mdl_reclaim_cancel_reserve(&s_reclaim_mgr, reclaim_ticket);
        rt_unlock();
        set_err(err_buf, err_cap, "failed to create module worker task");
        return false;
    }

    /* ---- TX Phase 2: INITIALIZE (keep old instance LIVE in s_slots[target_idx]!) ---- */
    kernel_slot_t *backup = replacing ? s_slots[target_idx] : NULL;
    s_staging_slots[target_idx] = staging;
    staging->core.state = MDL_SLOT_RUNNING;
    staging->core.last_active_tick = now_uptime_ms();

    /* Release management lock BEFORE waiting on module_init()! */
    rt_unlock();

    work_msg_t init_msg = {.kind = WORK_INIT};
    xQueueSend(staging->work_q, &init_msg, portMAX_DELAY);
    BaseType_t got_done = xSemaphoreTake(staging->done_sem, pdMS_TO_TICKS(MDL_K1_INIT_TIMEOUT_MS));

    rt_lock();
    /* Re-validate backup after reacquiring rt_lock (guard against concurrent unload). */
    kernel_slot_t *cur_backup = (replacing && backup != NULL && s_slots[target_idx] == backup)
                                    ? backup
                                    : NULL;
    mdl_inst_id_t cur_old_inst = (cur_backup != NULL) ? cur_backup->inst : MDL_INST_INVALID;

    bool init_failed = (got_done != pdTRUE) || staging->guard.faulted || (staging->last_rc < 0);
    if (init_failed) {
        /* ---- TX ROLLBACK: tear down ONLY staging (new_inst); old_inst untouched! ---- */
        if (got_done != pdTRUE) {
            record_fault_locked(target_idx, staging, 0xFFFF0002u, 0u, 0u, "init_timeout");
            snprintf(err_buf, err_cap, "module_init() timed out after %ums; rolled back",
                     (unsigned)MDL_K1_INIT_TIMEOUT_MS);
        } else if (staging->guard.faulted) {
            record_fault_locked(target_idx, staging, staging->guard.fault_mcause,
                                staging->guard.fault_mepc, staging->guard.fault_mtval,
                                staging->guard.fault_reason);
            snprintf(err_buf, err_cap, "module_init() faulted (%s mepc=0x%08" PRIX32 "); rolled back",
                     staging->guard.fault_reason, staging->guard.fault_mepc);
        } else if (cur_backup != NULL) {
            snprintf(err_buf, err_cap, "module_init() returned %d; rolled back to `%s`",
                     staging->last_rc, cur_backup->core.name);
        } else {
            snprintf(err_buf, err_cap, "module_init() returned %d; load aborted", staging->last_rc);
        }
        detach_slot_and_close_gate(target_idx, staging, true);
        mdl_reclaim_outcome_t ro = retire_slot_with_ticket(staging, reclaim_ticket, true, false, true);
        if (ro == MDL_RECLAIM_DEFERRED_PENDING) {
            mdl_kernel_puts("[kernel][DEFERRED_RECLAIM] init_fail staging queued for supervisor reclaim\r\n");
        } else if (ro == MDL_RECLAIM_TABLE_FULL) {
            mdl_kernel_puts("[kernel][TABLE_FULL] unexpected init_fail reclaim overflow\r\n");
        }
        rt_unlock();
        return false;
    }

    if (persist) {
        if (!mdl_persist_save(image, (uint32_t)len)) {
            /* ---- TX ROLLBACK on persist failure: old_inst stays 100% live! ---- */
            detach_slot_and_close_gate(target_idx, staging, true);
            mdl_reclaim_outcome_t ro = retire_slot_with_ticket(staging, reclaim_ticket, false, false, true);
            rt_unlock();
            if (ro == MDL_RECLAIM_DONE_NOW) {
                set_err(err_buf, err_cap, "flash persist save failed; rolled back");
            } else if (ro == MDL_RECLAIM_DEFERRED_PENDING) {
                set_err(err_buf, err_cap, "flash persist save failed; staging in DEFERRED_RECLAIM");
            } else {
                set_err(err_buf, err_cap, "flash persist save failed; staging reclaim TABLE_FULL");
            }
            return false;
        }
        staging->persisted = true;
    }

    /* ---- TX Phase 3: COMMIT (atomic promotion of new_inst & service/bus ownership flip) ---- */
    portENTER_CRITICAL(&s_wq_mux);
    s_slots[target_idx] = staging;
    s_staging_slots[target_idx] = NULL;
    staging->is_staging = false;
    if (cur_backup != NULL && cur_backup->wq_gate.state == MDL_WQ_STATE_OPEN) {
        cur_backup->wq_gate.state = MDL_WQ_STATE_CLOSING;
    }
    portEXIT_CRITICAL(&s_wq_mux);

    mdl_bus_esp_commit(cur_old_inst, staging->inst);

    svc_lock();
    mdl_svc_broker_commit_instance(cur_old_inst, staging->inst);
    svc_unlock();

    /* ---- TX Phase 4: RETIRE_OLD (strictly scoped to old_inst; NEVER touches new_inst!) ---- */
    if (cur_backup != NULL) {
        mdl_reclaim_outcome_t ro = retire_slot_with_ticket(cur_backup, reclaim_ticket, false, false, true);
        if (ro == MDL_RECLAIM_DEFERRED_PENDING) {
            mdl_kernel_puts("[kernel][DEFERRED_RECLAIM] hot-swap old instance queued for supervisor reclaim\r\n");
        } else if (ro == MDL_RECLAIM_TABLE_FULL) {
            mdl_kernel_puts("[kernel][TABLE_FULL] unexpected hot-swap old instance reclaim overflow\r\n");
        }
    } else {
        mdl_reclaim_cancel_reserve(&s_reclaim_mgr, reclaim_ticket);
    }

    staging->load_us = (uint32_t)(esp_timer_get_time() - t0);
    rt_unlock();
    return true;
}

static bool persist_op_has_named(const char *name, void *ctx)
{
    (void)ctx;
    return mdl_persist_has_name(name);
}

#if MDL_ALLOW_PERSIST_WRITE
static bool persist_op_remove_named(const char *name, void *ctx)
{
    (void)ctx;
    return mdl_persist_remove(name);
}

static bool persist_op_forget_all(void *ctx)
{
    (void)ctx;
    return mdl_persist_forget();
}

static void persist_op_clear_flags(const char *name, void *ctx)
{
    (void)ctx;
    if (name == NULL || name[0] == '\0') {
        for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
            if (s_slots[i] != NULL) s_slots[i]->persisted = false;
        }
    } else {
        for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
            if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
                strncmp(s_slots[i]->core.name, name, MDL_NAME_MAX) == 0) {
                s_slots[i]->persisted = false;
            }
        }
    }
}
#endif

static const mdl_persist_ops_t s_persist_ops = {
    .persist_write_allowed = (MDL_ALLOW_PERSIST_WRITE != 0),
    .has_persisted_named   = persist_op_has_named,
#if MDL_ALLOW_PERSIST_WRITE
    .remove_named          = persist_op_remove_named,
    .forget_all            = persist_op_forget_all,
    .clear_persisted_flags = persist_op_clear_flags,
#else
    .remove_named          = NULL,
    .forget_all            = NULL,
    .clear_persisted_flags = NULL,
#endif
    .ctx                   = NULL,
};

bool mdl_kernel_unload_ex(const char *name, bool forget_flag,
                          mdl_unload_forget_report_t *out_report,
                          char *err_buf, size_t err_cap)
{
    mdl_unload_forget_report_t rep;
    rt_lock();
    uint32_t now = now_uptime_ms();
    mdl_unload_forget_status_t st = mdl_reclaim_unload_and_forget(
        &s_reclaim_mgr, &s_slot_table_ops, &s_persist_ops,
        name, forget_flag, now, &rep);
    rt_unlock();

    if (out_report != NULL) {
        *out_report = rep;
    }

    const char *label = (name != NULL && name[0] != '\0') ? name : "*";
    switch (st) {
    case MDL_UF_OK:
    case MDL_UF_OK_PERSIST_ONLY_FORGOTTEN:
        return true;
    case MDL_UF_ERR_SAFE_BOOT_READ_ONLY:
        snprintf(err_buf, err_cap,
                 "persist write disabled (SAFE_BOOT read-only); unload+forget refused");
        return false;
    case MDL_UF_ERR_RAM_DEFERRED_PENDING:
        snprintf(err_buf, err_cap,
                 "unload deferred (DEFERRED_RECLAIM): `%s` worker still active%s",
                 label, forget_flag ? "; flash persisted copy preserved" : "; queued for supervisor");
        return false;
    case MDL_UF_ERR_RAM_RETAINED_TABLE_FULL:
        snprintf(err_buf, err_cap,
                 "unload deferred in-slot (DEFERRED_RECLAIM table full): `%s` worker still active%s",
                 label, forget_flag ? "; flash persisted copy preserved" : "; retained in slot for supervisor retry");
        return false;
    case MDL_UF_ERR_RAM_ALREADY_DEFERRED:
        snprintf(err_buf, err_cap,
                 "unload still pending (DEFERRED_RECLAIM): `%s` worker still active%s",
                 label, forget_flag ? "; flash persisted copy preserved" : "");
        return false;
    case MDL_UF_ERR_RAM_ALL_INCOMPLETE:
        snprintf(err_buf, err_cap,
                 "unload incomplete: %" PRIu32 " pending in DEFERRED_RECLAIM, %" PRIu32
                 " retained in slot (table_full)%s",
                 rep.ram_all_report.total_pending, rep.ram_all_report.total_retained,
                 forget_flag ? "; flash persisted store preserved" : "");
        return false;
    case MDL_UF_ERR_NOT_FOUND:
        snprintf(err_buf, err_cap,
                 forget_flag ? "no loaded or persisted module named `%s`"
                             : "no loaded module named `%s`",
                 label);
        return false;
    case MDL_UF_ERR_PERSIST_ERASE_FAILED:
        snprintf(err_buf, err_cap,
                 "flash forget failed for `%s` (RAM: %s)",
                 label,
                 (rep.ram_named_result == MDL_UNLOAD_NOT_FOUND && name != NULL && name[0] != '\0')
                     ? "not loaded"
                     : "unloaded");
        return false;
    case MDL_UF_ERR_INVALID_ARG:
    default:
        snprintf(err_buf, err_cap, "unload invalid state");
        return false;
    }
}

bool mdl_kernel_unload(const char *name, char *err_buf, size_t err_cap)
{
    return mdl_kernel_unload_ex(name, false, NULL, err_buf, err_cap);
}

bool mdl_kernel_forget(const char *name)
{
#if !MDL_ALLOW_PERSIST_WRITE
    (void)name;
    return false;
#else
    rt_lock();
    bool ok = false;
    if (name == NULL || name[0] == '\0') {
        ok = mdl_persist_forget();
        if (ok) {
            for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
                if (s_slots[i] != NULL) s_slots[i]->persisted = false;
            }
        }
    } else {
        ok = mdl_persist_remove(name);
        if (ok) {
            for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
                if (s_slots[i] != NULL && s_slots[i]->core.state != MDL_SLOT_EMPTY &&
                    strncmp(s_slots[i]->core.name, name, MDL_NAME_MAX) == 0) {
                    s_slots[i]->persisted = false;
                }
            }
        }
    }
    rt_unlock();
    return ok;
#endif
}

void mdl_kernel_restore_persisted(void)
{
    uint32_t cnt = mdl_persist_count();
#if !MDL_ALLOW_AUTO_RESTORE
    char msg[160];
    snprintf(msg, sizeof(msg),
             "[safe_boot] auto-restore disabled; %" PRIu32
             " persisted module(s) in mdl_store preserved read-only (not executed)\r\n",
             cnt);
    mdl_kernel_puts(msg);
    for (uint32_t i = 0; i < cnt; i++) {
        mdl_persist_entry_info_t pinfo;
        if (mdl_persist_read_info(i, &pinfo)) {
            snprintf(msg, sizeof(msg),
                     "  [mdl_store RO] #%u name=%s bytes=%" PRIu32 " crc32=0x%08" PRIX32 "\r\n",
                     (unsigned)i, pinfo.name, pinfo.stored_bytes, pinfo.crc32);
            mdl_kernel_puts(msg);
        }
    }
    return;
#else
    if (cnt == 0u) return;

    uint8_t *buf = (uint8_t *)heap_caps_malloc(MDL_PERSIST_BANK_SIZE, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (buf == NULL) buf = (uint8_t *)malloc(MDL_PERSIST_BANK_SIZE);
    if (buf == NULL) return;

    for (uint32_t i = 0; i < cnt; i++) {
        uint32_t len = mdl_persist_read(i, buf, MDL_PERSIST_BANK_SIZE);
        if (len == 0u) continue;
        char err[96] = {0};
        if (mdl_kernel_load_image(buf, len, false, err, sizeof(err))) {
            const mdl_header_t *h = (const mdl_header_t *)buf;
            rt_lock();
            for (int s = 0; s < MDL_KERNEL_MAX_SLOTS; s++) {
                if (s_slots[s] != NULL && s_slots[s]->core.state != MDL_SLOT_EMPTY &&
                    strncmp(s_slots[s]->core.name, h->name, MDL_NAME_MAX) == 0) {
                    s_slots[s]->persisted = true;
                    break;
                }
            }
            rt_unlock();
            char line[80];
            snprintf(line, sizeof(line), "[kernel] restored persisted MDL: %s\r\n", h->name);
            mdl_kernel_puts(line);
        } else {
            char line[160];
            snprintf(line, sizeof(line), "[kernel] skipped persisted MDL #%u: %s\r\n",
                     (unsigned)i, err);
            mdl_kernel_puts(line);
        }
    }
    free(buf);
#endif
}

int mdl_kernel_run_command(int argc, char **argv, int *out_ret)
{
    if (argc < 1 || argv == NULL || argv[0] == NULL) return -1;

    rt_lock();
    mdl_inst_id_t target_inst = MDL_INST_INVALID;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        kernel_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state == MDL_SLOT_RUNNING && s->core.cmd_entry != NULL &&
            s->work_q != NULL && strcmp(s->core.cmd_name, argv[0]) == 0) {
            target_inst = s->inst;
            break;
        }
    }
    kernel_slot_t *target = NULL;
    if (!mdl_inst_is_valid(target_inst) || !find_and_acquire_inst_wq(target_inst, &target)) {
        rt_unlock();
        return -1;
    }

    work_msg_t msg;
    memset(&msg, 0, sizeof(msg));
    msg.kind = WORK_CMD;
    msg.argc = (argc < KERNEL_CMD_ARGC_MAX) ? argc : KERNEL_CMD_ARGC_MAX;
    for (int i = 0; i < msg.argc; i++) {
        snprintf(msg.argv_copy[i], KERNEL_CMD_ARG_LEN, "%s", argv[i] ? argv[i] : "");
    }
    SemaphoreHandle_t sem = target->done_sem;
    /* Drain stale completion token and dispatch OUTSIDE s_rt_mtx while holding sender refcount! */
    xSemaphoreTake(sem, 0);
    rt_unlock();

    int sent = -1;
    for (uint32_t waited = 0u; waited < 100u; waited += 10u) {
        if (mdl_wq_is_closing(&target->wq_gate)) {
            sent = -2;
            break;
        }
        if (xQueueSend((QueueHandle_t)target->wq_gate.queue_handle, &msg, pdMS_TO_TICKS(10)) == pdTRUE) {
            sent = 0;
            break;
        }
    }
    if (sent != 0) {
        mdl_wq_sender_release(&target->wq_gate);
        if (out_ret != NULL) *out_ret = (sent == -2) ? -127 : -126;
        return 0;
    }

    /* Wait in bounded slices so closing/unload wakes us promptly instead of hanging on deleted sem. */
    int rc = -129;
    uint32_t total_wait = MDL_K1_EXEC_TIMEOUT_MS + 500u;
    for (uint32_t waited = 0u; waited < total_wait; waited += 20u) {
        if (xSemaphoreTake(sem, pdMS_TO_TICKS(20)) == pdTRUE) {
            rc = target->last_rc;
            break;
        }
        if (mdl_wq_is_closing(&target->wq_gate)) {
            rc = target->guard.faulted ? -128 : -127;
            break;
        }
    }
    mdl_wq_sender_release(&target->wq_gate);
    if (out_ret != NULL) *out_ret = rc;
    return 0;
}

bool mdl_kernel_param_get(const char *mod_name, uint16_t key_id, int32_t *out_val,
                          char *err_buf, size_t err_cap)
{
    rt_lock();
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        kernel_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY && !s->retire_pending &&
            strncmp(s->core.name, mod_name, MDL_NAME_MAX) == 0) {
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (s->params[p].key_id == key_id) {
                    if (out_val) *out_val = s->params[p].value;
                    rt_unlock();
                    return true;
                }
            }
            rt_unlock();
            snprintf(err_buf, err_cap, "param key %u not declared by `%s`", (unsigned)key_id, mod_name);
            return false;
        }
    }
    rt_unlock();
    snprintf(err_buf, err_cap, "module `%s` not loaded", mod_name);
    return false;
}

bool mdl_kernel_param_set(const char *mod_name, uint16_t key_id, int32_t val,
                          char *err_buf, size_t err_cap)
{
    rt_lock();
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        kernel_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY && !s->retire_pending &&
            strncmp(s->core.name, mod_name, MDL_NAME_MAX) == 0) {
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (s->params[p].key_id == key_id) {
                    if ((s->params[p].flags & MDL_DICT_PFLAG_WRITABLE) == 0u) {
                        rt_unlock();
                        snprintf(err_buf, err_cap, "param key %u is read-only", (unsigned)key_id);
                        return false;
                    }
                    if (val < s->params[p].min_val || val > s->params[p].max_val) {
                        rt_unlock();
                        snprintf(err_buf, err_cap, "value %" PRId32 " out of range [%" PRId32 ", %" PRId32 "]",
                                 val, s->params[p].min_val, s->params[p].max_val);
                        return false;
                    }
                    s->params[p].value = val;
                    rt_unlock();
                    return true;
                }
            }
            rt_unlock();
            snprintf(err_buf, err_cap, "param key %u not declared by `%s`", (unsigned)key_id, mod_name);
            return false;
        }
    }
    rt_unlock();
    snprintf(err_buf, err_cap, "module `%s` not loaded", mod_name);
    return false;
}

static const char *state_str(mdl_slot_state_t st)
{
    switch (st) {
    case MDL_SLOT_EMPTY:   return "EMPTY";
    case MDL_SLOT_LOADED:  return "LOADED";
    case MDL_SLOT_RUNNING: return "RUNNING";
    case MDL_SLOT_FAULTED: return "FAULTED";
    }
    return "UNKNOWN";
}

void mdl_kernel_print_mem(void)
{
    mdl_mem_snapshot_t m;
    mdl_kernel_get_mem_snapshot(&m);
    char line[160];
    snprintf(line, sizeof(line),
             "iram_exec: free=%uB largest=%uB total=%uB (boot_free=%uB boot_largest=%uB)\r\n",
             (unsigned)m.iram_exec_free, (unsigned)m.iram_exec_largest, (unsigned)m.iram_exec_total,
             (unsigned)s_boot_mem.iram_exec_free, (unsigned)s_boot_mem.iram_exec_largest);
    mdl_kernel_puts(line);
    snprintf(line, sizeof(line),
             "dram: free=%uB largest=%uB total=%uB | dma: free=%uB largest=%uB\r\n",
             (unsigned)m.dram_free, (unsigned)m.dram_largest, (unsigned)m.dram_total,
             (unsigned)m.dma_free, (unsigned)m.dma_largest);
    mdl_kernel_puts(line);
    snprintf(line, sizeof(line),
             "psram: free=%uB largest=%uB total=%uB | flash_persist: free=%" PRIu32 "B used=%" PRIu32 "B total=%" PRIu32 "B\r\n",
             (unsigned)m.psram_free, (unsigned)m.psram_largest, (unsigned)m.psram_total,
             m.flash_persist_free, m.flash_persist_used, m.flash_persist_total);
    mdl_kernel_puts(line);
}

void mdl_kernel_print_json(const mdl_hb_snapshot_t *hb)
{
    char buf[512];
    mdl_mem_snapshot_t m;
    mdl_kernel_get_mem_snapshot(&m);

    const esp_app_desc_t *app_desc = esp_app_get_description();
    char sha_hex[MDL_APP_ELF_SHA256_BUF_SIZE] = {0};
    if (app_desc != NULL) {
        (void)mdl_format_elf_sha256_prefix16(
            (const volatile uint8_t *)app_desc->app_elf_sha256,
            sizeof(app_desc->app_elf_sha256),
            sha_hex, sizeof(sha_hex));
    }

    snprintf(buf, sizeof(buf),
             "{\"abi\":%u,\"arch\":%u,\"board\":%u,\"build\":\"esp32s31-kernel-v1\","
             "\"kernel_profile\":\"%s\","
             "\"safe_boot\":%s,\"auto_restore\":%s,\"persist_write\":%s,"
             "\"isolation_model\":\"trusted-native-plugin: per-task+hw-stack-guard+4way-trap-classify+watchdog (NO PMP write-isolation)\","
             "\"named_unload\":true,\"app_elf_sha256\":\"%s\",\"uptime_ms\":%" PRIu32 ","
             "\"max_slots\":%d,\"stored\":%" PRIu32 ",",
             (unsigned)HOST_API_ABI_VERSION, (unsigned)MDL_ARCH_RV32,
             (unsigned)MDL_DICT_BOARD_ESP32S31,
             MDL_IS_SAFE_BOOT ? "k5-safe-boot" : "k5-microkernel",
             MDL_IS_SAFE_BOOT ? "true" : "false",
             MDL_ALLOW_AUTO_RESTORE ? "true" : "false",
             MDL_ALLOW_PERSIST_WRITE ? "true" : "false",
             sha_hex, now_uptime_ms(),
             MDL_KERNEL_MAX_SLOTS, mdl_persist_count());
    mdl_kernel_puts(buf);

    if (hb != NULL) {
        snprintf(buf, sizeof(buf),
                 "\"heartbeat_1khz\":{\"ticks\":%" PRIu32 ",\"min_us\":%" PRId64
                 ",\"max_us\":%" PRId64 ",\"over_1100us\":%" PRIu32 "},",
                 hb->ticks, hb->min_dt_us, hb->max_dt_us, hb->over_1100us);
        mdl_kernel_puts(buf);
    }

    snprintf(buf, sizeof(buf),
             "\"arena\":{\"free\":%u,\"largest\":%u},"
             "\"boot_memory\":{\"iram_exec_free\":%u,\"iram_exec_largest\":%u,\"dram_free\":%u,\"psram_free\":%u},"
             "\"memory_regions\":{"
             "\"iram\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},"
             "\"dram\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},",
             (unsigned)m.iram_exec_free, (unsigned)m.iram_exec_largest,
             (unsigned)s_boot_mem.iram_exec_free, (unsigned)s_boot_mem.iram_exec_largest,
             (unsigned)s_boot_mem.dram_free, (unsigned)s_boot_mem.psram_free,
             (unsigned)m.iram_exec_total, (unsigned)(m.iram_exec_total > m.iram_exec_free ? m.iram_exec_total - m.iram_exec_free : 0u),
             (unsigned)m.iram_exec_free, (unsigned)m.iram_exec_largest,
             (unsigned)m.dram_total, (unsigned)(m.dram_total > m.dram_free ? m.dram_total - m.dram_free : 0u),
             (unsigned)m.dram_free, (unsigned)m.dram_largest);
    mdl_kernel_puts(buf);

    snprintf(buf, sizeof(buf),
             "\"dma\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},"
             "\"psram\":{\"total_bytes\":%u,\"used_bytes\":%u,\"free_bytes\":%u,\"largest_block_bytes\":%u},"
             "\"flash_persist\":{\"total_bytes\":%" PRIu32 ",\"used_bytes\":%" PRIu32
             ",\"free_bytes\":%" PRIu32 ",\"largest_block_bytes\":%" PRIu32 "}},",
             (unsigned)m.dma_total, (unsigned)(m.dma_total > m.dma_free ? m.dma_total - m.dma_free : 0u),
             (unsigned)m.dma_free, (unsigned)m.dma_largest,
             (unsigned)m.psram_total, (unsigned)(m.psram_total > m.psram_free ? m.psram_total - m.psram_free : 0u),
             (unsigned)m.psram_free, (unsigned)m.psram_largest,
             m.flash_persist_total, m.flash_persist_used, m.flash_persist_free, m.flash_persist_free);
    mdl_kernel_puts(buf);

    rt_lock();
    mdl_kernel_puts("\"slots\":[");
    int printed_slots = 0;
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        const kernel_slot_t *s = s_slots[i];
        if (s == NULL || s->core.state == MDL_SLOT_EMPTY) continue;
        if (printed_slots != 0) mdl_kernel_puts(",");
        printed_slots++;
        snprintf(buf, sizeof(buf),
                 "{\"i\":%d,\"state\":\"%s\",\"name\":\"%s\",\"cmd\":\"%s\",\"text\":%" PRIu32
                 ",\"alloc_bytes\":%u,\"crc32\":\"0x%08" PRIX32 "\",\"persisted\":%s,\"load_us\":%" PRIu32
                 ",\"claims\":%u,\"task_active\":%s,\"retire_pending\":%s,\"events\":{\"delivered\":%" PRIu32 ",\"lost\":%" PRIu32 "}",
                 i, state_str(s->core.state), s->core.name, s->core.cmd_name,
                 (uint32_t)s->core.text_lo, (unsigned)s->exec_block_size, s->image_crc32,
                 s->persisted ? "true" : "false", s->load_us, (unsigned)s->core.res_count,
                 (s->worker_task != NULL) ? "true" : "false",
                 s->retire_pending ? "true" : "false",
                 s->events_delivered, s->events_dropped);
        mdl_kernel_puts(buf);
        if (s->dict_meta_len > 0) {
            mdl_kernel_puts(",\"dict_meta_hex\":\"");
            for (uint16_t k = 0; k < s->dict_meta_len; k++) {
                snprintf(buf, sizeof(buf), "%02x", s->dict_meta[k]);
                mdl_kernel_puts(buf);
            }
            mdl_kernel_puts("\"");
        }
        if (s->param_count > 0) {
            mdl_kernel_puts(",\"params\":{");
            for (uint8_t p = 0; p < s->param_count; p++) {
                if (p != 0) mdl_kernel_puts(",");
                snprintf(buf, sizeof(buf), "\"%u\":%" PRId32,
                         (unsigned)s->params[p].key_id, s->params[p].value);
                mdl_kernel_puts(buf);
            }
            mdl_kernel_puts("}");
        }
        mdl_kernel_puts("}");
    }
    rt_unlock();

    mdl_kernel_puts("],\"persisted_modules\":[");
    uint32_t pcnt = mdl_persist_count();
    uint32_t p_printed = 0;
    for (uint32_t i = 0; i < pcnt; i++) {
        mdl_persist_entry_info_t pinfo;
        if (!mdl_persist_read_info(i, &pinfo)) continue;
        if (p_printed != 0u) mdl_kernel_puts(",");
        p_printed++;
        snprintf(buf, sizeof(buf),
                 "{\"name\":\"%s\",\"stored_bytes\":%" PRIu32 ",\"crc32\":\"0x%08" PRIX32 "\"}",
                 pinfo.name, pinfo.stored_bytes, pinfo.crc32);
        mdl_kernel_puts(buf);
    }
    int pb = -1;
    uint32_t pseq = 0, pcnt_b = 0;
    mdl_persist_bank_info(&pb, &pseq, &pcnt_b);
    snprintf(buf, sizeof(buf),
             "],\"persist_bank\":{\"active_bank\":%d,\"seq\":%" PRIu32 ",\"count\":%" PRIu32 "},\"services\":[",
             pb, pseq, pcnt_b);
    mdl_kernel_puts(buf);

    mdl_svc_info_t svcs[MDL_SVC_MAX_SERVICES];
    svc_lock();
    int n_svc = mdl_svc_broker_list(svcs, MDL_SVC_MAX_SERVICES);
    svc_unlock();
    for (int i = 0; i < n_svc; i++) {
        if (i != 0) mdl_kernel_puts(",");
        snprintf(buf, sizeof(buf),
                 "{\"name\":\"%.23s\",\"ver\":\"%u.%u\",\"gen\":%u,\"slot\":%d}",
                 svcs[i].name, (unsigned)svcs[i].ver_major, (unsigned)svcs[i].ver_minor,
                 (unsigned)svcs[i].generation, (int)svcs[i].provider_slot);
        mdl_kernel_puts(buf);
    }
    mdl_kernel_puts("]");

    mdl_rpc_pool_stats_t rstats;
    mdl_rpc_pool_get_stats(&s_rpc_pool, &rstats);
    snprintf(buf, sizeof(buf),
             ",\"rpc_pool\":{\"cap\":%" PRIu32 ",\"in_use\":%" PRIu32
             ",\"hwm\":%" PRIu32 ",\"total\":%" PRIu32 ",\"late\":%" PRIu32
             ",\"exhausted\":%" PRIu32 "}",
             rstats.capacity, rstats.in_use, rstats.high_watermark,
             rstats.total_alloc, rstats.late_responses, rstats.pool_exhausted);
    mdl_kernel_puts(buf);

    mdl_reclaim_stats_t dstats;
    mdl_deferred_entry_t ditems[4];
    uint32_t in_slot_retiring = 0u;
    rt_lock();
    mdl_reclaim_get_stats(&s_reclaim_mgr, &dstats);
    uint32_t dn = mdl_reclaim_list_deferred(&s_reclaim_mgr, ditems, 4u);
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->retire_pending) {
            in_slot_retiring++;
        }
    }
    rt_unlock();
    snprintf(buf, sizeof(buf),
             ",\"deferred_reclaim\":{\"cap\":%" PRIu32 ",\"pending\":%" PRIu32
             ",\"reserved\":%" PRIu32 ",\"in_slot_retiring\":%" PRIu32
             ",\"total\":%" PRIu32 ",\"recovered\":%" PRIu32 ",\"overflows\":%" PRIu32 ",\"items\":[",
             dstats.capacity, dstats.pending, dstats.reserved, in_slot_retiring,
             dstats.total_deferred, dstats.total_recovered, dstats.table_overflows);
    mdl_kernel_puts(buf);
    for (uint32_t i = 0; i < dn; i++) {
        if (i != 0u) mdl_kernel_puts(",");
        snprintf(buf, sizeof(buf),
                 "{\"name\":\"%.15s\",\"slot\":%d,\"gen\":%" PRIu32 ",\"retries\":%" PRIu32 "}",
                 ditems[i].mod_name, (int)ditems[i].inst.slot_id,
                 ditems[i].inst.generation, ditems[i].retry_count);
        mdl_kernel_puts(buf);
    }
    mdl_kernel_puts("]}");

    if (s_last_fault.valid) {
        snprintf(buf, sizeof(buf),
                 ",\"fault\":{\"slot\":%d,\"module\":\"%s\",\"mcause\":%" PRIu32
                 ",\"mepc\":\"0x%08" PRIX32 "\",\"mtval\":\"0x%08" PRIX32
                 "\",\"text_offset\":%" PRIu32 ",\"uptime_ms\":%" PRIu32 ",\"reason\":\"%s\"}}\r\n",
                 s_last_fault.slot, s_last_fault.mod_name, s_last_fault.mcause,
                 s_last_fault.mepc, s_last_fault.mtval, s_last_fault.text_offset,
                 s_last_fault.uptime_ms, s_last_fault.reason);
        mdl_kernel_puts(buf);
    } else {
        mdl_kernel_puts(",\"fault\":null}\r\n");
    }
}

void mdl_kernel_print_slots(void)
{
    char line[192];
    int used = 0;
    rt_lock();
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        const kernel_slot_t *s = s_slots[i];
        if (s != NULL && s->core.state != MDL_SLOT_EMPTY) {
            used++;
            snprintf(line, sizeof(line),
                     "slot[%d] %-16s state=%-7s task=%d cmd=%-12s text=0x%08" PRIx32 " alloc=%uB\r\n",
                     i, s->core.name, state_str(s->core.state),
                     (s->worker_task != NULL) ? 1 : 0,
                     s->core.cmd_name[0] ? s->core.cmd_name : "-",
                     (uint32_t)s->core.text_lo, (unsigned)s->exec_block_size);
            mdl_kernel_puts(line);
        }
    }
    rt_unlock();
    mdl_reclaim_stats_t dstats;
    uint32_t in_slot_retiring = 0u;
    rt_lock();
    mdl_reclaim_get_stats(&s_reclaim_mgr, &dstats);
    for (int i = 0; i < MDL_KERNEL_MAX_SLOTS; i++) {
        if (s_slots[i] != NULL && s_slots[i]->retire_pending) {
            in_slot_retiring++;
        }
    }
    rt_unlock();
    uint32_t fp_tot = 0, fp_used = 0;
    mdl_persist_stats(&fp_tot, &fp_used);
    snprintf(line, sizeof(line),
             "%d active modules | deferred_reclaim=%" PRIu32 "/%" PRIu32 " (in_slot_retiring=%" PRIu32 ") | Flash: %" PRIu32 "/%" PRIu32 "B (%" PRIu32 " persisted)\r\n",
             used, dstats.pending, dstats.capacity, in_slot_retiring, fp_used, fp_tot, mdl_persist_count());
    mdl_kernel_puts(line);
}

void mdl_kernel_print_services(void)
{
    mdl_svc_info_t svcs[MDL_SVC_MAX_SERVICES];
    svc_lock();
    int n = mdl_svc_broker_list(svcs, MDL_SVC_MAX_SERVICES);
    svc_unlock();
    char line[128];
    for (int i = 0; i < n; i++) {
        snprintf(line, sizeof(line), "svc %-24.23s v%u.%u gen=%u provider=slot[%d]\r\n",
                 svcs[i].name, (unsigned)svcs[i].ver_major, (unsigned)svcs[i].ver_minor,
                 (unsigned)svcs[i].generation, (int)svcs[i].provider_slot);
        mdl_kernel_puts(line);
    }
    snprintf(line, sizeof(line), "%d active services\r\n", n);
    mdl_kernel_puts(line);
}

uint8_t mdl_kernel_slot0_state(void)
{
    return (s_slots[0] != NULL) ? (uint8_t)s_slots[0]->core.state : (uint8_t)MDL_SLOT_EMPTY;
}
