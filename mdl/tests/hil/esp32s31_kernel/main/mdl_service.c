#include "mdl_service.h"

#include <string.h>

typedef enum {
    SVC_STATE_EMPTY = 0,
    SVC_STATE_STAGING,  /* Registered during INITIALIZE; invisible until COMMIT */
    SVC_STATE_ACTIVE,
    SVC_STATE_UNLOADED,
    SVC_STATE_CRASHED,
} svc_state_t;

typedef struct {
    svc_state_t       state;
    char              name[MDL_SVC_NAME_MAX];
    uint16_t          ver_major;
    uint16_t          ver_minor;
    uint16_t          generation;    /* Service version generation (for stale handle detection) */
    mdl_inst_id_t     provider_inst; /* Exact owning module instance (slot_id + generation) */
    mdl_svc_handler_t handler;       /* Strictly private to kernel broker; never exposed! */
    void             *handler_ctx;
} svc_entry_t;

typedef struct {
    bool          in_use;
    mdl_inst_id_t owner_inst;
    uint16_t      svc_idx;
    uint16_t      bound_generation;
    uint16_t      req_major;
    uint16_t      min_minor;
} handle_entry_t;

typedef struct {
    bool          in_use;
    mdl_inst_id_t consumer_inst;
    mdl_inst_id_t provider_inst;
    char          service_name[MDL_SVC_NAME_MAX];
    uint16_t      req_major;
    uint16_t      min_minor;
} dep_entry_t;

typedef struct {
    bool            in_use;
    mdl_inst_id_t   owner_inst;
    char            topic[MDL_SVC_NAME_MAX];
    mdl_svc_event_t q[MDL_SVC_SUB_Q_DEPTH];
    uint8_t         head;
    uint8_t         tail;
    uint8_t         count;
    uint32_t        dropped;
} sub_entry_t;

static svc_entry_t          s_svcs[MDL_SVC_MAX_SERVICES];
static handle_entry_t       s_handles[MDL_SVC_MAX_HANDLES];
static dep_entry_t          s_deps[MDL_SVC_MAX_DEPS];
static sub_entry_t          s_subs[MDL_SVC_MAX_SUBS];
static mdl_svc_broker_ops_t s_ops;
static uint16_t             s_next_gen = 1u;

static mdl_svc_handle_t encode_handle(uint16_t hidx, uint16_t gen)
{
    return (((uint32_t)gen) << 16) | ((uint32_t)(hidx + 1u));
}

static bool decode_handle(mdl_svc_handle_t h, uint16_t *out_hidx, uint16_t *out_gen)
{
    uint32_t low = h & 0xFFFFu;
    if (low == 0u || low > MDL_SVC_MAX_HANDLES) return false;
    *out_hidx = (uint16_t)(low - 1u);
    *out_gen  = (uint16_t)(h >> 16);
    return true;
}

static uint16_t bump_gen(void)
{
    s_next_gen++;
    if (s_next_gen == 0u) s_next_gen = 1u;
    return s_next_gen;
}

static bool valid_name(const char *s)
{
    if (s == NULL || s[0] == '\0') return false;
    size_t n = strnlen(s, MDL_SVC_NAME_MAX);
    return (n > 0u && n < MDL_SVC_NAME_MAX);
}

static bool valid_inst(mdl_inst_id_t id)
{
    return (id.slot_id >= 0 && id.slot_id < MDL_SVC_MAX_SLOTS && id.generation != 0u);
}

/* Find the currently ACTIVE entry for `name` (never returns STAGING). */
static int find_active_svc(const char *name)
{
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_ACTIVE &&
            strncmp(s_svcs[i].name, name, MDL_SVC_NAME_MAX) == 0) {
            return i;
        }
    }
    return -1;
}

/* Find a STAGING entry for (`name`, `inst`). */
static int find_staging_svc(const char *name, mdl_inst_id_t inst)
{
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_STAGING &&
            mdl_inst_eq(s_svcs[i].provider_inst, inst) &&
            strncmp(s_svcs[i].name, name, MDL_SVC_NAME_MAX) == 0) {
            return i;
        }
    }
    return -1;
}

