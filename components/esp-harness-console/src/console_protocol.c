/*
 * console_protocol.c — line-based bidirectional serial console.
 *
 * Key invariants:
 *   1. Single-source tokenizer (`harness/console_tokenize.h`): excess arguments
 *      or unterminated quotes reject the whole line before handler dispatch.
 *   2. Framed TX isolation (`queued_log_vprintf`): ESP_LOG* from any task is
 *      pushed into a bounded ring buffer without blocking, and drained ONLY on
 *      the console task outside active command replies. Background logs can
 *      neither corrupt OK:/ERR:/BEGIN..END frames nor stall UI/render tasks.
 *   3. Checked bounded TX (`checked_tx`): writes directly to the active serial
 *      driver (USB-Serial/JTAG or UART) with a bounded timeout so a detached
 *      host never wedges the device, and a failed payload never fabricates a
 *      misleading `<TAG>_END` terminator.
 *   4. Raw stream handoff (`console_protocol_stream_begin/end`): lets binary
 *      protocols such as USB OTA take over RX without installing a second
 *      reader on the serial port.
 */

#include "harness/console_protocol.h"
#include "harness/console_log_buffer.h"
#include "harness/console_tokenize.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

#if defined(CONFIG_HARNESS_CONSOLE_TRANSPORT_UART)
#include "driver/uart.h"
#define HARNESS_USE_UART 1
#else
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#define HARNESS_USE_UART 0
#endif

#ifndef CONFIG_HARNESS_CONSOLE_RX_BUF_SIZE
#define CONFIG_HARNESS_CONSOLE_RX_BUF_SIZE 1024
#endif

#ifndef CONFIG_HARNESS_CONSOLE_TX_BUF_SIZE
#define CONFIG_HARNESS_CONSOLE_TX_BUF_SIZE 8192
#endif

#ifndef CONFIG_HARNESS_CONSOLE_TASK_STACK
#define CONFIG_HARNESS_CONSOLE_TASK_STACK 8192
#endif

#ifndef CONFIG_HARNESS_CONSOLE_UART_NUM
#define CONFIG_HARNESS_CONSOLE_UART_NUM 0
#endif

#ifndef CONFIG_HARNESS_CONSOLE_UART_BAUD
#define CONFIG_HARNESS_CONSOLE_UART_BAUD 115200
#endif

#if !defined(CONFIG_HARNESS_CONSOLE_LOG_QUEUE)
#define HARNESS_LOG_QUEUE_ENABLED 1
#else
#define HARNESS_LOG_QUEUE_ENABLED CONFIG_HARNESS_CONSOLE_LOG_QUEUE
#endif

static const char *TAG = "console";

static const console_cmd_t *s_registry[CONSOLE_MAX_COMMANDS];
static int s_registry_n = 0;

static bool s_payload_failed = false;
static bool s_driver_ready = false;
static console_transport_ops_t s_custom_transport;
static bool s_has_custom_transport = false;

void console_protocol_set_transport(const console_transport_ops_t *ops)
{
    if (ops == NULL) {
        memset(&s_custom_transport, 0, sizeof(s_custom_transport));
        s_has_custom_transport = false;
        return;
    }
    s_custom_transport = *ops;
    s_has_custom_transport = true;
}

static console_log_buffer_t s_logs;
static portMUX_TYPE s_log_lock = portMUX_INITIALIZER_UNLOCKED;

#if HARNESS_LOG_QUEUE_ENABLED
static int queued_log_vprintf(const char *fmt, va_list ap)
{
    char message[CONSOLE_LOG_BYTES];
    int n = vsnprintf(message, sizeof(message), fmt, ap);
    portENTER_CRITICAL(&s_log_lock);
    console_log_push(&s_logs, message, n);
    portEXIT_CRITICAL(&s_log_lock);
    return n;
}
#endif

