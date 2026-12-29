#include "harness/fb_dump.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "harness/console_protocol.h"
#endif

#define FB_DUMP_W_MIN 32u
#define FB_DUMP_W_MAX 480u
#define FB_MAX_SRC_W  800u

static harness_fb_provider_t s_provider;
static bool s_has_provider = false;

void harness_fb_set_provider(const harness_fb_provider_t *provider)
{
    if (!provider) {
        memset(&s_provider, 0, sizeof(s_provider));
        s_has_provider = false;
        return;
    }
    s_provider = *provider;
    s_has_provider = true;
}

static bool compute_target_dims(
    uint16_t src_w,
    uint16_t src_h,
    uint16_t requested_w,
    uint16_t *out_w,
    uint16_t *out_h)
{
    if (src_w == 0 || src_h == 0 || src_w > FB_MAX_SRC_W) {
        return false;
    }
    uint16_t tw = requested_w;
    if (tw < FB_DUMP_W_MIN) tw = FB_DUMP_W_MIN;
    if (tw > FB_DUMP_W_MAX) tw = FB_DUMP_W_MAX;
    if (tw > src_w) tw = src_w;

    uint32_t th = ((uint32_t)tw * (uint32_t)src_h + (uint32_t)(src_w / 2u)) / (uint32_t)src_w;
    if (th < 1u) th = 1u;
    if (th > src_h) th = src_h;

    *out_w = tw;
    *out_h = (uint16_t)th;
    return true;
}

bool harness_fb_capture_rgb565(
    uint16_t requested_w,
    uint16_t *out_w,
    uint16_t *out_h,
    uint16_t *out_pixels,
    size_t max_pixels)
{
    if (!s_has_provider || !s_provider.get_size || !s_provider.read_row || !out_w || !out_h || !out_pixels) {
        return false;
    }
    uint16_t src_w = 0, src_h = 0;
    if (!s_provider.get_size(s_provider.ctx, &src_w, &src_h)) {
        return false;
    }
    uint16_t tw = 0, th = 0;
    if (!compute_target_dims(src_w, src_h, requested_w, &tw, &th)) {
        return false;
    }
    if ((size_t)tw * (size_t)th > max_pixels) {
        return false;
    }

    uint16_t *src_row = (uint16_t *)malloc((size_t)src_w * sizeof(uint16_t));
    if (!src_row) {
        return false;
    }
    for (uint16_t dy = 0; dy < th; ++dy) {
        uint16_t sy = (uint16_t)(((uint32_t)dy * (uint32_t)src_h) / (uint32_t)th);
        if (sy >= src_h) sy = (uint16_t)(src_h - 1u);
        if (!s_provider.read_row(s_provider.ctx, sy, src_row, src_w)) {
            free(src_row);
            return false;
        }
        uint16_t *dst = out_pixels + (size_t)dy * (size_t)tw;
        for (uint16_t dx = 0; dx < tw; ++dx) {
            uint16_t sx = (uint16_t)(((uint32_t)dx * (uint32_t)src_w) / (uint32_t)tw);
            if (sx >= src_w) sx = (uint16_t)(src_w - 1u);
            dst[dx] = src_row[sx];
        }
    }
    free(src_row);
    *out_w = tw;
    *out_h = th;
    return true;
}

