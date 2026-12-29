/*
 * console_protocol — line-based bidirectional console for the AI loop.
 *
 *   host → device:  "<command> [arg1] [arg2] ...\n"
 *   device → host:  "OK: <text>\n" or "ERR: <reason>\n" or "EVT: <text>\n"
 *                   plus multi-line payloads delimited by BEGIN/END markers
 *
 * Zero LVGL dependency. Suitable for both display apps and headless/vehicle
 * firmware.
 *
 * Built-in commands provided by console_protocol_init():
 *   ?ping                 → OK: pong
 *   ?help [count|json]    → list all commands (or single-line count / JSON manifest)
 *   ?reset                → soft reset the device (esp_restart)
 *   ?console-log          → bounded asynchronous ESP_LOG queue & loss counters
 */

#pragma once

#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if defined(__has_include)
#if __has_include("sdkconfig.h")
#include "sdkconfig.h"
#endif
#endif

#ifdef __cplusplus
extern "C" {
#endif

#ifndef CONSOLE_MAX_ARGS
#define CONSOLE_MAX_ARGS       8
#endif

#ifndef CONSOLE_MAX_LINE
#ifdef CONFIG_HARNESS_CONSOLE_MAX_LINE
#define CONSOLE_MAX_LINE       CONFIG_HARNESS_CONSOLE_MAX_LINE
#else
#define CONSOLE_MAX_LINE       1024
#endif
#endif

#ifndef CONSOLE_MAX_COMMANDS
#ifdef CONFIG_HARNESS_CONSOLE_MAX_COMMANDS
#define CONSOLE_MAX_COMMANDS   CONFIG_HARNESS_CONSOLE_MAX_COMMANDS
#else
#define CONSOLE_MAX_COMMANDS   160
#endif
#endif

typedef struct {
    int          argc;
    const char  *argv[CONSOLE_MAX_ARGS];
} console_args_t;

typedef int (*console_handler_fn)(const console_args_t *args);

typedef struct {
    const char        *name;
    console_handler_fn fn;
    const char        *help;
} console_cmd_t;

/* Optional custom byte transport (e.g. TinyUSB CDC-ACM on single-USB S3 boards
 * running USB-OTG HID, or a Wi-Fi TCP control socket). Call before
 * console_protocol_init() to bypass the built-in UART / USB-Serial-JTAG driver. */
typedef struct {
    bool (*init)(void *ctx);
    int  (*read_bytes)(void *ctx, uint8_t *buf, size_t len, uint32_t timeout_ms);
    bool (*write_bytes)(void *ctx, const char *data, size_t len, uint32_t timeout_ms);
    void *ctx;
} console_transport_ops_t;

void console_protocol_set_transport(const console_transport_ops_t *ops);

/* Start serial input listener task + register built-in commands.
 * Call once at startup, after registering application commands (or anytime —
 * console_protocol_register is safe before and after init on single-core setup,
 * though registering before init guarantees ?help sees every command right away). */
void console_protocol_init(void);

/* Register an application command. The pointer must remain valid for the
 * lifetime of the program (use static storage). */
void console_protocol_register(const console_cmd_t *cmd);

/* Raw binary stream handoff (e.g. USB dual-slot OTA upload).
 * Once installed from a command handler on the console task, raw RX chunks
 * bypass line accumulation and go straight to `fn(data, len)`. `fn` returns
 * the number of bytes consumed; unconsumed trailing bytes resume line mode
 * once `console_protocol_stream_end()` is called. A `len == 0` call is the
 * read-timeout heartbeat so the sink can enforce silence timeouts. */
typedef size_t (*console_stream_fn)(const uint8_t *data, size_t len);
void console_protocol_stream_begin(console_stream_fn fn);
void console_protocol_stream_end(void);

/* Reply helpers — called from a command handler to acknowledge. */
void console_reply_ok(const char *fmt, ...);
void console_reply_err(const char *fmt, ...);

/* Asynchronous event line — safe from any task (non-blocking queue). */
void console_send_evt(const char *fmt, ...);

/* Multi-line payload framing for binary-ish or large JSON data.
 *
 * Canonical explicit-tag convention (G-4):
 *   console_reply_ok("dump start tag=DUMP w=128 h=128");
 *   console_begin_payload("DUMP", "w=128 h=128 fmt=RGB565LE bytes=32768");
 *   console_write_raw(buf, len);
 *   console_end_payload("DUMP");
 */
void console_begin_payload(const char *tag, const char *meta);
void console_write_raw(const char *data, size_t len);
void console_protocol_printf(const char *fmt, ...);
void console_end_payload(const char *tag);

/* Returns true if the current payload write experienced a TX failure/timeout.
 * Producers of large payloads (e.g. ?dump) can poll this to abort early. */
bool console_protocol_payload_failed(void);

#ifdef __cplusplus
}
#endif