static void reply_scope(bool active)
{
    portENTER_CRITICAL(&s_log_lock);
    s_logs.replying = active;
    portEXIT_CRITICAL(&s_log_lock);
}

/* Async EVT queue — non-blocking enqueue from any task; drained only by console_task. */
#define EVT_MSG_MAX   160
#define EVT_QUEUE_LEN 16
typedef struct {
    char s[EVT_MSG_MAX];
} evt_msg_t;
static QueueHandle_t s_evt_queue = NULL;

/* ── Checked bounded TX ─────────────────────────────────────────────── */

static bool checked_tx(const char *data, size_t len)
{
    if (len == 0) {
        return true;
    }
    if (!s_driver_ready) {
        return fwrite(data, 1, len, stdout) == len;
    }
    if (s_has_custom_transport && s_custom_transport.write_bytes != NULL) {
        return s_custom_transport.write_bytes(s_custom_transport.ctx, data, len, 1000u);
    }
#if HARNESS_USE_UART
    int written = uart_write_bytes((uart_port_t)CONFIG_HARNESS_CONSOLE_UART_NUM, data, len);
    return written >= 0 && (size_t)written == len;
#else
    size_t sent = 0;
    while (sent < len) {
        size_t chunk = len - sent;
        if (chunk > 1024) {
            chunk = 1024;
        }
        int count = usb_serial_jtag_write_bytes(data + sent, chunk, pdMS_TO_TICKS(1000));
        if (count <= 0) {
            return false;
        }
        sent += (size_t)count;
    }
    return true;
#endif
}

static void console_drain_logs(void)
{
    char message[CONSOLE_LOG_BYTES];
    for (unsigned i = 0; i < CONSOLE_LOG_CAPACITY; ++i) {
        portENTER_CRITICAL(&s_log_lock);
        bool found = console_log_pop(&s_logs, message);
        portEXIT_CRITICAL(&s_log_lock);
        if (!found) {
            return;
        }
        if (!checked_tx(message, strlen(message))) {
            portENTER_CRITICAL(&s_log_lock);
            s_logs.tx_failures++;
            portEXIT_CRITICAL(&s_log_lock);
            return;
        }
    }
}

static void write_line(const char *prefix, const char *body)
{
    char line[CONSOLE_MAX_LINE + 16];
    int n = snprintf(line, sizeof(line), "%s%s\n", prefix, body);
    s_payload_failed = (n < 0) || ((size_t)n >= sizeof(line)) || !checked_tx(line, (size_t)n);
    if (!s_driver_ready) {
        fflush(stdout);
    }
}

static void vreply(const char *prefix, const char *fmt, va_list ap)
{
    char buf[CONSOLE_MAX_LINE];
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    if (n < 0) {
        buf[0] = '\0';
    } else if ((size_t)n >= sizeof(buf)) {
        buf[sizeof(buf) - 1] = '\0';
    }
    write_line(prefix, buf);
}

void console_reply_ok(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vreply("OK: ", fmt, ap);
    va_end(ap);
}

void console_reply_err(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vreply("ERR: ", fmt, ap);
    va_end(ap);
}

static void console_drain_evts(void)
{
    if (s_evt_queue == NULL) {
        return;
    }
    evt_msg_t m;
    while (xQueueReceive(s_evt_queue, &m, 0) == pdTRUE) {
        write_line("EVT: ", m.s);
    }
}

void console_send_evt(const char *fmt, ...)
{
    evt_msg_t m;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(m.s, sizeof(m.s), fmt, ap);
    va_end(ap);
    if (n < 0) {
        m.s[0] = '\0';
    }

    if (s_evt_queue != NULL) {
        if (xQueueSend(s_evt_queue, &m, 0) != pdTRUE) {
            evt_msg_t discard;
            (void)xQueueReceive(s_evt_queue, &discard, 0);
            (void)xQueueSend(s_evt_queue, &m, 0);
        }
        return;
    }
    write_line("EVT: ", m.s);
}

