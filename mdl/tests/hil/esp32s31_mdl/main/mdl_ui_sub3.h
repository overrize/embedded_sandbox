#ifndef MDL_UI_SUB3_H
#define MDL_UI_SUB3_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "mdl_runtime_esp.h"
#include "mdl_ui_api.h"

typedef struct {
    bool     lcd_ready;
    bool     touch_ready;
    uint32_t touch_points;
    uint32_t ui_frames;
    uint32_t aurora_ticks;
    uint32_t lv_obj_count;
    bool     in_app;
    char     active_app[24];
    uint32_t active_app_pc;
    uint8_t  installed_apps;
    uint16_t fb_px_top;
    uint16_t fb_px_mid;
} esp_ui_stats_t;

typedef struct {
    int      slot;
    char     mod_name[24];
    char     title[24];
    char     badge[16];
    int32_t  icon_cx;
    int32_t  icon_cy;
    uint32_t text_addr;
} esp_ui_app_info_t;

/* Initialize SUB3_V1.3 800x480 LVGL double-buffered RGB display + GT1151 touch + iPhone SpringBoard. */
bool esp_ui_sub3_start(esp_hb_snapshot_t (*hb_fn)(void));

/* Cross-arch UI service table exposed to dynamic .mdl apps via mdl_host_api_ext_t. */
const mdl_ui_api_t *esp_ui_get_api(void);

/* Runtime lifecycle hooks called by mdl_runtime_esp.c (never hold s_rt_mtx across these!). */
void esp_ui_stage_begin(int slot, const char *mod_name, uint32_t text_addr, void *data_base);
void esp_ui_stage_abort(void);
void esp_ui_stage_commit(int slot, bool was_hot_replace);
void esp_ui_unregister_slot(int slot);
void esp_ui_on_param_changed(int slot, uint16_t key_id, int32_t val);

/* Console / Harness automation commands (alongside real GT1151 finger touch). */
bool esp_ui_open_app_by_name(const char *mod_name);
void esp_ui_go_home(void);
void esp_ui_inject_tap(int32_t x, int32_t y);
void esp_ui_inject_drag(int32_t x1, int32_t y1, int32_t x2, int32_t y2);

/* Telemetry & audit snapshots for JSON inspect. */
void esp_ui_get_stats(esp_ui_stats_t *out);
int  esp_ui_list_apps(esp_ui_app_info_t *out, int max_out);

#endif /* MDL_UI_SUB3_H */
