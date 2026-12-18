-- K01 Cross-Runtime Benchmark Driver for LuatOS MCU & Desktop Lua 5.3+.
--
-- Separates:
--   1. Cold `require("k01_workload")` import latency + Lua heap delta
--   2. Warm reload (`package.loaded` eviction + GC + `require`) latency
--   3. Steady-state 100-batch `bench_run` throughput (10 warmup + 100 timed;
--      ZERO logging inside timed brackets)
--
-- Explicitly labels `execution_env`:
--   - "BOARD_LUATOS_MCU"        when LuatOS `rtos` & `mcu` globals are present
--   - "DESKTOP_LUA_INTERPRETER" when executed on a desktop Lua interpreter

local is_luatos_mcu = (type(_G.rtos) == "table") and (type(_G.mcu) == "table")
local exec_env = is_luatos_mcu and "BOARD_LUATOS_MCU" or "DESKTOP_LUA_INTERPRETER"

-- Resolve local module directory when run from desktop CLI
if not is_luatos_mcu and type(arg) == "table" and type(arg[0]) == "string" then
    local dir = arg[0]:match("^(.*)[/\\][^/\\]+$")
    if dir and #dir > 0 then
        package.path = dir .. "/?.lua;" .. package.path
    end
end

local function now_us()
    if is_luatos_mcu and type(mcu.ticks2) == "function" then
        -- LuatOS mcu.ticks2(1) returns microsecond ticks on supported SoCs
        return mcu.ticks2(1)
    end
    return os.clock() * 1000000.0
end

local function percentile_linear(sorted, pct)
    local n = #sorted
    if n == 0 then return 0.0 end
    if n == 1 then return sorted[1] end
    local idx = (pct / 100.0) * (n - 1) + 1.0
    local lo = math.floor(idx)
    local hi = math.ceil(idx)
    if lo == hi then return sorted[lo] end
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo)
end

local function run_k01_luatos(warmup_n, trials_n)
    warmup_n = warmup_n or 10
    trials_n = trials_n or 100

    -- 1. Cold import measurement (logging excluded)
    collectgarbage("collect")
    local mem_before_kb = collectgarbage("count")
    local t_imp0 = now_us()
    local wl = require("k01_workload")
    local t_imp1 = now_us()
    local mem_after_kb = collectgarbage("count")
    local cold_import_us = t_imp1 - t_imp0
    local import_heap_delta_bytes = math.floor((mem_after_kb - mem_before_kb) * 1024.0 + 0.5)

    -- 2. Warm reload measurement (evict module cache + GC + re-require)
    package.loaded["k01_workload"] = nil
    collectgarbage("collect")
    local t_rel0 = now_us()
    wl = require("k01_workload")
    local t_rel1 = now_us()
    local warm_reload_us = t_rel1 - t_rel0

    -- 3. Canonical 4-seed digest check + warmup (outside timed region)
    local digest_ok, observed = wl.verify_digests()
    local fail_cnt = digest_ok and 0 or 1

    for w = 0, warmup_n - 1 do
        local idx = (w % 4) + 1
        local d = wl.bench_run(wl.SEEDS[idx], wl.BATCH_N)
        if d ~= wl.EXPECTED[idx] then
            fail_cnt = fail_cnt + 1
        end
    end

    -- 4. Steady-state timed batches (ZERO logging inside timed brackets)
    local samples = {}
    local bench_run = wl.bench_run
    local seeds = wl.SEEDS
    local expected = wl.EXPECTED
    local batch_n = wl.BATCH_N

    for t = 0, trials_n - 1 do
        local idx = (t % 4) + 1
        local seed = seeds[idx]
        local t0 = now_us()
        local d = bench_run(seed, batch_n)
        local t1 = now_us()
        samples[t + 1] = t1 - t0
        if d ~= expected[idx] then
            fail_cnt = fail_cnt + 1
        end
    end

    table.sort(samples)
    local sum_us = 0.0
    for i = 1, #samples do sum_us = sum_us + samples[i] end
    local min_us = samples[1]
    local avg_us = sum_us / #samples
    local p50_us = percentile_linear(samples, 50.0)
    local p95_us = percentile_linear(samples, 95.0)
    local max_us = samples[#samples]
    local batches_s = (p50_us > 0.0) and (1000000.0 / p50_us) or 0.0
    local points_s  = (p50_us > 0.0) and (batch_n * 1000000.0 / p50_us) or 0.0

    local json_line = string.format(
        '{"runtime":"luatos_lua","lua_version":"%s","execution_env":"%s","is_board_mcu":%s,' ..
        '"batch_n":%d,"warmup_batches":%d,"timed_batches":%d,"logging_excluded_from_timing":true,' ..
        '"import_timing_us":{"cold_import_us":%.3f,"warm_reload_us":%.3f,"heap_delta_bytes":%d},' ..
        '"seeds":[%d,%d,%d,%d],"expected_digests":[%d,%d,%d,%d],"observed_digests":[%d,%d,%d,%d],' ..
        '"digest_ok":%s,"fail_count":%d,' ..
        '"steady_state_batch_us":{"min":%.3f,"avg":%.3f,"p50":%.3f,"p95":%.3f,"max":%.3f},' ..
        '"steady_state_throughput":{"batches_per_s_p50":%.2f,"points_per_s_p50":%.2f}}',
        tostring(_VERSION), exec_env, is_luatos_mcu and "true" or "false",
        batch_n, warmup_n, trials_n,
        cold_import_us, warm_reload_us, import_heap_delta_bytes,
        seeds[1], seeds[2], seeds[3], seeds[4],
        expected[1], expected[2], expected[3], expected[4],
        observed[1], observed[2], observed[3], observed[4],
        (fail_cnt == 0) and "true" or "false", fail_cnt,
        min_us, avg_us, p50_us, p95_us, max_us,
        batches_s, points_s
    )
    print(json_line)

    if fail_cnt ~= 0 then
        error("K01 LuatOS digest verification failed (fail_cnt=" .. tostring(fail_cnt) .. ")")
    end
end

if is_luatos_mcu and type(_G.sys) == "table" and type(_G.sys.taskInit) == "function" then
    sys.taskInit(function()
        sys.wait(200)
        run_k01_luatos(10, 100)
    end)
    if type(_G.sys.run) == "function" then
        sys.run()
    end
else
    run_k01_luatos(10, 100)
end
