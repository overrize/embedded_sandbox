#include <stdint.h>
#include "host_api.h"
#include "mdl_bus_api.h"
#include "mdl_irq_api.h"
#include "mdl_kernel_ext.h"

/*
 * K5.9-K Minimal Reversible RMT TX-Done Hardware IRQ Verification Module.
 *
 * Uses ONLY the existing SAFE_BOOT microkernel ABI (v10 + KEXT v1):
 *   - Claims MDL_RES_GPIO(0) (ESP32-S31-Korvo-1 GPIO37).
 *   - Attaches K3 RMT TX-done route on channel 0 in module_init() WITHOUT
 *     transmitting any waveform on init (clean zero-firing baseline).
 *   - ONLY on explicit `rmt_probe tx [1..8]` command transmits finite all-zero
 *     WS2812B off-waveforms (R=0, G=0, B=0; LED dark) with rmt_irq_ch = 0.
 *   - Counts delivered MDL_EVT_SRC_RMT_TX_DONE bottom-half events in
 *     module_event() and exposes read-only counters via `rmt_probe stat`.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("rmt_irq_probe");
MDL_MODULE_COMMAND("rmt_probe");
MDL_MODULE_RESOURCES(MDL_RES_GPIO(0)); /* Whitelist index 0 = GPIO37 */
MDL_MODULE_EVENTS(8, 50);

#define RMT_PROBE_PIN_IDX     0
#define RMT_PROBE_IRQ_CH      0u
#define RMT_PROBE_RES_HZ      10000000u /* 100 ns/tick */
#define RMT_PROBE_T0H_TICKS   3u        /* 300 ns HIGH (WS2812B bit-0) */
#define RMT_PROBE_T0L_TICKS   9u        /* 900 ns LOW  (WS2812B bit-0) */
#define RMT_PROBE_RESET_US    320u
#define RMT_PROBE_SYMS        24u       /* 24 bit-0 symbols = GRB(0,0,0) off */
#define RMT_PROBE_MAX_BURST   8

static const mdl_bus_api_t *s_bus = NULL;
static const mdl_irq_api_t *s_irq = NULL;
static mdl_irq_handle_t     s_irq_handle = MDL_IRQ_INVALID_HANDLE;

static uint32_t s_tx_ok = 0u;
static uint32_t s_tx_err = 0u;
static volatile uint32_t s_bh_count = 0u;
static volatile uint32_t s_bh_events = 0u;
static volatile uint32_t s_bh_other = 0u;
static volatile uint32_t s_last_syms = 0u;

static int str_eq(const char *a, const char *b)
{
    if (a == NULL || b == NULL) return 0;
    while (*a != '\0' && *b != '\0') {
        if (*a != *b) return 0;
        a++;
        b++;
    }
    return (*a == '\0' && *b == '\0') ? 1 : 0;
}

static void append_str(char *dst, int *pos, int cap, const char *s)
{
    while (*s != '\0' && *pos < cap - 1) {
        dst[(*pos)++] = *s++;
    }
    dst[*pos] = '\0';
}

static void append_u32(char *dst, int *pos, int cap, uint32_t v)
{
    char tmp[12];
    int n = 0;
    if (v == 0u) {
        append_str(dst, pos, cap, "0");
        return;
    }
    while (v > 0u && n < 11) {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    while (n > 0 && *pos < cap - 1) {
        dst[(*pos)++] = tmp[--n];
    }
    dst[*pos] = '\0';
}

static void append_i32(char *dst, int *pos, int cap, int32_t v)
{
    if (v < 0) {
        append_str(dst, pos, cap, "-");
        append_u32(dst, pos, cap, (uint32_t)(-(v + 1)) + 1u);
    } else {
        append_u32(dst, pos, cap, (uint32_t)v);
    }
}

static int send_off_waveform_once(void)
{
    if (s_bus == NULL || s_bus->pulse_tx == NULL) return -1;
    mdl_pulse_item_t frame[RMT_PROBE_SYMS];
    for (uint16_t i = 0u; i < RMT_PROBE_SYMS; i++) {
        frame[i].lvl0 = 1u;
        frame[i].dur0 = RMT_PROBE_T0H_TICKS;
        frame[i].lvl1 = 0u;
        frame[i].dur1 = RMT_PROBE_T0L_TICKS;
    }
    return s_bus->pulse_tx(RMT_PROBE_PIN_IDX,
                           RMT_PROBE_RES_HZ,
                           frame,
                           RMT_PROBE_SYMS,
                           RMT_PROBE_RESET_US,
                           (int8_t)RMT_PROBE_IRQ_CH);
}

int module_init(const host_api_t *host)
{
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->irq == NULL || ext->bus == NULL ||
        ext->irq->attach_rmt_tx_done == NULL || ext->irq->get_stats == NULL ||
        ext->bus->pulse_tx == NULL) {
        host->log("[rmt_irq_probe] kernel ext (irq.attach_rmt_tx_done / bus.pulse_tx) unavailable");
        return -1;
    }

    s_bus = ext->bus;
    s_irq = ext->irq;
    s_tx_ok = 0u;
    s_tx_err = 0u;
    s_bh_count = 0u;
    s_bh_events = 0u;
    s_bh_other = 0u;
    s_last_syms = 0u;

    s_irq_handle = s_irq->attach_rmt_tx_done(RMT_PROBE_IRQ_CH, MDL_IRQ_BP_DROP_NEWEST, 8u);
    if (s_irq_handle == MDL_IRQ_INVALID_HANDLE) {
        host->log("[rmt_irq_probe] attach_rmt_tx_done(ch=0) failed");
        return -2;
    }

    /* Deliberately send ZERO waveforms during init for a clean zero-firing baseline. */
    host->log("[rmt_irq_probe] ready ch=0 pin=gpio37");
    return 0;
}

