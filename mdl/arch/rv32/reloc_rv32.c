#include "arch_if.h"
#include "registry.h"

/*
 * RV32 relocation engine for -fPIC -mno-relax modules.
 *
 * Unlike ARM's -msingle-pic-base (where text and data may sit at unrelated
 * addresses and r9 carries the GOT base), RV32 PIC uses PC-relative auipc
 * addressing from .text into .rodata/.got/.data/.bss. The loader therefore
 * keeps text and data at their linked relative offset (data_lo == text_lo +
 * text_size), and every R_RISCV_RELATIVE entry normalized by packer.py
 * simplifies to the exact same add-base operation used on ARMv7-M.
 */
void arch_apply_relocs(module_t *m, const mdl_reloc_t *tbl, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        uint32_t base = (tbl[i].kind == MDL_RELOC_TEXT_BASE)
                             ? (uint32_t)m->text_lo
                             : (uint32_t)m->data_lo;
        uint32_t *slot = (uint32_t *)(m->data_lo + tbl[i].got_offset);
        *slot += base;
    }
}
