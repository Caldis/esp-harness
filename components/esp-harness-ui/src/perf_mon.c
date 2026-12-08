/*
 * perf_mon.c — real LVGL 9 render/flush/inval profiler (`?perf`).
 */

#include "harness/perf_mon.h"
#include "harness/console_protocol.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

#include "esp_timer.h"
#include "freertos/FreeRTOS.h"

static portMUX_TYPE s_mux = portMUX_INITIALIZER_UNLOCKED;

static struct {
    uint32_t refr_n;
    uint32_t draw_n;
    uint32_t flush_n;
    uint32_t overrun;
    uint64_t refr_us, render_us, wait_us;
    uint32_t refr_max, render_max, wait_max;
    uint64_t inval_px;
    uint32_t inval_n;
    uint32_t inval_max_px;
} s_w;
static int64_t s_win_start_us;

static int64_t  s_refr_t0, s_render_t0, s_wait_t0;
static uint32_t s_cyc_render_us, s_cyc_wait_us;
static bool     s_cyc_drew;
static uint32_t s_period_ms = 33;

static void win_reset_locked(void)
{
    s_w = (typeof(s_w)){0};
    s_win_start_us = esp_timer_get_time();
}

static void on_disp_event(lv_event_t *e)
{
    int64_t now = esp_timer_get_time();
    switch (lv_event_get_code(e)) {
    case LV_EVENT_REFR_START:
        s_refr_t0 = now;
        s_cyc_render_us = 0;
        s_cyc_wait_us   = 0;
        s_cyc_drew      = false;
        break;

    case LV_EVENT_RENDER_START:
        s_render_t0 = now;
        s_cyc_drew  = true;
        break;
    case LV_EVENT_RENDER_READY:
        s_cyc_render_us += (uint32_t)(now - s_render_t0);
        break;

    case LV_EVENT_FLUSH_START:
        s_w.flush_n++;
        break;
    case LV_EVENT_FLUSH_WAIT_START:
        s_wait_t0 = now;
        break;
    case LV_EVENT_FLUSH_WAIT_FINISH:
        s_cyc_wait_us += (uint32_t)(now - s_wait_t0);
        break;

    case LV_EVENT_REFR_READY: {
        uint32_t total = (uint32_t)(now - s_refr_t0);
        portENTER_CRITICAL(&s_mux);
        s_w.refr_n++;
        if (s_cyc_drew) {
            s_w.draw_n++;
            s_w.refr_us   += total;
            s_w.render_us += s_cyc_render_us;
            s_w.wait_us   += s_cyc_wait_us;
            if (total > s_w.refr_max)             s_w.refr_max   = total;
            if (s_cyc_render_us > s_w.render_max) s_w.render_max = s_cyc_render_us;
            if (s_cyc_wait_us > s_w.wait_max)     s_w.wait_max   = s_cyc_wait_us;
            if (total > s_period_ms * 1000u)      s_w.overrun++;
        }
        portEXIT_CRITICAL(&s_mux);
        break;
    }

    case LV_EVENT_INVALIDATE_AREA: {
        const lv_area_t *a = (const lv_area_t *)lv_event_get_param(e);
        if (a) {
            uint32_t px = (uint32_t)lv_area_get_width(a) * (uint32_t)lv_area_get_height(a);
            portENTER_CRITICAL(&s_mux);
            s_w.inval_px += px;
            s_w.inval_n++;
            if (px > s_w.inval_max_px) s_w.inval_max_px = px;
            portEXIT_CRITICAL(&s_mux);
        }
        break;
    }

    default:
        break;
    }
}

void perf_mon_set_period(uint32_t ms)
{
    if (ms) {
        s_period_ms = ms;
    }
}

static int cmd_perf(const console_args_t *args)
{
    (void)args;
    int64_t now = esp_timer_get_time();

    portENTER_CRITICAL(&s_mux);
    typeof(s_w) w = s_w;
    int64_t win_us = now - s_win_start_us;
    win_reset_locked();
    portEXIT_CRITICAL(&s_mux);

    if (win_us <= 0) {
        win_us = 1;
    }
    uint32_t dn = w.draw_n ? w.draw_n : 1;

    char buf[416];
    snprintf(buf, sizeof(buf),
             "{\"win_ms\":%" PRId64 ",\"period_ms\":%" PRIu32 ","
             "\"frame_ms\":%.1f,\"fps_win\":%.1f,"
             "\"refr\":%" PRIu32 ",\"drawn\":%" PRIu32 ","
             "\"flush\":%" PRIu32 ",\"overrun\":%" PRIu32 ","
             "\"busy_pct\":%.1f,"
             "\"refr_avg_us\":%" PRIu32 ",\"refr_max_us\":%" PRIu32 ","
             "\"render_avg_us\":%" PRIu32 ",\"render_max_us\":%" PRIu32 ","
             "\"wait_avg_us\":%" PRIu32 ",\"wait_max_us\":%" PRIu32 ","
             "\"inval_px_per_frame\":%" PRIu32 ","
             "\"inval_n_per_frame\":%.1f,\"inval_max_px\":%" PRIu32 "}",
             win_us / 1000, s_period_ms,
             w.draw_n ? (float)w.refr_us / (float)w.draw_n / 1000.0f : 0.0f,
             (float)w.draw_n * 1000000.0f / (float)win_us,
             w.refr_n, w.draw_n, w.flush_n, w.overrun,
             (float)w.refr_us * 100.0f / (float)win_us,
             (uint32_t)(w.refr_us / dn), w.refr_max,
             (uint32_t)(w.render_us / dn), w.render_max,
             (uint32_t)(w.wait_us / dn), w.wait_max,
             (uint32_t)(w.inval_px / dn),
             (float)w.inval_n / (float)dn, w.inval_max_px);
    console_reply_ok("%s", buf);
    return 0;
}

static const console_cmd_t s_cmd_perf = {
    "?perf", cmd_perf, "JSON render perf for the window since the last ?perf"
};

void perf_mon_init(lv_display_t *disp)
{
    if (!disp) {
        return;
    }

    s_period_ms = LV_DEF_REFR_PERIOD;

    static const lv_event_code_t CODES[] = {
        LV_EVENT_REFR_START, LV_EVENT_REFR_READY,
        LV_EVENT_RENDER_START, LV_EVENT_RENDER_READY,
        LV_EVENT_FLUSH_START,
        LV_EVENT_FLUSH_WAIT_START, LV_EVENT_FLUSH_WAIT_FINISH,
        LV_EVENT_INVALIDATE_AREA,
    };
    for (unsigned i = 0; i < sizeof(CODES) / sizeof(CODES[0]); ++i) {
        lv_display_add_event_cb(disp, on_disp_event, CODES[i], NULL);
    }

    portENTER_CRITICAL(&s_mux);
    win_reset_locked();
    portEXIT_CRITICAL(&s_mux);

    console_protocol_register(&s_cmd_perf);
}
