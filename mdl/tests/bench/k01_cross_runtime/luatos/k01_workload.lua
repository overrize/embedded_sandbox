-- K01 Cross-Runtime Reference Workload for LuatOS (Lua 5.3+ integer arithmetic).
--
-- Exact algorithmic mirror of:
--   mdl/tests/modules/k01_bench/module.c
--   mdl/tests/hil/esp32s31_probe/main/workload.c
--
-- Bit-width & overflow contract:
--   - Targets Lua 5.3+ integer division (`//`) & modulo (`%`), including LuatOS
--     `LUA_32BITS=1` (`lua_Integer` = signed 32-bit `int32_t`).
--   - All intermediates stay strictly inside [-161783, 2091120] << 2^31 - 1
--     (zero 32-bit signed overflow).
--   - All division/modulo dividends (`seed*109+89`, `i`, `h*31+y+30000`) are
--     strictly >= 0, matching C99/C11 truncated-toward-zero `/` and `%` bit-for-bit.
--   - Zero device I/O and zero logging inside `bench_run`.

local M = {}

M.BATCH_N  = 4096
M.SEEDS    = { 0, 1, 17, 8191 }
M.EXPECTED = { 59650, 18762, 47994, 21952 }

local function clip(x, limit)
    if x > limit then
        return limit
    elseif x < -limit then
        return -limit
    end
    return x
end

M.clip = clip

function M.bench_run(seed, n)
    local a = 0
    local b = 0
    local prev = 0
    local sum = 0
    local h = 0
    for i = 0, n - 1 do
        seed = (seed * 109 + 89) % 8192
        local x = seed - 4096
        local e = (((i // 128) % 2) * 2 - 1) * 2048 - (x + 2 * a + b)
        b = a
        a = x
        sum = clip(sum + e, 32767)
        local y = clip(3 * e + sum + 2 * (e - prev), 30000)
        prev = e
        h = (h * 31 + y + 30000) % 65521
    end
    return h
end

function M.verify_digests()
    local observed = {}
    local ok = true
    for idx = 1, 4 do
        local d = M.bench_run(M.SEEDS[idx], M.BATCH_N)
        observed[idx] = d
        if d ~= M.EXPECTED[idx] then
            ok = false
        end
    end
    return ok, observed
end

return M
