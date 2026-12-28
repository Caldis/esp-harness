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

static bool backend_mounted(void)
{
    if (!s_has_backend || !s_backend.is_mounted) {
        return false;
    }
    return s_backend.is_mounted(s_backend.ctx);
}

static bool backend_send(uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan)
{
    if (!s_has_backend || !s_backend.send_mouse) {
        s_stats.errors++;
        return false;
    }
    bool ok = s_backend.send_mouse(s_backend.ctx, buttons, dx, dy, wheel, pan);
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

void harness_hid_set_backend(const harness_hid_backend_t *backend)
{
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
    }
}

void harness_hid_reset_stats(void)
{
    memset(&s_stats, 0, sizeof(s_stats));
}

esp_err_t harness_hid_exec(int argc, const char *const *argv, char *reply_buf, size_t reply_size)
{
    if (!reply_buf || reply_size == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    reply_buf[0] = '\0';

    if (argc < 2) {
        snprintf(reply_buf, reply_size, "usage: hid ?status|move|scroll|click|burst");
        return ESP_ERR_INVALID_ARG;
    }

    const char *sub = argv[1];
    if (strcmp(sub, "?status") == 0 || strcmp(sub, "status") == 0) {
        const char *tname = (s_has_backend && s_backend.transport_name) ? s_backend.transport_name : "unconfigured";
        snprintf(
            reply_buf,
            reply_size,
            "{\"transport\":\"%s\",\"mounted\":%s,\"reports\":%lu,\"bursts\":%lu,\"errors\":%lu}",
            tname,
            backend_mounted() ? "true" : "false",
            (unsigned long)s_stats.reports_sent,
            (unsigned long)s_stats.bursts_sent,
            (unsigned long)s_stats.errors);
        return ESP_OK;
    }

    if (!backend_mounted()) {
        snprintf(reply_buf, reply_size, "hid transport not mounted");
        return ESP_ERR_INVALID_STATE;
    }

    if (strcmp(sub, "move") == 0 && argc >= 4) {
        int8_t dx = clamp_i8(strtol(argv[2], NULL, 10));
        int8_t dy = clamp_i8(strtol(argv[3], NULL, 10));
        if (!backend_send(0, dx, dy, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid move send failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(reply_buf, reply_size, "{\"action\":\"move\",\"dx\":%d,\"dy\":%d}", (int)dx, (int)dy);
        return ESP_OK;
    }

    if (strcmp(sub, "scroll") == 0 && argc >= 3) {
        int8_t wheel = clamp_i8(strtol(argv[2], NULL, 10));
        int8_t pan = (argc >= 4) ? clamp_i8(strtol(argv[3], NULL, 10)) : 0;
        if (!backend_send(0, 0, 0, wheel, pan)) {
            snprintf(reply_buf, reply_size, "hid scroll send failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(reply_buf, reply_size, "{\"action\":\"scroll\",\"wheel\":%d,\"pan\":%d}", (int)wheel, (int)pan);
        return ESP_OK;
    }

    if (strcmp(sub, "click") == 0 && argc >= 3) {
        uint8_t btn = HARNESS_HID_BTN_LEFT;
        if (strcmp(argv[2], "right") == 0) {
            btn = HARNESS_HID_BTN_RIGHT;
        } else if (strcmp(argv[2], "middle") == 0) {
            btn = HARNESS_HID_BTN_MIDDLE;
        } else if (strcmp(argv[2], "left") != 0) {
            snprintf(reply_buf, reply_size, "unknown button: %s", argv[2]);
            return ESP_ERR_INVALID_ARG;
        }
        uint32_t hold_ms = (argc >= 4) ? (uint32_t)strtoul(argv[3], NULL, 10) : 20u;
        if (hold_ms > 5000u) {
            hold_ms = 5000u;
        }
        if (!backend_send(btn, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid click down failed");
            return ESP_ERR_INVALID_STATE;
        }
        backend_delay(hold_ms);
        if (!backend_send(0, 0, 0, 0, 0)) {
            snprintf(reply_buf, reply_size, "hid click up failed");
            return ESP_ERR_INVALID_STATE;
        }
        snprintf(reply_buf, reply_size, "{\"action\":\"click\",\"button\":\"%s\",\"hold_ms\":%lu}", argv[2], (unsigned long)hold_ms);
        return ESP_OK;
    }

    if (strcmp(sub, "burst") == 0 && argc >= 5) {
        long count = strtol(argv[2], NULL, 10);
        int8_t delta = clamp_i8(strtol(argv[3], NULL, 10));
        long interval_ms = strtol(argv[4], NULL, 10);
        if (count <= 0 || count > 1000 || interval_ms < 0 || interval_ms > 5000) {
            snprintf(reply_buf, reply_size, "invalid burst args (count 1..1000, interval_ms 0..5000)");
            return ESP_ERR_INVALID_ARG;
        }
        for (long i = 0; i < count; ++i) {
            if (!backend_send(0, 0, 0, delta, 0)) {
                snprintf(reply_buf, reply_size, "hid burst failed at tick %ld", i);
                return ESP_ERR_INVALID_STATE;
            }
            if (i + 1 < count && interval_ms > 0) {
                backend_delay((uint32_t)interval_ms);
            }
        }
        s_stats.bursts_sent++;
        snprintf(
            reply_buf,
            reply_size,
            "{\"action\":\"burst\",\"count\":%ld,\"delta\":%d,\"interval_ms\":%ld}",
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
        .help = "HID mouse/scroll/click/burst stimulus (hid ?status|move|scroll|click|burst)",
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
