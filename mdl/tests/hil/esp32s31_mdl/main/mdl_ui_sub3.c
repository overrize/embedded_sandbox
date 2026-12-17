#include "mdl_ui_sub3.h"

#include <inttypes.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "driver/i2c_master.h"
#include "esp_heap_caps.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_lvgl_port.h"
#include "esp_psram.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lvgl.h"
#include "mdl_persist_esp.h"
#include "mdl_ws2812_esp.h"

/* Official ESP32-S31-Korvo-1 V1.0/V1.1 + SUB3_V1.3 (ST7262 800x480 RGB565 + GT1151@0x14) */
#define LCD_W 800
#define LCD_H 480
#define STATUS_BAR_H 36
#define APP_NAV_H    48
#define HOME_BAR_H   24
#define APP_ROOT_H   (LCD_H - STATUS_BAR_H - APP_NAV_H - HOME_BAR_H) /* 372 */

#define UI_MAX_OBJS_PER_SLOT 64
#define UI_MAX_CBS_PER_SLOT  32

typedef struct {
    lv_obj_t         *obj;
    uint16_t         *canvas_buf; /* Non-NULL only for canvas widgets (PSRAM RGB565) */
    int32_t           grid_n;
    int32_t           cell_px;
    bool              in_use;
} ui_obj_entry_t;

typedef struct {
    bool              active;
    int               slot;
    mdl_ui_obj_t      handle;
    mdl_ui_event_cb_t cb;
    void             *user_data;
    int32_t           grid_n;
    int32_t           cell_px;
    int32_t           last_gx;
    int32_t           last_gy;
} ui_cb_entry_t;

typedef struct {
    bool              registered;
    char              mod_name[24];
    char              title[24];
    char              glyph[12];
    char              badge[16];
    uint32_t          bg_color;
    uint32_t          bg_color2;
    uint32_t          accent_color;
    uint32_t          text_addr;
    void             *data_base;
    void (*on_open)(const mdl_ui_api_t *ui, mdl_ui_obj_t root);
    void (*on_close)(const mdl_ui_api_t *ui);
    void (*on_tick)(const mdl_ui_api_t *ui, uint32_t elapsed_ms);
    void (*on_param)(const mdl_ui_api_t *ui, uint16_t key_id, int32_t val);

    uint32_t          timer_period_ms;
    int64_t           last_tick_us;

    int32_t           icon_cx;
    int32_t           icon_cy;
} ui_app_slot_t;

/* Only the single active foreground App holds live LVGL widgets/callbacks;
 * decoupling from ui_app_slot_t keeps 32-slot descriptor table under 5 KiB! */
static ui_obj_entry_t s_open_objs[UI_MAX_OBJS_PER_SLOT];
static ui_cb_entry_t  s_open_cbs[UI_MAX_CBS_PER_SLOT];

static esp_lcd_panel_handle_t s_panel = NULL;
static lv_display_t *s_disp = NULL;
static lv_indev_t *s_indev = NULL;
static i2c_master_bus_handle_t s_touch_bus = NULL;
static i2c_master_dev_handle_t s_gt1151 = NULL;
static esp_hb_snapshot_t (*s_hb_fn)(void) = NULL;

static bool s_lcd_ready = false;
static bool s_touch_ready = false;
static volatile uint32_t s_touch_points = 0;
static volatile uint32_t s_aurora_ticks = 0;

/* Virtual touch queue for automated Harness verification alongside real finger touch */
typedef struct {
    int32_t x;
    int32_t y;
    bool    pressed;
    uint8_t hold_ticks;
} vtouch_step_t;

#define VTOUCH_Q_CAP 24
static vtouch_step_t s_vtouch_q[VTOUCH_Q_CAP];
static volatile int s_vtouch_head = 0;
static volatile int s_vtouch_tail = 0;

/* SpringBoard LVGL objects (Frozen Host Shell — zero app business logic) */
static lv_obj_t *s_scr = NULL;
static lv_obj_t *s_orb[3] = {NULL, NULL, NULL};
static lv_obj_t *s_status_left = NULL;
static lv_obj_t *s_status_hb = NULL;
static lv_obj_t *s_status_right = NULL;
static lv_obj_t *s_home_layer = NULL;
static lv_obj_t *s_empty_card = NULL;
static lv_obj_t *s_icon_grid = NULL;
static lv_obj_t *s_dock_label = NULL;

static lv_obj_t *s_app_layer = NULL;
static lv_obj_t *s_app_nav_title = NULL;
static lv_obj_t *s_app_nav_pc = NULL;
static lv_obj_t *s_app_nav_badge = NULL;
static lv_obj_t *s_app_root = NULL;

static ui_app_slot_t s_apps[ESP_MDL_MAX_SLOTS];
static ui_app_slot_t s_staged_app;
static bool s_staging_mode = false;
static int s_open_slot = -1;
/* s_ctx_slot is strictly owned by CPU1 under lvgl_port_lock();
 * s_stage_* are strictly owned by CPU0 under s_rt_mtx during module_init() staging! */
static int s_ctx_slot = -1;
static int s_stage_slot = -1;
static char s_stage_mod_name[24] = {0};
static uint32_t s_stage_text_addr = 0;
static void *s_stage_data_base = NULL;

static const mdl_ui_api_t s_ui_api;

/* ---- Helper: count total LVGL objects recursively (for T7.6 zero-leak audit) ---- */
static uint32_t count_lv_objs(const lv_obj_t *root)
{
    if (root == NULL) return 0;
    uint32_t total = 1;
    uint32_t n = lv_obj_get_child_count(root);
    for (uint32_t i = 0; i < n; i++) {
        total += count_lv_objs(lv_obj_get_child(root, (int32_t)i));
    }
    return total;
}

static const lv_font_t *pick_font(uint32_t px)
{
    if (px >= 42u) return &lv_font_montserrat_48;
    if (px >= 26u) return &lv_font_montserrat_32;
    if (px >= 18u) return &lv_font_montserrat_20;
    if (px <= 12u) return &lv_font_montserrat_12;
    return &lv_font_montserrat_14;
}

/* ---- GT1151 capacitive touch + virtual tap/drag injection ---- */
static bool gt1151_init(void)
{
    i2c_master_bus_config_t bcfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = 0,
        .scl_io_num = 1,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    if (i2c_new_master_bus(&bcfg, &s_touch_bus) != ESP_OK) {
        return false;
    }
    if (i2c_master_probe(s_touch_bus, 0x14, 100) != ESP_OK) {
        return false;
    }
    i2c_device_config_t dcfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = 0x14,
        .scl_speed_hz = 400000,
    };
    return (i2c_master_bus_add_device(s_touch_bus, &dcfg, &s_gt1151) == ESP_OK);
}

static bool gt1151_read_point(int32_t *out_x, int32_t *out_y)
{
    if (s_gt1151 == NULL) return false;
    uint8_t reg[2] = {0x81, 0x4E};
    uint8_t st = 0;
    if (i2c_master_transmit_receive(s_gt1151, reg, 2, &st, 1, 15) != ESP_OK) return false;
    if ((st & 0x80u) == 0u) return false;

    uint8_t pts = st & 0x0Fu;
    bool hit = false;
    if (pts > 0u && pts <= 5u) {
        uint8_t preg[2] = {0x81, 0x50};
        uint8_t buf[4] = {0};
        if (i2c_master_transmit_receive(s_gt1151, preg, 2, buf, 4, 15) == ESP_OK) {
            int32_t x = (int32_t)((uint16_t)buf[0] | ((uint16_t)buf[1] << 8));
            int32_t y = (int32_t)((uint16_t)buf[2] | ((uint16_t)buf[3] << 8));
            if (x >= 0 && x < LCD_W && y >= 0 && y < LCD_H) {
                *out_x = x;
                *out_y = y;
                hit = true;
            }
        }
    }
    uint8_t clr[3] = {0x81, 0x4E, 0x00};
    i2c_master_transmit(s_gt1151, clr, 3, 15);
    return hit;
}

static void vtouch_push(int32_t x, int32_t y, bool pressed, uint8_t hold_ticks)
{
    int next = (s_vtouch_tail + 1) % VTOUCH_Q_CAP;
    if (next == s_vtouch_head) return;
    s_vtouch_q[s_vtouch_tail].x = x;
    s_vtouch_q[s_vtouch_tail].y = y;
    s_vtouch_q[s_vtouch_tail].pressed = pressed;
    s_vtouch_q[s_vtouch_tail].hold_ticks = hold_ticks;
    s_vtouch_tail = next;
}

void esp_ui_inject_tap(int32_t x, int32_t y)
{
    vtouch_push(x, y, true, 3);
    vtouch_push(x, y, false, 2);
}

