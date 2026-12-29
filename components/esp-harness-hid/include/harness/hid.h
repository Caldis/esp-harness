#pragma once

/*
 * harness/hid — zero-LVGL, transport-agnostic HID stimulus command harness.
 *
 * Accepts deterministic mouse/wheel/button/burst commands over console:
 *   - `hid ?status`
 *   - `hid move <dx> <dy>`
 *   - `hid scroll <wheel> [pan]`
 *   - `hid down <left|right|middle|back|forward|1..8>`
 *   - `hid up <left|right|middle|back|forward|1..8>`
 *   - `hid release`
 *   - `hid buttons <mask>`
 *   - `hid click <left|right|middle|back|forward|1..8> [hold_ms]`
 *   - `hid burst <count> <delta> <interval_ms> [async]`
 *   - `hid stop`
 *
 * Applications plug in any transport (TinyUSB USB-OTG HID, NimBLE BLE-HID, or a
 * host test mock) via `harness_hid_set_backend()`.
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

#define HARNESS_HID_BTN_LEFT    0x01u
#define HARNESS_HID_BTN_RIGHT   0x02u
#define HARNESS_HID_BTN_MIDDLE  0x04u
#define HARNESS_HID_BTN_BACK    0x08u
#define HARNESS_HID_BTN_FORWARD 0x10u

typedef struct {
    bool (*is_mounted)(void *ctx);
    /* Legacy 8-bit report callback (retained for backward compatibility). */
    bool (*send_mouse)(void *ctx, uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan);
    /* Optional 16-bit extended report callback (preferred when provided). */
    bool (*send_mouse_ext)(void *ctx, uint8_t buttons, int16_t dx, int16_t dy, int16_t wheel, int16_t pan);
    void (*delay_ms)(void *ctx, uint32_t ms);
    void *ctx;
    const char *transport_name;
} harness_hid_backend_t;

typedef struct {
    uint32_t reports_sent;
    uint32_t bursts_sent;
    uint32_t errors;
    uint8_t buttons_mask;
    bool burst_active;
} harness_hid_stats_t;

void harness_hid_set_backend(const harness_hid_backend_t *backend);
void harness_hid_get_stats(harness_hid_stats_t *out);
void harness_hid_reset_stats(void);

/* Host-portable dispatcher returning ESP_OK on valid execution and filling `reply_buf`. */
esp_err_t harness_hid_exec(int argc, const char *const *argv, char *reply_buf, size_t reply_size);

/* Register `hid` command on `esp-harness-console`. */
esp_err_t harness_hid_register_console(void);

#ifdef __cplusplus
}
#endif
