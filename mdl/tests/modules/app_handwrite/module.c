/*
 * Dynamic Native LVGL App: Digit AI (INT8 16x16->32->10 Handwritten Digit MLP)
 *
 * Previously hardcoded in the host; now 100% decoupled into a dynamically
 * installable iPhone-style .mdl App! The Frozen Host contains ZERO neural
 * network weights, ZERO drawing logic, and ZERO handwrite UI code.
 */
#include <stdbool.h>
#include <stdint.h>
#include "host_api.h"
#include "mdl_dict_v1.h"
#include "mdl_ui_api.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("app_handwrite");
MDL_MODULE_COMMAND("infer");

typedef struct __attribute__((packed)) {
    mdl_dict_meta_hdr_t  hdr;
    int32_t              tpl_args[3];
    mdl_dict_param_def_t params[1];
    char                 tag[4];
} ai_app_meta_t;

__attribute__((used, section(".mdl_dict_meta")))
const ai_app_meta_t __mdl_dict_meta = {
    .hdr = {
        .magic          = MDL_DICT_META_MAGIC,
        .dict_ver       = MDL_DICT_VERSION,
        .dict_hash      = MDL_DICT_CRC32,
        .category_id    = MDL_DICT_CAT_AI,
        .tpl_arg_count  = 3u,
        .role_id        = MDL_DICT_ROLE_AI_MLP_INT8,
        .cap_bits       = MDL_DICT_CAP_DISPLAY_UI | MDL_DICT_CAP_TOUCH_INPUT |
                          MDL_DICT_CAP_AI_INT8 | MDL_DICT_CAP_CONSOLE_CMD |
                          MDL_DICT_CAP_RUNTIME_PARAMS,
        .param_count    = 1u,
        .custom_tag_len = 4u,
        .module_ver     = MDL_DICT_MOD_VER(2, 1),
    },
    .tpl_args = { 16, 16, 10 },
    .params = {
        {
            .key_id      = MDL_DICT_PARAM_CONFIDENCE_PCT,
            .value_type  = MDL_DICT_PTYPE_U32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = 0,
            .max_val     = 100,
            .default_val = 50,
        },
    },
    .tag = { 'I', 'N', 'T', '8' },
};

#include "weights.inc"

static const host_api_t *s_host = NULL;
static uint8_t s_grid[256];
static int32_t s_last_pred = -1;
static int32_t s_last_conf = 0;
static uint32_t s_last_us = 0;
static uint8_t s_scores[10];

static mdl_ui_obj_t s_canvas   = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_pred = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_meta = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_bars[10];

static void run_mlp(const uint8_t pix[256], int32_t *out_pred, int32_t *out_conf,
                    uint32_t *out_cyc, uint8_t scores[10])
{
    uint32_t c0 = s_host ? s_host->cycles() : 0u;

    int32_t h1[32];
    for (int i = 0; i < 32; i++) {
        int32_t acc = kB1[i];
        const int8_t *wrow = &kW1[i * 256];
        for (int j = 0; j < 256; j++) {
            acc += (int32_t)wrow[j] * (int32_t)pix[j];
        }
        if (acc < 0) acc = 0;
        int32_t q = acc >> 7;
        if (q > 127) q = 127;
        h1[i] = q;
    }

    int32_t logits[10];
    int32_t max_l = -2147483647;
    int best = 0;
    for (int o = 0; o < 10; o++) {
        int32_t acc = kB2[o];
        const int8_t *wrow = &kW2[o * 32];
        for (int i = 0; i < 32; i++) {
            acc += (int32_t)wrow[i] * h1[i];
        }
        logits[o] = acc;
        if (acc > max_l) {
            max_l = acc;
            best = o;
        }
    }

    uint32_t c1 = s_host ? s_host->cycles() : 0u;
    int32_t min_l = max_l;
    for (int o = 0; o < 10; o++) {
        if (logits[o] < min_l) min_l = logits[o];
    }
    int32_t span = max_l - min_l;
    if (span < 1) span = 1;
    int32_t sum = 0;
    int32_t shifted[10];
    for (int o = 0; o < 10; o++) {
        int32_t s = ((logits[o] - min_l) * 100) / span;
        int32_t sq = (s * s) / 100;
        shifted[o] = sq;
        sum += sq;
    }
    if (sum < 1) sum = 1;
    for (int o = 0; o < 10; o++) {
        int32_t p = (shifted[o] * 100) / sum;
        scores[o] = (uint8_t)((p > 100) ? 100 : p);
    }

    *out_pred = best;
    *out_conf = (int32_t)scores[best];
    *out_cyc = c1 - c0;
}

static void refresh_results(const mdl_ui_api_t *ui)
{
    if (s_lbl_pred != MDL_UI_OBJ_INVALID) {
        if (s_last_pred >= 0 && s_last_pred <= 9) {
            char d[2] = {(char)('0' + s_last_pred), '\0'};
            ui->label_set_text(s_lbl_pred, d);
        } else {
            ui->label_set_text(s_lbl_pred, "-");
        }
    }
    if (s_lbl_meta != MDL_UI_OBJ_INVALID) {
        char buf[48];
        ui->fmt_int(buf, sizeof(buf), "CONF ", s_last_conf, "%   INT8 MLP");
        ui->label_set_text(s_lbl_meta, buf);
    }
    for (int i = 0; i < 10; i++) {
        if (s_bars[i] != MDL_UI_OBJ_INVALID) {
            ui->bar_set_value(s_bars[i], (int32_t)s_scores[i]);
        }
    }
}

static void do_infer_and_show(const mdl_ui_api_t *ui)
{
    uint32_t cyc = 0;
    run_mlp(s_grid, &s_last_pred, &s_last_conf, &cyc, s_scores);
    s_last_us = cyc / 320u;
    refresh_results(ui);
}

