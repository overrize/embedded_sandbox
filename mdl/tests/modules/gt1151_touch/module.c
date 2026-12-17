#include "host_api.h"
#include "mdl_irq_api.h"
#include "mdl_kernel_ext.h"
#include "mdl_std_services.h"

/*
 * K4 Dynamic Device Driver: gt1151_touch.mdl
 *
 * ALL GT1151 touch controller knowledge lives strictly inside this .mdl driver
 * (ZERO GT1151 addresses, registers, or init flows in the microkernel host ELF):
 *   - 7-bit I2C address: 0x14 on I2C0 (SDA=GPIO0, SCL=GPIO1)
 *   - Status register: 0x814E (bit7=ready, bits[3:0]=point count, write 0x00 to clear)
 *   - First point coordinates: 0x8150 (4 bytes LE: x_lo, x_hi, y_lo, y_hi)
 *   - Two-stage event-driven polling via K3 Hardware Timer IRQ (50 Hz, COALESCE)
 *   - Exports standardized K2 service "input.touch" v1.0 & publishes "input.touch.evt"
 */

MDL_MODULE_ABI_DECLARE();
MDL_MODULE_NAME("gt1151_touch");
MDL_MODULE_COMMAND("gt_stat");
MDL_MODULE_RESOURCES(MDL_RES_I2C(0));
MDL_MODULE_EVENTS(8, 50);

#define GT1151_I2C_BUS      0
#define GT1151_I2C_ADDR     0x14
#define GT1151_REG_PRODUCT  0x8140u
#define GT1151_REG_STATUS   0x814Eu
#define GT1151_REG_POINT0   0x8150u
#define GT1151_MAX_X        800
#define GT1151_MAX_Y        480
#define GT1151_POLL_US      20000u /* 50 Hz hardware timer IRQ via K3 */

static const host_api_t *s_host = NULL;
static const mdl_service_api_t *s_svc = NULL;
static mdl_irq_handle_t s_timer_irq = MDL_IRQ_INVALID_HANDLE;
static mdl_touch_sample_t s_last = {0, 0, 0, 0, 0};
static uint8_t s_ready = 0;

static bool gt1151_probe_chip(const host_api_t *host)
{
    uint8_t reg[2] = {(uint8_t)(GT1151_REG_PRODUCT >> 8), (uint8_t)(GT1151_REG_PRODUCT & 0xFFu)};
    uint8_t id[4] = {0};
    return (host->i2c_write_read(GT1151_I2C_BUS, GT1151_I2C_ADDR, reg, 2u, id, 4u) == 0);
}

static bool gt1151_poll_once(const host_api_t *host)
{
    uint8_t st_reg[2] = {(uint8_t)(GT1151_REG_STATUS >> 8), (uint8_t)(GT1151_REG_STATUS & 0xFFu)};
    uint8_t st = 0;
    if (host->i2c_write_read(GT1151_I2C_BUS, GT1151_I2C_ADDR, st_reg, 2u, &st, 1u) != 0) {
        return false;
    }
    if ((st & 0x80u) == 0u) {
        return false;
    }

    uint8_t pts = st & 0x0Fu;
    bool changed = false;
    if (pts > 0u && pts <= 5u) {
        uint8_t pt_reg[2] = {(uint8_t)(GT1151_REG_POINT0 >> 8), (uint8_t)(GT1151_REG_POINT0 & 0xFFu)};
        uint8_t raw[4] = {0};
        if (host->i2c_write_read(GT1151_I2C_BUS, GT1151_I2C_ADDR, pt_reg, 2u, raw, 4u) == 0) {
            int16_t x = (int16_t)((uint16_t)raw[0] | ((uint16_t)raw[1] << 8));
            int16_t y = (int16_t)((uint16_t)raw[2] | ((uint16_t)raw[3] << 8));
            if (x >= 0 && x < GT1151_MAX_X && y >= 0 && y < GT1151_MAX_Y) {
                s_last.x = x;
                s_last.y = y;
                s_last.pressed = 1u;
                s_last.points = pts;
                s_last.seq++;
                changed = true;
            }
        }
    } else if (s_last.pressed != 0u) {
        s_last.pressed = 0u;
        s_last.points = 0u;
        s_last.seq++;
        changed = true;
    }

    /* Clear GT1151 buffer status register (0x814E <- 0x00) */
    uint8_t clr[3] = {(uint8_t)(GT1151_REG_STATUS >> 8), (uint8_t)(GT1151_REG_STATUS & 0xFFu), 0x00u};
    (void)host->i2c_write(GT1151_I2C_BUS, GT1151_I2C_ADDR, clr, 3u);
    return changed;
}

