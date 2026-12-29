#pragma once

/*
 * harness/fb_dump — zero-LVGL, row-streaming RGB565LE framebuffer capture (`?dump`).
 *
 * Enables visual verification (`esp-harness fb-capture` / `esp-harness screenshot`)
 * on ANY ESP-IDF target that renders pixels to a physical display (raw esp_lcd,
 * bitmap status screens, e-paper, OLED) without requiring LVGL or PSRAM.
 *
 * Wire protocol matches `esp-harness-ui/src/screenshot.c` 1:1:
 *   OK: dump start tag=DUMP w=<W> h=<H> w_actual=<W> fmt=RGB565LE bytes=<N>
 *   DUMP_BEGIN w=<W> h=<H> fmt=RGB565LE bytes=<N>
 *   <base64 lines>
 *   DUMP_END
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef ESP_PLATFORM
#include "esp_err.h"
#else
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_STATE 0x103
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    bool (*get_size)(void *ctx, uint16_t *out_w, uint16_t *out_h);
    /* Fill `out_rgb565_le` with `w` little-endian RGB565 pixels for source row `y`. */
    bool (*read_row)(void *ctx, uint16_t y, uint16_t *out_rgb565_le, uint16_t w);
    void *ctx;
} harness_fb_provider_t;

void harness_fb_set_provider(const harness_fb_provider_t *provider);

/* Host-portable downsampled RGB565LE capture (useful for both host PNG tests and device). */
bool harness_fb_capture_rgb565(
    uint16_t requested_w,
    uint16_t *out_w,
    uint16_t *out_h,
    uint16_t *out_pixels,
    size_t max_pixels);

/* Register `?dump` command on `esp-harness-console`. */
esp_err_t harness_fb_register_console(void);

#ifdef __cplusplus
}
#endif