/* Find any tombstone (UNLOADED/CRASHED) with same name to reuse if needed. */
static int find_tombstone_svc(const char *name)
{
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if ((s_svcs[i].state == SVC_STATE_UNLOADED || s_svcs[i].state == SVC_STATE_CRASHED) &&
            strncmp(s_svcs[i].name, name, MDL_SVC_NAME_MAX) == 0) {
            return i;
        }
    }
    return -1;
}

static int alloc_svc_slot(void)
{
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_EMPTY) return i;
    }
    /* Recycle an inactive tombstone if table is full (preserve ACTIVE & STAGING). */
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_UNLOADED || s_svcs[i].state == SVC_STATE_CRASHED) {
            return i;
        }
    }
    return -1;
}

void mdl_svc_broker_init(const mdl_svc_broker_ops_t *ops)
{
    memset(s_svcs, 0, sizeof(s_svcs));
    memset(s_handles, 0, sizeof(s_handles));
    memset(s_deps, 0, sizeof(s_deps));
    memset(s_subs, 0, sizeof(s_subs));
    memset(&s_ops, 0, sizeof(s_ops));
    s_next_gen = 1u;
    if (ops != NULL) {
        s_ops = *ops;
    }
}

int mdl_svc_broker_register(mdl_inst_id_t caller_inst, bool is_staging,
                            const char *name,
                            uint16_t ver_major, uint16_t ver_minor,
                            mdl_svc_handler_t handler, void *ctx)
{
    if (!valid_inst(caller_inst) || !valid_name(name) || handler == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }

    int active_idx = find_active_svc(name);

    if (is_staging) {
        /*
         * INITIALIZE phase (transactional hot-swap):
         *   - If another DIFFERENT slot already owns ACTIVE `name`, reject conflict!
         *   - If the SAME slot's older instance owns ACTIVE `name`, leave that ACTIVE
         *     entry 100% untouched and create a separate STAGING candidate entry for
         *     `caller_inst` so rollback preserves the old service intact!
         */
        if (active_idx >= 0 && s_svcs[active_idx].provider_inst.slot_id != caller_inst.slot_id) {
            return MDL_SVC_ERR_ALREADY_EXISTS;
        }
        int stg = find_staging_svc(name, caller_inst);
        if (stg < 0) stg = alloc_svc_slot();
        if (stg < 0) return MDL_SVC_ERR_TABLE_FULL;

        svc_entry_t *e = &s_svcs[stg];
        memset(e, 0, sizeof(*e));
        e->state         = SVC_STATE_STAGING;
        strncpy(e->name, name, MDL_SVC_NAME_MAX - 1u);
        e->ver_major     = ver_major;
        e->ver_minor     = ver_minor;
        e->generation    = bump_gen();
        e->provider_inst = caller_inst;
        e->handler       = handler;
        e->handler_ctx   = ctx;
        return MDL_SVC_OK;
    }

    /* Non-staging registration (normal running instance registering/upgrading its own service). */
    if (active_idx >= 0) {
        svc_entry_t *e = &s_svcs[active_idx];
        if (!mdl_inst_eq(e->provider_inst, caller_inst)) {
            return MDL_SVC_ERR_ALREADY_EXISTS;
        }
        e->ver_major     = ver_major;
        e->ver_minor     = ver_minor;
        e->generation    = bump_gen(); /* Invalidate old handles on in-place upgrade */
        e->handler       = handler;
        e->handler_ctx   = ctx;
        return MDL_SVC_OK;
    }

    int idx = find_tombstone_svc(name);
    if (idx < 0) idx = alloc_svc_slot();
    if (idx < 0) return MDL_SVC_ERR_TABLE_FULL;

    svc_entry_t *e = &s_svcs[idx];
    memset(e, 0, sizeof(*e));
    e->state         = SVC_STATE_ACTIVE;
    strncpy(e->name, name, MDL_SVC_NAME_MAX - 1u);
    e->ver_major     = ver_major;
    e->ver_minor     = ver_minor;
    e->generation    = bump_gen();
    e->provider_inst = caller_inst;
    e->handler       = handler;
    e->handler_ctx   = ctx;
    return MDL_SVC_OK;
}

