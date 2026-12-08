# esp-harness-ota — dual-slot USB serial OTA receiver built on esp-harness-console.
#
# Uses console_protocol_stream_begin/end for zero-overhead raw binary streaming
# with windowed '+' ACK flow control and incremental PSA SHA-256 verification.

idf_component_register(
    SRCS
        "src/fw_update.c"
        "src/fw_update_console.c"
    INCLUDE_DIRS
        "include"
    REQUIRES
        app_update
        esp_partition
        mbedtls
        esp-harness-console
    PRIV_REQUIRES
        esp_timer
        esp_system
)