void esp_ui_inject_drag(int32_t x1, int32_t y1, int32_t x2, int32_t y2)
{
    const int steps = 5;
    for (int i = 0; i <= steps; i++) {
        int32_t x = x1 + ((x2 - x1) * i) / steps;
        int32_t y = y1 + ((y2 - y1) * i) / steps;
        vtouch_push(x, y, true, 1);
    }
    vtouch_push(x2, y2, false, 2);
}

static void touch_indev_read_cb(lv_indev_t *indev, lv_indev_data_t *data)
{
    (void)indev;
    static int32_t last_x = 0, last_y = 0;
    static bool last_pressed = false;
    static int64_t last_hit_us = 0;

    if (s_vtouch_head != s_vtouch_tail) {
        vtouch_step_t *cur = &s_vtouch_q[s_vtouch_head];
        last_x = cur->x;
        last_y = cur->y;
        last_pressed = cur->pressed;
        if (cur->pressed) s_touch_points++;
        if (cur->hold_ticks > 1) {
            cur->hold_ticks--;
        } else {
            s_vtouch_head = (s_vtouch_head + 1) % VTOUCH_Q_CAP;
        }
        data->point.x = last_x;
        data->point.y = last_y;
        data->state = last_pressed ? LV_INDEV_STATE_PRESSED : LV_INDEV_STATE_RELEASED;
        return;
    }

    int32_t x = 0, y = 0;
    int64_t now = esp_timer_get_time();
    if (gt1151_read_point(&x, &y)) {
        last_x = x;
        last_y = y;
        last_pressed = true;
        last_hit_us = now;
        s_touch_points++;
    } else if (last_pressed && (now - last_hit_us) > 55000LL) {
        last_pressed = false;
    }

    data->point.x = last_x;
    data->point.y = last_y;
    data->state = last_pressed ? LV_INDEV_STATE_PRESSED : LV_INDEV_STATE_RELEASED;
}

/* ---- Slot object handle management (100% isolated & auto-reclaimed) ---- */
static mdl_ui_obj_t alloc_obj_handle(int slot, lv_obj_t *obj, uint16_t *canvas_buf,
                                     int32_t grid_n, int32_t cell_px)
{
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS || slot != s_open_slot || obj == NULL) {
        return MDL_UI_OBJ_INVALID;
    }
    for (int i = 0; i < UI_MAX_OBJS_PER_SLOT; i++) {
        if (!s_open_objs[i].in_use) {
            s_open_objs[i].obj = obj;
            s_open_objs[i].canvas_buf = canvas_buf;
            s_open_objs[i].grid_n = grid_n;
            s_open_objs[i].cell_px = cell_px;
            s_open_objs[i].in_use = true;
            /* Handle 1 = s_app_root, 2..65 = dynamic child handles */
            return (mdl_ui_obj_t)(i + 2);
        }
    }
    return MDL_UI_OBJ_INVALID;
}

static lv_obj_t *resolve_obj(int slot, mdl_ui_obj_t h, ui_obj_entry_t **out_entry)
{
    if (out_entry) *out_entry = NULL;
    if (h == 1) return s_app_root;
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS || slot != s_open_slot) return NULL;
    int idx = (int)h - 2;
    if (idx < 0 || idx >= UI_MAX_OBJS_PER_SLOT) return NULL;
    ui_obj_entry_t *e = &s_open_objs[idx];
    if (!e->in_use) return NULL;
    if (out_entry) *out_entry = e;
    return e->obj;
}

static ui_cb_entry_t *alloc_cb_entry(int slot, mdl_ui_obj_t h, mdl_ui_event_cb_t cb,
                                     void *user_data, int32_t grid_n, int32_t cell_px)
{
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS || slot != s_open_slot || cb == NULL) return NULL;
    for (int i = 0; i < UI_MAX_CBS_PER_SLOT; i++) {
        if (!s_open_cbs[i].active) {
            s_open_cbs[i].active = true;
            s_open_cbs[i].slot = slot;
            s_open_cbs[i].handle = h;
            s_open_cbs[i].cb = cb;
            s_open_cbs[i].user_data = user_data;
            s_open_cbs[i].grid_n = grid_n;
            s_open_cbs[i].cell_px = cell_px;
            s_open_cbs[i].last_gx = -1;
            s_open_cbs[i].last_gy = -1;
            return &s_open_cbs[i];
        }
    }
    return NULL;
}

/* Must be called under lvgl_port_lock() */
static void cleanup_slot_widgets_locked(int slot)
{
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS) return;
    ui_app_slot_t *a = &s_apps[slot];
    a->timer_period_ms = 0;

    if (s_open_slot != slot) {
        return;
    }

    /* Wipe callback bindings FIRST so LVGL cannot fire into module .text */
    for (int i = 0; i < UI_MAX_CBS_PER_SLOT; i++) {
        s_open_cbs[i].active = false;
        s_open_cbs[i].cb = NULL;
        s_open_cbs[i].user_data = NULL;
    }

    /* Delete all children of app_root cleanly, then free any PSRAM canvas buffers */
    if (s_app_root != NULL) {
        lv_obj_clean(s_app_root);
    }
    for (int i = 0; i < UI_MAX_OBJS_PER_SLOT; i++) {
        if (s_open_objs[i].in_use) {
            if (s_open_objs[i].canvas_buf != NULL) {
                heap_caps_free(s_open_objs[i].canvas_buf);
                s_open_objs[i].canvas_buf = NULL;
            }
            s_open_objs[i].obj = NULL;
            s_open_objs[i].in_use = false;
        }
    }
}

/* ---- LVGL event trampolines into module native .text ---- */
static void lv_btn_event_trampoline(lv_event_t *e)
{
    ui_cb_entry_t *ce = (ui_cb_entry_t *)lv_event_get_user_data(e);
    if (ce == NULL || !ce->active || ce->cb == NULL) return;
    if (ce->slot != s_open_slot) return;
    int prev = s_ctx_slot;
    s_ctx_slot = ce->slot;
    ce->cb(&s_ui_api, ce->handle, 1, ce->user_data);
    s_ctx_slot = prev;
}

static void lv_slider_event_trampoline(lv_event_t *e)
{
    ui_cb_entry_t *ce = (ui_cb_entry_t *)lv_event_get_user_data(e);
    if (ce == NULL || !ce->active || ce->cb == NULL) return;
    if (ce->slot != s_open_slot) return;
    lv_obj_t *target = lv_event_get_target_obj(e);
    int32_t val = lv_slider_get_value(target);
    int prev = s_ctx_slot;
    s_ctx_slot = ce->slot;
    ce->cb(&s_ui_api, ce->handle, val, ce->user_data);
    s_ctx_slot = prev;
}

static void lv_switch_event_trampoline(lv_event_t *e)
{
    ui_cb_entry_t *ce = (ui_cb_entry_t *)lv_event_get_user_data(e);
    if (ce == NULL || !ce->active || ce->cb == NULL) return;
    if (ce->slot != s_open_slot) return;
    lv_obj_t *target = lv_event_get_target_obj(e);
    int32_t val = lv_obj_has_state(target, LV_STATE_CHECKED) ? 1 : 0;
    int prev = s_ctx_slot;
    s_ctx_slot = ce->slot;
    ce->cb(&s_ui_api, ce->handle, val, ce->user_data);
    s_ctx_slot = prev;
}

static void lv_canvas_event_trampoline(lv_event_t *e)
{
    ui_cb_entry_t *ce = (ui_cb_entry_t *)lv_event_get_user_data(e);
    if (ce == NULL || !ce->active || ce->cb == NULL) return;
    if (ce->slot != s_open_slot) return;

    lv_event_code_t code = lv_event_get_code(e);
    int prev = s_ctx_slot;
    s_ctx_slot = ce->slot;

    if (code == LV_EVENT_PRESSING) {
        lv_indev_t *ind = lv_indev_active();
        if (ind != NULL) {
            lv_point_t pt;
            lv_indev_get_point(ind, &pt);
            lv_obj_t *target = lv_event_get_target_obj(e);
            lv_area_t area;
            lv_obj_get_coords(target, &area);
            int32_t gx = (pt.x - area.x1) / ce->cell_px;
            int32_t gy = (pt.y - area.y1) / ce->cell_px;
            if (gx >= 0 && gx < ce->grid_n && gy >= 0 && gy < ce->grid_n) {
                if (gx != ce->last_gx || gy != ce->last_gy) {
                    ce->last_gx = gx;
                    ce->last_gy = gy;
                    int32_t packed = (gx & 0xFF) | ((gy & 0xFF) << 8) | (MDL_UI_CANVAS_EVT_STROKE << 16);
                    ce->cb(&s_ui_api, ce->handle, packed, ce->user_data);
                }
            }
        }
    } else if (code == LV_EVENT_RELEASED) {
        ce->last_gx = -1;
        ce->last_gy = -1;
        int32_t packed = (MDL_UI_CANVAS_EVT_RELEASE << 16);
        ce->cb(&s_ui_api, ce->handle, packed, ce->user_data);
    }

    s_ctx_slot = prev;
}