void mdl_svc_broker_commit_instance(mdl_inst_id_t old_inst, mdl_inst_id_t new_inst)
{
    /*
     * Atomic COMMIT transition:
     *   1. For every STAGING service owned by `new_inst`:
     *      - If an ACTIVE entry with the same name is owned by `old_inst` (same slot),
     *        update that entry IN-PLACE to `new_inst` and bump `generation` (so any
     *        existing handle pointing to that svc_idx sees STALE_HANDLE, NOT PROVIDER_GONE!),
     *        and clear the temporary STAGING slot.
     *      - Otherwise promote the STAGING slot directly to ACTIVE.
     *   2. Any service still ACTIVE on `old_inst` that `new_inst` did NOT re-register
     *      is marked UNLOADED with bumped generation.
     */
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state != SVC_STATE_STAGING ||
            !mdl_inst_eq(s_svcs[i].provider_inst, new_inst)) {
            continue;
        }
        int active_idx = find_active_svc(s_svcs[i].name);
        if (active_idx >= 0 && mdl_inst_is_valid(old_inst) &&
            mdl_inst_eq(s_svcs[active_idx].provider_inst, old_inst)) {
            svc_entry_t *dst = &s_svcs[active_idx];
            dst->ver_major     = s_svcs[i].ver_major;
            dst->ver_minor     = s_svcs[i].ver_minor;
            dst->generation    = bump_gen(); /* Strictly invalidates all handles bound to old_inst! */
            dst->provider_inst = new_inst;
            dst->handler       = s_svcs[i].handler;
            dst->handler_ctx   = s_svcs[i].handler_ctx;
            dst->state         = SVC_STATE_ACTIVE;
            memset(&s_svcs[i], 0, sizeof(s_svcs[i]));
        } else {
            /* Clear any stale tombstone with the same name before activating. */
            int tomb = find_tombstone_svc(s_svcs[i].name);
            if (tomb >= 0 && tomb != i) {
                memset(&s_svcs[tomb], 0, sizeof(s_svcs[tomb]));
            }
            s_svcs[i].state      = SVC_STATE_ACTIVE;
            s_svcs[i].generation = bump_gen();
        }
    }

    if (mdl_inst_is_valid(old_inst)) {
        for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
            if (s_svcs[i].state == SVC_STATE_ACTIVE &&
                mdl_inst_eq(s_svcs[i].provider_inst, old_inst)) {
                s_svcs[i].state       = SVC_STATE_UNLOADED;
                s_svcs[i].handler     = NULL;
                s_svcs[i].handler_ctx = NULL;
                s_svcs[i].generation  = bump_gen();
            }
        }
    }
}

void mdl_svc_broker_rollback_instance(mdl_inst_id_t new_inst)
{
    /* Discard ONLY `new_inst`'s staging services, handles, deps, and subs; old_inst untouched! */
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if ((s_svcs[i].state == SVC_STATE_STAGING || s_svcs[i].state == SVC_STATE_ACTIVE) &&
            mdl_inst_eq(s_svcs[i].provider_inst, new_inst)) {
            memset(&s_svcs[i], 0, sizeof(s_svcs[i]));
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_HANDLES; i++) {
        if (s_handles[i].in_use && mdl_inst_eq(s_handles[i].owner_inst, new_inst)) {
            memset(&s_handles[i], 0, sizeof(s_handles[i]));
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use &&
            (mdl_inst_eq(s_deps[i].consumer_inst, new_inst) ||
             mdl_inst_eq(s_deps[i].provider_inst, new_inst))) {
            memset(&s_deps[i], 0, sizeof(s_deps[i]));
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && mdl_inst_eq(s_subs[i].owner_inst, new_inst)) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
        }
    }
}

