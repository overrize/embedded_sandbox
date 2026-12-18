"""
K01 Cross-Runtime Reference Workload for MicroPython (.py / mpy-cross .mpy).

Exact algorithmic mirror of:
  mdl/tests/modules/k01_bench/module.c
  mdl/tests/hil/esp32s31_probe/main/workload.c

Bit-width & overflow contract:
  - Pure integer arithmetic (`//`, `%`), zero floats, zero CPython-only imports.
  - All intermediates stay strictly inside [-161783, 2091120], well inside both
    32-bit signed int32_t and MicroPython's 30-bit small-int range
    ([-536870912, 536870911] -> zero heap bignum allocations in the hot loop).
  - All division/modulo dividends (`seed*109+89`, `i`, `h*31+y+30000`) are
    strictly >= 0, matching C99/C11 truncated-toward-zero `/` and `%` bit-for-bit.
  - Zero device I/O and zero logging inside `bench_run`.
"""

BATCH_N = 4096
SEEDS = (0, 1, 17, 8191)
EXPECTED = (59650, 18762, 47994, 21952)


def clip(x, limit):
    if x > limit:
        return limit
    if x < -limit:
        return -limit
    return x


def bench_run(seed, n):
    a = 0
    b = 0
    prev = 0
    total = 0
    h = 0
    for i in range(n):
        seed = (seed * 109 + 89) % 8192
        x = seed - 4096
        e = (((i // 128) % 2) * 2 - 1) * 2048 - (x + 2 * a + b)
        b = a
        a = x
        s = total + e
        if s > 32767:
            total = 32767
        elif s < -32767:
            total = -32767
        else:
            total = s
        y = 3 * e + total + 2 * (e - prev)
        if y > 30000:
            y = 30000
        elif y < -30000:
            y = -30000
        prev = e
        h = (h * 31 + y + 30000) % 65521
    return h


def verify_digests():
    observed = []
    ok = True
    for idx in range(4):
        d = bench_run(SEEDS[idx], BATCH_N)
        observed.append(d)
        if d != EXPECTED[idx]:
            ok = False
    return ok, observed
