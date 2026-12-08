/*
 * screenshot.c — `?dump` console command implementation.
 *
 * Threading:
 *   - All LVGL calls on the console task (screen size query, persistent
 *     draw buffer creation, lv_async_call) hold bsp_display_lock(-1).
 *   - The lock is released BEFORE waiting on s_dump_done_sem so the LVGL
 *     task can acquire the lock and execute do_snapshot_async().
 *
 * Non-square panels:
 *   - target_h preserves the active panel aspect ratio:
 *     target_h = round(target_w * src_h / src_w).
 *     On square panels (480x480, 466x466), target_h == target_w.
 *
 * Memory:
 *   - Uses PSRAM when present on the target, falling back to DEFAULT heap
 *     on PSRAM-less boards (ESP32-C3 / ESP32-C6 / ESP32-S3 N8).
 */

#include "harness/screenshot.h"
#include "harness/bsp_iface.h"
#include "harness/console_protocol.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl.h"

/* ── base64 ──────────────────────────────────────────────────────── */

static const char b64chars[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static void b64_encode_chunk(const uint8_t *in, size_t n, char *out)
{
    uint32_t v = (uint32_t)in[0] << 16;
    if (n > 1) v |= (uint32_t)in[1] << 8;
    if (n > 2) v |= (uint32_t)in[2];
    out[0] = b64chars[(v >> 18) & 0x3F];
    out[1] = b64chars[(v >> 12) & 0x3F];
    out[2] = (n > 1) ? b64chars[(v >> 6) & 0x3F] : '=';
    out[3] = (n > 2) ? b64chars[v & 0x3F]        : '=';
}

/* ── persistent snapshot buffer + async machinery ─────────────────── */

static lv_draw_buf_t    *s_snap_buf = NULL;
static int32_t           s_snap_w   = 0;
static int32_t           s_snap_h   = 0;
static SemaphoreHandle_t s_dump_done_sem = NULL;
static lv_result_t       s_dump_async_result = LV_RESULT_INVALID;

static void composite_top_over_screen(lv_draw_buf_t *screen, lv_draw_buf_t *top)
{
    int32_t W = screen->header.w;
    int32_t H = screen->header.h;
    int32_t s_stride_px = screen->header.stride / 2; /* RGB565 */
    int32_t t_stride_px = top->header.stride / 4;    /* ARGB8888 */
    uint16_t *sbuf = (uint16_t *)screen->data;
    uint32_t *tbuf = (uint32_t *)top->data;

    for (int y = 0; y < H; ++y) {
        uint16_t *srow = sbuf + (size_t)y * s_stride_px;
        uint32_t *trow = tbuf + (size_t)y * t_stride_px;
        for (int x = 0; x < W; ++x) {
            uint32_t tp = trow[x];
            uint8_t a = (uint8_t)((tp >> 24) & 0xFF);
            if (a == 0) {
                continue;
            }
            uint8_t tr = (uint8_t)((tp >> 16) & 0xFF);
            uint8_t tg = (uint8_t)((tp >>  8) & 0xFF);
            uint8_t tb = (uint8_t)( tp        & 0xFF);
            if (a == 0xFF) {
                srow[x] = (uint16_t)(((tr & 0xF8) << 8) |
                                      ((tg & 0xFC) << 3) |
                                      ((tb & 0xF8) >> 3));
            } else {
                uint16_t s = srow[x];
                uint32_t sr = ((s >> 11) & 0x1F) << 3;
                uint32_t sg = ((s >>  5) & 0x3F) << 2;
                uint32_t sb = ( s        & 0x1F) << 3;
                uint32_t r = (tr * a + sr * (255 - a)) / 255;
                uint32_t g = (tg * a + sg * (255 - a)) / 255;
                uint32_t b = (tb * a + sb * (255 - a)) / 255;
                srow[x] = (uint16_t)(((r & 0xF8) << 8) |
                                      ((g & 0xFC) << 3) |
                                      ((b & 0xF8) >> 3));
            }
        }
    }
}

static void do_snapshot_async(void *user)
{
    (void)user;
    s_dump_async_result = lv_snapshot_take_to_draw_buf(
        lv_screen_active(), LV_COLOR_FORMAT_RGB565, s_snap_buf);

    if (s_dump_async_result == LV_RESULT_OK) {
        lv_draw_buf_t *top = lv_snapshot_take(lv_layer_top(),
                                               LV_COLOR_FORMAT_ARGB8888);
        if (top != NULL) {
            composite_top_over_screen(s_snap_buf, top);
            lv_draw_buf_destroy(top);
        }
    }

    if (s_dump_done_sem) {
        xSemaphoreGive(s_dump_done_sem);
    }
}

/* ── cmd_dump ────────────────────────────────────────────────────── */

#define DUMP_YIELD_US     (200 * 1000)
#define DUMP_TARGET_W_MIN 32
#define DUMP_TARGET_W_MAX 2048

static int cmd_dump(const console_args_t *args)
{
    int requested_w = 128;
    bool w_was_set = false;
    for (int i = 1; i < args->argc; ++i) {
        const char *a = args->argv[i];
        if (strncmp(a, "w=", 2) == 0) {
            int v = atoi(a + 2);
            if (v > 0) {
                requested_w = v;
                w_was_set = true;
            }
        }
    }

    int target_w = requested_w;
    const char *clamp_reason = "ok";
    if (!w_was_set) {
        clamp_reason = "default";
    } else if (target_w < DUMP_TARGET_W_MIN) {
        target_w = DUMP_TARGET_W_MIN;
        clamp_reason = "below_min";
    } else if (target_w > DUMP_TARGET_W_MAX) {
        target_w = DUMP_TARGET_W_MAX;
        clamp_reason = "above_max";
    }

    const bool has_psram = heap_caps_get_total_size(MALLOC_CAP_SPIRAM) > 0;
    const uint32_t alloc_caps = has_psram
                                    ? (MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT)
                                    : (MALLOC_CAP_DEFAULT | MALLOC_CAP_8BIT);

    if (s_dump_done_sem == NULL) {
        s_dump_done_sem = xSemaphoreCreateBinary();
    }
    xSemaphoreTake(s_dump_done_sem, 0);

    int32_t src_w = 0;
    int32_t src_h = 0;
    size_t alloc_need = 0;
    size_t alloc_free = 0;
    int alloc_err = 0; /* 1=invalid screen, 2=mem low, 3=draw_buf_create */

    if (!bsp_display_lock((uint32_t)-1)) {
        console_reply_err("dump: failed to acquire display lock");
        return 1;
    }

    lv_obj_t *scr = lv_screen_active();
    src_w = scr ? lv_obj_get_width(scr) : 0;
    src_h = scr ? lv_obj_get_height(scr) : 0;
    if (src_w <= 0 || src_h <= 0) {
        alloc_err = 1;
    } else if (s_snap_buf == NULL || s_snap_w != src_w || s_snap_h != src_h) {
        if (s_snap_buf) {
            lv_draw_buf_destroy(s_snap_buf);
            s_snap_buf = NULL;
        }
        alloc_need = (size_t)src_w * (size_t)src_h * 2;
        alloc_free = heap_caps_get_free_size(has_psram ? MALLOC_CAP_SPIRAM : MALLOC_CAP_DEFAULT);
        if (alloc_free < alloc_need + 16 * 1024) {
            alloc_err = 2;
        } else {
            s_snap_buf = lv_draw_buf_create(src_w, src_h,
                                             LV_COLOR_FORMAT_RGB565,
                                             LV_STRIDE_AUTO);
            if (!s_snap_buf) {
                alloc_err = 3;
            } else {
                s_snap_w = src_w;
                s_snap_h = src_h;
            }
        }
    }

    if (alloc_err == 0) {
        lv_async_call(do_snapshot_async, NULL);
    }
    bsp_display_unlock();

    if (alloc_err == 1) {
        console_reply_err("invalid screen size %dx%d", (int)src_w, (int)src_h);
        return 1;
    }
    if (alloc_err == 2) {
        console_reply_err("heap low: need %u, free %u",
                          (unsigned)alloc_need, (unsigned)alloc_free);
        return 1;
    }
    if (alloc_err == 3) {
        console_reply_err("lv_draw_buf_create failed (need %u)", (unsigned)alloc_need);
        return 1;
    }

    if (target_w > src_w) {
        target_w = (int)src_w;
        clamp_reason = "panel_cap";
    }
    int target_h = (int)(((int64_t)target_w * src_h + src_w / 2) / src_w);
    if (target_h < 1) {
        target_h = 1;
    }

    if (xSemaphoreTake(s_dump_done_sem, pdMS_TO_TICKS(3000)) != pdTRUE) {
        console_reply_err("snapshot timed out (LVGL task not draining)");
        return 1;
    }
    if (s_dump_async_result != LV_RESULT_OK) {
        console_reply_err("snapshot failed: %d", (int)s_dump_async_result);
        return 1;
    }
    lv_draw_buf_t *snap = s_snap_buf;

    size_t out_px = (size_t)target_w * (size_t)target_h;
    size_t out_bytes = out_px * 2;
    uint16_t *small = (uint16_t *)heap_caps_malloc(out_bytes, alloc_caps);
    if (!small) {
        console_reply_err("downsample alloc %u bytes failed", (unsigned)out_bytes);
        return 1;
    }

    const uint16_t *src = (const uint16_t *)snap->data;
    int32_t stride_px = snap->header.stride / 2;
    for (int y = 0; y < target_h; ++y) {
        int sy_lo = (int)((int64_t)y * src_h / target_h);
        int sy_hi = (int)((int64_t)(y + 1) * src_h / target_h);
        if (sy_hi <= sy_lo) sy_hi = sy_lo + 1;
        if (sy_hi > src_h)  sy_hi = src_h;
        uint16_t *drow = small + (size_t)y * target_w;
        for (int x = 0; x < target_w; ++x) {
            int sx_lo = (int)((int64_t)x * src_w / target_w);
            int sx_hi = (int)((int64_t)(x + 1) * src_w / target_w);
            if (sx_hi <= sx_lo) sx_hi = sx_lo + 1;
            if (sx_hi > src_w)  sx_hi = src_w;

            uint32_t rs = 0, gs = 0, bs = 0;
            uint32_t n = 0;
            for (int sy = sy_lo; sy < sy_hi; ++sy) {
                const uint16_t *srow = src + (size_t)sy * stride_px;
                for (int sx = sx_lo; sx < sx_hi; ++sx) {
                    uint16_t v = srow[sx];
                    uint32_t r5 = (v >> 11) & 0x1F;
                    uint32_t g6 = (v >>  5) & 0x3F;
                    uint32_t b5 =  v        & 0x1F;
                    rs += (r5 << 3) | (r5 >> 2);
                    gs += (g6 << 2) | (g6 >> 4);
                    bs += (b5 << 3) | (b5 >> 2);
                    n++;
                }
            }
            uint32_t r8 = rs / n, g8 = gs / n, b8 = bs / n;
            drow[x] = (uint16_t)(((r8 & 0xF8) << 8) |
                                  ((g8 & 0xFC) << 3) |
                                  ((b8 & 0xF8) >> 3));
        }
    }

    char meta[160];
    snprintf(meta, sizeof(meta), "w=%d h=%d fmt=RGB565LE bytes=%u",
             target_w, target_h, (unsigned)out_bytes);
    console_reply_ok(
        "dump start tag=DUMP %s w_requested=%d w_actual=%d reason=%s",
        meta, requested_w, target_w, clamp_reason);
    console_begin_payload("DUMP", meta);

    const uint8_t *p = (const uint8_t *)small;
    size_t left = out_bytes;
    char line[72];
    int64_t last_yield_us = esp_timer_get_time();
    while (left > 0 && !console_protocol_payload_failed()) {
        size_t chunk = left >= 48 ? 48 : left;
        int line_len = 0;
        size_t i = 0;
        while (i < chunk) {
            size_t n = (chunk - i) >= 3 ? 3 : (chunk - i);
            b64_encode_chunk(p + i, n, &line[line_len]);
            line_len += 4;
            i += n;
        }
        line[line_len++] = '\n';
        console_write_raw(line, (size_t)line_len);
        p += chunk;
        left -= chunk;

        int64_t now_us = esp_timer_get_time();
        if (now_us - last_yield_us >= DUMP_YIELD_US) {
            vTaskDelay(1);
            last_yield_us = now_us;
        }
    }
    console_end_payload("DUMP");

    free(small);
    return console_protocol_payload_failed() ? 1 : 0;
}

static const console_cmd_t s_cmd_dump = {
    "?dump", cmd_dump,
    "screenshot DUMP_BEGIN/END base64 RGB565 (default w=128, aspect-preserved; "
    "pass w=N capped at panel width or 2048)"
};

void harness_screenshot_register(void)
{
    console_protocol_register(&s_cmd_dump);
}