int mdl_svc_broker_unregister(mdl_inst_id_t caller_inst, const char *name)
{
    if (!valid_inst(caller_inst) || !valid_name(name)) return MDL_SVC_ERR_INVALID_ARG;
    int idx = find_active_svc(name);
    if (idx < 0) return MDL_SVC_ERR_NOT_FOUND;
    if (!mdl_inst_eq(s_svcs[idx].provider_inst, caller_inst)) return MDL_SVC_ERR_PERMISSION;

    s_svcs[idx].state       = SVC_STATE_UNLOADED;
    s_svcs[idx].handler     = NULL;
    s_svcs[idx].handler_ctx = NULL;
    s_svcs[idx].generation  = bump_gen();
    return MDL_SVC_OK;
}

int mdl_svc_broker_query(const char *name, mdl_svc_info_t *out_info)
{
    if (!valid_name(name) || out_info == NULL) return MDL_SVC_ERR_INVALID_ARG;
    int idx = find_active_svc(name);
    if (idx < 0) return MDL_SVC_ERR_NOT_FOUND;

    memset(out_info, 0, sizeof(*out_info));
    strncpy(out_info->name, s_svcs[idx].name, MDL_SVC_NAME_MAX - 1u);
    out_info->ver_major     = s_svcs[idx].ver_major;
    out_info->ver_minor     = s_svcs[idx].ver_minor;
    out_info->generation    = s_svcs[idx].generation;
    out_info->provider_slot = s_svcs[idx].provider_inst.slot_id;
    out_info->active        = true;
    return MDL_SVC_OK;
}

