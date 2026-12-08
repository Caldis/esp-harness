# esp-harness-core — compatibility meta-component combining:
#
#   - esp-harness-console  (zero-LVGL line-protocol console, queued ESP_LOG,
#                           raw binary stream handoff, G-7 tokenizer)
#   - esp-harness-ui       (LVGL 9 scene framework, overlays, ?stat/?dump/tap/swipe)
#
# Headless / non-LVGL projects should require `esp-harness-console` directly
# so they do not pull LVGL into the build graph. Display projects may require
# either `esp-harness-core` (convenience umbrella) or `esp-harness-ui` directly.

idf_component_register(
    REQUIRES
        esp-harness-console
        esp-harness-ui
)
