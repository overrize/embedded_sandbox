#include "mdl_persist_esp.h"

#include <stdlib.h>
#include <string.h>
#include "crc32.h"
#include "esp_heap_caps.h"
#include "esp_partition.h"
#include "mdl_format.h"
#include "sdkconfig.h"

#if defined(CONFIG_MDL_SAFE_BOOT) || !defined(CONFIG_MDL_PERSIST_WRITE)
#define MDL_PERSIST_READ_ONLY 1
#else
#define MDL_PERSIST_READ_ONLY 0
#endif

#define BANK_MAGIC 0x3142444Du /* 'MDB1' */
#define FLASH_SECTOR_SIZE 4096u

typedef struct {
    uint32_t magic;
    uint32_t seq;
    uint32_t count;
    uint32_t data_len;
    uint32_t crc32;
} bank_hdr_t;

typedef struct {
    uint32_t len;
} entry_hdr_t;

static const esp_partition_t *s_part = NULL;
static int s_active_bank = -1;
static uint32_t s_active_seq = 0;
static uint32_t s_active_count = 0;
static uint32_t s_active_used = 0;

static void *alloc_stage_buf(size_t sz)
{
    void *p = heap_caps_malloc(sz, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p != NULL) {
        return p;
    }
    return malloc(sz);
}

static uint32_t bank_offset(int bank)
{
    return (bank == 0) ? 0u : MDL_PERSIST_BANK_SIZE;
}

static uint32_t align_sector(uint32_t bytes)
{
    uint32_t aligned = (bytes + (FLASH_SECTOR_SIZE - 1u)) & ~(FLASH_SECTOR_SIZE - 1u);
    if (aligned < FLASH_SECTOR_SIZE) {
        aligned = FLASH_SECTOR_SIZE;
    }
    if (aligned > MDL_PERSIST_BANK_SIZE) {
        aligned = MDL_PERSIST_BANK_SIZE;
    }
    return aligned;
}

static bool validate_bank(int bank, bank_hdr_t *out_hdr)
{
    if (s_part == NULL) {
        return false;
    }
    bank_hdr_t hdr;
    if (esp_partition_read(s_part, bank_offset(bank), &hdr, sizeof(hdr)) != ESP_OK) {
        return false;
    }
    if (hdr.magic != BANK_MAGIC ||
        hdr.data_len > (MDL_PERSIST_BANK_SIZE - sizeof(bank_hdr_t)) ||
        hdr.count > (MDL_PERSIST_BANK_SIZE / sizeof(mdl_header_t))) {
        return false;
    }
    if (hdr.data_len == 0u) {
        if (hdr.count != 0u) {
            return false;
        }
        if (hdr.crc32 != mdl_crc32(NULL, 0u)) {
            return false;
        }
        *out_hdr = hdr;
        return true;
    }
    uint8_t *buf = (uint8_t *)alloc_stage_buf(hdr.data_len);
    if (buf == NULL) {
        return false;
    }
    bool ok = false;
    if (esp_partition_read(s_part, bank_offset(bank) + sizeof(bank_hdr_t), buf, hdr.data_len) == ESP_OK) {
        if (mdl_crc32(buf, hdr.data_len) == hdr.crc32) {
            ok = true;
            *out_hdr = hdr;
        }
    }
    free(buf);
    return ok;
}