int mdl_svc_broker_acquire(mdl_inst_id_t caller_inst, const char *name,
                           uint16_t req_major, uint16_t min_minor,
                           mdl_svc_handle_t *out_handle)
{
    if (!valid_inst(caller_inst) || !valid_name(name) || out_handle == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    *out_handle = MDL_SVC_INVALID_HANDLE;

    int idx = find_active_svc(name);
    if (idx < 0) return MDL_SVC_ERR_NOT_FOUND;

    svc_entry_t *e = &s_svcs[idx];
    if (e->ver_major != req_major || e->ver_minor < min_minor) {
        return MDL_SVC_ERR_VERSION_MISMATCH;
    }

    int hidx = -1;
    for (int i = 0; i < MDL_SVC_MAX_HANDLES; i++) {
        if (!s_handles[i].in_use) {
            hidx = i;
            break;
        }
    }
    if (hidx < 0) return MDL_SVC_ERR_TABLE_FULL;

    s_handles[hidx].in_use           = true;
    s_handles[hidx].owner_inst       = caller_inst;
    s_handles[hidx].svc_idx          = (uint16_t)idx;
    s_handles[hidx].bound_generation = e->generation;
    s_handles[hidx].req_major        = req_major;
    s_handles[hidx].min_minor        = min_minor;
    *out_handle = encode_handle((uint16_t)hidx, e->generation);
    return MDL_SVC_OK;
}

int mdl_svc_broker_release(mdl_inst_id_t caller_inst, mdl_svc_handle_t handle)
{
    uint16_t hidx = 0, hgen = 0;
    if (!valid_inst(caller_inst) || !decode_handle(handle, &hidx, &hgen)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    if (!s_handles[hidx].in_use || s_handles[hidx].bound_generation != hgen) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }
    if (!mdl_inst_eq(s_handles[hidx].owner_inst, caller_inst)) {
        return MDL_SVC_ERR_PERMISSION;
    }
    memset(&s_handles[hidx], 0, sizeof(s_handles[hidx]));
    return MDL_SVC_OK;
}

int mdl_svc_broker_call(mdl_inst_id_t caller_inst, mdl_svc_handle_t handle, uint32_t opcode,
                        const void *req, uint16_t req_len,
                        void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                        uint32_t timeout_ms)
{
    if (out_resp_len != NULL) *out_resp_len = 0u;
    if (!valid_inst(caller_inst)) return MDL_SVC_ERR_INVALID_ARG;
    if (req_len > MDL_SVC_MAX_PAYLOAD || resp_cap > MDL_SVC_MAX_PAYLOAD) {
        return MDL_SVC_ERR_PAYLOAD_TOO_BIG;
    }
    if ((req_len > 0u && req == NULL) || (resp_cap > 0u && resp == NULL)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }

    uint16_t hidx = 0, hgen = 0;
    if (!decode_handle(handle, &hidx, &hgen)) return MDL_SVC_ERR_INVALID_ARG;

    handle_entry_t *he = &s_handles[hidx];
    if (!he->in_use || he->bound_generation != hgen) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }
    if (!mdl_inst_eq(he->owner_inst, caller_inst)) {
        return MDL_SVC_ERR_PERMISSION;
    }
    if (he->svc_idx >= MDL_SVC_MAX_SERVICES) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }

    svc_entry_t *se = &s_svcs[he->svc_idx];
    if (se->state == SVC_STATE_CRASHED) {
        return MDL_SVC_ERR_PROVIDER_CRASHED;
    }
    if (se->state == SVC_STATE_UNLOADED || se->state == SVC_STATE_EMPTY) {
        return MDL_SVC_ERR_PROVIDER_GONE;
    }
    if (se->state != SVC_STATE_ACTIVE || se->generation != he->bound_generation || se->handler == NULL) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }

    uint8_t req_copy[MDL_SVC_MAX_PAYLOAD];
    uint8_t resp_copy[MDL_SVC_MAX_PAYLOAD];
    if (req_len > 0u) memcpy(req_copy, req, req_len);
    memset(resp_copy, 0, sizeof(resp_copy));
    uint16_t actual_resp_len = 0u;

    int rc;
    if (s_ops.dispatch_fn != NULL) {
        rc = s_ops.dispatch_fn(caller_inst, se->provider_inst, se->handler, se->handler_ctx,
                               opcode, req_copy, req_len,
                               resp_copy, resp_cap, &actual_resp_len,
                               timeout_ms, s_ops.user_ctx);
    } else {
        rc = se->handler(opcode, req_copy, req_len,
                         resp_copy, resp_cap, &actual_resp_len, se->handler_ctx);
    }

    if (rc == MDL_SVC_OK && actual_resp_len > 0u) {
        if (actual_resp_len > resp_cap) actual_resp_len = resp_cap;
        if (resp != NULL) memcpy(resp, resp_copy, actual_resp_len);
        if (out_resp_len != NULL) *out_resp_len = actual_resp_len;
    }
    return rc;
}

static bool dep_can_reach(int from_slot, int target_slot, bool visited[MDL_SVC_MAX_SLOTS])
{
    if (from_slot == target_slot) return true;
    if (from_slot < 0 || from_slot >= MDL_SVC_MAX_SLOTS || visited[from_slot]) return false;
    visited[from_slot] = true;
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use && s_deps[i].consumer_inst.slot_id == from_slot) {
            if (dep_can_reach(s_deps[i].provider_inst.slot_id, target_slot, visited)) {
                return true;
            }
        }
    }
    return false;
}