/* ---- Forward declarations for SpringBoard transitions ---- */
static void rebuild_home_icons_locked(void);
static bool open_slot_locked(int slot);
static void go_home_locked(void);

/* ---- mdl_ui_api_t implementation (called by dynamic .mdl native code) ---- */

static int api_register_app(const mdl_ui_app_desc_t *desc)
{
    int slot = s_staging_mode ? s_stage_slot : s_ctx_slot;
    if (desc == NULL || slot < 0 || slot >= ESP_MDL_MAX_SLOTS) return -1;
    ui_app_slot_t *a = s_staging_mode ? &s_staged_app : &s_apps[slot];
    const char *mname = s_staging_mode ? s_stage_mod_name : s_apps[slot].mod_name;
    uint32_t taddr = s_staging_mode ? s_stage_text_addr : s_apps[slot].text_addr;
    void *dbase = s_staging_mode ? s_stage_data_base : s_apps[slot].data_base;
    memset(a, 0, sizeof(*a));
    a->registered = true;
    snprintf(a->mod_name, sizeof(a->mod_name), "%s", mname);
    snprintf(a->title, sizeof(a->title), "%s", desc->title ? desc->title : mname);
    snprintf(a->glyph, sizeof(a->glyph), "%s", desc->icon_glyph ? desc->icon_glyph : "APP");
    snprintf(a->badge, sizeof(a->badge), "%s", desc->badge ? desc->badge : "");
    a->bg_color = desc->bg_color ? desc->bg_color : 0x2563EB;
    a->bg_color2 = desc->bg_color2 ? desc->bg_color2 : 0x1D4ED8;
    a->accent_color = desc->accent_color ? desc->accent_color : 0x38BDF8;
    a->text_addr = taddr;
    a->data_base = dbase;
    a->on_open = desc->on_open;
    a->on_close = desc->on_close;
    a->on_tick = desc->on_tick;
    a->on_param = desc->on_param;
    a->timer_period_ms = 0;
    a->last_tick_us = 0;
    return 0;
}

static mdl_ui_obj_t api_panel_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                     int32_t w, int32_t h, uint32_t bg_rgb, int32_t radius)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *o = lv_obj_create(p);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_bg_color(o, lv_color_hex(bg_rgb), 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(o, radius, 0);
    lv_obj_set_style_border_width(o, 1, 0);
    lv_obj_set_style_border_color(o, lv_color_hex(0x334155), 0);
    lv_obj_set_style_pad_all(o, 0, 0);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return alloc_obj_handle(s_ctx_slot, o, NULL, 0, 0);
}

static mdl_ui_obj_t api_label_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                     const char *text, uint32_t font_px, uint32_t color_rgb)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *o = lv_label_create(p);
    lv_obj_set_pos(o, x, y);
    lv_label_set_text(o, text ? text : "");
    lv_obj_set_style_text_font(o, pick_font(font_px), 0);
    lv_obj_set_style_text_color(o, lv_color_hex(color_rgb), 0);
    return alloc_obj_handle(s_ctx_slot, o, NULL, 0, 0);
}

static mdl_ui_obj_t api_btn_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                   int32_t w, int32_t h, const char *text,
                                   uint32_t bg_rgb, mdl_ui_event_cb_t cb, void *user_data)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *b = lv_button_create(p);
    lv_obj_set_pos(b, x, y);
    lv_obj_set_size(b, w, h);
    lv_obj_set_style_bg_color(b, lv_color_hex(bg_rgb), 0);
    lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(b, 14, 0);
    lv_obj_set_style_shadow_width(b, 0, 0);

    lv_obj_t *lbl = lv_label_create(b);
    lv_label_set_text(lbl, text ? text : "");
    lv_obj_set_style_text_font(lbl, &lv_font_montserrat_20, 0);
    lv_obj_set_style_text_color(lbl, lv_color_hex(0xFFFFFF), 0);
    lv_obj_center(lbl);

    mdl_ui_obj_t handle = alloc_obj_handle(s_ctx_slot, b, NULL, 0, 0);
    if (handle != MDL_UI_OBJ_INVALID && cb != NULL) {
        ui_cb_entry_t *ce = alloc_cb_entry(s_ctx_slot, handle, cb, user_data, 0, 0);
        if (ce != NULL) {
            lv_obj_add_event_cb(b, lv_btn_event_trampoline, LV_EVENT_CLICKED, ce);
        }
    }
    return handle;
}

static mdl_ui_obj_t api_slider_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                      int32_t w, int32_t h, int32_t min_val, int32_t max_val,
                                      int32_t init_val, uint32_t color_rgb,
                                      mdl_ui_event_cb_t cb, void *user_data)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *s = lv_slider_create(p);
    lv_obj_set_pos(s, x, y);
    lv_obj_set_size(s, w, h);
    lv_slider_set_range(s, min_val, max_val);
    lv_slider_set_value(s, init_val, LV_ANIM_OFF);
    lv_obj_set_style_bg_color(s, lv_color_hex(0x1E293B), LV_PART_MAIN);
    lv_obj_set_style_bg_color(s, lv_color_hex(color_rgb), LV_PART_INDICATOR);
    lv_obj_set_style_bg_color(s, lv_color_hex(0xFFFFFF), LV_PART_KNOB);
    lv_obj_set_style_pad_all(s, 6, LV_PART_KNOB);

    mdl_ui_obj_t handle = alloc_obj_handle(s_ctx_slot, s, NULL, 0, 0);
    if (handle != MDL_UI_OBJ_INVALID && cb != NULL) {
        ui_cb_entry_t *ce = alloc_cb_entry(s_ctx_slot, handle, cb, user_data, 0, 0);
        if (ce != NULL) {
            lv_obj_add_event_cb(s, lv_slider_event_trampoline, LV_EVENT_VALUE_CHANGED, ce);
        }
    }
    return handle;
}

static mdl_ui_obj_t api_switch_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                      bool checked, uint32_t color_rgb,
                                      mdl_ui_event_cb_t cb, void *user_data)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *sw = lv_switch_create(p);
    lv_obj_set_pos(sw, x, y);
    lv_obj_set_size(sw, 66, 34);
    lv_obj_set_style_bg_color(sw, lv_color_hex(0x334155), LV_PART_MAIN);
    lv_obj_set_style_bg_color(sw, lv_color_hex(color_rgb), LV_PART_INDICATOR | LV_STATE_CHECKED);
    if (checked) lv_obj_add_state(sw, LV_STATE_CHECKED);

    mdl_ui_obj_t handle = alloc_obj_handle(s_ctx_slot, sw, NULL, 0, 0);
    if (handle != MDL_UI_OBJ_INVALID && cb != NULL) {
        ui_cb_entry_t *ce = alloc_cb_entry(s_ctx_slot, handle, cb, user_data, 0, 0);
        if (ce != NULL) {
            lv_obj_add_event_cb(sw, lv_switch_event_trampoline, LV_EVENT_VALUE_CHANGED, ce);
        }
    }
    return handle;
}

static mdl_ui_obj_t api_bar_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                   int32_t w, int32_t h, int32_t min_val, int32_t max_val,
                                   int32_t init_val, uint32_t color_rgb)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL) return MDL_UI_OBJ_INVALID;
    lv_obj_t *b = lv_bar_create(p);
    lv_obj_set_pos(b, x, y);
    lv_obj_set_size(b, w, h);
    lv_bar_set_range(b, min_val, max_val);
    lv_bar_set_value(b, init_val, LV_ANIM_OFF);
    lv_obj_set_style_bg_color(b, lv_color_hex(0x1E293B), LV_PART_MAIN);
    lv_obj_set_style_bg_color(b, lv_color_hex(color_rgb), LV_PART_INDICATOR);
    lv_obj_set_style_radius(b, 8, LV_PART_MAIN);
    lv_obj_set_style_radius(b, 8, LV_PART_INDICATOR);
    return alloc_obj_handle(s_ctx_slot, b, NULL, 0, 0);
}

