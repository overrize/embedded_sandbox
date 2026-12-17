#include "mdl_service.h"

#include <string.h>

typedef enum {
    SVC_STATE_EMPTY = 0,
    SVC_STATE_ACTIVE,
    SVC_STATE_UNLOADED,
    SVC_STATE_CRASHED,
} svc_state_t;

typedef struct {
    svc_state_t       state;
    char              name[MDL_SVC_NAME_MAX];
    uint16_t          ver_major;
    uint16_t          ver_minor;
    uint16_t          generation;
    int16_t           provider_slot;
    mdl_svc_handler_t handler; /* Strictly private to kernel broker; never exposed! */
    void             *handler_ctx;
} svc_entry_t;

typedef struct {
    bool     in_use;
    int16_t  owner_slot;
    uint16_t svc_idx;
    uint16_t bound_generation;
    uint16_t req_major;
    uint16_t min_minor;
} handle_entry_t;

typedef struct {
    bool    in_use;
    int16_t consumer_slot;
    int16_t provider_slot;
    char    service_name[MDL_SVC_NAME_MAX];
    uint16_t req_major;
    uint16_t min_minor;
} dep_entry_t;

typedef struct {
    bool            in_use;
    int16_t         slot;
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

/* Handle encoding: [31:16] generation, [15:0] (handle_idx + 1) */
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

static int find_svc_by_name(const char *name)
{
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state != SVC_STATE_EMPTY &&
            strncmp(s_svcs[i].name, name, MDL_SVC_NAME_MAX) == 0) {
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

int mdl_svc_broker_register(int caller_slot, const char *name,
                            uint16_t ver_major, uint16_t ver_minor,
                            mdl_svc_handler_t handler, void *ctx)
{
    if (caller_slot < 0 || caller_slot >= MDL_SVC_MAX_SLOTS ||
        !valid_name(name) || handler == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }

    int idx = find_svc_by_name(name);
    if (idx >= 0) {
        svc_entry_t *e = &s_svcs[idx];
        /* Allow atomic upgrade/replacement if same provider or previous provider is gone. */
        if (e->state == SVC_STATE_ACTIVE && e->provider_slot != caller_slot) {
            return MDL_SVC_ERR_ALREADY_EXISTS;
        }
        e->state         = SVC_STATE_ACTIVE;
        e->ver_major     = ver_major;
        e->ver_minor     = ver_minor;
        e->generation    = bump_gen(); /* Immediately invalidates all pre-upgrade handles! */
        e->provider_slot = (int16_t)caller_slot;
        e->handler       = handler;
        e->handler_ctx   = ctx;
        return MDL_SVC_OK;
    }

    int free_idx = -1;
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_EMPTY) {
            free_idx = i;
            break;
        }
    }
    if (free_idx < 0) {
        /* Recycle an inactive tombstone slot if table is full. */
        for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
            if (s_svcs[i].state != SVC_STATE_ACTIVE) {
                free_idx = i;
                break;
            }
        }
    }
    if (free_idx < 0) return MDL_SVC_ERR_TABLE_FULL;

    svc_entry_t *e = &s_svcs[free_idx];
    memset(e, 0, sizeof(*e));
    e->state         = SVC_STATE_ACTIVE;
    strncpy(e->name, name, MDL_SVC_NAME_MAX - 1u);
    e->ver_major     = ver_major;
    e->ver_minor     = ver_minor;
    e->generation    = bump_gen();
    e->provider_slot = (int16_t)caller_slot;
    e->handler       = handler;
    e->handler_ctx   = ctx;
    return MDL_SVC_OK;
}

int mdl_svc_broker_unregister(int caller_slot, const char *name)
{
    if (!valid_name(name)) return MDL_SVC_ERR_INVALID_ARG;
    int idx = find_svc_by_name(name);
    if (idx < 0 || s_svcs[idx].state != SVC_STATE_ACTIVE) return MDL_SVC_ERR_NOT_FOUND;
    if (s_svcs[idx].provider_slot != caller_slot) return MDL_SVC_ERR_PERMISSION;

    s_svcs[idx].state = SVC_STATE_UNLOADED;
    s_svcs[idx].handler = NULL;
    s_svcs[idx].handler_ctx = NULL;
    s_svcs[idx].generation = bump_gen();
    return MDL_SVC_OK;
}

int mdl_svc_broker_query(const char *name, mdl_svc_info_t *out_info)
{
    if (!valid_name(name) || out_info == NULL) return MDL_SVC_ERR_INVALID_ARG;
    int idx = find_svc_by_name(name);
    if (idx < 0 || s_svcs[idx].state != SVC_STATE_ACTIVE) return MDL_SVC_ERR_NOT_FOUND;

    memset(out_info, 0, sizeof(*out_info));
    strncpy(out_info->name, s_svcs[idx].name, MDL_SVC_NAME_MAX - 1u);
    out_info->ver_major     = s_svcs[idx].ver_major;
    out_info->ver_minor     = s_svcs[idx].ver_minor;
    out_info->generation    = s_svcs[idx].generation;
    out_info->provider_slot = s_svcs[idx].provider_slot;
    out_info->active        = true;
    return MDL_SVC_OK;
}