#ifdef ESP_PLATFORM
static const char k_b64[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static void b64_triplet(const uint8_t *in, size_t n, char out[4])
{
    uint32_t v = ((uint32_t)in[0]) << 16;
    if (n > 1) v |= ((uint32_t)in[1]) << 8;
    if (n > 2) v |= (uint32_t)in[2];
    out[0] = k_b64[(v >> 18) & 0x3Fu];
    out[1] = k_b64[(v >> 12) & 0x3Fu];
    out[2] = (n > 1) ? k_b64[(v >> 6) & 0x3Fu] : '=';
    out[3] = (n > 2) ? k_b64[v & 0x3Fu] : '=';
}

static int cmd_fb_dump(const console_args_t *args)
{
    if (!s_has_provider || !s_provider.get_size || !s_provider.read_row) {
        console_reply_err("no framebuffer provider configured (headless)");
        return -1;
    }

    uint16_t src_w = 0, src_h = 0;
    if (!s_provider.get_size(s_provider.ctx, &src_w, &src_h) || src_w == 0 || src_h == 0) {
        console_reply_err("display inactive (headless)");
        return -1;
    }

    uint16_t req_w = 180u;
    if (args) {
        for (int i = 1; i < args->argc; ++i) {
            if (strncmp(args->argv[i], "w=", 2) == 0) {
                int v = atoi(args->argv[i] + 2);
                if (v > 0 && v <= 2048) {
                    req_w = (uint16_t)v;
                }
            }
        }
    }

    uint16_t tw = 0, th = 0;
    if (!compute_target_dims(src_w, src_h, req_w, &tw, &th)) {
        console_reply_err("invalid display dimensions %ux%u", (unsigned)src_w, (unsigned)src_h);
        return -1;
    }

    uint16_t *src_row = (uint16_t *)malloc((size_t)src_w * sizeof(uint16_t));
    if (!src_row) {
        console_reply_err("oom allocating fb dump row buffer");
        return -1;
    }

    const size_t total_bytes = (size_t)tw * (size_t)th * 2u;
    char meta[96];
    snprintf(
        meta,
        sizeof(meta),
        "w=%u h=%u fmt=RGB565LE bytes=%u",
        (unsigned)tw,
        (unsigned)th,
        (unsigned)total_bytes);

    console_reply_ok(
        "dump start tag=DUMP w=%u h=%u w_actual=%u fmt=RGB565LE bytes=%u",
        (unsigned)tw,
        (unsigned)th,
        (unsigned)tw,
        (unsigned)total_bytes);
    console_begin_payload("DUMP", meta);

    /* Stream RGB565LE rows through a 3-byte carry buffer into 76-char base64 lines. */
    uint8_t carry[3];
    size_t carry_n = 0;
    char line[80];
    size_t line_n = 0;

    for (uint16_t dy = 0; dy < th; ++dy) {
        if (console_protocol_payload_failed()) {
            break;
        }
        uint16_t sy = (uint16_t)(((uint32_t)dy * (uint32_t)src_h) / (uint32_t)th);
        if (sy >= src_h) sy = (uint16_t)(src_h - 1u);
        if (!s_provider.read_row(s_provider.ctx, sy, src_row, src_w)) {
            memset(src_row, 0, (size_t)src_w * sizeof(uint16_t));
        }

        for (uint16_t dx = 0; dx < tw; ++dx) {
            uint16_t sx = (uint16_t)(((uint32_t)dx * (uint32_t)src_w) / (uint32_t)tw);
            if (sx >= src_w) sx = (uint16_t)(src_w - 1u);
            uint16_t px = src_row[sx];
            uint8_t pair[2] = { (uint8_t)(px & 0xFFu), (uint8_t)(px >> 8) };
            for (int bi = 0; bi < 2; ++bi) {
                carry[carry_n++] = pair[bi];
                if (carry_n == 3) {
                    b64_triplet(carry, 3, &line[line_n]);
                    line_n += 4;
                    carry_n = 0;
                    if (line_n >= 76) {
                        line[line_n++] = '\n';
                        console_write_raw(line, line_n);
                        line_n = 0;
                    }
                }
            }
        }
        if ((dy & 0x0Fu) == 0x0Fu) {
            vTaskDelay(1);
        }
    }

    if (!console_protocol_payload_failed()) {
        if (carry_n > 0) {
            b64_triplet(carry, carry_n, &line[line_n]);
            line_n += 4;
            carry_n = 0;
        }
        if (line_n > 0) {
            line[line_n++] = '\n';
            console_write_raw(line, line_n);
        }
    }

    free(src_row);
    console_end_payload("DUMP");
    return console_protocol_payload_failed() ? -1 : 0;
}

esp_err_t harness_fb_register_console(void)
{
    static const console_cmd_t cmd = {
        .name = "?dump",
        .fn = cmd_fb_dump,
        .help = "Capture zero-LVGL RGB565LE framebuffer payload (?dump [w=N])",
    };
    console_protocol_register(&cmd);
    return ESP_OK;
}
#else
esp_err_t harness_fb_register_console(void)
{
    return ESP_OK;
}
#endif