static mdl_ui_obj_t api_canvas_create(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                      int32_t cell_px, int32_t grid_n,
                                      mdl_ui_event_cb_t cb, void *user_data)
{
    lv_obj_t *p = resolve_obj(s_ctx_slot, parent, NULL);
    if (p == NULL || cell_px <= 0 || grid_n <= 0 || grid_n > 32) return MDL_UI_OBJ_INVALID;
    int32_t sz = cell_px * grid_n;
    if (sz > 360) return MDL_UI_OBJ_INVALID;

    size_t bytes = (size_t)sz * (size_t)sz * sizeof(uint16_t);
    uint16_t *cbuf = (uint16_t *)heap_caps_calloc(1, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (cbuf == NULL) return MDL_UI_OBJ_INVALID;

    lv_obj_t *cv = lv_canvas_create(p);
    lv_canvas_set_buffer(cv, cbuf, sz, sz, LV_COLOR_FORMAT_RGB565);
    lv_obj_set_pos(cv, x, y);
    lv_obj_set_style_border_width(cv, 2, 0);
    lv_obj_set_style_border_color(cv, lv_color_hex(0x38BDF8), 0);
    lv_obj_add_flag(cv, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_clear_flag(cv, LV_OBJ_FLAG_SCROLLABLE);

    mdl_ui_obj_t handle = alloc_obj_handle(s_ctx_slot, cv, cbuf, grid_n, cell_px);
    if (handle == MDL_UI_OBJ_INVALID) {
        lv_obj_delete(cv);
        heap_caps_free(cbuf);
        return MDL_UI_OBJ_INVALID;
    }
    if (cb != NULL) {
        ui_cb_entry_t *ce = alloc_cb_entry(s_ctx_slot, handle, cb, user_data, grid_n, cell_px);
        if (ce != NULL) {
            lv_obj_add_event_cb(cv, lv_canvas_event_trampoline, LV_EVENT_PRESSING, ce);
            lv_obj_add_event_cb(cv, lv_canvas_event_trampoline, LV_EVENT_RELEASED, ce);
        }
    }
    return handle;
}

static void api_label_set_text(mdl_ui_obj_t obj, const char *text)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o != NULL) lv_label_set_text(o, text ? text : "");
}

static void api_obj_set_bg_color(mdl_ui_obj_t obj, uint32_t bg_rgb)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o != NULL) lv_obj_set_style_bg_color(o, lv_color_hex(bg_rgb), 0);
}

static void api_obj_set_border(mdl_ui_obj_t obj, int32_t width, uint32_t rgb)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o != NULL) {
        lv_obj_set_style_border_width(o, width, 0);
        lv_obj_set_style_border_color(o, lv_color_hex(rgb), 0);
    }
}

static void api_slider_set_value(mdl_ui_obj_t obj, int32_t val)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o != NULL) lv_slider_set_value(o, val, LV_ANIM_OFF);
}

static void api_switch_set_state(mdl_ui_obj_t obj, bool checked)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o == NULL) return;
    if (checked) lv_obj_add_state(o, LV_STATE_CHECKED);
    else lv_obj_clear_state(o, LV_STATE_CHECKED);
}

static void api_bar_set_value(mdl_ui_obj_t obj, int32_t val)
{
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, NULL);
    if (o != NULL) lv_bar_set_value(o, val, LV_ANIM_OFF);
}

static void api_canvas_set_cell(mdl_ui_obj_t obj, int32_t gx, int32_t gy, uint8_t gray)
{
    ui_obj_entry_t *e = NULL;
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, &e);
    if (o == NULL || e == NULL || e->canvas_buf == NULL) return;
    if (gx < 0 || gx >= e->grid_n || gy < 0 || gy >= e->grid_n) return;

    int32_t sz = e->grid_n * e->cell_px;
    uint16_t r = (uint16_t)(gray >> 3);
    uint16_t g = (uint16_t)(gray >> 2);
    uint16_t b = (uint16_t)(gray >> 3);
    uint16_t rgb565 = (uint16_t)((r << 11) | (g << 5) | b);

    int32_t x0 = gx * e->cell_px;
    int32_t y0 = gy * e->cell_px;
    for (int32_t yy = y0; yy < y0 + e->cell_px; yy++) {
        uint16_t *row = e->canvas_buf + yy * sz + x0;
        for (int32_t xx = 0; xx < e->cell_px; xx++) row[xx] = rgb565;
    }
    lv_obj_invalidate(o);
}

static void api_canvas_clear(mdl_ui_obj_t obj)
{
    ui_obj_entry_t *e = NULL;
    lv_obj_t *o = resolve_obj(s_ctx_slot, obj, &e);
    if (o == NULL || e == NULL || e->canvas_buf == NULL) return;
    int32_t sz = e->grid_n * e->cell_px;
    memset(e->canvas_buf, 0, (size_t)sz * (size_t)sz * sizeof(uint16_t));
    lv_obj_invalidate(o);
}

static void api_set_timer_ms(uint32_t period_ms)
{
    if (s_ctx_slot < 0 || s_ctx_slot >= ESP_MDL_MAX_SLOTS) return;
    s_apps[s_ctx_slot].timer_period_ms = period_ms;
    s_apps[s_ctx_slot].last_tick_us = esp_timer_get_time();
}

static int32_t api_param_get(uint16_t key_id)
{
    if (s_ctx_slot < 0 || s_ctx_slot >= ESP_MDL_MAX_SLOTS) return 0;
    int32_t val = 0;
    char err[48];
    if (esp_mdl_param_get(s_apps[s_ctx_slot].mod_name, key_id, &val, err, sizeof(err))) {
        return val;
    }
    return 0;
}

static int api_param_set(uint16_t key_id, int32_t val)
{
    if (s_ctx_slot < 0 || s_ctx_slot >= ESP_MDL_MAX_SLOTS) return -1;
    char err[48];
    return esp_mdl_param_set_raw(s_apps[s_ctx_slot].mod_name, key_id, val, err, sizeof(err)) ? 0 : -1;
}

static int api_ws2812_set(uint8_t r, uint8_t g, uint8_t b)
{
    return esp_ws2812_set_rgb(r, g, b);
}

static void api_fmt_int(char *buf, size_t cap, const char *prefix, int32_t val, const char *suffix)
{
    if (buf == NULL || cap == 0) return;
    snprintf(buf, cap, "%s%" PRId32 "%s", prefix ? prefix : "", val, suffix ? suffix : "");
}

static void api_fmt_hex(char *buf, size_t cap, const char *prefix, uint32_t val, const char *suffix)
{
    if (buf == NULL || cap == 0) return;
    snprintf(buf, cap, "%s%08" PRIX32 "%s", prefix ? prefix : "", val, suffix ? suffix : "");
}

static uint32_t api_self_text_addr(void)
{
    if (s_ctx_slot < 0 || s_ctx_slot >= ESP_MDL_MAX_SLOTS) return 0;
    return s_apps[s_ctx_slot].text_addr;
}

static const mdl_ui_api_t s_ui_api = {
    .version          = MDL_UI_API_VERSION,
    .screen_w         = LCD_W,
    .screen_h         = LCD_H,
    .app_w            = LCD_W,
    .app_h            = APP_ROOT_H,
    .register_app     = api_register_app,
    .panel_create     = api_panel_create,
    .label_create     = api_label_create,
    .btn_create       = api_btn_create,
    .slider_create    = api_slider_create,
    .switch_create    = api_switch_create,
    .bar_create       = api_bar_create,
    .canvas_create    = api_canvas_create,
    .label_set_text   = api_label_set_text,
    .obj_set_bg_color = api_obj_set_bg_color,
    .obj_set_border   = api_obj_set_border,
    .slider_set_value = api_slider_set_value,
    .switch_set_state = api_switch_set_state,
    .bar_set_value    = api_bar_set_value,
    .canvas_set_cell  = api_canvas_set_cell,
    .canvas_clear     = api_canvas_clear,
    .set_timer_ms     = api_set_timer_ms,
    .param_get        = api_param_get,
    .param_set        = api_param_set,
    .ws2812_set       = api_ws2812_set,
    .fmt_int          = api_fmt_int,
    .fmt_hex          = api_fmt_hex,
    .self_text_addr   = api_self_text_addr,
};

const mdl_ui_api_t *esp_ui_get_api(void)
{
    return &s_ui_api;
}

/* ---- SpringBoard navigation & icon click handlers ---- */

static void on_home_btn_clicked(lv_event_t *e)
{
    (void)e;
    go_home_locked();
}

static void on_app_icon_clicked(lv_event_t *e)
{
    int slot = (int)(intptr_t)lv_event_get_user_data(e);
    open_slot_locked(slot);
}

static void go_home_locked(void)
{
    if (s_open_slot >= 0 && s_open_slot < ESP_MDL_MAX_SLOTS) {
        int slot = s_open_slot;
        ui_app_slot_t *a = &s_apps[slot];
        if (a->registered && a->on_close != NULL) {
            int prev = s_ctx_slot;
            s_ctx_slot = slot;
            a->on_close(&s_ui_api);
            s_ctx_slot = prev;
        }
        cleanup_slot_widgets_locked(slot);
        s_open_slot = -1;
    }
    if (s_app_layer != NULL) lv_obj_add_flag(s_app_layer, LV_OBJ_FLAG_HIDDEN);
    if (s_home_layer != NULL) lv_obj_clear_flag(s_home_layer, LV_OBJ_FLAG_HIDDEN);
    rebuild_home_icons_locked();
}

