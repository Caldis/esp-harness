/*
 * bsp/pmu.h — AXP2101 PMU PWR-key + battery telemetry driver (I2C 0x34)
 * for Waveshare ESP32-S3-Touch-AMOLED-2.16.
 *
 * Pure board peripheral driver (zero app dependencies). Applications receive
 * PWR short-press and periodic battery readings via callbacks.
 */

#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    int8_t batt_pct;      /* 0..100, or -1 if no battery present / unread */
    bool   charging;      /* true if actively charging */
    bool   vbus_present;  /* true if USB/VBUS power is good */
} bsp_pmu_battery_t;

typedef void (*bsp_pmu_pwr_cb_t)(void *usr_data);
typedef void (*bsp_pmu_battery_cb_t)(const bsp_pmu_battery_t *info, void *usr_data);

/* Probe AXP2101 at 0x34 and start the polling task. Safe to call once. */
bool bsp_pmu_init(void);

bool bsp_pmu_is_present(void);

/* Register/replace short-press callback for the PWR button. */
void bsp_pmu_set_pwr_handler(bsp_pmu_pwr_cb_t cb, void *usr_data);

/* Register/replace battery telemetry callback (invoked every ~5s and immediately
 * on the first poll). */
void bsp_pmu_set_battery_handler(bsp_pmu_battery_cb_t cb, void *usr_data);

/* Read the last sampled battery status snapshot (thread-safe). */
void bsp_pmu_get_battery(bsp_pmu_battery_t *out);

#ifdef __cplusplus
}
#endif