void console_write_raw(const char *data, size_t len)
{
    if (!s_payload_failed && !checked_tx(data, len)) {
        s_payload_failed = true;
    }
}

void console_protocol_printf(const char *fmt, ...)
{
    if (s_payload_failed) {
        return;
    }
    char line[CONSOLE_MAX_LINE + 32];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (n < 0 || (size_t)n >= sizeof(line)) {
        s_payload_failed = true;
        return;
    }
    console_write_raw(line, (size_t)n);
}

void console_begin_payload(const char *tag, const char *meta)
{
    console_protocol_printf("%s_BEGIN %s\n", tag, meta ? meta : "");
}

void console_end_payload(const char *tag)
{
    /* Never emit a fabricated END marker after a failed/truncated payload TX. */
    if (!s_payload_failed) {
        console_protocol_printf("\n%s_END\n", tag);
    }
    if (!s_driver_ready) {
        fflush(stdout);
    }
}

bool console_protocol_payload_failed(void)
{
    return s_payload_failed;
}

/* ── Built-in commands ──────────────────────────────────────────────── */

static int cmd_ping(const console_args_t *a)
{
    (void)a;
    console_reply_ok("pong");
    return 0;
}

static void emit_json_escaped(const char *s)
{
    if (s == NULL) {
        return;
    }
    for (const char *p = s; *p; ++p) {
        if (*p == '"' || *p == '\\') {
            console_write_raw("\\", 1);
        }
        console_write_raw(p, 1);
    }
}

static int cmd_help(const console_args_t *a)
{
    bool json_mode = (a->argc >= 2 &&
                      (strcmp(a->argv[1], "json") == 0 ||
                       strcmp(a->argv[1], "--json") == 0));
    if (!json_mode) {
        console_reply_ok("%d commands", s_registry_n);
        if (a->argc == 2 && strcmp(a->argv[1], "count") == 0) {
            return 0;
        }
        for (int i = 0; i < s_registry_n; ++i) {
            console_protocol_printf("  %-12s  %s\n",
                                    s_registry[i]->name,
                                    s_registry[i]->help ? s_registry[i]->help : "");
        }
        if (!s_driver_ready) {
            fflush(stdout);
        }
        return 0;
    }

    console_reply_ok("manifest follows tag=HELP");
    console_begin_payload("HELP", "fmt=json");
    console_protocol_printf("{\"count\":%d,\"commands\":[", s_registry_n);
    for (int i = 0; i < s_registry_n; ++i) {
        console_protocol_printf("%s{\"name\":\"", i == 0 ? "" : ",");
        emit_json_escaped(s_registry[i]->name);
        console_protocol_printf("\",\"usage\":\"");
        emit_json_escaped(s_registry[i]->help ? s_registry[i]->help : "");
        console_protocol_printf("\"}");
    }
    console_protocol_printf("]}");
    console_end_payload("HELP");
    return 0;
}

static int cmd_reset(const console_args_t *a)
{
    (void)a;
    console_reply_ok("resetting");
    vTaskDelay(pdMS_TO_TICKS(50));
    esp_restart();
    return 0;
}

static int cmd_console_log(const console_args_t *a)
{
    if (a->argc != 1) {
        console_reply_err("usage: ?console-log");
        return 1;
    }
    portENTER_CRITICAL(&s_log_lock);
    unsigned queued = s_logs.count;
    uint32_t dropped = s_logs.dropped;
    uint32_t truncated = s_logs.truncated;
    uint32_t errors = s_logs.format_errors;
    uint32_t tx = s_logs.tx_failures;
    portEXIT_CRITICAL(&s_log_lock);

    console_reply_ok("bounded asynchronous diagnostics tag=CONSOLE_LOG");
    console_begin_payload("CONSOLE_LOG", "fmt=json");
    console_protocol_printf(
        "{\"schema\":\"harness-console-log/v1\","
        "\"capacity\":%u,\"message_bytes\":%u,\"queued\":%u,"
        "\"dropped\":%lu,\"truncated\":%lu,\"format_errors\":%lu,\"tx_failures\":%lu}",
        (unsigned)CONSOLE_LOG_CAPACITY, (unsigned)CONSOLE_LOG_BYTES, queued,
        (unsigned long)dropped, (unsigned long)truncated,
        (unsigned long)errors, (unsigned long)tx);
    console_end_payload("CONSOLE_LOG");
    return 0;
}