static int touch_svc_handler(uint32_t opcode,
                             const uint8_t *req, uint16_t req_len,
                             uint8_t *resp, uint16_t resp_cap,
                             uint16_t *out_resp_len,
                             void *ctx)
{
    (void)req; (void)req_len; (void)ctx;
    if (opcode == MDL_TOUCH_OP_READ) {
        if (resp == NULL || resp_cap < sizeof(mdl_touch_sample_t)) return MDL_SVC_ERR_INVALID_ARG;
        *(mdl_touch_sample_t *)resp = s_last;
        *out_resp_len = (uint16_t)sizeof(mdl_touch_sample_t);
        return MDL_SVC_OK;
    }
    if (opcode == MDL_TOUCH_OP_INFO) {
        if (resp == NULL || resp_cap < sizeof(mdl_touch_info_t)) return MDL_SVC_ERR_INVALID_ARG;
        mdl_touch_info_t info = {
            .max_x = GT1151_MAX_X,
            .max_y = GT1151_MAX_Y,
            .i2c_addr = GT1151_I2C_ADDR,
            .ready = s_ready,
            .reserved = 0u,
        };
        *(mdl_touch_info_t *)resp = info;
        *out_resp_len = (uint16_t)sizeof(mdl_touch_info_t);
        return MDL_SVC_OK;
    }
    return MDL_SVC_ERR_INVALID_ARG;
}

int module_init(const host_api_t *host)
{
    s_host = host;
    const mdl_host_kernel_ext_t *ext = mdl_host_get_kernel_ext(host);
    if (ext == NULL || ext->svc == NULL || ext->irq == NULL) {
        host->log("[gt1151_touch] kernel extension (svc/irq) unavailable");
        return -1;
    }
    s_svc = ext->svc;
    s_ready = gt1151_probe_chip(host) ? 1u : 0u;

    if (ext->svc->register_svc(MDL_SVC_INPUT_TOUCH, 1u, 0u, touch_svc_handler, NULL) != MDL_SVC_OK) {
        host->log("[gt1151_touch] failed to register input.touch service");
        return -2;
    }
    s_timer_irq = ext->irq->attach_timer(GT1151_POLL_US, MDL_IRQ_BP_COALESCE, 4u);
    if (s_timer_irq == MDL_IRQ_INVALID_HANDLE) {
        host->log("[gt1151_touch] failed to attach K3 50Hz hardware timer IRQ");
        return -3;
    }
    host->log("[gt1151_touch] dynamic I2C touch driver ready; registered `input.touch` v1.0");
    return 0;
}

int module_event(const host_api_t *host, const mdl_event_t *evt)
{
    if (evt == NULL || evt->source != MDL_EVT_SRC_TIMER_IRQ) return 0;
    if (gt1151_poll_once(host) && s_svc != NULL) {
        (void)s_svc->publish(MDL_TOPIC_TOUCH_EVT, s_last.seq, &s_last, (uint16_t)sizeof(s_last));
    }
    return 0;
}

int module_cmd(const host_api_t *host, int argc, const char *const *argv)
{
    (void)argc; (void)argv;
    host->log(s_ready ? "[gt1151_touch] ready=1 addr=0x14" : "[gt1151_touch] ready=0 addr=0x14");
    return (int)s_last.seq;
}
