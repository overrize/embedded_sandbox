/*
 * Dynamic Native LVGL App: RGB Lab (Step 7 T7.3)
 *
 * Zero code for this app exists in the Frozen Host firmware.
 * When pushed via Harness SDK (no reboot), an iPhone-style squircle icon
 * appears on the Aurora SpringBoard desktop. Opening it runs native RV32/ARM
 * code directly from dynamically allocated EXEC SRAM, driving:
 *   - 3 LVGL sliders (R / G / B) + live RGB color swatch
 *   - Breath animation switch (LVGL timer -> on_tick)
 *   - Real Korvo-1 onboard WS2812 RGB LED (GPIO37 via RMT)
 *   - Bidirectional Harness live parameter sync (brightness / enable)
 *   - Real callback PC display proving execution inside dynamic EXEC SRAM
 */
#include <stdbool.h>
#include <stdint.h>
#include "host_api.h"
#include "mdl_dict_v1.h"
#include "mdl_ui_api.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("app_rgb_lab");

/* Compact 54-byte dictionary metadata for zero-cache Harness inspect */
typedef struct __attribute__((packed)) {
    mdl_dict_meta_hdr_t  hdr;
    int32_t              tpl_args[2];
    mdl_dict_param_def_t params[2];
    char                 custom_tag[7];
} rgb_dict_meta_t;

__attribute__((used, section(".mdl_dict_meta")))
const rgb_dict_meta_t __mdl_dict_meta = {
    .hdr = {
        .magic         = MDL_DICT_META_MAGIC,
        .dict_ver      = MDL_DICT_VERSION,
        .dict_hash     = MDL_DICT_CRC32,
        .category_id   = MDL_DICT_CAT_UI,
        .tpl_arg_count = 2,
        .role_id       = MDL_DICT_ROLE_UI_LED_INDICATOR,
        .cap_bits      = MDL_DICT_CAP_DISPLAY_UI | MDL_DICT_CAP_TOUCH_INPUT |
                         MDL_DICT_CAP_RUNTIME_PARAMS | MDL_DICT_CAP_GPIO,
        .param_count   = 2,
        .custom_tag_len = 7,
        .module_ver    = MDL_DICT_MOD_VER(1, 0),
    },
    .tpl_args = {37, 40},
    .params = {
        {
            .key_id      = MDL_DICT_PARAM_BRIGHTNESS, /* R/Master brightness 0..255 */
            .value_type  = MDL_DICT_PTYPE_U32,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = 0,
            .max_val     = 255,
            .default_val = 96,
        },
        {
            .key_id      = MDL_DICT_PARAM_ENABLE, /* Breath mode 0/1 */
            .value_type  = MDL_DICT_PTYPE_BOOL,
            .flags       = MDL_DICT_PFLAG_WRITABLE,
            .min_val     = 0,
            .max_val     = 1,
            .default_val = 0,
        },
    },
    .custom_tag = "RGB_LAB",
};

static int32_t s_r = 96, s_g = 40, s_b = 200;
static bool    s_breath = false;
static uint32_t s_phase = 0;

static mdl_ui_obj_t s_swatch = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_sl_r   = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_sl_g   = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_sl_b   = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_sw_br  = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_r  = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_g  = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_b  = MDL_UI_OBJ_INVALID;
static mdl_ui_obj_t s_lbl_st = MDL_UI_OBJ_INVALID;

