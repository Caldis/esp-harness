/*
 * console_protocol implementation.
 *
 * Tokeniser: simple whitespace-split, no quoting, no escapes. Keep commands
 * cleanly tokenisable (no spaces in arg values).
 *
 * Output: goes through printf, which by ESP-IDF default routes to the chosen
 * console (USB-Serial/JTAG on this board). We do NOT install the usb_serial_jtag
 * driver for output — IDF console already handles it.
 *
 * Input: we DO install usb_serial_jtag driver, in receive-only mode, on the
 * same controller. They coexist because output uses VFS hooks above the
 * driver, while input we read via the driver directly.
 */

#include "harness/console_protocol.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

#include "driver/usb_serial_jtag.h"
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

static const char *TAG = "console";

static const console_cmd_t *s_registry[CONSOLE_MAX_COMMANDS];
static int s_registry_n = 0;

/* Async EVT queue ─────────────────────────────────────────────────────
 *
 * EVT lines are emitted from ARBITRARY tasks — the LVGL render task (scene
 * changes, heap watchdog), the button task (permission decisions), etc. The
 * underlying stdout write BLOCKS when the USB host isn't draining (bridge down
 * or wedged). If that block happens on the LVGL task while it holds the display
 * lock, the render loop stalls past the 300 ms interrupt watchdog → panic →
 * reboot; repeated reboots wedge the USB endpoint (host sees it "stop
 * functioning") and the only recovery was a physical replug.
 *
 * Fix: console_send_evt() NEVER writes inline. It formats the line and drops it
 * on a fixed queue; the console task (which holds no UI lock and is time-
 * insensitive) drains the queue and does the actual, possibly-blocking, TX.
 * A full queue drops the oldest EVT rather than block the caller — EVTs are
 * best-effort telemetry, never worth stalling a UI/button task for. This makes
 * the device self-heal: a dead host can never freeze rendering, so it never
 * reboots itself into a wedged-USB state. */
#define EVT_MSG_MAX     160
#define EVT_QUEUE_LEN   16
typedef struct { char s[EVT_MSG_MAX]; } evt_msg_t;
static QueueHandle_t s_evt_queue = NULL;

/* ── Reply helpers ──────────────────────────────────────────────────── */

/* Write one framed line to stdout. MAY block if the host isn't draining — only
 * ever called on the console task (command replies) or the EVT drain, never on
 * a UI/button task holding a lock. */
static void write_line(const char *prefix, const char *body)
{
    /* Single fwrite for atomicity vs interleaved log lines is best-effort
     * (ESP_LOG also uses stdout). The "OK:" prefix on its own line is the
     * reliable framing. */
    fputs(prefix, stdout);
    fputs(body, stdout);
    fputc('\n', stdout);
    fflush(stdout);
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
    va_list ap; va_start(ap, fmt); vreply("OK: ", fmt, ap); va_end(ap);
}
void console_reply_err(const char *fmt, ...)
{
    va_list ap; va_start(ap, fmt); vreply("ERR: ", fmt, ap); va_end(ap);
}

/* Drain queued EVTs onto the wire. Called only from the console task. */
static void console_drain_evts(void)
{
    if (s_evt_queue == NULL) return;
    evt_msg_t m;
    while (xQueueReceive(s_evt_queue, &m, 0) == pdTRUE) {
        write_line("EVT: ", m.s);
    }
}

void console_send_evt(const char *fmt, ...)
{
    evt_msg_t m;
    va_list ap; va_start(ap, fmt);
    int n = vsnprintf(m.s, sizeof(m.s), fmt, ap);
    va_end(ap);
    if (n < 0) m.s[0] = '\0';

    if (s_evt_queue != NULL) {
        /* Non-blocking enqueue. If the queue is full (host stalled and EVTs
         * piling up), drop the OLDEST to make room — telemetry currency beats
         * completeness, and we must NEVER block the calling task. */
        if (xQueueSend(s_evt_queue, &m, 0) != pdTRUE) {
            evt_msg_t discard;
            (void)xQueueReceive(s_evt_queue, &discard, 0);
            (void)xQueueSend(s_evt_queue, &m, 0);
        }
        return;
    }
    /* Pre-init (queue not created yet): only reached during very early boot,
     * before any UI task exists, so a direct write can't stall the UI. */
    write_line("EVT: ", m.s);
}

void console_begin_payload(const char *tag, const char *meta)
{
    printf("%s_BEGIN %s\n", tag, meta ? meta : "");
    fflush(stdout);
}
void console_write_raw(const char *data, size_t len)
{
    fwrite(data, 1, len, stdout);
}
void console_end_payload(const char *tag)
{
    /* Ensure tag starts on its own line. */
    fputc('\n', stdout);
    printf("%s_END\n", tag);
    fflush(stdout);
}

/* ── Built-in commands ──────────────────────────────────────────────── */

static int cmd_ping(const console_args_t *a) { (void)a; console_reply_ok("pong"); return 0; }

/* JSON-escape a string for output between double quotes. Handles the
 * subset of characters our `help` strings actually contain — namely
 * `"` and `\`. Anything outside is passed through. We don't worry
 * about control characters because our help strings are author-curated
 * ASCII. */