int module_event(const host_api_t *host, const mdl_event_t *evt)
{
    (void)host;
    if (evt == NULL) return 0;
    if (evt->source == MDL_EVT_SRC_RMT_TX_DONE && evt->id == RMT_PROBE_IRQ_CH) {
        uint32_t inc = (evt->coalesced > 0u) ? (uint32_t)evt->coalesced : 1u;
        s_bh_count += inc;
        s_bh_events++;
        s_last_syms = evt->payload;
    } else {
        s_bh_other++;
    }
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    char line[160];
    int pos = 0;

    if (argc < 2) {
        host->log("RMT_PROBE_ERR: usage: rmt_probe stat | rmt_probe tx [1..8]");
        return -1;
    }

    if (str_eq(argv[1], "stat")) {
        mdl_irq_stats_t st;
        if (s_irq == NULL || s_irq->get_stats == NULL || s_irq_handle == MDL_IRQ_INVALID_HANDLE) {
            host->log("RMT_PROBE_ERR: irq handle unavailable");
            return -3;
        }
        if (s_irq->get_stats(s_irq_handle, &st) != 0) {
            host->log("RMT_PROBE_ERR: get_stats failed");
            return -3;
        }
        append_str(line, &pos, (int)sizeof(line), "RMT_PROBE_STAT: route=");
        append_i32(line, &pos, (int)sizeof(line), s_irq_handle);
        append_str(line, &pos, (int)sizeof(line), " ch=0 tx_ok=");
        append_u32(line, &pos, (int)sizeof(line), s_tx_ok);
        append_str(line, &pos, (int)sizeof(line), " tx_err=");
        append_u32(line, &pos, (int)sizeof(line), s_tx_err);
        append_str(line, &pos, (int)sizeof(line), " bh=");
        append_u32(line, &pos, (int)sizeof(line), s_bh_count);
        append_str(line, &pos, (int)sizeof(line), " bh_other=");
        append_u32(line, &pos, (int)sizeof(line), s_bh_other);
        append_str(line, &pos, (int)sizeof(line), " syms=");
        append_u32(line, &pos, (int)sizeof(line), s_last_syms);
        append_str(line, &pos, (int)sizeof(line), " isr=");
        append_u32(line, &pos, (int)sizeof(line), st.hw_isr_fired);
        append_str(line, &pos, (int)sizeof(line), " task=");
        append_u32(line, &pos, (int)sizeof(line), st.task_notify_fired);
        append_str(line, &pos, (int)sizeof(line), " sim=");
        append_u32(line, &pos, (int)sizeof(line), st.sim_fired);
        append_str(line, &pos, (int)sizeof(line), " deliv=");
        append_u32(line, &pos, (int)sizeof(line), st.delivered);
        append_str(line, &pos, (int)sizeof(line), " drop=");
        append_u32(line, &pos, (int)sizeof(line), st.dropped);
        host->log(line);
        return 0;
    }

    if (str_eq(argv[1], "tx")) {
        int req = 1;
        if (argc >= 3) {
            req = host->atoi(argv[2]);
        }
        if (req < 1 || req > RMT_PROBE_MAX_BURST) {
            host->log("RMT_PROBE_ERR: count out of range [1..8]");
            return -2;
        }
        uint32_t ok_n = 0u;
        uint32_t err_n = 0u;
        for (int i = 0; i < req; i++) {
            if (send_off_waveform_once() == 0) {
                ok_n++;
                s_tx_ok++;
            } else {
                err_n++;
                s_tx_err++;
            }
        }
        append_str(line, &pos, (int)sizeof(line), "RMT_PROBE_TX: req=");
        append_u32(line, &pos, (int)sizeof(line), (uint32_t)req);
        append_str(line, &pos, (int)sizeof(line), " ok=");
        append_u32(line, &pos, (int)sizeof(line), ok_n);
        append_str(line, &pos, (int)sizeof(line), " err=");
        append_u32(line, &pos, (int)sizeof(line), err_n);
        append_str(line, &pos, (int)sizeof(line), " tx_total=");
        append_u32(line, &pos, (int)sizeof(line), s_tx_ok);
        host->log(line);
        return (err_n == 0u) ? 0 : -4;
    }

    host->log("RMT_PROBE_ERR: unknown subcommand (expected stat|tx)");
    return -1;
}