static void apply_rgb(const mdl_ui_api_t *ui, int32_t r, int32_t g, int32_t b)
{
    uint32_t rgb = (((uint32_t)(r & 0xFF)) << 16) |
                   (((uint32_t)(g & 0xFF)) << 8)  |
                   ((uint32_t)(b & 0xFF));
    if (s_swatch != MDL_UI_OBJ_INVALID) {
        ui->obj_set_bg_color(s_swatch, rgb);
    }
    ui->ws2812_set((uint8_t)r, (uint8_t)g, (uint8_t)b);

    char buf[32];
    if (s_lbl_r != MDL_UI_OBJ_INVALID) { ui->fmt_int(buf, sizeof(buf), "RED:   ", r, ""); ui->label_set_text(s_lbl_r, buf); }
    if (s_lbl_g != MDL_UI_OBJ_INVALID) { ui->fmt_int(buf, sizeof(buf), "GREEN: ", g, ""); ui->label_set_text(s_lbl_g, buf); }
    if (s_lbl_b != MDL_UI_OBJ_INVALID) { ui->fmt_int(buf, sizeof(buf), "BLUE:  ", b, ""); ui->label_set_text(s_lbl_b, buf); }
    if (s_lbl_st != MDL_UI_OBJ_INVALID) {
        ui->fmt_hex(buf, sizeof(buf), "WS2812 #", rgb, "");
        ui->label_set_text(s_lbl_st, buf);
    }
}

static void on_slider_r(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)ud;
    s_r = val;
    ui->param_set(MDL_DICT_PARAM_BRIGHTNESS, s_r);
    apply_rgb(ui, s_r, s_g, s_b);
}

static void on_slider_g(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)ud;
    s_g = val;
    apply_rgb(ui, s_r, s_g, s_b);
}

static void on_slider_b(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)ud;
    s_b = val;
    apply_rgb(ui, s_r, s_g, s_b);
}

static void on_breath_sw(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)ud;
    s_breath = (val != 0);
    ui->param_set(MDL_DICT_PARAM_ENABLE, s_breath ? 1 : 0);
    ui->set_timer_ms(s_breath ? 40u : 0u);
    if (!s_breath) apply_rgb(ui, s_r, s_g, s_b);
}

static void on_reset_btn(const mdl_ui_api_t *ui, mdl_ui_obj_t obj, int32_t val, void *ud)
{
    (void)obj; (void)val; (void)ud;
    s_r = 96; s_g = 40; s_b = 200; s_breath = false;
    ui->set_timer_ms(0u);
    ui->slider_set_value(s_sl_r, s_r);
    ui->slider_set_value(s_sl_g, s_g);
    ui->slider_set_value(s_sl_b, s_b);
    ui->switch_set_state(s_sw_br, false);
    ui->param_set(MDL_DICT_PARAM_BRIGHTNESS, s_r);
    ui->param_set(MDL_DICT_PARAM_ENABLE, 0);
    apply_rgb(ui, s_r, s_g, s_b);
}

static void app_on_tick(const mdl_ui_api_t *ui, uint32_t elapsed_ms)
{
    (void)elapsed_ms;
    if (!s_breath) return;
    s_phase = (s_phase + 6u) & 255u;
    int32_t tri = (s_phase < 128u) ? (int32_t)s_phase : (int32_t)(255u - s_phase);
    int32_t scale = 20 + (tri * 235) / 127; /* 20..255 */
    apply_rgb(ui, (s_r * scale) / 255, (s_g * scale) / 255, (s_b * scale) / 255);
}

static void app_on_param(const mdl_ui_api_t *ui, uint16_t key_id, int32_t val)
{
    if (key_id == MDL_DICT_PARAM_BRIGHTNESS) {
        s_r = val;
        if (s_sl_r != MDL_UI_OBJ_INVALID) ui->slider_set_value(s_sl_r, s_r);
        apply_rgb(ui, s_r, s_g, s_b);
    } else if (key_id == MDL_DICT_PARAM_ENABLE) {
        s_breath = (val != 0);
        if (s_sw_br != MDL_UI_OBJ_INVALID) ui->switch_set_state(s_sw_br, s_breath);
        ui->set_timer_ms(s_breath ? 40u : 0u);
        if (!s_breath) apply_rgb(ui, s_r, s_g, s_b);
    }
}

