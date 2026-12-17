#ifndef MDL_RUNTIME_ESP_H
#define MDL_RUNTIME_ESP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "mdl_format.h"

#define ESP_MDL_MAX_SLOTS      32
#define ESP_MDL_MAX_DICT_BYTES 192
#define ESP_MDL_MAX_PARAMS     8

typedef struct {
    uint32_t ticks;
    int64_t  min_dt_us;
    int64_t  max_dt_us;
    uint32_t over_1100us;
} esp_hb_snapshot_t;

void esp_mdl_runtime_init(void);
void esp_mdl_set_console_writer(void (*writer)(const char *data, size_t len));
void esp_mdl_puts(const char *s);

/* Load or atomically hot-replace a module (with rollback on init failure). */
bool esp_mdl_load_image(const uint8_t *image, size_t len, bool persist,
                        char *err_buf, size_t err_cap);
/* Unload one module by name, or all modules if name == NULL or name[0] == '\0'. */
bool esp_mdl_unload(const char *name, char *err_buf, size_t err_cap);
/* Remove one persisted module from Flash, or wipe all if name == NULL or empty. */
bool esp_mdl_forget(const char *name);
/* Boot-time restore of persisted module set. */
void esp_mdl_restore_persisted(void);
/* Invoke a loaded module's console command. Returns 0 if dispatched, -1 if not found. */
int esp_mdl_run_command(int argc, char **argv, int *out_ret);
/* Runtime parameter hot-get / hot-set (<=10 ms). */
bool esp_mdl_param_get(const char *mod_name, uint16_t key_id, int32_t *out_val,
                       char *err_buf, size_t err_cap);
bool esp_mdl_param_set(const char *mod_name, uint16_t key_id, int32_t val,
                       char *err_buf, size_t err_cap);
bool esp_mdl_param_set_raw(const char *mod_name, uint16_t key_id, int32_t val,
                           char *err_buf, size_t err_cap);
/* Emit single-line machine-parseable JSON device snapshot (zero-cache inspect). */
void esp_mdl_print_json(const esp_hb_snapshot_t *hb);
void esp_mdl_print_slots(void);
/* Slot 0 status for MDLC CMD_STATUS. */
uint8_t esp_mdl_slot0_state(void);

#endif /* MDL_RUNTIME_ESP_H */
