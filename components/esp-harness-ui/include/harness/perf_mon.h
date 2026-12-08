#pragma once

/*
 * harness/perf_mon — real LVGL 9 render / flush / dirty-area profiler (`?perf`).
 *
 * Hooks LVGL display events directly:
 *   REFR_START/READY        wall-clock refresh cycle duration
 *   RENDER_START/READY      CPU rasterization time into draw buffer
 *   FLUSH_WAIT_START/FINISH DMA/bus wait time pushing buffer to panel
 *   INVALIDATE_AREA         dirty pixels invalidated per frame
 *
 * Each `?perf` call returns the JSON window since the previous `?perf`
 * and resets the counters. Zero application-specific dependencies.
 */

#include <stdint.h>
#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Attach display event hooks and register the `?perf` console command. */
void perf_mon_init(lv_display_t *disp);

/* Update the overrun budget threshold when dynamic refresh rate changes. */
void perf_mon_set_period(uint32_t ms);

#ifdef __cplusplus
}
#endif
