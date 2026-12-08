#pragma once

/*
 * console_log_buffer.h — bounded asynchronous ESP_LOG ring buffer.
 *
 * Host-portable (zero ESP-IDF dependency). Caller serializes access
 * (e.g. via a portMUX spinlock on FreeRTOS). Fixed storage; no heap
 * allocation, no I/O, and no blocking inside push/pop.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

#ifndef CONSOLE_LOG_CAPACITY
#define CONSOLE_LOG_CAPACITY 8
#endif

#ifndef CONSOLE_LOG_BYTES
#define CONSOLE_LOG_BYTES 192
#endif

typedef struct {
    char     messages[CONSOLE_LOG_CAPACITY][CONSOLE_LOG_BYTES];
    unsigned head;
    unsigned count;
    bool     replying;
    uint32_t dropped;
    uint32_t truncated;
    uint32_t format_errors;
    uint32_t tx_failures;
} console_log_buffer_t;

/* Compatibility typedef matching vehicle-dashboard naming. */
typedef console_log_buffer_t console_log_buffer;

static inline void console_log_push(console_log_buffer_t *b, const char *text, int formatted)
{
    if (formatted < 0) {
        b->format_errors++;
        return;
    }
    if (formatted >= CONSOLE_LOG_BYTES) {
        b->truncated++;
    }
    if (b->count == CONSOLE_LOG_CAPACITY) {
        b->dropped++;
        return;
    }
    unsigned tail = (b->head + b->count) % CONSOLE_LOG_CAPACITY;
    size_t length = (formatted < CONSOLE_LOG_BYTES)
                        ? (size_t)formatted
                        : (size_t)(CONSOLE_LOG_BYTES - 1);
    memcpy(b->messages[tail], text, length);
    b->messages[tail][length] = '\0';
    b->count++;
}

static inline bool console_log_pop(console_log_buffer_t *b, char *out)
{
    if (b->replying || b->count == 0) {
        return false;
    }
    memcpy(out, b->messages[b->head], CONSOLE_LOG_BYTES);
    b->head = (b->head + 1) % CONSOLE_LOG_CAPACITY;
    b->count--;
    return true;
}

#ifdef __cplusplus
}
#endif
