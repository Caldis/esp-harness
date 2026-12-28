#pragma once

/*
 * harness/probe — zero-LVGL microsecond latency & timing probe.
 *
 * Host-portable ring statistics (min / max / mean / p95 / count) suitable for
 * any input-to-output hardware loop: USB-HID mouse stimulus latency, CAN-to-UI
 * telemetry latency, or sensor-to-actuator loops.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef ESP_PLATFORM
#include "esp_err.h"
#else
typedef int esp_err_t;
#define ESP_OK 0
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define HARNESS_PROBE_WINDOW 128

typedef struct {
    uint32_t samples[HARNESS_PROBE_WINDOW];
    uint32_t total_count;
    uint32_t write_idx;
    uint32_t min_us;
    uint32_t max_us;
    uint64_t sum_us;
    uint64_t last_start_us;
    bool active;
} harness_probe_t;

typedef struct {
    uint32_t count;
    uint32_t window_count;
    uint32_t min_us;
    uint32_t max_us;
    uint32_t mean_us;
    uint32_t p95_us;
} harness_probe_stats_t;

void harness_probe_init(harness_probe_t *p);
void harness_probe_reset(harness_probe_t *p);
void harness_probe_record(harness_probe_t *p, uint32_t duration_us);
void harness_probe_begin_at(harness_probe_t *p, uint64_t now_us);
uint32_t harness_probe_end_at(harness_probe_t *p, uint64_t now_us);
void harness_probe_stats(const harness_probe_t *p, harness_probe_stats_t *out);

/* Default global probe instance + console registration (`?probe`, `probe reset`). */
harness_probe_t *harness_probe_default(void);
esp_err_t harness_probe_register_console(void);

#ifdef __cplusplus
}
#endif