void mdl_persist_init(void)
{
    s_part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, "mdl_store");
    s_active_bank = -1;
    s_active_seq = 0;
    s_active_count = 0;
    s_active_used = 0;
    if (s_part == NULL || s_part->size < MDL_PERSIST_BANK_SIZE * 2u) {
        return;
    }

    bank_hdr_t h0 = {0}, h1 = {0};
    bool ok0 = validate_bank(0, &h0);
    bool ok1 = validate_bank(1, &h1);

    if (ok0 && ok1) {
        if ((int32_t)(h1.seq - h0.seq) > 0) {
            s_active_bank = 1;
            s_active_seq = h1.seq;
            s_active_count = h1.count;
            s_active_used = (h1.count == 0u) ? 0u : ((uint32_t)sizeof(bank_hdr_t) + h1.data_len);
        } else {
            s_active_bank = 0;
            s_active_seq = h0.seq;
            s_active_count = h0.count;
            s_active_used = (h0.count == 0u) ? 0u : ((uint32_t)sizeof(bank_hdr_t) + h0.data_len);
        }
    } else if (ok0) {
        s_active_bank = 0;
        s_active_seq = h0.seq;
        s_active_count = h0.count;
        s_active_used = (h0.count == 0u) ? 0u : ((uint32_t)sizeof(bank_hdr_t) + h0.data_len);
    } else if (ok1) {
        s_active_bank = 1;
        s_active_seq = h1.seq;
        s_active_count = h1.count;
        s_active_used = (h1.count == 0u) ? 0u : ((uint32_t)sizeof(bank_hdr_t) + h1.data_len);
    }
}

uint32_t mdl_persist_count(void)
{
    return (s_active_bank < 0) ? 0u : s_active_count;
}

uint32_t mdl_persist_read(uint32_t idx, uint8_t *dst, size_t dst_cap)
{
    if (s_active_bank < 0 || idx >= s_active_count || s_part == NULL) {
        return 0u;
    }
    uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
    for (uint32_t i = 0; i <= idx; i++) {
        entry_hdr_t eh;
        if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
            return 0u;
        }
        pos += (uint32_t)sizeof(eh);
        if (i == idx) {
            if (eh.len == 0u || eh.len > dst_cap) {
                return 0u;
            }
            if (esp_partition_read(s_part, pos, dst, eh.len) != ESP_OK) {
                return 0u;
            }
            return eh.len;
        }
        pos += (eh.len + 3u) & ~3u;
    }
    return 0u;
}

bool mdl_persist_read_info(uint32_t idx, mdl_persist_entry_info_t *out)
{
    if (out == NULL || s_active_bank < 0 || idx >= s_active_count || s_part == NULL) {
        return false;
    }
    uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
    for (uint32_t i = 0; i <= idx; i++) {
        entry_hdr_t eh;
        if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
            return false;
        }
        pos += (uint32_t)sizeof(eh);
        if (i == idx) {
            if (eh.len < sizeof(mdl_header_t)) {
                return false;
            }
            mdl_header_t mh;
            if (esp_partition_read(s_part, pos, &mh, sizeof(mh)) != ESP_OK) {
                return false;
            }
            memset(out, 0, sizeof(*out));
            memcpy(out->name, mh.name, sizeof(out->name) - 1u);
            out->stored_bytes = eh.len;
            out->crc32 = mh.crc32;
            return true;
        }
        pos += (eh.len + 3u) & ~3u;
    }
    return false;
}

uint32_t mdl_persist_list(mdl_persist_entry_info_t *out, uint32_t max_out)
{
    if (out == NULL || max_out == 0u || s_active_bank < 0 || s_part == NULL) {
        return 0u;
    }
    uint32_t n = 0;
    uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
    for (uint32_t i = 0; i < s_active_count && n < max_out; i++) {
        entry_hdr_t eh;
        if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
            break;
        }
        pos += (uint32_t)sizeof(eh);
        if (eh.len >= sizeof(mdl_header_t)) {
            mdl_header_t mh;
            if (esp_partition_read(s_part, pos, &mh, sizeof(mh)) == ESP_OK) {
                memset(&out[n], 0, sizeof(out[n]));
                memcpy(out[n].name, mh.name, sizeof(out[n].name) - 1u);
                out[n].stored_bytes = eh.len;
                out[n].crc32 = mh.crc32;
                n++;
            }
        }
        pos += (eh.len + 3u) & ~3u;
    }
    return n;
}

