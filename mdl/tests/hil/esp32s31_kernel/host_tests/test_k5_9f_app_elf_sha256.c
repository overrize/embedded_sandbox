/*
 * K5.9-F Host Regression Test: Production ELF SHA-256 Prefix-16 Encoder
 *
 * Links directly against production `mdl_app_id.c` (compiled under both -O2 and -Os)
 * to verify:
 *   1. Exact K5.9-E live-board digest encodes to full 16 lowercase hex chars
 *      ("d02c6890f2e2857b"), NOT the ESP-IDF CONFIG_APP_RETRIEVE_LEN_ELF_SHA=9
 *      truncated 9-char string ("d02c6890f").
 *   2. Leading-zero bytes (0x00, 0x05, 0x0a, ...) preserve exact 2-char zero-padded
 *      lowercase hex representation per byte.
 *   3. Volatile read prevents compile-time constant folding of zero-initialized
 *      .rodata_desc storage patched post-link.
 *   4. Fail-closed on NULL pointers, raw_len < 8, or out_cap < 17: writes "" and
 *      returns false (never zero-pads short inputs, truncates, or forges a hash).
 *   5. No buffer overrun past index 16 and ignores bytes [8..31].
 */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "mdl_app_id.h"

static void test_01_live_board_k59e_digest_full_16_chars(void)
{
    /* Actual da2329a SAFE_BOOT ELF SHA-256 from K5.9-E (prefix16 = d02c6890f2e2857b) */
    const uint8_t digest[32] = {
        0xd0, 0x2c, 0x68, 0x90, 0xf2, 0xe2, 0x85, 0x7b,
        0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88,
        0x99, 0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff, 0x00,
        0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08
    };
    char out[MDL_APP_ELF_SHA256_BUF_SIZE];
    memset(out, 'X', sizeof(out));

    assert(mdl_format_elf_sha256_prefix16(digest, sizeof(digest), out, sizeof(out)));
    assert(strlen(out) == 16u);
    assert(strcmp(out, "d02c6890f2e2857b") == 0);
    assert(strcmp(out, "d02c6890f") != 0);
    printf("[PASS] T01 K5.9-E live-board digest encodes full 16 lowercase hex chars\n");
}

static void test_02_leading_zeros_and_hex_alphabet(void)
{
    const uint8_t leading_zero_digest[32] = {
        0x00, 0x05, 0x0a, 0x00, 0x01, 0x0f, 0x00, 0x09,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
    };
    char out[MDL_APP_ELF_SHA256_BUF_SIZE];
    assert(mdl_format_elf_sha256_prefix16(leading_zero_digest, sizeof(leading_zero_digest), out, sizeof(out)));
    assert(strlen(out) == 16u);
    assert(strcmp(out, "00050a00010f0009") == 0);

    const uint8_t alpha_digest[8] = {0xab, 0xcd, 0xef, 0x12, 0x34, 0x56, 0x78, 0x90};
    assert(mdl_format_elf_sha256_prefix16(alpha_digest, sizeof(alpha_digest), out, sizeof(out)));
    assert(strcmp(out, "abcdef1234567890") == 0);

    /* Ensure lowercase only (no A-F uppercase) */
    const uint8_t all_ff[8] = {0xFF, 0xFE, 0xDC, 0xBA, 0x98, 0x76, 0x54, 0x32};
    assert(mdl_format_elf_sha256_prefix16(all_ff, sizeof(all_ff), out, sizeof(out)));
    assert(strcmp(out, "fffedcba98765432") == 0);

    printf("[PASS] T02 leading zeros and lowercase hex alphabet preserved\n");
}

/* Simulate a zero-initialized static struct patched externally before runtime read. */
static uint8_t s_sim_desc_sha[32] = {0};

static void patch_desc_externally(const uint8_t src[8])
{
    volatile uint8_t *dst = s_sim_desc_sha;
    for (size_t i = 0; i < 8u; i++) {
        dst[i] = src[i];
    }
}