static void emit_json_escaped(const char *s)
{
    if (s == NULL) return;
    for (const char *p = s; *p; ++p) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', stdout);
        }
        fputc(*p, stdout);
    }
}

static int cmd_help(const console_args_t *a)
{
    bool json_mode = (a->argc >= 2 &&
                      (strcmp(a->argv[1], "json") == 0 ||
                       strcmp(a->argv[1], "--json") == 0));
    if (!json_mode) {
        /* Text mode — readable in a serial monitor by humans. */
        console_reply_ok("%d commands", s_registry_n);
        for (int i = 0; i < s_registry_n; ++i) {
            printf("  %-12s  %s\n",
                   s_registry[i]->name,
                   s_registry[i]->help ? s_registry[i]->help : "");
        }
        fflush(stdout);
        return 0;
    }
    /* JSON mode — machine-readable manifest of every registered command.
     * The toolkit's `manifest` CLI calls this to enumerate firmware
     * capabilities without grepping source. Framed with HELP_BEGIN /
     * HELP_END so it can exceed CONSOLE_MAX_LINE. The OK line names the
     * tag explicitly (`tag=HELP`) so a host parser can pick the right
     * `--payload TAG` value without grepping firmware source — the
     * agent-dashboard project surfaced this as gap G-4. */
    console_reply_ok("manifest follows tag=HELP");
    console_begin_payload("HELP", "fmt=json");
    printf("{\"count\":%d,\"commands\":[", s_registry_n);
    for (int i = 0; i < s_registry_n; ++i) {
        printf("%s{\"name\":\"", i == 0 ? "" : ",");
        emit_json_escaped(s_registry[i]->name);
        printf("\",\"usage\":\"");
        emit_json_escaped(s_registry[i]->help ? s_registry[i]->help : "");
        printf("\"}");
    }
    printf("]}");
    fflush(stdout);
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

static const console_cmd_t s_builtin_ping  = { "?ping",  cmd_ping,  "liveness probe; returns 'pong'" };
static const console_cmd_t s_builtin_help  = { "?help",  cmd_help,  "list all commands" };
static const console_cmd_t s_builtin_reset = { "?reset", cmd_reset, "soft-reset (esp_restart)" };

/* ── Registration ──────────────────────────────────────────────────── */

void console_protocol_register(const console_cmd_t *cmd)
{
    if (cmd == NULL || cmd->name == NULL || cmd->fn == NULL) return;
    if (s_registry_n >= CONSOLE_MAX_COMMANDS) {
        ESP_LOGE(TAG, "registry full, dropping '%s'", cmd->name);
        return;
    }
    /* Replace if name already present, otherwise append. */
    for (int i = 0; i < s_registry_n; ++i) {
        if (strcmp(s_registry[i]->name, cmd->name) == 0) {
            s_registry[i] = cmd;
            return;
        }
    }
    s_registry[s_registry_n++] = cmd;
}

/* ── Parser ────────────────────────────────────────────────────────── */

static const console_cmd_t *lookup(const char *name)
{
    for (int i = 0; i < s_registry_n; ++i) {
        if (strcmp(s_registry[i]->name, name) == 0) return s_registry[i];
    }
    return NULL;
}

static void dispatch_line(char *line)
{
    /* Trim trailing CR / spaces */
    size_t len = strlen(line);
    while (len > 0 && (line[len-1] == '\r' || line[len-1] == ' ' || line[len-1] == '\t')) {
        line[--len] = '\0';
    }
    /* Skip leading whitespace */
    char *p = line;
    while (*p == ' ' || *p == '\t') p++;
    if (*p == '\0') return;  /* empty line: ignore silently */

    /* Tokenise — whitespace-separated, with double-quote support so
     * values containing spaces / apostrophes (e.g. wifi connect
     * ssid="My Wi-Fi") survive as a single argv entry. Quotes are
     * stripped in-place. Inside a quote-leading token, backslash escapes
     * (\") are passed through verbatim so JSON payloads with escaped
     * quotes survive intact (the JSON layer decodes them). Legacy
     * unquoted tokens keep the simple no-escape behaviour.
     */
    console_args_t args = { .argc = 0 };
    while (*p && args.argc < CONSOLE_MAX_ARGS) {
        char *out = p;
        args.argv[args.argc++] = out;
        bool in_quote = false;
        bool quoted_token = false;  /* did this token open with a `"` ? */
        if (*p == '"') {
            quoted_token = true;
            in_quote = true;
            p++;
        }
        while (*p) {
            if (!in_quote && (*p == ' ' || *p == '\t')) break;
            if (quoted_token && *p == '\\' && *(p + 1) != '\0') {
                /* Escaped byte inside a quote-leading token: copy the
                 * backslash AND the next byte verbatim so an escaped quote
                 * (\") is never mistaken for the closing delimiter. Without
                 * this, a JSON payload value containing `\" ` (escaped quote
                 * followed by whitespace, e.g. a tool summary like
                 * `$ echo "hi" world`) truncated the token mid-string and the
                 * snapshot was rejected as malformed JSON. The JSON layer
                 * (tiny_json) decodes the escape later; this matches
                 * tiny_json/skip_value's existing backslash awareness. */
                *out++ = *p++;   /* backslash */
                *out++ = *p++;   /* escaped byte */
                continue;
            }
            if (*p == '"') {
                /* For quoted tokens, ONLY the matching close-quote terminates;
                 * inner `"` are passed through verbatim (essential for JSON
                 * payloads — `dash prompt "{\"id\":...}"` must reach the
                 * handler with the inner quotes intact). For unquoted tokens,
                 * any `"` toggles in_quote (legacy behaviour preserved for
                 * `wifi connect ssid="My Wi-Fi"`-style argv where spaces
                 * inside need the quote pair). G-7 (agent-dashboard project)
                 * surfaced the old "strip all quotes" behaviour as a real
                 * bug — nested JSON payloads collapsed to invalid syntax. */
                if (quoted_token) {
                    /* Look ahead: a `"` at end-of-token (whitespace or NUL
                     * follows) is the closing delimiter. Anything else is a
                     * literal embedded quote. */
                    char nx = *(p + 1);
                    if (nx == '\0' || nx == ' ' || nx == '\t') {
                        in_quote = false;
                        p++;
                        break;
                    }
                    /* Embedded `"` — copy it through verbatim. */
                    *out++ = *p++;
                    continue;
                }
                /* Legacy unquoted-token quote-toggle path. */
                in_quote = !in_quote;
                p++;
                continue;
            }
            *out++ = *p++;
        }
        if (*p) {
            *p++ = '\0';
            while (*p == ' ' || *p == '\t') p++;
        }
        *out = '\0';
    }
    if (args.argc == 0) return;

    const console_cmd_t *cmd = lookup(args.argv[0]);
    if (cmd == NULL) {
        console_reply_err("unknown command: %s (use ?help)", args.argv[0]);
        return;
    }
    cmd->fn(&args);
}

static void console_task(void *arg)
{
    (void)arg;

    usb_serial_jtag_driver_config_t cfg = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    cfg.rx_buffer_size = 1024;
    esp_err_t err = usb_serial_jtag_driver_install(&cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "usb_serial_jtag_driver_install failed: 0x%x", err);
        vTaskDelete(NULL);
        return;
    }
    ESP_LOGI(TAG, "console protocol ready · %d builtin + %d app cmds",
             3, s_registry_n - 3);

    static char line[CONSOLE_MAX_LINE];
    size_t pos = 0;
    /* When a single line exceeds CONSOLE_MAX_LINE-1 bytes we cannot
     * accumulate it. The OLD behaviour was: emit ERR, reset pos=0,
     * and keep filling line[] with the tail of the same long line — so
     * the *rest* of the oversize input got parsed as a fresh command
     * the moment '\n' arrived. Hosts pushing big JSON payloads (e.g.
     * the agent-dashboard scenes that stream sensor snapshots >1 KB)
     * got "ERR: line too long" PLUS a bogus "unknown command: <noise>"
     * for the truncated tail.
     *
     * The fix is a drain state: once overflowed, ignore every byte
     * until the next '\n', then resume normally. The host gets exactly
     * one ERR per oversize line and no spurious dispatch. */
    bool draining = false;
    uint8_t buf[64];

    while (1) {
        /* Flush any EVTs other tasks enqueued since the last pass. Done here,
         * on the console task, so a blocking TX never stalls a UI/button task. */
        console_drain_evts();
        int n = usb_serial_jtag_read_bytes(buf, sizeof(buf), pdMS_TO_TICKS(200));
        for (int i = 0; i < n; ++i) {
            uint8_t c = buf[i];
            if (c == '\n') {
                if (draining) {
                    /* End of oversize line — back to normal accumulation. */
                    draining = false;
                    pos = 0;
                    continue;
                }
                line[pos] = '\0';
                if (pos > 0) {
                    dispatch_line(line);
                }
                pos = 0;
            } else if (draining) {
                /* Silently discard the rest of an oversize line. */
                continue;
            } else if (c == '\r') {
                continue;  /* ignore CR; handled by trim too */
            } else if (pos + 1 < sizeof(line)) {
                line[pos++] = (char)c;
            } else {
                /* Overflow: emit one ERR, enter drain until '\n'. */
                draining = true;
                pos = 0;
                console_reply_err("line too long, max %d bytes (rest of line discarded)",
                                  (int)sizeof(line) - 1);
            }
        }
    }
}

void console_protocol_init(void)
{
    console_protocol_register(&s_builtin_ping);
    console_protocol_register(&s_builtin_help);
    console_protocol_register(&s_builtin_reset);

    /* Create the async EVT queue BEFORE the task starts so any EVT emitted
     * during early boot is buffered rather than written inline. */
    if (s_evt_queue == NULL) {
        s_evt_queue = xQueueCreate(EVT_QUEUE_LEN, sizeof(evt_msg_t));
    }

    xTaskCreate(console_task, "console", 8192, NULL, 5, NULL);
}