bool mdl_persist_can_fit(const char *name, uint32_t len)
{
    if (s_part == NULL || s_part->size < MDL_PERSIST_BANK_SIZE * 2u ||
        name == NULL || len < sizeof(mdl_header_t)) {
        return false;
    }
    uint32_t data_pos = (uint32_t)sizeof(bank_hdr_t);
    uint32_t new_count = 0;

    if (s_active_bank >= 0) {
        uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
        for (uint32_t i = 0; i < s_active_count; i++) {
            entry_hdr_t eh;
            if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
                return false;
            }
            pos += (uint32_t)sizeof(eh);
            if (eh.len >= sizeof(mdl_header_t)) {
                mdl_header_t mh;
                if (esp_partition_read(s_part, pos, &mh, sizeof(mh)) != ESP_OK) {
                    return false;
                }
                if (strncmp(mh.name, name, MDL_NAME_MAX) != 0) {
                    uint32_t aligned_len = (eh.len + 3u) & ~3u;
                    data_pos += (uint32_t)sizeof(entry_hdr_t) + aligned_len;
                    new_count++;
                }
            }
            pos += (eh.len + 3u) & ~3u;
        }
    }

    uint32_t new_aligned = (len + 3u) & ~3u;
    (void)new_count;
    if (data_pos + (uint32_t)sizeof(entry_hdr_t) + new_aligned > MDL_PERSIST_BANK_SIZE) {
        return false;
    }
    return true;
}

bool mdl_persist_save(const uint8_t *image, uint32_t len)
{
#if MDL_PERSIST_READ_ONLY
    (void)image; (void)len;
    return false;
#else
    if (s_part == NULL || s_part->size < MDL_PERSIST_BANK_SIZE * 2u ||
        image == NULL || len < sizeof(mdl_header_t)) {
        return false;
    }
    const mdl_header_t *new_hdr = (const mdl_header_t *)image;
    uint8_t *stage = (uint8_t *)alloc_stage_buf(MDL_PERSIST_BANK_SIZE);
    if (stage == NULL) {
        return false;
    }
    memset(stage, 0xFF, MDL_PERSIST_BANK_SIZE);

    uint32_t data_pos = (uint32_t)sizeof(bank_hdr_t);
    uint32_t new_count = 0;

    /* Copy existing entries whose name differs from new_hdr->name */
    if (s_active_bank >= 0) {
        uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
        for (uint32_t i = 0; i < s_active_count; i++) {
            entry_hdr_t eh;
            if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
                free(stage);
                return false;
            }
            pos += (uint32_t)sizeof(eh);
            uint32_t cur_len = eh.len;
            uint32_t aligned_len = (cur_len + 3u) & ~3u;
            if (cur_len >= sizeof(mdl_header_t)) {
                mdl_header_t ehdr;
                if (esp_partition_read(s_part, pos, &ehdr, sizeof(ehdr)) != ESP_OK) {
                    free(stage);
                    return false;
                }
                if (strncmp(ehdr.name, new_hdr->name, MDL_NAME_MAX) != 0) {
                    if (data_pos + (uint32_t)sizeof(entry_hdr_t) + aligned_len > MDL_PERSIST_BANK_SIZE) {
                        free(stage);
                        return false;
                    }
                    entry_hdr_t oeh = {.len = cur_len};
                    memcpy(stage + data_pos, &oeh, sizeof(oeh));
                    data_pos += (uint32_t)sizeof(oeh);
                    if (esp_partition_read(s_part, pos, stage + data_pos, cur_len) != ESP_OK) {
                        free(stage);
                        return false;
                    }
                    data_pos += aligned_len;
                    new_count++;
                }
            }
            pos += aligned_len;
        }
    }

    /* Append new image (strictly bounded by physical bank size, no count limit!) */
    uint32_t new_aligned = (len + 3u) & ~3u;
    if (data_pos + (uint32_t)sizeof(entry_hdr_t) + new_aligned > MDL_PERSIST_BANK_SIZE) {
        free(stage);
        return false;
    }
    entry_hdr_t neh = {.len = len};
    memcpy(stage + data_pos, &neh, sizeof(neh));
    data_pos += (uint32_t)sizeof(neh);
    memcpy(stage + data_pos, image, len);
    data_pos += new_aligned;
    new_count++;

    uint32_t data_len = data_pos - (uint32_t)sizeof(bank_hdr_t);
    int dst_bank = (s_active_bank == 0) ? 1 : 0;
    uint32_t next_seq = (s_active_bank < 0) ? 1u : (s_active_seq + 1u);

    bank_hdr_t bh = {
        .magic = BANK_MAGIC,
        .seq = next_seq,
        .count = new_count,
        .data_len = data_len,
        .crc32 = mdl_crc32(stage + sizeof(bank_hdr_t), data_len),
    };

    /* Power-loss atomic write:
     * 1) Erase sectors [0 .. align4k(data_pos)) on INACTIVE bank (invalidates old dst header immediately)
     * 2) Write full payload while header sector stays 0xFF
     * 3) Commit bank_hdr_t (with seq & CRC32) LAST */
    uint32_t base = bank_offset(dst_bank);
    uint32_t erase_len = align_sector(data_pos);
    if (esp_partition_erase_range(s_part, base, erase_len) != ESP_OK) {
        free(stage);
        return false;
    }
    if (esp_partition_write(s_part, base + sizeof(bank_hdr_t),
                            stage + sizeof(bank_hdr_t), data_len) != ESP_OK) {
        free(stage);
        return false;
    }
    if (esp_partition_write(s_part, base, &bh, sizeof(bh)) != ESP_OK) {
        free(stage);
        return false;
    }

    free(stage);
    s_active_bank = dst_bank;
    s_active_seq = next_seq;
    s_active_count = new_count;
    s_active_used = data_pos;
    return true;
