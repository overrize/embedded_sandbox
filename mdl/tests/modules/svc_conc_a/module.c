#include <stdint.h>
#include "host_api.h"
#include "mdl_irq_api.h"
#include "mdl_kernel_ext.h"

/*
 * K5.9-Q Independent Pure-Compute Service Consumer A: svc_conc_a.mdl (cid=1)
 *
 * - ZERO external hardware peripherals (uses ONLY internal SoC GPTimer via K3
 *   irq->attach_timer, auto-detached once bounded target calls complete and
 *   also reclaimed by kernel on unload).
 * - Invokes "bench.conc_calc" v1.0 from its own independent FreeRTOS worker
 *   task via module_event(), recording exact monotonic uptime_ms call/service
 *   intervals and verifying per-call ownership and deterministic answer.
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("svc_conc_a");
MDL_MODULE_COMMAND("conc_a");
MDL_MODULE_EVENTS(8, 0);

#define CONC_CLIENT_ID       1u
#define CONC_ARG_BASE        1000u
#define CONC_ARG_STEP        37u
#define CONC_SVC_NAME        "bench.conc_calc"
#define CONC_OP_COMPUTE      1u
#define CONC_MAX_CALLS       16u
#define CONC_MAX_YIELD_MS    80u
#define CONC_RPC_TIMEOUT_MS  1500u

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

typedef struct {
    uint32_t seq;
    uint32_t arg;
    uint32_t rcid;
    uint32_t rseq;
    uint32_t ans;
    uint32_t ts;
    uint32_t te;
    uint32_t se;
    uint32_t sx;
    uint32_t pseq;
    int32_t  rc;
} conc_rec_t;

static const mdl_service_api_t *s_svc = NULL;
static const mdl_irq_api_t *s_irq = NULL;
static mdl_svc_handle_t s_h = MDL_SVC_INVALID_HANDLE;
static mdl_irq_handle_t s_timer = MDL_IRQ_INVALID_HANDLE;

static uint32_t s_armed = 0u;
static uint32_t s_target = 0u;
static uint32_t s_yield_ms = 25u;
static uint32_t s_done = 0u;
static uint32_t s_ok = 0u;
static uint32_t s_fail = 0u;
static uint32_t s_timeout = 0u;
static uint32_t s_mismatch = 0u;
static conc_rec_t s_recs[CONC_MAX_CALLS];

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

static void append_i32(char *dst, int *pos, int cap, int32_t v)
{
    if (v < 0) {
        append_str(dst, pos, cap, "-");
        append_u32(dst, pos, cap, (uint32_t)(-v));
    } else {
        append_u32(dst, pos, cap, (uint32_t)v);
    }
}

static void disarm_timer(void)
{
    s_armed = 0u;
    if (s_irq != NULL && s_timer != MDL_IRQ_INVALID_HANDLE) {
        (void)s_irq->detach(s_timer);
        s_timer = MDL_IRQ_INVALID_HANDLE;
    }
}

int module_init(const host_api_t *host)
{
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL || ext->irq == NULL) {
        host->log("CONC_ERR: cid=1 kernel svc/irq extension unavailable");
        return -1;
    }
    s_svc = ext->svc;
    s_irq = ext->irq;
    s_h = MDL_SVC_INVALID_HANDLE;
    s_timer = MDL_IRQ_INVALID_HANDLE;
    s_armed = 0u;
    s_target = 0u;
    s_done = 0u;
    s_ok = 0u;
    s_fail = 0u;
    s_timeout = 0u;
    s_mismatch = 0u;

    if (s_svc->declare_dep(CONC_SVC_NAME, 1u, 0u) != MDL_SVC_OK) {
        host->log("CONC_ERR: cid=1 missing bench.conc_calc");
        return -2;
    }
    if (s_svc->acquire(CONC_SVC_NAME, 1u, 0u, &s_h) != MDL_SVC_OK) {
        host->log("CONC_ERR: cid=1 acquire bench.conc_calc failed");
        return -3;
    }
    host->log("[svc_conc_a] ready (cid=1)");
    return 0;
}

int module_event(const host_api_t *host, const mdl_event_t *evt)
{
    (void)evt;
    if (!s_armed || s_done >= s_target || s_done >= CONC_MAX_CALLS || s_svc == NULL) {
        disarm_timer();
        return 0;
    }

    uint32_t seq = s_done + 1u;
    uint32_t arg = CONC_ARG_BASE + (seq * CONC_ARG_STEP);
    conc_req_t req;
    req.client_id = CONC_CLIENT_ID;
    req.seq = seq;
    req.arg = arg;
    req.yield_ms = s_yield_ms;

    conc_resp_t resp;
    resp.client_id = 0u;
    resp.seq = 0u;
    resp.arg = 0u;
    resp.ans = 0u;
    resp.t_svc_enter_ms = 0u;
    resp.t_svc_exit_ms = 0u;
    resp.prov_seq = 0u;
    uint16_t rlen = 0u;

    uint32_t ts = host->uptime_ms();
    int rc = s_svc->call(s_h, CONC_OP_COMPUTE, &req, (uint16_t)sizeof(req),
                         &resp, (uint16_t)sizeof(resp), &rlen, CONC_RPC_TIMEOUT_MS);
    uint32_t te = host->uptime_ms();

    conc_rec_t *rec = &s_recs[s_done];
    rec->seq = seq;
    rec->arg = arg;
    rec->rcid = resp.client_id;
    rec->rseq = resp.seq;
    rec->ans = resp.ans;
    rec->ts = ts;
    rec->te = te;
    rec->se = resp.t_svc_enter_ms;
    rec->sx = resp.t_svc_exit_ms;
    rec->pseq = resp.prov_seq;
    rec->rc = (int32_t)rc;

    uint32_t exp_ans = conc_calc_formula(CONC_CLIENT_ID, seq, arg);
    if (rc == MDL_SVC_OK && rlen == (uint16_t)sizeof(resp) &&
        resp.client_id == CONC_CLIENT_ID && resp.seq == seq &&
        resp.arg == arg && resp.ans == exp_ans) {
        s_ok++;
    } else {
        s_fail++;
        if (rc == MDL_SVC_ERR_TIMEOUT) {
            s_timeout++;
        } else if (rc == MDL_SVC_OK) {
            s_mismatch++;
        }
    }

    s_done++;
    if (s_done >= s_target || s_done >= CONC_MAX_CALLS) {
        disarm_timer();
    }
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    if (argc >= 2 && argv[1][0] == 'a') {
        /* conc_a arm <target> <yield_ms> <period_ms> */
        int target = (argc >= 3) ? host->atoi(argv[2]) : 8;
        int yield_ms = (argc >= 4) ? host->atoi(argv[3]) : 30;
        int period_ms = (argc >= 5) ? host->atoi(argv[4]) : 35;
        if (target < 1 || target > (int)CONC_MAX_CALLS ||
            yield_ms < 1 || yield_ms > (int)CONC_MAX_YIELD_MS ||
            period_ms < 5 || period_ms > 200) {
            host->log("CONC_ERR: cid=1 invalid arm params");
            return -1;
        }
        disarm_timer();
        s_target = (uint32_t)target;
        s_yield_ms = (uint32_t)yield_ms;
        s_done = 0u;
        s_ok = 0u;
        s_fail = 0u;
        s_timeout = 0u;
        s_mismatch = 0u;
        s_armed = 1u;

        s_timer = s_irq->attach_timer((uint32_t)period_ms * 1000u, MDL_IRQ_BP_COALESCE, 4u);
        if (s_timer == MDL_IRQ_INVALID_HANDLE) {
            s_armed = 0u;
            host->log("CONC_ERR: cid=1 attach_timer failed");
            return -2;
        }
        char line[128];
        int pos = 0;
        append_str(line, &pos, (int)sizeof(line), "CONC_ARM: cid=1 target=");
        append_u32(line, &pos, (int)sizeof(line), s_target);
        append_str(line, &pos, (int)sizeof(line), " yield_ms=");
        append_u32(line, &pos, (int)sizeof(line), s_yield_ms);
        append_str(line, &pos, (int)sizeof(line), " period_ms=");
        append_u32(line, &pos, (int)sizeof(line), (uint32_t)period_ms);
        host->log(line);
        return 0;
    }

    if (argc >= 2 && argv[1][0] == 'x') {
        /* conc_a x (disarm/stop) */
        disarm_timer();
        char line[96];
        int pos = 0;
        append_str(line, &pos, (int)sizeof(line), "CONC_STOP: cid=1 done=");
        append_u32(line, &pos, (int)sizeof(line), s_done);
        append_str(line, &pos, (int)sizeof(line), " timer_active=0");
        host->log(line);
        return 0;
    }

    /* Default: conc_a stat */
    char line[160];
    int pos = 0;
    append_str(line, &pos, (int)sizeof(line), "CONC_STAT: cid=1 target=");
    append_u32(line, &pos, (int)sizeof(line), s_target);
    append_str(line, &pos, (int)sizeof(line), " done=");
    append_u32(line, &pos, (int)sizeof(line), s_done);
    append_str(line, &pos, (int)sizeof(line), " ok=");
    append_u32(line, &pos, (int)sizeof(line), s_ok);
    append_str(line, &pos, (int)sizeof(line), " fail=");
    append_u32(line, &pos, (int)sizeof(line), s_fail);
    append_str(line, &pos, (int)sizeof(line), " timeout=");
    append_u32(line, &pos, (int)sizeof(line), s_timeout);
    append_str(line, &pos, (int)sizeof(line), " mismatch=");
    append_u32(line, &pos, (int)sizeof(line), s_mismatch);
    append_str(line, &pos, (int)sizeof(line), " timer_active=");
    append_u32(line, &pos, (int)sizeof(line), (s_timer != MDL_IRQ_INVALID_HANDLE) ? 1u : 0u);
    host->log(line);

    for (uint32_t i = 0u; i < s_done && i < CONC_MAX_CALLS; i++) {
        const conc_rec_t *r = &s_recs[i];
        pos = 0;
        append_str(line, &pos, (int)sizeof(line), "CONC_REC: cid=1 seq=");
        append_u32(line, &pos, (int)sizeof(line), r->seq);
        append_str(line, &pos, (int)sizeof(line), " arg=");
        append_u32(line, &pos, (int)sizeof(line), r->arg);
        append_str(line, &pos, (int)sizeof(line), " rcid=");
        append_u32(line, &pos, (int)sizeof(line), r->rcid);
        append_str(line, &pos, (int)sizeof(line), " rseq=");
        append_u32(line, &pos, (int)sizeof(line), r->rseq);
        append_str(line, &pos, (int)sizeof(line), " ans=");
        append_u32(line, &pos, (int)sizeof(line), r->ans);
        append_str(line, &pos, (int)sizeof(line), " ts=");
        append_u32(line, &pos, (int)sizeof(line), r->ts);
        append_str(line, &pos, (int)sizeof(line), " te=");
        append_u32(line, &pos, (int)sizeof(line), r->te);
        append_str(line, &pos, (int)sizeof(line), " se=");
        append_u32(line, &pos, (int)sizeof(line), r->se);
        append_str(line, &pos, (int)sizeof(line), " sx=");
        append_u32(line, &pos, (int)sizeof(line), r->sx);
        append_str(line, &pos, (int)sizeof(line), " pseq=");
        append_u32(line, &pos, (int)sizeof(line), r->pseq);
        append_str(line, &pos, (int)sizeof(line), " rc=");
        append_i32(line, &pos, (int)sizeof(line), r->rc);
        host->log(line);
    }
    return 0;
}