int mdl_svc_broker_declare_dep(mdl_inst_id_t caller_inst, const char *service_name,
                               uint16_t req_major, uint16_t min_minor)
{
    if (!valid_inst(caller_inst) || !valid_name(service_name)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    int sidx = find_active_svc(service_name);
    if (sidx < 0) return MDL_SVC_ERR_DEP_MISSING;

    svc_entry_t *se = &s_svcs[sidx];
    if (se->ver_major != req_major || se->ver_minor < min_minor) {
        return MDL_SVC_ERR_VERSION_MISMATCH;
    }

    bool visited[MDL_SVC_MAX_SLOTS];
    memset(visited, 0, sizeof(visited));
    if (dep_can_reach(se->provider_inst.slot_id, caller_inst.slot_id, visited)) {
        return MDL_SVC_ERR_CYCLE;
    }

    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use && mdl_inst_eq(s_deps[i].consumer_inst, caller_inst) &&
            strncmp(s_deps[i].service_name, service_name, MDL_SVC_NAME_MAX) == 0) {
            s_deps[i].provider_inst = se->provider_inst;
            s_deps[i].req_major     = req_major;
            s_deps[i].min_minor     = min_minor;
            return MDL_SVC_OK;
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (!s_deps[i].in_use) {
            s_deps[i].in_use        = true;
            s_deps[i].consumer_inst = caller_inst;
            s_deps[i].provider_inst = se->provider_inst;
            strncpy(s_deps[i].service_name, service_name, MDL_SVC_NAME_MAX - 1u);
            s_deps[i].req_major     = req_major;
            s_deps[i].min_minor     = min_minor;
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_TABLE_FULL;
}

int mdl_svc_broker_subscribe(mdl_inst_id_t caller_inst, const char *topic)
{
    if (!valid_inst(caller_inst) || !valid_name(topic)) return MDL_SVC_ERR_INVALID_ARG;
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && mdl_inst_eq(s_subs[i].owner_inst, caller_inst) &&
            strncmp(s_subs[i].topic, topic, MDL_SVC_NAME_MAX) == 0) {
            return MDL_SVC_OK;
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (!s_subs[i].in_use) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
            s_subs[i].in_use     = true;
            s_subs[i].owner_inst = caller_inst;
            strncpy(s_subs[i].topic, topic, MDL_SVC_NAME_MAX - 1u);
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_TABLE_FULL;
}

int mdl_svc_broker_unsubscribe(mdl_inst_id_t caller_inst, const char *topic)
{
    if (!valid_inst(caller_inst) || !valid_name(topic)) return MDL_SVC_ERR_INVALID_ARG;
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && mdl_inst_eq(s_subs[i].owner_inst, caller_inst) &&
            strncmp(s_subs[i].topic, topic, MDL_SVC_NAME_MAX) == 0) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_NOT_FOUND;
}

int mdl_svc_broker_publish(mdl_inst_id_t caller_inst, const char *topic, uint32_t code,
                           const void *data, uint16_t data_len)
{
    (void)caller_inst;
    if (!valid_name(topic)) return MDL_SVC_ERR_INVALID_ARG;
    if (data_len > MDL_SVC_MAX_PAYLOAD) return MDL_SVC_ERR_PAYLOAD_TOO_BIG;
    if (data_len > 0u && data == NULL) return MDL_SVC_ERR_INVALID_ARG;

    mdl_svc_event_t evt;
    memset(&evt, 0, sizeof(evt));
    strncpy(evt.topic, topic, MDL_SVC_NAME_MAX - 1u);
    evt.code         = code;
    evt.timestamp_ms = (s_ops.now_ms_fn != NULL) ? s_ops.now_ms_fn() : 0u;
    evt.data_len     = data_len;
    if (data_len > 0u) memcpy(evt.data, data, data_len);

    int delivered = 0;
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (!s_subs[i].in_use || strncmp(s_subs[i].topic, topic, MDL_SVC_NAME_MAX) != 0) {
            continue;
        }
        sub_entry_t *sub = &s_subs[i];
        if (sub->count >= MDL_SVC_SUB_Q_DEPTH) {
            sub->head = (uint8_t)((sub->head + 1u) % MDL_SVC_SUB_Q_DEPTH);
            sub->count--;
            sub->dropped++;
        }
        sub->q[sub->tail] = evt;
        sub->tail = (uint8_t)((sub->tail + 1u) % MDL_SVC_SUB_Q_DEPTH);
        sub->count++;
        delivered++;
        if (s_ops.notify_evt_fn != NULL) {
            s_ops.notify_evt_fn(sub->owner_inst, &evt, s_ops.user_ctx);
        }
    }
    return delivered;
}

