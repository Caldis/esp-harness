#include "harness/hid.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "harness/console_protocol.h"
#endif

static harness_hid_backend_t s_backend;
static bool s_has_backend;
static harness_hid_stats_t s_stats;
static uint8_t s_pressed_buttons;
static volatile bool s_burst_active;
static volatile bool s_burst_cancel;

static int8_t clamp_i8(long v)
{
    if (v < -127) {
        return -127;
    }
    if (v > 127) {
        return 127;
    }
    return (int8_t)v;
}

static int16_t clamp_i16(long v)
{
    if (v < -32767) {
        return -32767;
    }
    if (v > 32767) {
        return 32767;
    }
    return (int16_t)v;
}

static bool parse_button_bit(const char *name, uint8_t *out_bit)
{
    if (!name || !out_bit) {
        return false;
    }
    if (strcmp(name, "left") == 0 || strcmp(name, "1") == 0) {
        *out_bit = HARNESS_HID_BTN_LEFT;
        return true;
    }
    if (strcmp(name, "right") == 0 || strcmp(name, "2") == 0) {
        *out_bit = HARNESS_HID_BTN_RIGHT;
        return true;
    }
    if (strcmp(name, "middle") == 0 || strcmp(name, "3") == 0) {
        *out_bit = HARNESS_HID_BTN_MIDDLE;
        return true;
    }
    if (strcmp(name, "back") == 0 || strcmp(name, "side1") == 0 || strcmp(name, "4") == 0) {
        *out_bit = HARNESS_HID_BTN_BACK;
        return true;
    }
    if (strcmp(name, "forward") == 0 || strcmp(name, "side2") == 0 || strcmp(name, "5") == 0) {
        *out_bit = HARNESS_HID_BTN_FORWARD;
        return true;
    }
    if (name[0] >= '6' && name[0] <= '8' && name[1] == '\0') {
        *out_bit = (uint8_t)(1u << (unsigned)(name[0] - '1'));
        return true;
    }
    return false;
}

static bool backend_mounted(void)
{
    if (!s_has_backend || !s_backend.is_mounted) {
        return false;
    }
    return s_backend.is_mounted(s_backend.ctx);
}

static bool backend_send(uint8_t buttons, int16_t dx, int16_t dy, int16_t wheel, int16_t pan)
{
    if (!s_has_backend || (!s_backend.send_mouse_ext && !s_backend.send_mouse)) {
        s_stats.errors++;
        return false;
    }
    bool ok = false;
    if (s_backend.send_mouse_ext) {
        ok = s_backend.send_mouse_ext(s_backend.ctx, buttons, dx, dy, wheel, pan);
    } else {
        ok = s_backend.send_mouse(
            s_backend.ctx,
            buttons,
            clamp_i8(dx),
            clamp_i8(dy),
            clamp_i8(wheel),
            clamp_i8(pan));
    }
    if (ok) {
        s_stats.reports_sent++;
    } else {
        s_stats.errors++;
    }
    return ok;
}

static void backend_delay(uint32_t ms)
{
    if (ms == 0) {
        return;
    }
    if (s_has_backend && s_backend.delay_ms) {
        s_backend.delay_ms(s_backend.ctx, ms);
        return;
    }
#ifdef ESP_PLATFORM
    vTaskDelay(pdMS_TO_TICKS(ms));
#endif
}

#ifdef ESP_PLATFORM
typedef struct {
    long count;
    int16_t delta;
    uint32_t interval_ms;
} hid_burst_job_t;

static hid_burst_job_t s_burst_job;

static void hid_burst_task(void *arg)
{
    const hid_burst_job_t job = *(const hid_burst_job_t *)arg;
    long sent = 0;
    bool cancelled = false;
    for (long i = 0; i < job.count; ++i) {
        if (s_burst_cancel || !backend_mounted()) {
            cancelled = true;
            break;
        }
        if (!backend_send(s_pressed_buttons, 0, 0, job.delta, 0)) {
            break;
        }
        sent++;
        if (i + 1 < job.count && job.interval_ms > 0) {
            backend_delay(job.interval_ms);
        }
    }
    if (sent == job.count) {
        s_stats.bursts_sent++;
    }
    s_burst_active = false;
    s_burst_cancel = false;
    console_send_evt(
        "hid_burst_done sent=%ld count=%ld cancelled=%s",
        sent,
        job.count,
        cancelled ? "true" : "false");
    vTaskDelete(NULL);
}
#endif

