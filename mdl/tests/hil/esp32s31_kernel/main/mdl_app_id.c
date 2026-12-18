#include "mdl_app_id.h"

bool mdl_format_elf_sha256_prefix16(const volatile uint8_t *raw_sha256,
                                    size_t raw_len,
                                    char *out_hex,
                                    size_t out_cap)
{
    if (out_hex == NULL || out_cap == 0u) {
        return false;
    }
    if (raw_sha256 == NULL ||
        raw_len < MDL_APP_ELF_SHA256_PREFIX_BYTES ||
        out_cap < MDL_APP_ELF_SHA256_BUF_SIZE) {
        out_hex[0] = '\0';
        return false;
    }

    static const char k_hex_lower[16] = {
        '0', '1', '2', '3', '4', '5', '6', '7',
        '8', '9', 'a', 'b', 'c', 'd', 'e', 'f'
    };

    for (size_t i = 0u; i < MDL_APP_ELF_SHA256_PREFIX_BYTES; i++) {
        /* Volatile byte load prevents compile-time folding of .rodata_desc zeros. */
        uint8_t byte_val = raw_sha256[i];
        out_hex[i * 2u]      = k_hex_lower[(byte_val >> 4) & 0x0Fu];
        out_hex[i * 2u + 1u] = k_hex_lower[byte_val & 0x0Fu];
    }
    out_hex[MDL_APP_ELF_SHA256_HEX_LEN] = '\0';
    return true;
}