static void on_canvas_evt(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)ud;
    int evt = MDL_UI_CANVAS_EVT(val);
    if (evt == MDL_UI_CANVAS_EVT_STROKE) {
        int gx = MDL_UI_CANVAS_GX(val);
        int gy = MDL_UI_CANVAS_GY(val);
        for (int dy = -1; dy <= 1; dy++) {
            for (int dx = -1; dx <= 1; dx++) {
                int nx = gx + dx;
                int ny = gy + dy;
                if (nx < 0 || nx >= 16 || ny < 0 || ny >= 16) continue;
                int add = (dx == 0 && dy == 0) ? 255 : ((dx == 0 || dy == 0) ? 145 : 70);
                int cur = (int)s_grid[ny * 16 + nx] + add;
                if (cur > 255) cur = 255;
                s_grid[ny * 16 + nx] = (uint8_t)cur;
                ui->canvas_set_cell(obj, nx, ny, (uint8_t)cur);
            }
        }
    } else if (evt == MDL_UI_CANVAS_EVT_RELEASE) {
        do_infer_and_show(ui);
    }
}

static void on_clear_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    for (int i = 0; i < 256; i++) s_grid[i] = 0;
    for (int i = 0; i < 10; i++) s_scores[i] = 0;
    s_last_pred = -1;
    s_last_conf = 0;
    if (s_canvas != MDL_UI_OBJ_INVALID) ui->canvas_clear(s_canvas);
    refresh_results(ui);
}

static void on_infer_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    do_infer_and_show(ui);
}

static void app_on_open(const mdl_ui_api_t *ui, mdl_ui_obj_t root)
{
    /* Left: 16x16 interactive touch canvas (18px * 16 = 288x288) + CLEAR / INFER */
    s_canvas = ui->canvas_create(root, 26, 12, 18, 16, on_canvas_evt, NULL);
    for (int y = 0; y < 16; y++) {
        for (int x = 0; x < 16; x++) {
            uint8_t v = s_grid[y * 16 + x];
            if (v) ui->canvas_set_cell(s_canvas, x, y, v);
        }
    }
    ui->btn_create(root, 26,  312, 136, 46, "CLEAR", 0xD97706, on_clear_btn, NULL);
    ui->btn_create(root, 178, 312, 136, 46, "INFER", 0x059669, on_infer_btn, NULL);

    /* Right: Prediction readout + 10-class probability bars */
    mdl_ui_obj_t rcard = ui->panel_create(root, 340, 12, 434, 346, 0x0F172A, 22);
    ui->label_create(rcard, 24, 16, "DYNAMIC INT8 DIGIT CLASSIFIER", MDL_UI_FONT_SM, 0x38BDF8);

    mdl_ui_obj_t dbox = ui->panel_create(rcard, 24, 46, 108, 108, 0x020617, 18);
    ui->obj_set_border(dbox, 2, 0x10B981);
    s_lbl_pred = ui->label_create(dbox, 36, 26, "-", MDL_UI_FONT_XL, 0x34D399);

    s_lbl_meta = ui->label_create(rcard, 150, 60, "Draw digit 0-9 on left", MDL_UI_FONT_MD, 0xF8FAFC);
    char pc_buf[36];
    ui->fmt_hex(pc_buf, sizeof(pc_buf), "MLP_PC: 0x", (uint32_t)(uintptr_t)&run_mlp, "");
    ui->label_create(rcard, 150, 102, pc_buf, MDL_UI_FONT_SM, 0x94A3B8);
    ui->label_create(rcard, 150, 128, "Zero AI code in Host Flash", MDL_UI_FONT_SM, 0x34D399);

    for (int d = 0; d < 10; d++) {
        int col = d / 5;
        int row = d % 5;
        int bx = 24 + col * 204;
        int by = 172 + row * 32;
        char dl[4] = {(char)('0' + d), ':', '\0', '\0'};
        ui->label_create(rcard, bx, by, dl, MDL_UI_FONT_SM, 0xCBD5E1);
        s_bars[d] = ui->bar_create(rcard, bx + 26, by + 3, 154, 14, 0, 100, 0, 0x06B6D4);
    }
    refresh_results(ui);
}

static void app_on_close(const mdl_ui_api_t *ui)
{
    (void)ui;
    s_canvas = s_lbl_pred = s_lbl_meta = MDL_UI_OBJ_INVALID;
    for (int i = 0; i < 10; i++) s_bars[i] = MDL_UI_OBJ_INVALID;
}

static int hex_nib(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    s_host = host;
    if (argc >= 2 && argv[1]) {
        for (int i = 0; i < 256; i++) {
            char hi = argv[1][i * 2];
            if (!hi) { s_grid[i] = 0; continue; }
            char lo = argv[1][i * 2 + 1];
            s_grid[i] = (uint8_t)((hex_nib(hi) << 4) | hex_nib(lo));
        }
    }
    uint32_t cyc = 0;
    run_mlp(s_grid, &s_last_pred, &s_last_conf, &cyc, s_scores);
    return s_last_pred;
}

int module_init(const host_api_t *host)
{
    s_host = host;
    const mdl_ui_api_t *ui = mdl_get_ui_api(host);
    if (ui == NULL) return -1;
    mdl_ui_app_desc_t desc = {
        .title        = "Digit AI",
        .icon_glyph   = "AI",
        .badge        = "INT8",
        .bg_color     = 0x06B6D4,
        .bg_color2    = 0x2563EB,
        .accent_color = 0x22D3EE,
        .on_open      = app_on_open,
        .on_close     = app_on_close,
    };
    return ui->register_app(&desc);
}
