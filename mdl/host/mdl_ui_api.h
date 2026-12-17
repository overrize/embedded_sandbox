#ifndef MDL_UI_API_H
#define MDL_UI_API_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "host_api.h"

/*
 * Cross-architecture MDL UI Service ABI (LVGL-backed on ESP32-S31 & ARM hosts).
 *
 * Design principles:
 *   1. Zero LVGL or vendor-SDK headers required in module C sources.
 *   2. Handle-based isolation (mdl_ui_obj_t is an opaque slot-owned integer ID,
 *      never a raw host pointer). On app close, hot-update, unload, or init
 *      failure, the host atomically reclaims 100% of objects, callbacks, and
 *      timers owned by that slot -> zero leaks, zero dangling touch crashes.
 *   3. Backward-compatible extension wrapper around host_api_t v10: existing
 *      non-UI modules and AT32F435 builds remain 100% unchanged.
 */

#define MDL_HOST_EXT_MAGIC   0x55494558u /* "UIEX" */
#define MDL_UI_API_VERSION   1u

typedef int32_t mdl_ui_obj_t;
#define MDL_UI_OBJ_INVALID   ((mdl_ui_obj_t)0)

/* Standard font sizes mapped to host LVGL Montserrat fonts */
#define MDL_UI_FONT_SM       14u
#define MDL_UI_FONT_MD       20u
#define MDL_UI_FONT_LG       32u
#define MDL_UI_FONT_XL       48u

/* Canvas callback event kinds encoded in bits [23:16] of val */
#define MDL_UI_CANVAS_EVT_STROKE  0
#define MDL_UI_CANVAS_EVT_RELEASE 1
#define MDL_UI_CANVAS_GX(v)       ((int)((v) & 0xFF))
#define MDL_UI_CANVAS_GY(v)       ((int)(((v) >> 8) & 0xFF))
#define MDL_UI_CANVAS_EVT(v)      ((int)(((v) >> 16) & 0xFF))

struct mdl_ui_api;

typedef void (*mdl_ui_event_cb_t)(const struct mdl_ui_api *ui,
                                  mdl_ui_obj_t obj,
                                  int32_t val,
                                  void *user_data);

/*
 * App manifest registered by a dynamic .mdl during module_init().
 * The Frozen Host has ZERO built-in knowledge of any app's title, icon,
 * colors, widgets, or callbacks; the SpringBoard renders an iPhone-style
 * home icon directly from this struct.
 */
typedef struct {
    const char *title;        /* Icon label & nav-bar title, e.g. "RGB Lab" */
    const char *icon_glyph;   /* Centered icon badge text, e.g. "RGB", "AI" */
    const char *badge;        /* Small top-right pill, e.g. "v1.0", "INT8"  */
    uint32_t    bg_color;     /* Icon gradient start 0xRRGGBB               */
    uint32_t    bg_color2;    /* Icon gradient end   0xRRGGBB               */
    uint32_t    accent_color; /* Highlight / title accent 0xRRGGBB          */
    void (*on_open)(const struct mdl_ui_api *ui, mdl_ui_obj_t root);
    void (*on_close)(const struct mdl_ui_api *ui);
    void (*on_tick)(const struct mdl_ui_api *ui, uint32_t elapsed_ms);
    void (*on_param)(const struct mdl_ui_api *ui, uint16_t key_id, int32_t val);
} mdl_ui_app_desc_t;

typedef struct mdl_ui_api {
    uint32_t version;
    int32_t  screen_w;        /* Full display width (e.g. 800)              */
    int32_t  screen_h;        /* Full display height (e.g. 480)             */
    int32_t  app_w;           /* Usable app_root width (e.g. 800)           */
    int32_t  app_h;           /* Usable app_root height (e.g. 388)          */

    /* Register this module as a SpringBoard Home-Screen App (call in module_init). */
    int (*register_app)(const mdl_ui_app_desc_t *desc);

    /* Widget constructors (all handles auto-reclaimed on close/unload). */
    mdl_ui_obj_t (*panel_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                 int32_t w, int32_t h, uint32_t bg_rgb, int32_t radius);
    mdl_ui_obj_t (*label_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                 const char *text, uint32_t font_px, uint32_t color_rgb);
    mdl_ui_obj_t (*btn_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                               int32_t w, int32_t h, const char *text,
                               uint32_t bg_rgb, mdl_ui_event_cb_t cb, void *user_data);
    mdl_ui_obj_t (*slider_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                  int32_t w, int32_t h, int32_t min_val, int32_t max_val,
                                  int32_t init_val, uint32_t color_rgb,
                                  mdl_ui_event_cb_t cb, void *user_data);
    mdl_ui_obj_t (*switch_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                  bool checked, uint32_t color_rgb,
                                  mdl_ui_event_cb_t cb, void *user_data);
    mdl_ui_obj_t (*bar_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                               int32_t w, int32_t h, int32_t min_val, int32_t max_val,
                               int32_t init_val, uint32_t color_rgb);
    mdl_ui_obj_t (*canvas_create)(mdl_ui_obj_t parent, int32_t x, int32_t y,
                                  int32_t cell_px, int32_t grid_n,
                                  mdl_ui_event_cb_t cb, void *user_data);

    /* Widget mutators */
    void (*label_set_text)(mdl_ui_obj_t obj, const char *text);
    void (*obj_set_bg_color)(mdl_ui_obj_t obj, uint32_t bg_rgb);
    void (*obj_set_border)(mdl_ui_obj_t obj, int32_t width, uint32_t rgb);
    void (*slider_set_value)(mdl_ui_obj_t obj, int32_t val);
    void (*switch_set_state)(mdl_ui_obj_t obj, bool checked);
    void (*bar_set_value)(mdl_ui_obj_t obj, int32_t val);
    void (*canvas_set_cell)(mdl_ui_obj_t obj, int32_t gx, int32_t gy, uint8_t gray);
    void (*canvas_clear)(mdl_ui_obj_t obj);

    /* Periodic on_tick timer inside LVGL context (0 disables). */
    void (*set_timer_ms)(uint32_t period_ms);

    /* Live parameter sync with Harness SDK (CMD_PARAM_GET / CMD_PARAM_SET). */
    int32_t (*param_get)(uint16_t key_id);
    int     (*param_set)(uint16_t key_id, int32_t val);

    /* Real onboard physical peripheral: WS2812 RGB LED (Korvo-1 GPIO37). */
    int (*ws2812_set)(uint8_t r, uint8_t g, uint8_t b);

    /* Host-provided formatting helpers so -nostdlib modules stay tiny. */
    void (*fmt_int)(char *buf, size_t cap, const char *prefix, int32_t val, const char *suffix);
    void (*fmt_hex)(char *buf, size_t cap, const char *prefix, uint32_t val, const char *suffix);

    /* Query host-side module text/exec load address for self-proving PC checks. */
    uint32_t (*self_text_addr)(void);
} mdl_ui_api_t;

/* Extended host_api wrapper: binary-compatible with host_api_t v10 at offset 0. */
typedef struct {
    host_api_t          base;
    uint32_t            ext_magic;
    uint32_t            ext_version;
    const mdl_ui_api_t *ui;
} mdl_host_api_ext_t;

static inline const mdl_ui_api_t *mdl_get_ui_api(const host_api_t *host)
{
    if (host == NULL) return NULL;
    const mdl_host_api_ext_t *ext = (const mdl_host_api_ext_t *)host;
    if (ext->ext_magic != MDL_HOST_EXT_MAGIC || ext->ext_version < MDL_UI_API_VERSION) {
        return NULL;
    }
    return ext->ui;
}

#endif /* MDL_UI_API_H */