int mdl_svc_broker_acquire(int caller_slot, const char *name,
                           uint16_t req_major, uint16_t min_minor,
                           mdl_svc_handle_t *out_handle)
{
    if (caller_slot < 0 || caller_slot >= MDL_SVC_MAX_SLOTS ||
        !valid_name(name) || out_handle == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    *out_handle = MDL_SVC_INVALID_HANDLE;

    int idx = find_svc_by_name(name);
    if (idx < 0 || s_svcs[idx].state != SVC_STATE_ACTIVE) {
        return MDL_SVC_ERR_NOT_FOUND;
    }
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
    s_handles[hidx].owner_slot       = (int16_t)caller_slot;
    s_handles[hidx].svc_idx          = (uint16_t)idx;
    s_handles[hidx].bound_generation = e->generation;
    s_handles[hidx].req_major        = req_major;
    s_handles[hidx].min_minor        = min_minor;
    *out_handle = encode_handle((uint16_t)hidx, e->generation);
    return MDL_SVC_OK;
}

int mdl_svc_broker_release(int caller_slot, mdl_svc_handle_t handle)
{
    uint16_t hidx = 0, hgen = 0;
    if (!decode_handle(handle, &hidx, &hgen)) return MDL_SVC_ERR_INVALID_ARG;
    if (!s_handles[hidx].in_use || s_handles[hidx].bound_generation != hgen) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }
    if (s_handles[hidx].owner_slot != caller_slot) {
        return MDL_SVC_ERR_PERMISSION;
    }
    memset(&s_handles[hidx], 0, sizeof(s_handles[hidx]));
    return MDL_SVC_OK;
}

int mdl_svc_broker_call(int caller_slot, mdl_svc_handle_t handle, uint32_t opcode,
                        const void *req, uint16_t req_len,
                        void *resp, uint16_t resp_cap, uint16_t *out_resp_len,
                        uint32_t timeout_ms)
{
    if (out_resp_len != NULL) *out_resp_len = 0u;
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
    if (he->owner_slot != caller_slot) {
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
    if (se->generation != he->bound_generation || se->handler == NULL) {
        return MDL_SVC_ERR_STALE_HANDLE;
    }

    /* Value-copy isolation buffers: provider NEVER sees caller memory pointers! */
    uint8_t req_copy[MDL_SVC_MAX_PAYLOAD];
    uint8_t resp_copy[MDL_SVC_MAX_PAYLOAD];
    if (req_len > 0u) memcpy(req_copy, req, req_len);
    memset(resp_copy, 0, sizeof(resp_copy));
    uint16_t actual_resp_len = 0u;

    int rc;
    if (s_ops.dispatch_fn != NULL) {
        rc = s_ops.dispatch_fn(se->provider_slot, se->handler, se->handler_ctx,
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

/* DFS cycle detection: returns true if `from_slot` can reach `target_slot` via s_deps[]. */
static bool dep_can_reach(int from_slot, int target_slot, bool visited[MDL_SVC_MAX_SLOTS])
{
    if (from_slot == target_slot) return true;
    if (from_slot < 0 || from_slot >= MDL_SVC_MAX_SLOTS || visited[from_slot]) return false;
    visited[from_slot] = true;
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use && s_deps[i].consumer_slot == from_slot) {
            if (dep_can_reach(s_deps[i].provider_slot, target_slot, visited)) {
                return true;
            }
        }
    }
    return false;
}

int mdl_svc_broker_declare_dep(int caller_slot, const char *service_name,
                               uint16_t req_major, uint16_t min_minor)
{
    if (caller_slot < 0 || caller_slot >= MDL_SVC_MAX_SLOTS || !valid_name(service_name)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    int sidx = find_svc_by_name(service_name);
    if (sidx < 0 || s_svcs[sidx].state != SVC_STATE_ACTIVE) {
        return MDL_SVC_ERR_DEP_MISSING;
    }
    svc_entry_t *se = &s_svcs[sidx];
    if (se->ver_major != req_major || se->ver_minor < min_minor) {
        return MDL_SVC_ERR_VERSION_MISMATCH;
    }
    int provider_slot = se->provider_slot;
    /* Adding edge caller_slot -> provider_slot creates a cycle iff provider_slot can reach caller_slot! */
    bool visited[MDL_SVC_MAX_SLOTS];
    memset(visited, 0, sizeof(visited));
    if (dep_can_reach(provider_slot, caller_slot, visited)) {
        return MDL_SVC_ERR_CYCLE;
    }

    /* Idempotent if exact edge already declared. */
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use && s_deps[i].consumer_slot == caller_slot &&
            strncmp(s_deps[i].service_name, service_name, MDL_SVC_NAME_MAX) == 0) {
            s_deps[i].provider_slot = (int16_t)provider_slot;
            s_deps[i].req_major = req_major;
            s_deps[i].min_minor = min_minor;
            return MDL_SVC_OK;
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (!s_deps[i].in_use) {
            s_deps[i].in_use        = true;
            s_deps[i].consumer_slot = (int16_t)caller_slot;
            s_deps[i].provider_slot = (int16_t)provider_slot;
            strncpy(s_deps[i].service_name, service_name, MDL_SVC_NAME_MAX - 1u);
            s_deps[i].req_major     = req_major;
            s_deps[i].min_minor     = min_minor;
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_TABLE_FULL;
}

int mdl_svc_broker_subscribe(int caller_slot, const char *topic)
{
    if (caller_slot < 0 || caller_slot >= MDL_SVC_MAX_SLOTS || !valid_name(topic)) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && s_subs[i].slot == caller_slot &&
            strncmp(s_subs[i].topic, topic, MDL_SVC_NAME_MAX) == 0) {
            return MDL_SVC_OK;
        }
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (!s_subs[i].in_use) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
            s_subs[i].in_use = true;
            s_subs[i].slot   = (int16_t)caller_slot;
            strncpy(s_subs[i].topic, topic, MDL_SVC_NAME_MAX - 1u);
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_TABLE_FULL;
}

int mdl_svc_broker_unsubscribe(int caller_slot, const char *topic)
{
    if (!valid_name(topic)) return MDL_SVC_ERR_INVALID_ARG;
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && s_subs[i].slot == caller_slot &&
            strncmp(s_subs[i].topic, topic, MDL_SVC_NAME_MAX) == 0) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_NOT_FOUND;
}

int mdl_svc_broker_publish(int caller_slot, const char *topic, uint32_t code,
                           const void *data, uint16_t data_len)
{
    (void)caller_slot;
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
            /* Backpressure: drop oldest to preserve freshest event. */
            sub->head = (uint8_t)((sub->head + 1u) % MDL_SVC_SUB_Q_DEPTH);
            sub->count--;
            sub->dropped++;
        }
        sub->q[sub->tail] = evt;
        sub->tail = (uint8_t)((sub->tail + 1u) % MDL_SVC_SUB_Q_DEPTH);
        sub->count++;
        delivered++;
        if (s_ops.notify_evt_fn != NULL) {
            s_ops.notify_evt_fn(sub->slot, &evt, s_ops.user_ctx);
        }
    }
    return delivered;
}