#endif
}

bool mdl_persist_remove(const char *name)
{
#if MDL_PERSIST_READ_ONLY
    (void)name;
    return false;
#else
    if (s_part == NULL || s_part->size < MDL_PERSIST_BANK_SIZE * 2u ||
        name == NULL || name[0] == '\0') {
        return false;
    }
    if (s_active_bank < 0 || s_active_count == 0u) {
        return true;
    }
    uint8_t *stage = (uint8_t *)alloc_stage_buf(MDL_PERSIST_BANK_SIZE);
    if (stage == NULL) {
        return false;
    }
    memset(stage, 0xFF, MDL_PERSIST_BANK_SIZE);

    uint32_t data_pos = (uint32_t)sizeof(bank_hdr_t);
    uint32_t new_count = 0;
    bool removed = false;

    uint32_t pos = bank_offset(s_active_bank) + (uint32_t)sizeof(bank_hdr_t);
    for (uint32_t i = 0; i < s_active_count; i++) {
        entry_hdr_t eh;
        if (esp_partition_read(s_part, pos, &eh, sizeof(eh)) != ESP_OK) {
            free(stage);
            return false;
        }
        pos += (uint32_t)sizeof(eh);
        uint32_t cur_len = eh.len;
        uint32_t aligned_len = (cur_len + 3u) & ~3u;
        if (cur_len >= sizeof(mdl_header_t)) {
            mdl_header_t ehdr;
            if (esp_partition_read(s_part, pos, &ehdr, sizeof(ehdr)) != ESP_OK) {
                free(stage);
                return false;
            }
            if (strncmp(ehdr.name, name, MDL_NAME_MAX) == 0) {
                removed = true;
            } else {
                if (data_pos + (uint32_t)sizeof(entry_hdr_t) + aligned_len > MDL_PERSIST_BANK_SIZE) {
                    free(stage);
                    return false;
                }
                entry_hdr_t oeh = {.len = cur_len};
                memcpy(stage + data_pos, &oeh, sizeof(oeh));
                data_pos += (uint32_t)sizeof(oeh);
                if (esp_partition_read(s_part, pos, stage + data_pos, cur_len) != ESP_OK) {
                    free(stage);
                    return false;
                }
                data_pos += aligned_len;
                new_count++;
            }
        }
        pos += aligned_len;
    }

    if (!removed) {
        free(stage);
        return true;
    }

    uint32_t data_len = data_pos - (uint32_t)sizeof(bank_hdr_t);
    int dst_bank = (s_active_bank == 0) ? 1 : 0;
    uint32_t next_seq = s_active_seq + 1u;

    bank_hdr_t bh = {
        .magic = BANK_MAGIC,
        .seq = next_seq,
        .count = new_count,
        .data_len = data_len,
        .crc32 = (data_len == 0u) ? mdl_crc32(NULL, 0u)
                                  : mdl_crc32(stage + sizeof(bank_hdr_t), data_len),
    };

    uint32_t base = bank_offset(dst_bank);
    uint32_t erase_len = align_sector(data_pos);
    if (esp_partition_erase_range(s_part, base, erase_len) != ESP_OK) {
        free(stage);
        return false;
    }
    if (data_len > 0u) {
        if (esp_partition_write(s_part, base + sizeof(bank_hdr_t),
                                stage + sizeof(bank_hdr_t), data_len) != ESP_OK) {
            free(stage);
            return false;
        }
    }
    if (esp_partition_write(s_part, base, &bh, sizeof(bh)) != ESP_OK) {
        free(stage);
        return false;
    }

    free(stage);
    s_active_bank = dst_bank;
    s_active_seq = next_seq;
    s_active_count = new_count;
    s_active_used = (new_count == 0u) ? 0u : data_pos;
    return true;
#endif
}