static void app_on_open(const mdl_ui_api_t *ui, mdl_ui_obj_t root)
{
    /* Sync initial state from live params */
    s_r = ui->param_get(MDL_DICT_PARAM_BRIGHTNESS);
    s_breath = (ui->param_get(MDL_DICT_PARAM_ENABLE) != 0);

    /* Left card: live RGB color swatch + native callback PC proof */
    mdl_ui_obj_t lcard = ui->panel_create(root, 24, 18, 286, 336, 0x0F172A, 22);
    s_swatch = ui->panel_create(lcard, 33, 24, 220, 196, 0x6028C8, 28);
    ui->obj_set_border(s_swatch, 3, 0xFFFFFF);
    s_lbl_st = ui->label_create(lcard, 33, 236, "WS2812 #000000", MDL_UI_FONT_MD, 0xF8FAFC);

    char pc_buf[40];
    uint32_t cb_pc = (uint32_t)(uintptr_t)&on_slider_r;
    ui->fmt_hex(pc_buf, sizeof(pc_buf), "CB_PC: 0x", cb_pc, "");
    ui->label_create(lcard, 33, 274, pc_buf, MDL_UI_FONT_SM, 0x38BDF8);
    ui->label_create(lcard, 33, 300, "GPIO37 RMT Hardware LED", MDL_UI_FONT_SM, 0x94A3B8);

    /* Right card: 3 interactive RGB sliders + Breath switch + Reset button */
    mdl_ui_obj_t rcard = ui->panel_create(root, 330, 18, 446, 336, 0x0F172A, 22);

    s_lbl_r = ui->label_create(rcard, 28, 22, "RED:   96", MDL_UI_FONT_MD, 0xFB7185);
    s_sl_r  = ui->slider_create(rcard, 28, 56, 390, 20, 0, 255, s_r, 0xEF4444, on_slider_r, NULL);

    s_lbl_g = ui->label_create(rcard, 28, 96, "GREEN: 40", MDL_UI_FONT_MD, 0x34D399);
    s_sl_g  = ui->slider_create(rcard, 28, 130, 390, 20, 0, 255, s_g, 0x10B981, on_slider_g, NULL);

    s_lbl_b = ui->label_create(rcard, 28, 170, "BLUE:  200", MDL_UI_FONT_MD, 0x60A5FA);
    s_sl_b  = ui->slider_create(rcard, 28, 204, 390, 20, 0, 255, s_b, 0x3B82F6, on_slider_b, NULL);

    ui->label_create(rcard, 28, 266, "BREATH MODE", MDL_UI_FONT_MD, 0xE2E8F0);
    s_sw_br = ui->switch_create(rcard, 196, 260, s_breath, 0x8B5CF6, on_breath_sw, NULL);
    ui->btn_create(rcard, 290, 254, 128, 46, "RESET", 0x334155, on_reset_btn, NULL);

    if (s_breath) ui->set_timer_ms(40u);
    apply_rgb(ui, s_r, s_g, s_b);
}

static void app_on_close(const mdl_ui_api_t *ui)
{
    ui->set_timer_ms(0u);
    s_swatch = s_sl_r = s_sl_g = s_sl_b = s_sw_br = MDL_UI_OBJ_INVALID;
    s_lbl_r = s_lbl_g = s_lbl_b = s_lbl_st = MDL_UI_OBJ_INVALID;
}

int module_init(const host_api_t *host)
{
    const mdl_ui_api_t *ui = mdl_get_ui_api(host);
    if (ui == NULL) return -1;

    mdl_ui_app_desc_t desc = {
        .title        = "RGB Lab",
        .icon_glyph   = "RGB",
        .badge        = "v1.0",
        .bg_color     = 0xF43F5E,
        .bg_color2    = 0x7C3AED,
        .accent_color = 0xFB7185,
        .on_open      = app_on_open,
        .on_close     = app_on_close,
        .on_tick      = app_on_tick,
        .on_param     = app_on_param,
    };
    return ui->register_app(&desc);
}
