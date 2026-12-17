#ifndef MDL_STD_SERVICES_H
#define MDL_STD_SERVICES_H

#include <stdint.h>

/*
 * Standardized K2 Service Contracts shared between dynamic drivers (.mdl) and
 * business applications (.mdl). The microkernel host NEVER includes this header.
 */

/* ---- Service: "led.rgb" (v1.x) ---- */
#define MDL_SVC_LED_RGB       "led.rgb"
#define MDL_LED_OP_SET_RGB    1u
#define MDL_LED_OP_GET_RGB    2u
#define MDL_LED_OP_GET_PROTO  3u

typedef struct {
    uint8_t r;
    uint8_t g;
    uint8_t b;
    uint8_t reserved;
} mdl_led_rgb_t;

/* ---- Service: "input.touch" (v1.x) ---- */
#define MDL_SVC_INPUT_TOUCH   "input.touch"
#define MDL_TOPIC_TOUCH_EVT   "input.touch.evt"
#define MDL_TOUCH_OP_READ     1u
#define MDL_TOUCH_OP_INFO     2u

typedef struct {
    int16_t  x;
    int16_t  y;
    uint8_t  pressed;
    uint8_t  points;
    uint16_t seq;
} mdl_touch_sample_t;

typedef struct {
    uint16_t max_x;
    uint16_t max_y;
    uint8_t  i2c_addr;
    uint8_t  ready;
    uint16_t reserved;
} mdl_touch_info_t;

#endif /* MDL_STD_SERVICES_H */