static const console_cmd_t s_builtin_ping = {
    "?ping", cmd_ping, "liveness probe; returns 'pong'"
};
static const console_cmd_t s_builtin_help = {
    "?help", cmd_help, "list all commands; count = single-line count, json|--json = manifest"
};
static const console_cmd_t s_builtin_reset = {
    "?reset", cmd_reset, "soft-reset (esp_restart)"
};
static const console_cmd_t s_builtin_log = {
    "?console-log", cmd_console_log, "bounded ESP_LOG queue and loss counters"
};

/* ── Registration ──────────────────────────────────────────────────── */

void console_protocol_register(const console_cmd_t *cmd)
{
    if (cmd == NULL || cmd->name == NULL || cmd->fn == NULL) {
        return;
    }
    for (int i = 0; i < s_registry_n; ++i) {
        if (strcmp(s_registry[i]->name, cmd->name) == 0) {
            s_registry[i] = cmd;
            return;
        }
    }
    if (s_registry_n >= CONSOLE_MAX_COMMANDS) {
        ESP_LOGE(TAG, "registry full (%d), dropping '%s'", CONSOLE_MAX_COMMANDS, cmd->name);
        return;
    }
    s_registry[s_registry_n++] = cmd;
}

/* ── Raw binary stream handoff ─────────────────────────────────────── */

static console_stream_fn s_stream = NULL;

void console_protocol_stream_begin(console_stream_fn fn)
{
    s_stream = fn;
}

void console_protocol_stream_end(void)
{
    s_stream = NULL;
}

/* ── Parser & dispatch ─────────────────────────────────────────────── */

static const console_cmd_t *lookup(const char *name)
{
    for (int i = 0; i < s_registry_n; ++i) {
        if (strcmp(s_registry[i]->name, name) == 0) {
            return s_registry[i];
        }
    }
    return NULL;
}

static void dispatch_line(char *line)
{
    s_payload_failed = false;
    console_args_t args;
    const char *error = console_tokenize(line, &args);
    if (error != NULL) {
        console_reply_err("%s; command not executed", error);
        return;
    }
    if (args.argc == 0) {
        return;
    }

    const console_cmd_t *cmd = lookup(args.argv[0]);
    if (cmd == NULL) {
        console_reply_err("unknown command: %s (use ?help)", args.argv[0]);
        return;
    }
    cmd->fn(&args);
}

static bool install_transport_driver(void)
{
    if (s_has_custom_transport) {
        if (s_custom_transport.init != NULL && !s_custom_transport.init(s_custom_transport.ctx)) {
            ESP_LOGE(TAG, "custom console transport init failed");
            return false;
        }
        s_driver_ready = true;
        return true;
    }
#if HARNESS_USE_UART
    const uart_port_t port = (uart_port_t)CONFIG_HARNESS_CONSOLE_UART_NUM;
    uart_config_t ucfg = {
        .baud_rate = CONFIG_HARNESS_CONSOLE_UART_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    esp_err_t err = uart_driver_install(
        port, CONFIG_HARNESS_CONSOLE_RX_BUF_SIZE,
        CONFIG_HARNESS_CONSOLE_TX_BUF_SIZE, 0, NULL, 0);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "uart_driver_install failed: 0x%x", err);
        return false;
    }
    (void)uart_param_config(port, &ucfg);
    s_driver_ready = true;
    return true;
