/*
 * bsp/rtc.h — PCF85063A/TP hardware RTC driver (I2C 0x51) on the
 * Waveshare ESP32-S3-Touch-AMOLED-2.16 board.
 *
 * Pure board peripheral driver (zero app dependencies). Best-effort: if the
 * chip does not answer I2C probe, every call degrades cleanly to false.
 */

#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Probe 0x51 on the BSP I2C bus and attach the device handle. Idempotent. */
bool bsp_rtc_init(void);

bool bsp_rtc_is_present(void);

/* Read UTC Unix epoch from PCF85063. Returns true iff the chip answered,
 * the Oscillator-Stop (OS) flag is clear, and the decoded calendar date is
 * in [2024, 2099]. If out_os_flag != NULL, reports the raw OS bit. */
bool bsp_rtc_read_epoch(uint32_t *out_epoch, bool *out_os_flag);

/* Write UTC Unix epoch to PCF85063 and clear the OS flag. */
bool bsp_rtc_write_epoch(uint32_t epoch_utc);

#ifdef __cplusplus
}
#endif
