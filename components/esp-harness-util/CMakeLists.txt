# esp-harness-util — zero-LVGL, zero-malloc C utility library.
#
# Currently provides:
#   - harness/tiny_json.h  Single-pass non-allocating JSON reader (host-portable)

idf_component_register(
    SRCS
        "src/tiny_json.c"
    INCLUDE_DIRS
        "include"
)