static bool open_slot_locked(int slot)
{
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS || !s_apps[slot].registered) return false;
    if (s_open_slot == slot) return true;
    if (s_open_slot >= 0) {
        go_home_locked();
    }

    ui_app_slot_t *a = &s_apps[slot];
    s_open_slot = slot;

    if (s_home_layer != NULL) lv_obj_add_flag(s_home_layer, LV_OBJ_FLAG_HIDDEN);
    if (s_app_layer != NULL) lv_obj_clear_flag(s_app_layer, LV_OBJ_FLAG_HIDDEN);

    char pc_buf[32];
    snprintf(pc_buf, sizeof(pc_buf), "PC:0x%08" PRIX32, a->text_addr);
    if (s_app_nav_title) lv_label_set_text(s_app_nav_title, a->title);
    if (s_app_nav_pc) lv_label_set_text(s_app_nav_pc, pc_buf);
    if (s_app_nav_badge) {
        lv_label_set_text(s_app_nav_badge, a->badge[0] ? a->badge : "LIVE");
        lv_obj_set_style_bg_color(s_app_nav_badge, lv_color_hex(a->accent_color), 0);
    }

    if (s_app_root != NULL) lv_obj_clean(s_app_root);

    if (a->on_open != NULL) {
        int prev = s_ctx_slot;
        s_ctx_slot = slot;
        a->on_open(&s_ui_api, 1); /* handle 1 == s_app_root */
        s_ctx_slot = prev;
    }
    return true;
}

