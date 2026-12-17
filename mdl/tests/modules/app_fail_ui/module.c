/*
 * Faulty UI App (Step 7 T7.6): registers on SpringBoard during module_init()
 * and then fails with -7! Host must atomically abort & roll back to previous
 * working "smart_pad" without leaking any LVGL objects or crashing!
 */
#include <stdint.h>
#include "host_api.h"
#include "mdl_ui_api.h"

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("smart_pad");

static void dummy_open(const mdl_ui_api_t *ui, mdl_ui_obj_t root)
{
    (void)ui; (void)root;
}

int module_init(const host_api_t *host)
{
    const mdl_ui_api_t *ui = mdl_get_ui_api(host);
    if (ui != NULL) {
        static const mdl_ui_app_desc_t bad_desc = {
            .title      = "BROKEN",
            .icon_glyph = "ERR",
            .badge      = "BAD",
            .bg_color   = 0xDC2626,
            .bg_color2  = 0x991B1B,
            .on_open    = dummy_open,
        };
        ui->register_app(&bad_desc);
    }
    return -7; /* Intentional init failure to test staged UI rollback */
}