int mdl_svc_broker_poll_event(mdl_inst_id_t caller_inst, mdl_svc_event_t *out_evt)
{
    if (!valid_inst(caller_inst) || out_evt == NULL) return MDL_SVC_ERR_INVALID_ARG;
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && mdl_inst_eq(s_subs[i].owner_inst, caller_inst) && s_subs[i].count > 0u) {
            sub_entry_t *sub = &s_subs[i];
            *out_evt = sub->q[sub->head];
            sub->head = (uint8_t)((sub->head + 1u) % MDL_SVC_SUB_Q_DEPTH);
            sub->count--;
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_NOT_FOUND;
}

static void cleanup_instance_internal(mdl_inst_id_t inst, svc_state_t end_state)
{
    if (!valid_inst(inst)) return;

    /* 1. Retire ONLY services strictly owned by `inst` (exact slot_id + generation!). */
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if ((s_svcs[i].state == SVC_STATE_ACTIVE || s_svcs[i].state == SVC_STATE_STAGING) &&
            mdl_inst_eq(s_svcs[i].provider_inst, inst)) {
            if (s_svcs[i].state == SVC_STATE_STAGING) {
                memset(&s_svcs[i], 0, sizeof(s_svcs[i]));
            } else {
                s_svcs[i].state       = end_state;
                s_svcs[i].handler     = NULL;
                s_svcs[i].handler_ctx = NULL;
                s_svcs[i].generation  = bump_gen();
            }
        }
    }
    /* 2. Release ONLY handles owned by `inst`. */
    for (int i = 0; i < MDL_SVC_MAX_HANDLES; i++) {
        if (s_handles[i].in_use && mdl_inst_eq(s_handles[i].owner_inst, inst)) {
            memset(&s_handles[i], 0, sizeof(s_handles[i]));
        }
    }
    /* 3. Remove ONLY dependency edges belonging to `inst`. */
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use &&
            (mdl_inst_eq(s_deps[i].consumer_inst, inst) ||
             mdl_inst_eq(s_deps[i].provider_inst, inst))) {
            memset(&s_deps[i], 0, sizeof(s_deps[i]));
        }
    }
    /* 4. Remove ONLY topic subscriptions owned by `inst`. */
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && mdl_inst_eq(s_subs[i].owner_inst, inst)) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
        }
    }
}

void mdl_svc_broker_on_inst_unload(mdl_inst_id_t inst)
{
    cleanup_instance_internal(inst, SVC_STATE_UNLOADED);
}

void mdl_svc_broker_on_inst_crash(mdl_inst_id_t inst)
{
    cleanup_instance_internal(inst, SVC_STATE_CRASHED);
}

int mdl_svc_broker_list(mdl_svc_info_t *out_arr, int max_out)
{
    if (out_arr == NULL || max_out <= 0) return 0;
    int n = 0;
    for (int i = 0; i < MDL_SVC_MAX_SERVICES && n < max_out; i++) {
        if (s_svcs[i].state == SVC_STATE_ACTIVE) {
            memset(&out_arr[n], 0, sizeof(out_arr[n]));
            strncpy(out_arr[n].name, s_svcs[i].name, MDL_SVC_NAME_MAX - 1u);
            out_arr[n].ver_major     = s_svcs[i].ver_major;
            out_arr[n].ver_minor     = s_svcs[i].ver_minor;
            out_arr[n].generation    = s_svcs[i].generation;
            out_arr[n].provider_slot = s_svcs[i].provider_inst.slot_id;
            out_arr[n].active        = true;
            n++;
        }
    }
    return n;
}

void mdl_svc_broker_get_counts(mdl_svc_resource_counts_t *out)
{
    if (out == NULL) return;
    memset(out, 0, sizeof(*out));
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_ACTIVE)  out->active_services++;
        if (s_svcs[i].state == SVC_STATE_STAGING) out->staging_services++;
    }
    for (int i = 0; i < MDL_SVC_MAX_HANDLES; i++) {
        if (s_handles[i].in_use) out->active_handles++;
    }
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use) out->active_deps++;
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use) out->active_subs++;
    }
}
