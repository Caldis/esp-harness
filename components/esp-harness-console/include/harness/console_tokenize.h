/*
 * console_tokenize.h — single-source-of-truth G-7 line tokenizer.
 *
 * Host-portable header (zero ESP-IDF dependency). Both target firmware
 * (console_protocol.c) and host-side parity tests / WASM shims include
 * this header directly so tokenization rules never drift.
 *
 * On error (excess arguments or unterminated quote), args->argc is cleared
 * to 0 and a static error message string is returned so an incomplete
 * command is never dispatched.
 */

#pragma once

#include "harness/console_protocol.h"

#include <stdbool.h>
#include <stddef.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

static inline const char *console_tokenize(char *line, console_args_t *args)
{
    args->argc = 0;
    for (int i = 0; i < CONSOLE_MAX_ARGS; ++i) {
        args->argv[i] = NULL;
    }

    if (line == NULL) {
        return NULL;
    }

    /* Trim trailing CR / spaces / tabs. */
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == ' ' || line[len - 1] == '\t')) {
        line[--len] = '\0';
    }

    /* Skip leading whitespace. */
    char *p = line;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (*p == '\0') {
        return NULL; /* empty line */
    }

    /* Whitespace-separated tokens with double-quote support:
     *   - Quote-leading token: ONLY the closing `"` at end-of-token
     *     (followed by whitespace or NUL) terminates; embedded `"` and
     *     backslash escapes (`\"`, `\\`, ...) pass through verbatim so
     *     JSON payloads survive intact for the JSON layer to decode.
     *   - Unquoted token: any `"` toggles in_quote (legacy behaviour for
     *     `wifi connect ssid="My Wi-Fi"`). */
    while (*p) {
        if (args->argc >= CONSOLE_MAX_ARGS) {
            args->argc = 0;
            return "too many arguments";
        }
        char *out = p;
        args->argv[args->argc++] = out;
        bool in_quote = false;
        bool quoted_token = false;
        if (*p == '"') {
            quoted_token = true;
            in_quote = true;
            p++;
        }
        while (*p) {
            if (!in_quote && (*p == ' ' || *p == '\t')) {
                break;
            }
            if (quoted_token && *p == '\\' && *(p + 1) != '\0') {
                *out++ = *p++;
                *out++ = *p++;
                continue;
            }
            if (*p == '"') {
                if (quoted_token) {
                    char nx = *(p + 1);
                    if (nx == '\0' || nx == ' ' || nx == '\t') {
                        in_quote = false;
                        p++;
                        break;
                    }
                    *out++ = *p++;
                    continue;
                }
                in_quote = !in_quote;
                p++;
                continue;
            }
            *out++ = *p++;
        }
        if (in_quote) {
            args->argc = 0;
            return "unterminated quote";
        }
        if (*p) {
            *p++ = '\0';
            while (*p == ' ' || *p == '\t') {
                p++;
            }
        }
        *out = '\0';
    }
    return NULL;
}

#ifdef __cplusplus
}
#endif