static void rebuild_home_icons_locked(void)
{
    if (s_icon_grid == NULL) return;
    lv_obj_clean(s_icon_grid);

    int count = 0;
    for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
        if (!s_apps[i].registered) continue;
        ui_app_slot_t *a = &s_apps[i];

        int col = count % 3;
        int row = count / 3;
        int32_t cell_x = 94 + col * 214;
        int32_t cell_y = 14 + row * 168;

        /* Transparent icon wrapper */
        lv_obj_t *cell = lv_obj_create(s_icon_grid);
        lv_obj_set_pos(cell, cell_x, cell_y);
        lv_obj_set_size(cell, 184, 152);
        lv_obj_set_style_bg_opa(cell, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(cell, 0, 0);
        lv_obj_set_style_pad_all(cell, 0, 0);
        lv_obj_clear_flag(cell, LV_OBJ_FLAG_SCROLLABLE);

        /* iPhone Squircle App Icon Button */
        lv_obj_t *btn = lv_button_create(cell);
        lv_obj_set_pos(btn, 36, 4);
        lv_obj_set_size(btn, 112, 112);
        lv_obj_set_style_radius(btn, 28, 0);
        lv_obj_set_style_bg_color(btn, lv_color_hex(a->bg_color), 0);
        lv_obj_set_style_bg_grad_color(btn, lv_color_hex(a->bg_color2), 0);
        lv_obj_set_style_bg_grad_dir(btn, LV_GRAD_DIR_VER, 0);
        lv_obj_set_style_bg_opa(btn, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(btn, 2, 0);
        lv_obj_set_style_border_color(btn, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_border_opa(btn, LV_OPA_40, 0);
        lv_obj_set_style_shadow_width(btn, 18, 0);
        lv_obj_set_style_shadow_color(btn, lv_color_hex(a->bg_color), 0);
        lv_obj_set_style_shadow_opa(btn, LV_OPA_50, 0);
        lv_obj_add_event_cb(btn, on_app_icon_clicked, LV_EVENT_CLICKED, (void *)(intptr_t)i);

        /* Record screen-space icon center so automated tests can tap exact coordinates */
        a->icon_cx = cell_x + 36 + 56;
        a->icon_cy = STATUS_BAR_H + cell_y + 4 + 56;

        lv_obj_t *glyph = lv_label_create(btn);
        lv_label_set_text(glyph, a->glyph);
        lv_obj_set_style_text_font(glyph, (strlen(a->glyph) <= 4) ? &lv_font_montserrat_32 : &lv_font_montserrat_20, 0);
        lv_obj_set_style_text_color(glyph, lv_color_hex(0xFFFFFF), 0);
        lv_obj_center(glyph);

        /* Optional iOS corner pill badge */
        if (a->badge[0] != '\0') {
            lv_obj_t *pill = lv_label_create(cell);
            lv_label_set_text(pill, a->badge);
            lv_obj_set_style_text_font(pill, &lv_font_montserrat_12, 0);
            lv_obj_set_style_text_color(pill, lv_color_hex(0x0F172A), 0);
            lv_obj_set_style_bg_color(pill, lv_color_hex(0xF8FAFC), 0);
            lv_obj_set_style_bg_opa(pill, LV_OPA_90, 0);
            lv_obj_set_style_radius(pill, 10, 0);
            lv_obj_set_style_pad_hor(pill, 7, 0);
            lv_obj_set_style_pad_ver(pill, 2, 0);
            lv_obj_set_pos(pill, 114, 0);
        }

        /* Icon caption below squircle */
        lv_obj_t *title = lv_label_create(cell);
        lv_label_set_text(title, a->title);
        lv_obj_set_style_text_font(title, &lv_font_montserrat_14, 0);
        lv_obj_set_style_text_color(title, lv_color_hex(0xF8FAFC), 0);
        lv_obj_align(title, LV_ALIGN_BOTTOM_MID, 0, -6);

        count++;
    }

    if (s_empty_card != NULL) {
        if (count == 0) lv_obj_clear_flag(s_empty_card, LV_OBJ_FLAG_HIDDEN);
        else lv_obj_add_flag(s_empty_card, LV_OBJ_FLAG_HIDDEN);
    }

    if (s_dock_label != NULL) {
        uint32_t fp_tot = 0, fp_used = 0;
        mdl_persist_stats(&fp_tot, &fp_used);
        size_t iram_kb = heap_caps_get_free_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL) / 1024u;
        char buf[96];
        snprintf(buf, sizeof(buf),
                 "Flash: %u/%uKB  |  IRAM Free: %uKB  |  %d Apps (%" PRIu32 " Stored)",
                 (unsigned)((fp_used + 512u) / 1024u), (unsigned)(fp_tot / 1024u),
                 (unsigned)iram_kb, count, mdl_persist_count());
        lv_label_set_text(s_dock_label, buf);
    }
}

/* ---- Dynamic Aurora wallpaper + Status Bar + Active App Tick timer (33 ms / ~30 FPS) ---- */
static void springboard_anim_timer_cb(lv_timer_t *t)
{
    (void)t;
    s_aurora_ticks++;

    /* Smooth sinusoidal Aurora orbs whenever on Home desktop (continuous fluid motion!) */
    if (s_open_slot < 0 && s_orb[0] != NULL) {
        float phase = (float)s_aurora_ticks * 0.045f;
        int32_t x0 = 110 + (int32_t)(160.0f * sinf(phase * 0.7f));
        int32_t y0 = 60  + (int32_t)(95.0f  * cosf(phase * 0.5f));
        int32_t x1 = 440 + (int32_t)(170.0f * cosf(phase * 0.6f + 1.2f));
        int32_t y1 = 150 + (int32_t)(110.0f * sinf(phase * 0.8f + 0.7f));
        int32_t x2 = 290 + (int32_t)(210.0f * sinf(phase * 0.5f + 2.4f));
        int32_t y2 = 220 + (int32_t)(85.0f  * cosf(phase * 0.9f + 1.9f));
        lv_obj_set_pos(s_orb[0], x0, y0);
        lv_obj_set_pos(s_orb[1], x1, y1);
        lv_obj_set_pos(s_orb[2], x2, y2);
    }

    /* Update iOS Status Bar every ~250 ms (every 8 ticks) */
    if ((s_aurora_ticks & 7u) == 0u) {
        uint32_t sec = (uint32_t)(esp_timer_get_time() / 1000000LL);
        uint32_t hh = (sec / 3600u) % 24u;
        uint32_t mm = (sec / 60u) % 60u;
        uint32_t ss = sec % 60u;
        char buf[64];
        snprintf(buf, sizeof(buf), "%02u:%02u:%02u", (unsigned)hh, (unsigned)mm, (unsigned)ss);
        if (s_status_left) lv_label_set_text(s_status_left, buf);

        if (s_hb_fn != NULL && s_status_hb != NULL) {
            esp_hb_snapshot_t hb = s_hb_fn();
            snprintf(buf, sizeof(buf), "1KHz:%" PRIu32 " DROP:%" PRIu32, hb.ticks, hb.over_1100us);
            lv_label_set_text(s_status_hb, buf);
            lv_obj_set_style_text_color(
                s_status_hb,
                lv_color_hex(hb.over_1100us == 0 ? 0x34D399 : 0xF87171),
                0);
        }

        if (s_status_right != NULL) {
            size_t iram_kb = heap_caps_get_free_size(MALLOC_CAP_EXEC | MALLOC_CAP_INTERNAL) / 1024u;
            size_t ps_mb = heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / (1024u * 1024u);
            snprintf(buf, sizeof(buf), "IRAM %uK  PSRAM %uM", (unsigned)iram_kb, (unsigned)ps_mb);
            lv_label_set_text(s_status_right, buf);
        }
    }

    /* Invoke open App's optional on_tick() inside LVGL thread */
    if (s_open_slot >= 0 && s_open_slot < ESP_MDL_MAX_SLOTS) {
        ui_app_slot_t *a = &s_apps[s_open_slot];
        if (a->registered && a->on_tick != NULL && a->timer_period_ms > 0u) {
            int64_t now = esp_timer_get_time();
            int64_t elapsed_ms = (now - a->last_tick_us) / 1000LL;
            if (elapsed_ms >= (int64_t)a->timer_period_ms) {
                a->last_tick_us = now;
                int prev = s_ctx_slot;
                s_ctx_slot = s_open_slot;
                a->on_tick(&s_ui_api, (uint32_t)elapsed_ms);
                s_ctx_slot = prev;
            }
        }
    }
}

/* ---- Build the Frozen Host iPhone-style SpringBoard UI tree ---- */
static void build_springboard_ui_locked(void)
{
    s_scr = lv_screen_active();
    lv_obj_set_style_bg_color(s_scr, lv_color_hex(0x060D21), 0);
    lv_obj_set_style_bg_grad_color(s_scr, lv_color_hex(0x131E3E), 0);
    lv_obj_set_style_bg_grad_dir(s_scr, LV_GRAD_DIR_VER, 0);
    lv_obj_set_style_bg_opa(s_scr, LV_OPA_COVER, 0);
    lv_obj_clear_flag(s_scr, LV_OBJ_FLAG_SCROLLABLE);

    /* 3 animated Aurora backdrop orbs (iPhone dynamic wallpaper, VSYNC-matched smooth load) */
    const uint32_t orb_col[3] = {0x00D4FF, 0x7C3AED, 0xEC4899};
    const int32_t  orb_sz[3]  = {180, 200, 160};
    const lv_opa_t orb_opa[3] = {LV_OPA_30, LV_OPA_30, LV_OPA_20};
    for (int i = 0; i < 3; i++) {
        lv_obj_t *o = lv_obj_create(s_scr);
        lv_obj_set_size(o, orb_sz[i], orb_sz[i]);
        lv_obj_set_style_radius(o, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(o, lv_color_hex(orb_col[i]), 0);
        lv_obj_set_style_bg_opa(o, orb_opa[i], 0);
        lv_obj_set_style_border_width(o, 0, 0);
        lv_obj_clear_flag(o, LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE);
        s_orb[i] = o;
    }

    /* Top iOS Status Bar (always visible, zero flicker) */
    lv_obj_t *sbar = lv_obj_create(s_scr);
    lv_obj_set_pos(sbar, 0, 0);
    lv_obj_set_size(sbar, LCD_W, STATUS_BAR_H);
    lv_obj_set_style_bg_color(sbar, lv_color_hex(0x050914), 0);
    lv_obj_set_style_bg_opa(sbar, LV_OPA_70, 0);
    lv_obj_set_style_border_width(sbar, 0, 0);
    lv_obj_set_style_radius(sbar, 0, 0);
    lv_obj_set_style_pad_all(sbar, 0, 0);
    lv_obj_clear_flag(sbar, LV_OBJ_FLAG_SCROLLABLE);

    s_status_left = lv_label_create(sbar);
    lv_label_set_text(s_status_left, "00:00:00");
    lv_obj_set_style_text_font(s_status_left, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_status_left, lv_color_hex(0xF8FAFC), 0);
    lv_obj_align(s_status_left, LV_ALIGN_LEFT_MID, 18, 0);

    s_status_hb = lv_label_create(sbar);
    lv_label_set_text(s_status_hb, "1KHz:0 DROP:0");
    lv_obj_set_style_text_font(s_status_hb, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_status_hb, lv_color_hex(0x34D399), 0);
    lv_obj_align(s_status_hb, LV_ALIGN_LEFT_MID, 118, 0);

    lv_obj_t *brand = lv_label_create(sbar);
    lv_label_set_text(brand, "MDL SpringBoard");
    lv_obj_set_style_text_font(brand, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(brand, lv_color_hex(0x38BDF8), 0);
    lv_obj_align(brand, LV_ALIGN_CENTER, 0, 0);

    s_status_right = lv_label_create(sbar);
    lv_label_set_text(s_status_right, "IRAM -- PSRAM --");
    lv_obj_set_style_text_font(s_status_right, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_status_right, lv_color_hex(0xCBD5E1), 0);
    lv_obj_align(s_status_right, LV_ALIGN_RIGHT_MID, -18, 0);

    /* Home Desktop Layer */
    s_home_layer = lv_obj_create(s_scr);
    lv_obj_set_pos(s_home_layer, 0, STATUS_BAR_H);
    lv_obj_set_size(s_home_layer, LCD_W, LCD_H - STATUS_BAR_H);
    lv_obj_set_style_bg_opa(s_home_layer, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_home_layer, 0, 0);
    lv_obj_set_style_pad_all(s_home_layer, 0, 0);
    lv_obj_clear_flag(s_home_layer, LV_OBJ_FLAG_SCROLLABLE);

    /* Empty-state frosted card */
    s_empty_card = lv_obj_create(s_home_layer);
    lv_obj_set_size(s_empty_card, 520, 152);
    lv_obj_align(s_empty_card, LV_ALIGN_CENTER, 0, -26);
    lv_obj_set_style_radius(s_empty_card, 28, 0);
    lv_obj_set_style_bg_color(s_empty_card, lv_color_hex(0x0F172A), 0);
    lv_obj_set_style_bg_opa(s_empty_card, LV_OPA_60, 0);
    lv_obj_set_style_border_width(s_empty_card, 2, 0);
    lv_obj_set_style_border_color(s_empty_card, lv_color_hex(0x38BDF8), 0);
    lv_obj_set_style_border_opa(s_empty_card, LV_OPA_40, 0);
    lv_obj_clear_flag(s_empty_card, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *et = lv_label_create(s_empty_card);
    lv_label_set_text(et, "SpringBoard Ready");
    lv_obj_set_style_text_font(et, &lv_font_montserrat_32, 0);
    lv_obj_set_style_text_color(et, lv_color_hex(0xF8FAFC), 0);
    lv_obj_align(et, LV_ALIGN_TOP_MID, 0, 18);

    lv_obj_t *es = lv_label_create(s_empty_card);
    lv_label_set_text(es, "0 Apps Installed  -  Push any .mdl App via Harness SDK");
    lv_obj_set_style_text_font(es, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(es, lv_color_hex(0x94A3B8), 0);
    lv_obj_align(es, LV_ALIGN_BOTTOM_MID, 0, -24);

    /* Dynamic App Icon Grid container (vertically scrollable for >6 Apps!) */
    s_icon_grid = lv_obj_create(s_home_layer);
    lv_obj_set_pos(s_icon_grid, 0, 0);
    lv_obj_set_size(s_icon_grid, LCD_W, 360);
    lv_obj_set_style_bg_opa(s_icon_grid, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_icon_grid, 0, 0);
    lv_obj_set_style_pad_all(s_icon_grid, 0, 0);
    lv_obj_set_style_pad_bottom(s_icon_grid, 18, 0);
    lv_obj_set_scroll_dir(s_icon_grid, LV_DIR_VER);
    lv_obj_set_scrollbar_mode(s_icon_grid, LV_SCROLLBAR_MODE_AUTO);

    /* iPhone-style Frosted Bottom Dock */
    lv_obj_t *dock = lv_obj_create(s_home_layer);
    lv_obj_set_size(dock, 640, 54);
    lv_obj_align(dock, LV_ALIGN_BOTTOM_MID, 0, -14);
    lv_obj_set_style_radius(dock, 24, 0);
    lv_obj_set_style_bg_color(dock, lv_color_hex(0x0B1328), 0);
    lv_obj_set_style_bg_opa(dock, LV_OPA_60, 0);
    lv_obj_set_style_border_width(dock, 1, 0);
    lv_obj_set_style_border_color(dock, lv_color_hex(0xFFFFFF), 0);
    lv_obj_set_style_border_opa(dock, LV_OPA_20, 0);
    lv_obj_clear_flag(dock, LV_OBJ_FLAG_SCROLLABLE);

    s_dock_label = lv_label_create(dock);
    lv_label_set_text(s_dock_label, "ESP32-S31 RV32  |  Zero-Reboot Native Apps: 0 / 6  |  LVGL 9.3 Partial Composite");
    lv_obj_set_style_text_font(s_dock_label, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_dock_label, lv_color_hex(0xE2E8F0), 0);
    lv_obj_center(s_dock_label);

    /* Full-Screen Dynamic App Layer (hidden while on Home) */
    s_app_layer = lv_obj_create(s_scr);
    lv_obj_set_pos(s_app_layer, 0, STATUS_BAR_H);
    lv_obj_set_size(s_app_layer, LCD_W, LCD_H - STATUS_BAR_H);
    lv_obj_set_style_bg_color(s_app_layer, lv_color_hex(0x080E1E), 0);
    lv_obj_set_style_bg_opa(s_app_layer, LV_OPA_90, 0);
    lv_obj_set_style_border_width(s_app_layer, 0, 0);
    lv_obj_set_style_radius(s_app_layer, 0, 0);
    lv_obj_set_style_pad_all(s_app_layer, 0, 0);
    lv_obj_clear_flag(s_app_layer, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_app_layer, LV_OBJ_FLAG_HIDDEN);

    /* iOS App Navigation Bar */
    lv_obj_t *nav = lv_obj_create(s_app_layer);
    lv_obj_set_pos(nav, 0, 0);
    lv_obj_set_size(nav, LCD_W, APP_NAV_H);
    lv_obj_set_style_bg_color(nav, lv_color_hex(0x0F172A), 0);
    lv_obj_set_style_bg_opa(nav, LV_OPA_COVER, 0);
    lv_obj_set_style_border_side(nav, LV_BORDER_SIDE_BOTTOM, 0);
    lv_obj_set_style_border_width(nav, 1, 0);
    lv_obj_set_style_border_color(nav, lv_color_hex(0x1E293B), 0);
    lv_obj_set_style_radius(nav, 0, 0);
    lv_obj_set_style_pad_all(nav, 0, 0);
    lv_obj_clear_flag(nav, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *back_btn = lv_button_create(nav);
    lv_obj_set_pos(back_btn, 14, 7);
    lv_obj_set_size(back_btn, 114, 34);
    lv_obj_set_style_radius(back_btn, 17, 0);
    lv_obj_set_style_bg_color(back_btn, lv_color_hex(0x1E293B), 0);
    lv_obj_set_style_shadow_width(back_btn, 0, 0);
    lv_obj_add_event_cb(back_btn, on_home_btn_clicked, LV_EVENT_CLICKED, NULL);
    lv_obj_t *bl = lv_label_create(back_btn);
    lv_label_set_text(bl, "< Home");
    lv_obj_set_style_text_font(bl, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(bl, lv_color_hex(0x38BDF8), 0);
    lv_obj_center(bl);

    s_app_nav_title = lv_label_create(nav);
    lv_label_set_text(s_app_nav_title, "App");
    lv_obj_set_style_text_font(s_app_nav_title, &lv_font_montserrat_20, 0);
    lv_obj_set_style_text_color(s_app_nav_title, lv_color_hex(0xF8FAFC), 0);
    lv_obj_align(s_app_nav_title, LV_ALIGN_CENTER, -50, 0);

    s_app_nav_pc = lv_label_create(nav);
    lv_label_set_text(s_app_nav_pc, "PC:0x00000000");
    lv_obj_set_style_text_font(s_app_nav_pc, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_app_nav_pc, lv_color_hex(0x38BDF8), 0);
    lv_obj_align(s_app_nav_pc, LV_ALIGN_RIGHT_MID, -110, 0);

    s_app_nav_badge = lv_label_create(nav);
    lv_label_set_text(s_app_nav_badge, "LIVE");
    lv_obj_set_style_text_font(s_app_nav_badge, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_app_nav_badge, lv_color_hex(0x0F172A), 0);
    lv_obj_set_style_bg_color(s_app_nav_badge, lv_color_hex(0x38BDF8), 0);
    lv_obj_set_style_bg_opa(s_app_nav_badge, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(s_app_nav_badge, 10, 0);
    lv_obj_set_style_pad_hor(s_app_nav_badge, 10, 0);
    lv_obj_set_style_pad_ver(s_app_nav_badge, 4, 0);
    lv_obj_align(s_app_nav_badge, LV_ALIGN_RIGHT_MID, -16, 0);

    /* Module App Root Container */
    s_app_root = lv_obj_create(s_app_layer);
    lv_obj_set_pos(s_app_root, 0, APP_NAV_H);
    lv_obj_set_size(s_app_root, LCD_W, APP_ROOT_H);
    lv_obj_set_style_bg_opa(s_app_root, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_app_root, 0, 0);
    lv_obj_set_style_radius(s_app_root, 0, 0);
    lv_obj_set_style_pad_all(s_app_root, 0, 0);
    lv_obj_clear_flag(s_app_root, LV_OBJ_FLAG_SCROLLABLE);

    /* iPhone Bottom Home Indicator Bar */
    lv_obj_t *hbar = lv_button_create(s_app_layer);
    lv_obj_set_pos(hbar, 0, APP_NAV_H + APP_ROOT_H);
    lv_obj_set_size(hbar, LCD_W, HOME_BAR_H);
    lv_obj_set_style_bg_opa(hbar, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(hbar, 0, 0);
    lv_obj_set_style_shadow_width(hbar, 0, 0);
    lv_obj_add_event_cb(hbar, on_home_btn_clicked, LV_EVENT_CLICKED, NULL);

    lv_obj_t *pill = lv_obj_create(hbar);
    lv_obj_set_size(pill, 160, 5);
    lv_obj_set_style_radius(pill, 3, 0);
    lv_obj_set_style_bg_color(pill, lv_color_hex(0xE2E8F0), 0);
    lv_obj_set_style_bg_opa(pill, LV_OPA_80, 0);
    lv_obj_set_style_border_width(pill, 0, 0);
    lv_obj_clear_flag(pill, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_center(pill);

    rebuild_home_icons_locked();
    lv_timer_create(springboard_anim_timer_cb, 50, NULL);
}

/* ---- Runtime lifecycle bridge (thread-safe via lvgl_port_lock) ---- */

void esp_ui_stage_begin(int slot, const char *mod_name, uint32_t text_addr, void *data_base)
{
    memset(&s_staged_app, 0, sizeof(s_staged_app));
    s_staging_mode = true;
    s_stage_slot = slot;
    snprintf(s_stage_mod_name, sizeof(s_stage_mod_name), "%s", mod_name ? mod_name : "");
    s_stage_text_addr = text_addr;
    s_stage_data_base = data_base;
}

void esp_ui_stage_abort(void)
{
    memset(&s_staged_app, 0, sizeof(s_staged_app));
    s_staging_mode = false;
    s_stage_slot = -1;
    s_stage_mod_name[0] = '\0';
    s_stage_text_addr = 0;
    s_stage_data_base = NULL;
}

void esp_ui_stage_commit(int slot, bool was_hot_replace)
{
    s_staging_mode = false;
    s_stage_slot = -1;
    s_stage_mod_name[0] = '\0';
    s_stage_text_addr = 0;
    s_stage_data_base = NULL;

    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS) return;
    if (!s_lcd_ready) {
        s_apps[slot] = s_staged_app;
        memset(&s_staged_app, 0, sizeof(s_staged_app));
        return;
    }
    if (lvgl_port_lock(0)) {
        bool was_open = (s_open_slot == slot);
        if (was_open) {
            go_home_locked();
        } else if (was_hot_replace) {
            cleanup_slot_widgets_locked(slot);
        }
        s_apps[slot] = s_staged_app;
        memset(&s_staged_app, 0, sizeof(s_staged_app));

        if (was_hot_replace && was_open && s_apps[slot].registered) {
            open_slot_locked(slot);
        } else {
            rebuild_home_icons_locked();
        }
        lvgl_port_unlock();
    }
}

void esp_ui_unregister_slot(int slot)
{
    if (slot < 0 || slot >= ESP_MDL_MAX_SLOTS) return;
    if (!s_lcd_ready) {
        memset(&s_apps[slot], 0, sizeof(s_apps[slot]));
        return;
    }
    if (lvgl_port_lock(0)) {
        if (s_open_slot == slot) {
            go_home_locked();
        } else {
            cleanup_slot_widgets_locked(slot);
        }
        memset(&s_apps[slot], 0, sizeof(s_apps[slot]));
        rebuild_home_icons_locked();
        lvgl_port_unlock();
    }
}

void esp_ui_on_param_changed(int slot, uint16_t key_id, int32_t val)
{
    if (!s_lcd_ready || slot < 0 || slot >= ESP_MDL_MAX_SLOTS) return;
    if (lvgl_port_lock(200)) {
        ui_app_slot_t *a = &s_apps[slot];
        if (a->registered && a->on_param != NULL && s_open_slot == slot) {
            int prev = s_ctx_slot;
            s_ctx_slot = slot;
            a->on_param(&s_ui_api, key_id, val);
            s_ctx_slot = prev;
        }
        lvgl_port_unlock();
    }
}

bool esp_ui_open_app_by_name(const char *mod_name)
{
    if (!s_lcd_ready || mod_name == NULL) return false;
    bool ok = false;
    if (lvgl_port_lock(500)) {
        for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
            if (s_apps[i].registered &&
                (strcmp(s_apps[i].mod_name, mod_name) == 0 || strcmp(s_apps[i].title, mod_name) == 0)) {
                ok = open_slot_locked(i);
                break;
            }
        }
        lvgl_port_unlock();
    }
    return ok;
}

void esp_ui_go_home(void)
{
    if (!s_lcd_ready) return;
    if (lvgl_port_lock(500)) {
        go_home_locked();
        lvgl_port_unlock();
    }
}

void esp_ui_get_stats(esp_ui_stats_t *out)
{
    if (out == NULL) return;
    memset(out, 0, sizeof(*out));
    out->lcd_ready = s_lcd_ready;
    out->touch_ready = s_touch_ready;
    out->touch_points = s_touch_points;
    out->ui_frames = s_aurora_ticks;
    out->aurora_ticks = s_aurora_ticks;

    if (s_lcd_ready && lvgl_port_lock(100)) {
        out->lv_obj_count = count_lv_objs(s_scr);
        out->in_app = (s_open_slot >= 0);
        if (s_open_slot >= 0 && s_open_slot < ESP_MDL_MAX_SLOTS && s_apps[s_open_slot].registered) {
            snprintf(out->active_app, sizeof(out->active_app), "%s", s_apps[s_open_slot].mod_name);
            out->active_app_pc = s_apps[s_open_slot].text_addr;
        }
        for (int i = 0; i < ESP_MDL_MAX_SLOTS; i++) {
            if (s_apps[i].registered) out->installed_apps++;
        }
        void *fb0 = NULL;
        if (s_panel != NULL && esp_lcd_rgb_panel_get_frame_buffer(s_panel, 1, &fb0) == ESP_OK && fb0 != NULL) {
            const uint16_t *p16 = (const uint16_t *)fb0;
            out->fb_px_top = p16[10 * LCD_W + 400];
            out->fb_px_mid = p16[240 * LCD_W + 400];
        }
        lvgl_port_unlock();
    }
}

int esp_ui_list_apps(esp_ui_app_info_t *out, int max_out)
{
    if (out == NULL || max_out <= 0) return 0;
    int n = 0;
    if (s_lcd_ready && lvgl_port_lock(100)) {
        for (int i = 0; i < ESP_MDL_MAX_SLOTS && n < max_out; i++) {
            if (!s_apps[i].registered) continue;
            out[n].slot = i;
            snprintf(out[n].mod_name, sizeof(out[n].mod_name), "%s", s_apps[i].mod_name);
            snprintf(out[n].title, sizeof(out[n].title), "%s", s_apps[i].title);
            snprintf(out[n].badge, sizeof(out[n].badge), "%s", s_apps[i].badge);
            out[n].icon_cx = s_apps[i].icon_cx;
            out[n].icon_cy = s_apps[i].icon_cy;
            out[n].text_addr = s_apps[i].text_addr;
            n++;
        }
        lvgl_port_unlock();
    }
    return n;
}

/* ---- Bring up ST7262 800x480 Dual-FB PSRAM RGB LCD + LVGL 9 + GT1151 Touch ---- */
/* Runs on CPU1 so the RGB LCD bounce-buffer DMA ISR stays pinned to CPU1,
 * leaving CPU0 100% free for 1 kHz real-time gptimer + 921600 bps UART0! */
typedef struct {
    SemaphoreHandle_t done_sem;
    bool              ok;
} lcd_init_ctx_t;

static void lcd_init_cpu1_task(void *arg)
{
    lcd_init_ctx_t *ctx = (lcd_init_ctx_t *)arg;
    ctx->ok = false;

    /* Let ST7262 glass power rail finish cold-boot POR before starting PCLK/VSYNC */
    vTaskDelay(pdMS_TO_TICKS(120));

    /* Verbatim Step-5 proven-aligned Korvo-1 V1.0/V1.1 -> SUB3_V1.3 (ST7262 800x480 RGB565):
     *   - 16 MHz PCLK, HSYNC 40/40/48, VSYNC 23/32/13, explicit RGB565 in/out format
     *   - Official Korvo-1 DB0..DB15 mapping: B=8..12, G=13..18, R=19,33..36
     *   - num_fbs = 1 + 10-line bounce buffer + LVGL PARTIAL off-screen compositing */
    esp_lcd_rgb_panel_config_t cfg = {
        .clk_src = LCD_CLK_SRC_DEFAULT,
        .timings = {
            .pclk_hz = 16000000,
            .h_res = LCD_W,
            .v_res = LCD_H,
            .hsync_pulse_width = 40,
            .hsync_back_porch  = 40,
            .hsync_front_porch = 48,
            .vsync_pulse_width = 23,
            .vsync_back_porch  = 32,
            .vsync_front_porch = 13,
            .flags = {
                .pclk_active_neg = 1,
            },
        },
        .data_width = 16,
        .in_color_format = LCD_COLOR_FMT_RGB565,
        .out_color_format = LCD_COLOR_FMT_RGB565,
        .num_fbs = 1,
        .bounce_buffer_size_px = LCD_W * 10,
        .hsync_gpio_num = 44,
        .vsync_gpio_num = 45,
        .de_gpio_num    = 43,
        .pclk_gpio_num  = 40,
        .disp_gpio_num  = -1,
        .data_gpio_nums = {
            8, 9, 10, 11, 12,        /* B3..B7 */
            13, 14, 15, 16, 17, 18,  /* G2..G7 */
            19, 33, 34, 35, 36,      /* R3..R7 */
        },
        .flags = {
            .fb_in_psram = 1,
        },
    };

    if (esp_lcd_new_rgb_panel(&cfg, &s_panel) == ESP_OK &&
        esp_lcd_panel_reset(s_panel) == ESP_OK &&
        esp_lcd_panel_init(s_panel) == ESP_OK) {
        ctx->ok = true;
    }
    xSemaphoreGive(ctx->done_sem);
    vTaskDelete(NULL);
}

bool esp_ui_sub3_start(esp_hb_snapshot_t (*hb_fn)(void))
{
    s_hb_fn = hb_fn;
    if (!esp_psram_is_initialized()) return false;

    lcd_init_ctx_t ictx = {
        .done_sem = xSemaphoreCreateBinary(),
        .ok = false,
    };
    if (ictx.done_sem == NULL) return false;
    xTaskCreatePinnedToCore(lcd_init_cpu1_task, "lcd_init1", 4096, &ictx, 5, NULL, 1);
    xSemaphoreTake(ictx.done_sem, portMAX_DELAY);
    vSemaphoreDelete(ictx.done_sem);
    if (!ictx.ok) return false;

    lvgl_port_cfg_t lv_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    lv_cfg.task_priority = 3;
    lv_cfg.task_stack = 10240;
    lv_cfg.task_affinity = 1; /* Keep LVGL on CPU1 while UART/MDLC hot-loader runs on CPU0 */
    lv_cfg.timer_period_ms = 5;
    if (lvgl_port_init(&lv_cfg) != ESP_OK) return false;

    const lvgl_port_display_cfg_t disp_cfg = {
        .panel_handle = s_panel,
        .buffer_size = LCD_W * 40,
        .double_buffer = false,
        .hres = LCD_W,
        .vres = LCD_H,
        .monochrome = false,
        .color_format = LV_COLOR_FORMAT_RGB565,
        .flags = {
            .buff_spiram = 1,
            .direct_mode = 0,
            .full_refresh = 0,
        },
    };
    const lvgl_port_display_rgb_cfg_t rgb_cfg = {
        .flags = {
            .bb_mode = 1,
            .avoid_tearing = 0,
        },
    };
    s_disp = lvgl_port_add_disp_rgb(&disp_cfg, &rgb_cfg);
    if (s_disp == NULL) return false;

    s_touch_ready = gt1151_init();

    if (lvgl_port_lock(0)) {
        s_indev = lv_indev_create();
        lv_indev_set_type(s_indev, LV_INDEV_TYPE_POINTER);
        lv_indev_set_read_cb(s_indev, touch_indev_read_cb);
        lv_indev_set_display(s_indev, s_disp);

        build_springboard_ui_locked();
        lvgl_port_unlock();
    }

    s_lcd_ready = true;
    return true;
}
