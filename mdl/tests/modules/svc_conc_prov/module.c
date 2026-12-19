#include <stdint.h>
#include "host_api.h"
#include "mdl_kernel_ext.h"

/*
 * K5.9-Q Reversible RAM-Only Pure-Compute Service Provider: svc_conc_prov.mdl
 *
 * - ZERO external hardware peripherals (no GPIO, I2C, RMT, SPI, UART, Flash).
 * - Exports K2 service "bench.conc_calc" v1.0 over the unmodified SAFE_BOOT ABI.
 * - Uses host->delay_ms(yield_ms) (FreeRTOS vTaskDelay + K1 guard park, ZERO
 *   busy-wait) to create a deterministic, bounded in-flight overlap window so
 *   two independent consumer modules genuinely queue overlapping RPCs.
 * - Echoes client_id, seq, arg, deterministic answer, provider entry/exit
 *   uptime_ms timestamps, and monotonic provider sequence for independent audit.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("svc_conc_prov");
MDL_MODULE_COMMAND("conc_p");

#define CONC_SVC_NAME        "bench.conc_calc"
#define CONC_OP_COMPUTE      1u
#define CONC_MAX_YIELD_MS    80u

typedef struct {
    uint32_t client_id;
    uint32_t seq;
    uint32_t arg;
    uint32_t yield_ms;
} conc_req_t;

typedef struct {
    uint32_t client_id;
    uint32_t seq;
    uint32_t arg;
    uint32_t ans;
    uint32_t t_svc_enter_ms;
    uint32_t t_svc_exit_ms;
    uint32_t prov_seq;
} conc_resp_t;

static const host_api_t *s_host = NULL;
static const mdl_service_api_t *s_svc = NULL;
static uint32_t s_handled = 0u;
static uint32_t s_c1 = 0u;
static uint32_t s_c2 = 0u;
static uint32_t s_switches = 0u;
static uint32_t s_last_cid = 0u;

static uint32_t conc_calc_formula(uint32_t cid, uint32_t seq, uint32_t arg)
{
    uint32_t x = arg & 0xFFFFu;
    uint32_t mult = (cid == 1u) ? 24u : 31u;
    uint32_t mix = (cid == 1u) ? 29u : 43u;
    uint32_t xor_m = (cid == 1u) ? 0x6B4Du : 0x7C5Eu;
    uint32_t v = ((x * mult) + (seq * 31u) + 13u) ^ xor_m;
    v = ((v + ((x >> 1) * mix)) & 0x3FFFFFFFu) + 1u;
    return v;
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

static int conc_svc_handler(uint32_t opcode,
                            const uint8_t *req_buf, uint16_t req_len,
                            uint8_t *resp_buf, uint16_t resp_cap,
                            uint16_t *out_resp_len,
                            void *ctx)
{
    (void)ctx;
    if (s_host == NULL || opcode != CONC_OP_COMPUTE) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    if (req_buf == NULL || req_len != (uint16_t)sizeof(conc_req_t)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    if (resp_buf == NULL || resp_cap < (uint16_t)sizeof(conc_resp_t) || out_resp_len == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }

    const conc_req_t *req = (const conc_req_t *)req_buf;
    if ((req->client_id != 1u && req->client_id != 2u) || req->seq == 0u || req->yield_ms > CONC_MAX_YIELD_MS) {
        return MDL_SVC_ERR_INVALID_ARG;
    }

    uint32_t t_enter = s_host->uptime_ms();
    s_handled++;
    uint32_t pseq = s_handled;
    if (req->client_id == 1u) {
        s_c1++;
    } else {
        s_c2++;
    }
    if (s_last_cid != 0u && s_last_cid != req->client_id) {
        s_switches++;
    }
    s_last_cid = req->client_id;

    /* Genuine OS sleep (vTaskDelay + K1 guard park), ZERO busy-wait. */
    if (req->yield_ms > 0u) {
        s_host->delay_ms(req->yield_ms);
    }

    uint32_t ans = conc_calc_formula(req->client_id, req->seq, req->arg);
    uint32_t t_exit = s_host->uptime_ms();

    conc_resp_t out;
    out.client_id = req->client_id;
    out.seq = req->seq;
    out.arg = req->arg;
    out.ans = ans;
    out.t_svc_enter_ms = t_enter;
    out.t_svc_exit_ms = t_exit;
    out.prov_seq = pseq;

    *(conc_resp_t *)resp_buf = out;
    *out_resp_len = (uint16_t)sizeof(conc_resp_t);
    return MDL_SVC_OK;
}

int module_init(const host_api_t *host)
{
    s_host = host;
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL) {
        host->log("CONC_PROV_ERR: kernel service broker unavailable");
        return -1;
    }
    s_svc = ext->svc;
    s_handled = 0u;
    s_c1 = 0u;
    s_c2 = 0u;
    s_switches = 0u;
    s_last_cid = 0u;

    int rc = s_svc->register_svc(CONC_SVC_NAME, 1u, 0u, conc_svc_handler, NULL);
    if (rc != MDL_SVC_OK) {
        host->log("CONC_PROV_ERR: register_svc failed");
        return -2;
    }
    host->log("[svc_conc_prov] registered bench.conc_calc v1.0");
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    if (argc >= 2 && argv[1][0] == 'r') {
        s_handled = 0u;
        s_c1 = 0u;
        s_c2 = 0u;
        s_switches = 0u;
        s_last_cid = 0u;
    }
    char line[128];
    int pos = 0;
    append_str(line, &pos, (int)sizeof(line), "CONC_PROV: handled=");
    append_u32(line, &pos, (int)sizeof(line), s_handled);
    append_str(line, &pos, (int)sizeof(line), " c1=");
    append_u32(line, &pos, (int)sizeof(line), s_c1);
    append_str(line, &pos, (int)sizeof(line), " c2=");
    append_u32(line, &pos, (int)sizeof(line), s_c2);
    append_str(line, &pos, (int)sizeof(line), " switches=");
    append_u32(line, &pos, (int)sizeof(line), s_switches);
    host->log(line);
    return 0;
}
