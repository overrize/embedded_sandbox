#ifndef MDL_PERSIST_ESP_H
#define MDL_PERSIST_ESP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Flash persistence capacity is governed strictly by physical bank bytes
 * (128 KiB active + 128 KiB ping-pong backup = 256 KiB mdl_store partition),
 * NOT by an artificial module count limit. */
#define MDL_PERSIST_BANK_SIZE (128u * 1024u)

typedef struct {
    char     name[16];
    uint32_t stored_bytes;
    uint32_t crc32;
} mdl_persist_entry_info_t;

void mdl_persist_init(void);
uint32_t mdl_persist_count(void);
/* Copies entry i into caller buffer; returns byte length or 0 if invalid. */
uint32_t mdl_persist_read(uint32_t idx, uint8_t *dst, size_t dst_cap);
/* Read metadata (name, stored_bytes, crc32) for entry idx directly from Flash. */
bool mdl_persist_read_info(uint32_t idx, mdl_persist_entry_info_t *out);
/* Read-only existence check by module name (never writes/erases Flash). */
bool mdl_persist_has_name(const char *name);
/* Pre-flight physical byte-capacity check before committing in RAM (prevents split-brain). */
bool mdl_persist_can_fit(const char *name, uint32_t len);
/* Add or replace by image name using dual-bank atomic flip. */
bool mdl_persist_save(const uint8_t *image, uint32_t len);
/* Remove a single persisted image by name using dual-bank atomic flip. */
bool mdl_persist_remove(const char *name);
/* Erase both bank headers. */
bool mdl_persist_forget(void);
/* Enumerate persisted module metadata directly from Flash (zero-cache inspect). */
uint32_t mdl_persist_list(mdl_persist_entry_info_t *out, uint32_t max_out);
/* Stats for DEVICE_DESCRIBE / json. */
void mdl_persist_stats(uint32_t *total_bytes, uint32_t *used_bytes);
void mdl_persist_bank_info(int *active_bank, uint32_t *active_seq, uint32_t *count);
/* Controlled HIL fault-injection: corrupt active bank CRC in NOR Flash to test dual-bank fallback. */
bool mdl_persist_corrupt_active_bank(void);

#endif /* MDL_PERSIST_ESP_H */