void harness_hid_set_backend(const harness_hid_backend_t *backend)
{
    s_burst_cancel = true;
    s_pressed_buttons = 0;
    if (!backend) {
        memset(&s_backend, 0, sizeof(s_backend));
        s_has_backend = false;
        return;
    }
    s_backend = *backend;
    s_has_backend = true;
}

void harness_hid_get_stats(harness_hid_stats_t *out)
{
    if (out) {
        *out = s_stats;
        out->buttons_mask = s_pressed_buttons;
        out->burst_active = s_burst_active;
    }
}

void harness_hid_reset_stats(void)
{
    memset(&s_stats, 0, sizeof(s_stats));
    s_pressed_buttons = 0;
    s_burst_cancel = false;
}

esp_err_t harness_hid_exec(int argc, const char *const *argv, char *reply_buf, size_t reply_size)
{
    if (!reply_buf || reply_size == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    reply_buf[0] = '\0';

    if (argc < 2) {
        snprintf(reply_buf, reply_size, "usage: hid ?status|move|scroll|down|up|release|buttons|click|burst|stop");
        return ESP_ERR_INVALID_ARG;
    }

    const char *sub = argv[1];
    if (strcmp(sub, "?status") == 0 || strcmp(sub, "status") == 0) {
        const char *tname = (s_has_backend && s_backend.transport_name) ? s_backend.transport_name : "unconfigured";
        snprintf(
            reply_buf,
            reply_size,
            "{\"transport\":\"%s\",\"mounted\":%s,\"reports\":%lu,\"bursts\":%lu,\"errors\":%lu,\"buttons\":%u,\"burst_active\":%s}",
            tname,
            backend_mounted() ? "true" : "false",
            (unsigned long)s_stats.reports_sent,
            (unsigned long)s_stats.bursts_sent,
            (unsigned long)s_stats.errors,
            (unsigned)s_pressed_buttons,
            s_burst_active ? "true" : "false");
        return ESP_OK;
    }

    if (strcmp(sub, "stop") == 0) {
        bool was_active = s_burst_active;
        s_burst_cancel = true;
        snprintf(reply_buf, reply_size, "{\"action\":\"stop\",\"was_active\":%s}", was_active ? "true" : "false");
        return ESP_OK;
    }

    if (!backend_mounted()) {
        snprintf(reply_buf, reply_size, "hid transport not mounted");
        return ESP_ERR_INVALID_STATE;
    }

    if (strcmp(sub, "move") == 0 && argc >= 4) {
        long raw_dx = strtol(argv[2], NULL, 10);
        long raw_dy = strtol(argv[3], NULL, 10);
        int16_t dx = s_backend.send_mouse_ext ? clamp_i16(raw_dx) : (int16_t)clamp_i8(raw_dx);
        int16_t dy = s_backend.send_mouse_ext ? clamp_i16(raw_dy) : (int16_t)clamp_i8(raw_dy);
        if (!backend_send(s_pressed_buttons, dx, dy, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid move send failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(
            reply_buf,
            reply_size,
            "{\"action\":\"move\",\"dx\":%d,\"dy\":%d,\"buttons\":%u}",
            (int)dx,
            (int)dy,
            (unsigned)s_pressed_buttons);
        return ESP_OK;
    }

    if (strcmp(sub, "scroll") == 0 && argc >= 3) {
        long raw_wheel = strtol(argv[2], NULL, 10);
        long raw_pan = (argc >= 4) ? strtol(argv[3], NULL, 10) : 0;
        int16_t wheel = s_backend.send_mouse_ext ? clamp_i16(raw_wheel) : (int16_t)clamp_i8(raw_wheel);
        int16_t pan = s_backend.send_mouse_ext ? clamp_i16(raw_pan) : (int16_t)clamp_i8(raw_pan);
        if (!backend_send(s_pressed_buttons, 0, 0, wheel, pan)) {
            snprintf(reply_buf, reply_size, "hid scroll send failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(
            reply_buf,
            reply_size,
            "{\"action\":\"scroll\",\"wheel\":%d,\"pan\":%d,\"buttons\":%u}",
            (int)wheel,
            (int)pan,
            (unsigned)s_pressed_buttons);
        return ESP_OK;
    }

    if (strcmp(sub, "down") == 0 && argc >= 3) {
        uint8_t bit = 0;
        if (!parse_button_bit(argv[2], &bit)) {
            snprintf(reply_buf, reply_size, "unknown button: %s", argv[2]);
            return ESP_ERR_INVALID_ARG;
        }
        uint8_t next = (uint8_t)(s_pressed_buttons | bit);
        if (!backend_send(next, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid down send failed");
            return ESP_ERR_INVALID_STATE;
        }
        s_pressed_buttons = next;
        snprintf(reply_buf, reply_size, "{\"action\":\"down\",\"button\":\"%s\",\"buttons\":%u}", argv[2], (unsigned)s_pressed_buttons);
        return ESP_OK;
    }

    if (strcmp(sub, "up") == 0 && argc >= 3) {
        uint8_t bit = 0;
        if (!parse_button_bit(argv[2], &bit)) {
            snprintf(reply_buf, reply_size, "unknown button: %s", argv[2]);
            return ESP_ERR_INVALID_ARG;
        }
        uint8_t next = (uint8_t)(s_pressed_buttons & (uint8_t)(~bit));
        if (!backend_send(next, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid up send failed");
            return ESP_ERR_INVALID_STATE;
        }
        s_pressed_buttons = next;
        snprintf(reply_buf, reply_size, "{\"action\":\"up\",\"button\":\"%s\",\"buttons\":%u}", argv[2], (unsigned)s_pressed_buttons);
        return ESP_OK;
    }

    if (strcmp(sub, "release") == 0) {
        if (!backend_send(0, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid release send failed");
            return ESP_ERR_INVALID_STATE;
        }
        s_pressed_buttons = 0;
        snprintf(reply_buf, reply_size, "{\"action\":\"release\",\"buttons\":0}");
        return ESP_OK;
    }

    if (strcmp(sub, "buttons") == 0 && argc >= 3) {
        char *endp = NULL;
        long raw = strtol(argv[2], &endp, 0);
        if (endp == argv[2] || *endp != '\0' || raw < 0 || raw > 255) {
            snprintf(reply_buf, reply_size, "invalid button mask (0..255): %s", argv[2]);
            return ESP_ERR_INVALID_ARG;
        }
        uint8_t next = (uint8_t)raw;
        if (!backend_send(next, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid buttons send failed");
            return ESP_ERR_INVALID_STATE;
        }
        s_pressed_buttons = next;
        snprintf(reply_buf, reply_size, "{\"action\":\"buttons\",\"buttons\":%u}", (unsigned)s_pressed_buttons);
        return ESP_OK;
    }

    if (strcmp(sub, "click") == 0 && argc >= 3) {
        uint8_t btn = 0;
        if (!parse_button_bit(argv[2], &btn)) {
            snprintf(reply_buf, reply_size, "unknown button: %s", argv[2]);
            return ESP_ERR_INVALID_ARG;
        }
        uint32_t hold_ms = (argc >= 4) ? (uint32_t)strtoul(argv[3], NULL, 10) : 20u;
        if (hold_ms > 5000u) {
            hold_ms = 5000u;
        }
        uint8_t prev = s_pressed_buttons;
        uint8_t down_mask = (uint8_t)(prev | btn);
        if (!backend_send(down_mask, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid click down failed");
            return ESP_ERR_INVALID_STATE;
        }
        backend_delay(hold_ms);
        if (!backend_send(prev, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid click up failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(reply_buf, reply_size, "{\"action\":\"click\",\"button\":\"%s\",\"hold_ms\":%lu}", argv[2], (unsigned long)hold_ms);
        return ESP_OK;
    }

    if (strcmp(sub, "burst") == 0 && argc >= 5) {
        long count = strtol(argv[2], NULL, 10);
        long raw_delta = strtol(argv[3], NULL, 10);
        int16_t delta = s_backend.send_mouse_ext ? clamp_i16(raw_delta) : (int16_t)clamp_i8(raw_delta);
        long interval_ms = strtol(argv[4], NULL, 10);
        bool want_async = (argc >= 6 && strcmp(argv[5], "async") == 0);
        if (count <= 0 || count > 1000 || interval_ms < 0 || interval_ms > 5000) {
            snprintf(reply_buf, reply_size, "invalid burst args (count 1..1000, interval_ms 0..5000)");
            return ESP_ERR_INVALID_ARG;
        }
        if (s_burst_active) {
            snprintf(reply_buf, reply_size, "hid burst already running");
            return ESP_ERR_INVALID_STATE;
        }

#ifdef ESP_PLATFORM
        if (want_async) {
            s_burst_job.count = count;
            s_burst_job.delta = delta;
            s_burst_job.interval_ms = (uint32_t)interval_ms;
            s_burst_cancel = false;
            s_burst_active = true;
            if (xTaskCreate(hid_burst_task, "hid_burst", 3072, &s_burst_job, 4, NULL) != pdPASS) {
                s_burst_active = false;
                snprintf(reply_buf, reply_size, "hid async burst task alloc failed");
                return ESP_ERR_INVALID_STATE;
            }
            snprintf(
                reply_buf,
                reply_size,
                "{\"action\":\"burst\",\"async\":true,\"count\":%ld,\"delta\":%d,\"interval_ms\":%ld}",
                count,
                (int)delta,
                interval_ms);
            return ESP_OK;
        }
#else
        (void)want_async;
#endif

        s_burst_cancel = false;
        s_burst_active = true;
        for (long i = 0; i < count; ++i) {
            if (s_burst_cancel) {
                s_burst_active = false;
                snprintf(reply_buf, reply_size, "hid burst cancelled at tick %ld", i);
                return ESP_ERR_INVALID_STATE;
            }
            if (!backend_send(s_pressed_buttons, 0, 0, delta, 0)) {
                s_burst_active = false;
                snprintf(reply_buf, reply_size, "hid burst failed at tick %ld", i);
                return ESP_ERR_INVALID_STATE;
            }
            if (i + 1 < count && interval_ms > 0) {
                backend_delay((uint32_t)interval_ms);
            }
        }
        s_burst_active = false;
        s_stats.bursts_sent++;
        snprintf(
            reply_buf,
            reply_size,
            "{\"action\":\"burst\",\"async\":false,\"count\":%ld,\"delta\":%d,\"interval_ms\":%ld}",
            count,
            (int)delta,
            interval_ms);
        return ESP_OK;
    }

    snprintf(reply_buf, reply_size, "unknown hid subcommand: %s", sub);
    return ESP_ERR_INVALID_ARG;
}

#ifdef ESP_PLATFORM
static int cmd_hid(const console_args_t *args)
{
    char reply[256];
    esp_err_t err = harness_hid_exec(
        args ? args->argc : 0,
        args ? args->argv : NULL,
        reply,
        sizeof(reply));
    if (err == ESP_OK) {
        console_reply_ok("%s", reply);
        return 0;
    }
    console_reply_err("%s", reply);
    return -1;
}

esp_err_t harness_hid_register_console(void)
{
    static const console_cmd_t cmd = {
        .name = "hid",
        .fn = cmd_hid,
        .help = "HID mouse/scroll/button/burst stimulus (hid ?status|move|scroll|down|up|release|buttons|click|burst|stop)",
    };
    console_protocol_register(&cmd);
    return ESP_OK;
}
#else
esp_err_t harness_hid_register_console(void)
{
    return ESP_OK;
}
#endif
