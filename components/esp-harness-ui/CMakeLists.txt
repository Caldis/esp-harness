# esp-harness-ui — LVGL 9 scene framework, overlays, motion, perf, and UI cmds.
#
# Built on top of esp-harness-console (zero-LVGL transport) and lvgl__lvgl.
# Board-agnostic: links against whichever BSP provides bsp_display_lock/unlock
# (see include/harness/bsp_iface.h).

idf_component_register(
    SRCS
        "src/scene_framework.c"
        "src/default_cmds.c"
        "src/toast.c"
        "src/screenshot.c"
        "src/progress.c"
        "src/apple_ease.c"
        "src/spring.c"
        "src/ui_motion.c"
        "src/perf_mon.c"
    INCLUDE_DIRS
        "include"
    REQUIRES
        esp-harness-console
        lvgl__lvgl
    PRIV_REQUIRES
        esp_timer
)