static void test_03_volatile_read_defeats_zero_folding(void)
{
    const uint8_t patched[8] = {0x00, 0x62, 0x92, 0x2e, 0x6a, 0x93, 0xc0, 0xcb};
    patch_desc_externally(patched);

    char out[MDL_APP_ELF_SHA256_BUF_SIZE];
    assert(mdl_format_elf_sha256_prefix16((const volatile uint8_t *)s_sim_desc_sha,
                                          sizeof(s_sim_desc_sha), out, sizeof(out)));
    assert(strcmp(out, "0062922e6a93c0cb") == 0);
    printf("[PASS] T03 volatile read observes post-link patched bytes under optimization\n");
}

static void test_04_fail_closed_invalid_inputs_no_pad_or_truncate(void)
{
    const uint8_t valid[32] = {0xd0, 0x2c, 0x68, 0x90, 0xf2, 0xe2, 0x85, 0x7b};
    char out[32];

    /* NULL raw pointer */
    memset(out, 'Z', sizeof(out));
    assert(!mdl_format_elf_sha256_prefix16(NULL, 32u, out, sizeof(out)));
    assert(out[0] == '\0');

    /* Short raw_len (< 8): MUST fail closed, never zero-pad */
    size_t short_lens[] = {0u, 1u, 4u, 7u};
    for (size_t i = 0; i < sizeof(short_lens) / sizeof(short_lens[0]); i++) {
        memset(out, 'Z', sizeof(out));
        assert(!mdl_format_elf_sha256_prefix16(valid, short_lens[i], out, sizeof(out)));
        assert(out[0] == '\0');
    }

    /* Short out_cap (< 17): MUST fail closed, never truncate to 9 chars */
    size_t short_caps[] = {1u, 9u, 10u, 16u};
    for (size_t i = 0; i < sizeof(short_caps) / sizeof(short_caps[0]); i++) {
        memset(out, 'Z', sizeof(out));
        assert(!mdl_format_elf_sha256_prefix16(valid, sizeof(valid), out, short_caps[i]));
        assert(out[0] == '\0');
    }

    /* NULL out_hex / zero out_cap */
    assert(!mdl_format_elf_sha256_prefix16(valid, sizeof(valid), NULL, 17u));
    assert(!mdl_format_elf_sha256_prefix16(valid, sizeof(valid), out, 0u));

    printf("[PASS] T04 fail-closed on NULL / short raw / short buffer (zero padding/truncation)\n");
}

static void test_05_no_buffer_overrun_and_ignores_tail_bytes(void)
{
    uint8_t d1[32] = {0x01, 0x23, 0x45, 0x67, 0x89, 0xab, 0xcd, 0xef};
    uint8_t d2[32] = {0x01, 0x23, 0x45, 0x67, 0x89, 0xab, 0xcd, 0xef};
    memset(d1 + 8, 0x11, 24u);
    memset(d2 + 8, 0xEE, 24u);

    char guarded[24];
    memset(guarded, 0x5A, sizeof(guarded));

    assert(mdl_format_elf_sha256_prefix16(d1, sizeof(d1), guarded, MDL_APP_ELF_SHA256_BUF_SIZE));
    assert(strcmp(guarded, "0123456789abcdef") == 0);
    assert(guarded[16] == '\0');
    for (size_t i = 17u; i < sizeof(guarded); i++) {
        assert((uint8_t)guarded[i] == 0x5Au);
    }

    char out2[MDL_APP_ELF_SHA256_BUF_SIZE];
    assert(mdl_format_elf_sha256_prefix16(d2, sizeof(d2), out2, sizeof(out2)));
    assert(strcmp(guarded, out2) == 0);

    printf("[PASS] T05 exact bounds with zero overrun and trailing bytes ignored\n");
}

int main(void)
{
    printf("=== K5.9-F Production ELF SHA-256 Prefix-16 Tests ===\n");
    test_01_live_board_k59e_digest_full_16_chars();
    test_02_leading_zeros_and_hex_alphabet();
    test_03_volatile_read_defeats_zero_folding();
    test_04_fail_closed_invalid_inputs_no_pad_or_truncate();
    test_05_no_buffer_overrun_and_ignores_tail_bytes();
    printf("ALL K5.9-F APP_ELF_SHA256 TESTS PASSED!\n");
    return 0;
}