#else
    usb_serial_jtag_driver_config_t cfg = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    cfg.rx_buffer_size = CONFIG_HARNESS_CONSOLE_RX_BUF_SIZE;
    cfg.tx_buffer_size = CONFIG_HARNESS_CONSOLE_TX_BUF_SIZE;
    esp_err_t err = usb_serial_jtag_driver_install(&cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "usb_serial_jtag_driver_install failed: 0x%x", err);
        return false;
    }
    usb_serial_jtag_vfs_use_driver();
    s_driver_ready = true;
    return true;
#endif
}

static int transport_read_bytes(uint8_t *buf, size_t len, TickType_t timeout_ticks)
{
    if (s_has_custom_transport && s_custom_transport.read_bytes != NULL) {
        uint32_t timeout_ms = (uint32_t)pdTICKS_TO_MS(timeout_ticks);
        return s_custom_transport.read_bytes(s_custom_transport.ctx, buf, len, timeout_ms);
    }
#if HARNESS_USE_UART
    return uart_read_bytes((uart_port_t)CONFIG_HARNESS_CONSOLE_UART_NUM, buf, len, timeout_ticks);
#else
    return usb_serial_jtag_read_bytes(buf, len, timeout_ticks);
#endif
}

static void console_task(void *arg)
{
    (void)arg;

    if (!install_transport_driver()) {
        vTaskDelete(NULL);
        return;
    }
    ESP_LOGI(TAG, "console protocol ready · 4 builtin + %d app cmds",
             s_registry_n >= 4 ? (s_registry_n - 4) : 0);

    static char line[CONSOLE_MAX_LINE];
    static uint8_t buf[1024];
    size_t pos = 0;
    bool draining = false;

    while (1) {
        console_drain_evts();
        console_drain_logs();
        int n = transport_read_bytes(buf, sizeof(buf), pdMS_TO_TICKS(200));
        if (n <= 0) {
            if (s_stream != NULL) {
                s_stream(NULL, 0);
            }
            continue;
        }
        for (int i = 0; i < n; ) {
            if (s_stream != NULL) {
                size_t left = (size_t)(n - i);
                size_t eaten = s_stream(buf + i, left);
                if (eaten > left) {
                    eaten = left;
                }
                i += (int)eaten;
                if (s_stream != NULL) {
                    if (eaten == 0) {
                        break;
                    }
                    continue;
                }
                if (eaten > 0) {
                    continue;
                }
            }

            uint8_t c = buf[i++];
            if (c == '\n') {
                if (draining) {
                    draining = false;
                    pos = 0;
                    continue;
                }
                line[pos] = '\0';
                if (pos > 0) {
                    reply_scope(true);
                    dispatch_line(line);
                    reply_scope(false);
                }
                pos = 0;
            } else if (draining) {
                continue;
            } else if (c == '\r') {
                continue;
            } else if (pos + 1 < sizeof(line)) {
                line[pos++] = (char)c;
            } else {
                draining = true;
                pos = 0;
                reply_scope(true);
                console_reply_err("line too long, max %d bytes (rest of line discarded)",
                                  (int)sizeof(line) - 1);
                reply_scope(false);
            }
        }
    }
}

void console_protocol_init(void)
{
    console_protocol_register(&s_builtin_ping);
    console_protocol_register(&s_builtin_help);
    console_protocol_register(&s_builtin_reset);
    console_protocol_register(&s_builtin_log);

    if (s_evt_queue == NULL) {
        s_evt_queue = xQueueCreate(EVT_QUEUE_LEN, sizeof(evt_msg_t));
    }

#if HARNESS_LOG_QUEUE_ENABLED
    esp_log_set_vprintf(queued_log_vprintf);
#endif

    xTaskCreate(console_task, "console", CONFIG_HARNESS_CONSOLE_TASK_STACK, NULL, 5, NULL);
}