bool mdl_persist_forget(void)
{
#if MDL_PERSIST_READ_ONLY
    return false;
#else
    if (s_part == NULL) {
        return false;
    }
    if (s_active_bank < 0) {
        return true;
    }
    /* Erase header sector (4 KiB) of BOTH banks — invalidates both headers atomically & fast */
    bool ok0 = (esp_partition_erase_range(s_part, bank_offset(0), FLASH_SECTOR_SIZE) == ESP_OK);
    bool ok1 = (esp_partition_erase_range(s_part, bank_offset(1), FLASH_SECTOR_SIZE) == ESP_OK);
    s_active_bank = -1;
    s_active_seq = 0;
    s_active_count = 0;
    s_active_used = 0;
    return ok0 && ok1;
#endif
}

void mdl_persist_stats(uint32_t *total_bytes, uint32_t *used_bytes)
{
    if (total_bytes) *total_bytes = MDL_PERSIST_BANK_SIZE;
    if (used_bytes) *used_bytes = (s_active_bank < 0) ? 0u : s_active_used;
}

void mdl_persist_bank_info(int *active_bank, uint32_t *active_seq, uint32_t *count)
{
    if (active_bank) *active_bank = s_active_bank;
    if (active_seq) *active_seq = s_active_seq;
    if (count) *count = s_active_count;
}

bool mdl_persist_has_name(const char *name)
{
    if (name == NULL || name[0] == '\0') {
        return false;
    }
    uint32_t cnt = mdl_persist_count();
    for (uint32_t i = 0; i < cnt; i++) {
        mdl_persist_entry_info_t info;
        if (mdl_persist_read_info(i, &info) && strncmp(info.name, name, MDL_NAME_MAX) == 0) {
            return true;
        }
    }
    return false;
}

bool mdl_persist_corrupt_active_bank(void)
{
#if MDL_PERSIST_READ_ONLY
    return false;
#else
    if (s_part == NULL || s_active_bank < 0) {
        return false;
    }
    /* Clear CRC32 field of active bank to 0x00000000 in NOR Flash (1->0 needs no erase)
     * to simulate a torn write / power-loss corruption on the active bank. */
    uint32_t zero = 0u;
    uint32_t off = bank_offset(s_active_bank) + (uint32_t)offsetof(bank_hdr_t, crc32);
    return (esp_partition_write(s_part, off, &zero, sizeof(zero)) == ESP_OK);
#endif
}
