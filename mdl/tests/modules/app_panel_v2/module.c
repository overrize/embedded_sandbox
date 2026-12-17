/*
 * Dynamic Native LVGL App: Smart Counter v2.0 (Step 7 T7.5 Live Hot-Upgrade)
 * Same module name "smart_pad": atomically upgrades v1.0 in place (no reboot!)
 * Adds [-1], [x2] buttons + Threshold Slider + Progress Bar + WS2812 alert!
 */
#include <stdint.h>
#include "host_api.h"
#include "mdl_dict_v1.h"
#include "mdl_ui_api.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("smart_pad");

typedef struct __attribute__((packed)) {
    mdl_dict_meta_hdr_t  hdr;
    int32_t              tpl_args[3];
    mdl_dict_param_def_t params[2];
    char                 custom_tag[4];
} pad_v2_meta_t;

__attribute__((used, section(".mdl_dict_meta")))
const pad_v2_meta_t __mdl_dict_meta = {
    .hdr = {
        .magic         = MDL_DICT_META_MAGIC,
        .dict_ver      = MDL_DICT_VERSION,
        .dict_hash     = MDL_DICT_CRC32,
        .category_id   = MDL_DICT_CAT_UI,
        .tpl_arg_count = 3,
        .role_id       = MDL_DICT_ROLE_UI_STATUS_DASHBOARD,
        .cap_bits      = MDL_DICT_CAP_DISPLAY_UI | MDL_DICT_CAP_TOUCH_INPUT |
                         MDL_DICT_CAP_RUNTIME_PARAMS | MDL_DICT_CAP_GPIO,
        .param_count   = 2,
        .custom_tag_len = 4,
        .module_ver    = MDL_DICT_MOD_VER(2, 0),
    },
    .tpl_args = {800, 480, 30},
    .params = {
        {
            .key_id      = MDL_DICT_PARAM_WINDOW_SIZE, /* Live counter value */
            .value_type  = MDL_DICT_PTYPE_I32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = -10000,
            .max_val     = 10000,
            .default_val = 3,
        },
        {
            .key_id      = MDL_DICT_PARAM_THRESHOLD, /* Alert threshold */
            .value_type  = MDL_DICT_PTYPE_U32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = 1,
            .max_val     = 100,
            .default_val = 10,
        },
    },
    .custom_tag = "V2.0",
};

static int32_t s_count = 3;
static int32_t s_thresh = 10;
static mdl_ui_obj_t s_lbl_val = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_th  = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_bar     = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_sl_th   = MDL_UI_OBJ_INVALID;

static void update_view(const mdl_ui_api_t *ui)
{
    char buf[40];
    ui->fmt_int(buf, sizeof(buf), "COUNT: ", s_count, "");
    if (s_lbl_val != MDL_UI_OBJ_INVALID) ui->label_set_text(s_lbl_val, buf);
    ui->fmt_int(buf, sizeof(buf), "ALARM THRESHOLD: ", s_thresh, "");
    if (s_lbl_th != MDL_UI_OBJ_INVALID) ui->label_set_text(s_lbl_th, buf);

    int32_t pct = (s_thresh > 0) ? ((s_count * 100) / s_thresh) : 0;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    if (s_bar != MDL_UI_OBJ_INVALID) ui->bar_set_value(s_bar, pct);

    /* Hardware feedback: red LED when count >= threshold, emerald green otherwise */
    if (s_count >= s_thresh) ui->ws2812_set(180, 12, 12);
    else ui->ws2812_set(10, 100, 40);
}

static void on_inc_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    s_count += 1;
    ui->param_set(MDL_DICT_PARAM_WINDOW_SIZE, s_count);
    update_view(ui);
}

static void on_dec_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    s_count -= 1;
    ui->param_set(MDL_DICT_PARAM_WINDOW_SIZE, s_count);
    update_view(ui);
}

static void on_mul2_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    s_count *= 2;
    ui->param_set(MDL_DICT_PARAM_WINDOW_SIZE, s_count);
    update_view(ui);
}

static void on_thresh_slider(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)ud;
    s_thresh = val;
    ui->param_set(MDL_DICT_PARAM_THRESHOLD, s_thresh);
    update_view(ui);
}

static void app_on_param(const mdl_ui_api_t *ui, uint16_t key_id, int32_t val)
{
    if (key_id == MDL_DICT_PARAM_WINDOW_SIZE) s_count = val;
    else if (key_id == MDL_DICT_PARAM_THRESHOLD) {
        s_thresh = val;
        if (s_sl_th != MDL_UI_OBJ_INVALID) ui->slider_set_value(s_sl_th, s_thresh);
    }
    update_view(ui);
}

static void app_on_open(const mdl_ui_api_t *ui, mdl_ui_obj_t root)
{
    s_count = ui->param_get(MDL_DICT_PARAM_WINDOW_SIZE);
    s_thresh = ui->param_get(MDL_DICT_PARAM_THRESHOLD);

    mdl_ui_obj_t card = ui->panel_create(root, 60, 18, 680, 336, 0x0F172A, 24);
    ui->label_create(card, 30, 18, "SMART PAD v2.0 (HOT-UPGRADED: +3 NEW CONTROLS)", MDL_UI_FONT_MD, 0x34D399);
    s_lbl_val = ui->label_create(card, 30, 58, "COUNT: 3", MDL_UI_FONT_XL, 0xF8FAFC);
    s_bar     = ui->bar_create(card, 360, 74, 290, 26, 0, 100, 30, 0x10B981);

    /* 3 Action Buttons: [-1], [+1], [x2]
     * [x2] screen center: x = 60 + 450 + 95 = 605, y = 84 + 18 + 140 + 32 = 274 */
    ui->btn_create(card, 30,  140, 190, 64, "-1", 0x475569, on_dec_btn, NULL);
    ui->btn_create(card, 240, 140, 190, 64, "+1", 0x2563EB, on_inc_btn, NULL);
    ui->btn_create(card, 450, 140, 190, 64, "x2", 0x10B981, on_mul2_btn, NULL);

    s_lbl_th = ui->label_create(card, 30, 232, "ALARM THRESHOLD: 10", MDL_UI_FONT_MD, 0xFBBF24);
    s_sl_th  = ui->slider_create(card, 30, 276, 610, 22, 1, 100, s_thresh, 0xF59E0B, on_thresh_slider, NULL);
    update_view(ui);
}

static void app_on_close(const mdl_ui_api_t *ui)
{
    (void)ui;
    s_lbl_val = s_lbl_th = s_bar = s_sl_th = MDL_UI_OBJ_INVALID;
}

int module_init(const host_api_t *host)
{
    const mdl_ui_api_t *ui = mdl_get_ui_api(host);
    if (ui == NULL) return -1;
    mdl_ui_app_desc_t desc = {
        .title        = "Counter+",
        .icon_glyph   = "x2",
        .badge        = "v2.0",
        .bg_color     = 0x10B981,
        .bg_color2    = 0x059669,
        .accent_color = 0x34D399,
        .on_open      = app_on_open,
        .on_close     = app_on_close,
        .on_param     = app_on_param,
    };
    return ui->register_app(&desc);
}
