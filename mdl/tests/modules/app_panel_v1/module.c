/*
 * Dynamic Native LVGL App: Smart Counter v1.0 (Step 7 T7.5 baseline)
 * Contains 1 interactive button [+1]; will be hot-upgraded live to v2.0!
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
    mdl_dict_param_def_t params[1];
    char                 custom_tag[4];
} pad_v1_meta_t;

__attribute__((used, section(".mdl_dict_meta")))
const pad_v1_meta_t __mdl_dict_meta = {
    .hdr = {
        .magic         = MDL_DICT_META_MAGIC,
        .dict_ver      = MDL_DICT_VERSION,
        .dict_hash     = MDL_DICT_CRC32,
        .category_id   = MDL_DICT_CAT_UI,
        .tpl_arg_count = 3,
        .role_id       = MDL_DICT_ROLE_UI_STATUS_DASHBOARD,
        .cap_bits      = MDL_DICT_CAP_DISPLAY_UI | MDL_DICT_CAP_TOUCH_INPUT | MDL_DICT_CAP_RUNTIME_PARAMS,
        .param_count   = 1,
        .custom_tag_len = 4,
        .module_ver    = MDL_DICT_MOD_VER(1, 0),
    },
    .tpl_args = {800, 480, 30},
    .params = {
        {
            .key_id      = MDL_DICT_PARAM_WINDOW_SIZE, /* Live counter value */
            .value_type  = MDL_DICT_PTYPE_I32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = -10000,
            .max_val     = 10000,
            .default_val = 0,
        },
    },
    .custom_tag = "V1.0",
};

static int32_t s_count = 0;
static mdl_ui_obj_t s_lbl_val = MDL_UI_OBJ_INVALID;

static void update_view(const mdl_ui_api_t *ui)
{
    char buf[32];
    ui->fmt_int(buf, sizeof(buf), "COUNT: ", s_count, "");
    if (s_lbl_val != MDL_UI_OBJ_INVALID) ui->label_set_text(s_lbl_val, buf);
}

static void on_inc_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    s_count += 1;
    ui->param_set(MDL_DICT_PARAM_WINDOW_SIZE, s_count);
    update_view(ui);
}

static void app_on_open(const mdl_ui_api_t *ui, mdl_ui_obj_t root)
{
    s_count = ui->param_get(MDL_DICT_PARAM_WINDOW_SIZE);
    mdl_ui_obj_t card = ui->panel_create(root, 120, 32, 560, 300, 0x0F172A, 24);
    ui->label_create(card, 36, 24, "SMART PAD v1.0 (1 CONTROL)", MDL_UI_FONT_MD, 0x38BDF8);
    s_lbl_val = ui->label_create(card, 36, 86, "COUNT: 0", MDL_UI_FONT_XL, 0xF8FAFC);
    /* Button center in screen coords: x = 120 + 180 + 100 = 400, y = 84 + 32 + 190 + 34 = 340 */
    ui->btn_create(card, 180, 190, 200, 68, "+1", 0x2563EB, on_inc_btn, NULL);
    update_view(ui);
}

static void app_on_close(const mdl_ui_api_t *ui)
{
    (void)ui;
    s_lbl_val = MDL_UI_OBJ_INVALID;
}

int module_init(const host_api_t *host)
{
    const mdl_ui_api_t *ui = mdl_get_ui_api(host);
    if (ui == NULL) return -1;
    mdl_ui_app_desc_t desc = {
        .title        = "Counter",
        .icon_glyph   = "+1",
        .badge        = "v1.0",
        .bg_color     = 0x0EA5E9,
        .bg_color2    = 0x2563EB,
        .accent_color = 0x38BDF8,
        .on_open      = app_on_open,
        .on_close     = app_on_close,
    };
    return ui->register_app(&desc);
}
