# esp-harness-console — board-agnostic, zero-LVGL line-protocol console.
#
# Provides:
#   - Line-based bidirectional serial I/O (OK: / ERR: / EVT: + BEGIN/END payloads)
#   - G-7 quote/escape-aware tokenizer (harness/console_tokenize.h, host-portable)
#   - Bounded asynchronous ESP_LOG ring buffer (harness/console_log_buffer.h)
#     so background logs never corrupt framed replies or stall UI tasks
#   - Bounded, checked driver TX (USB-Serial/JTAG or UART via Kconfig)
#   - Raw binary stream handoff (console_protocol_stream_begin/end) for USB OTA
#
# Zero LVGL dependency — safe for headless / telemetry / vehicle targets.

set(priv_reqs esp_driver_uart)
if(NOT IDF_TARGET STREQUAL "esp32" AND NOT IDF_TARGET STREQUAL "esp32s2")
    list(APPEND priv_reqs esp_driver_usb_serial_jtag)
endif()

idf_component_register(
    SRCS
        "src/console_protocol.c"
    INCLUDE_DIRS
        "include"
    PRIV_REQUIRES
        ${priv_reqs}
)
