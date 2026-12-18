#ifndef MDL_KERNEL_RT_H
#define MDL_KERNEL_RT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "mdl_format.h"
#include "mdl_instance.h"
#include "mdl_reclaim_mgr.h"

#define MDL_KERNEL_MAX_SLOTS      32
#define MDL_KERNEL_MAX_DICT_BYTES 256
#define MDL_KERNEL_MAX_PARAMS     16

typedef struct {
    uint32_t ticks;
    int64_t  min_dt_us;
    int64_t  max_dt_us;
    uint32_t over_1100us;
} mdl_hb_snapshot_t;

typedef struct {
    bool     valid;
    int      slot;
    uint32_t generation;
    char     mod_name[16];
    uint32_t mcause;
    uint32_t mepc;
    uint32_t mtval;
    uint32_t text_offset;
    uint32_t uptime_ms;
    char     reason[48];
} mdl_fault_record_t;

typedef struct {
    size_t   iram_exec_total;
    size_t   iram_exec_free;
    size_t   iram_exec_largest;
    size_t   dram_total;
    size_t   dram_free;
    size_t   dram_largest;
    size_t   dma_total;
    size_t   dma_free;
    size_t   dma_largest;
    size_t   psram_total;
    size_t   psram_free;
    size_t   psram_largest;
    uint32_t flash_persist_total;
    uint32_t flash_persist_used;
    uint32_t flash_persist_free;
} mdl_mem_snapshot_t;

typedef void (*mdl_inst_reclaim_hook_t)(mdl_inst_id_t inst);

void mdl_kernel_init(void);
void mdl_kernel_set_console_writer(void (*writer)(const char *data, size_t len));
void mdl_kernel_puts(const char *s);
void mdl_kernel_register_reclaim_hook(mdl_inst_reclaim_hook_t hook);

/* Query current caller instance identity from inside a module worker task. */
mdl_inst_id_t mdl_kernel_current_inst(void);
bool mdl_kernel_current_is_staging(void);
bool mdl_kernel_inst_has_resource(mdl_inst_id_t inst, uint8_t kind, uint8_t id);
bool mdl_kernel_inst_is_running(mdl_inst_id_t inst);

/* K5.6-A: Track host mutex nesting on the current module worker task so a
 * forced kill NEVER deletes a task while it still holds a host lock. */
void mdl_kernel_host_lock_enter(void);
void mdl_kernel_host_lock_exit(void);

/* Post an event to an exact module instance's independent worker task. */
bool mdl_kernel_post_event(mdl_inst_id_t inst, const mdl_event_t *evt);

bool mdl_kernel_load_image(const uint8_t *image, size_t len, bool persist,
                           char *err_buf, size_t err_cap);
bool mdl_kernel_unload(const char *name, char *err_buf, size_t err_cap);
bool mdl_kernel_unload_ex(const char *name, bool forget_flag,
                          mdl_unload_forget_report_t *out_report,
                          char *err_buf, size_t err_cap);
bool mdl_kernel_forget(const char *name);
void mdl_kernel_restore_persisted(void);

int  mdl_kernel_run_command(int argc, char **argv, int *out_ret);
bool mdl_kernel_param_get(const char *mod_name, uint16_t key_id, int32_t *out_val,
                          char *err_buf, size_t err_cap);
bool mdl_kernel_param_set(const char *mod_name, uint16_t key_id, int32_t val,
                          char *err_buf, size_t err_cap);

void mdl_kernel_get_mem_snapshot(mdl_mem_snapshot_t *out);
void mdl_kernel_get_boot_mem_snapshot(mdl_mem_snapshot_t *out);
void mdl_kernel_get_last_fault(mdl_fault_record_t *out);
void mdl_kernel_clear_fault(void);

void mdl_kernel_print_json(const mdl_hb_snapshot_t *hb);
void mdl_kernel_print_slots(void);
void mdl_kernel_print_mem(void);
void mdl_kernel_print_services(void);
uint8_t mdl_kernel_slot0_state(void);

#endif /* MDL_KERNEL_RT_H */
