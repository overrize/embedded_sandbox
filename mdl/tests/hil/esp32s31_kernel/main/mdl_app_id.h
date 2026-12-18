#ifndef MDL_APP_ID_H
#define MDL_APP_ID_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define MDL_APP_ELF_SHA256_PREFIX_BYTES 8u
#define MDL_APP_ELF_SHA256_HEX_LEN      16u
#define MDL_APP_ELF_SHA256_BUF_SIZE     (MDL_APP_ELF_SHA256_HEX_LEN + 1u)

/*
 * K5.9-F: Reliably encode the first 8 bytes of the running image's raw
 * 32-byte ELF SHA-256 (esp_app_get_description()->app_elf_sha256) into an
 * exact 16-character lowercase hexadecimal string + NUL terminator.
 *
 * Why not esp_app_get_elf_sha256()?
 *   ESP-IDF defaults CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9, causing
 *   esp_app_get_elf_sha256(buf, 17) to truncate output to 9 hex characters.
 *
 * Compiler optimization safety:
 *   Reads through `const volatile uint8_t *` so the compiler CANNOT
 *   constant-fold compile-time zero-initialized `.rodata_desc` bytes that
 *   esptool patches post-link into the firmware binary.
 *
 * Fail-closed contract:
 *   If raw_sha256 == NULL, raw_len < 8, out_hex == NULL, or out_cap < 17,
 *   writes "" (when out_hex && out_cap > 0) and returns false.
 *   Never zero-pads short inputs, never truncates, and never forges a hash.
 */
bool mdl_format_elf_sha256_prefix16(const volatile uint8_t *raw_sha256,
                                    size_t raw_len,
                                    char *out_hex,
                                    size_t out_cap);

#endif /* MDL_APP_ID_H */