int mdl_svc_broker_poll_event(int caller_slot, mdl_svc_event_t *out_evt)
{
    if (caller_slot < 0 || caller_slot >= MDL_SVC_MAX_SLOTS || out_evt == NULL) {
        return MDL_SVC_ERR_INVALID_ARG;
    }
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && s_subs[i].slot == caller_slot && s_subs[i].count > 0u) {
            sub_entry_t *sub = &s_subs[i];
            *out_evt = sub->q[sub->head];
            sub->head = (uint8_t)((sub->head + 1u) % MDL_SVC_SUB_Q_DEPTH);
            sub->count--;
            return MDL_SVC_OK;
        }
    }
    return MDL_SVC_ERR_NOT_FOUND;
}

static void cleanup_slot_internal(int slot, svc_state_t end_state)
{
    /* 1. Mark all services provided by this slot as unloaded/crashed & bump generation. */
    for (int i = 0; i < MDL_SVC_MAX_SERVICES; i++) {
        if (s_svcs[i].state == SVC_STATE_ACTIVE && s_svcs[i].provider_slot == slot) {
            s_svcs[i].state = end_state;
            s_svcs[i].handler = NULL;
            s_svcs[i].handler_ctx = NULL;
            s_svcs[i].generation = bump_gen();
        }
    }
    /* 2. Release all handles owned by this slot. */
    for (int i = 0; i < MDL_SVC_MAX_HANDLES; i++) {
        if (s_handles[i].in_use && s_handles[i].owner_slot == slot) {
            memset(&s_handles[i], 0, sizeof(s_handles[i]));
        }
    }
    /* 3. Remove dependency edges owned by or pointing to this slot. */
    for (int i = 0; i < MDL_SVC_MAX_DEPS; i++) {
        if (s_deps[i].in_use &&
            (s_deps[i].consumer_slot == slot || s_deps[i].provider_slot == slot)) {
            memset(&s_deps[i], 0, sizeof(s_deps[i]));
        }
    }
    /* 4. Remove all topic subscriptions of this slot. */
    for (int i = 0; i < MDL_SVC_MAX_SUBS; i++) {
        if (s_subs[i].in_use && s_subs[i].slot == slot) {
            memset(&s_subs[i], 0, sizeof(s_subs[i]));
        }
    }
}

void mdl_svc_broker_on_slot_unload(int slot)
{
    cleanup_slot_internal(slot, SVC_STATE_UNLOADED);
}

void mdl_svc_broker_on_slot_crash(int slot)
{
    cleanup_slot_internal(slot, SVC_STATE_CRASHED);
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
            out_arr[n].provider_slot = s_svcs[i].provider_slot;
            out_arr[n].active        = true;
            n++;
        }
    }
    return n;
}
