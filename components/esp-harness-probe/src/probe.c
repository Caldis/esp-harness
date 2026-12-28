#include "harness/probe.h"

#include <stdio.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "esp_timer.h"
#include "harness/console_protocol.h"
#endif

static harness_probe_t s_default_probe;

void harness_probe_init(harness_probe_t *p)
{
    if (!p) {
        return;
    }
    memset(p, 0, sizeof(*p));
}

void harness_probe_reset(harness_probe_t *p)
{
    harness_probe_init(p);
}

void harness_probe_record(harness_probe_t *p, uint32_t duration_us)
{
    if (!p) {
        return;
    }
    if (p->total_count == 0 || duration_us < p->min_us) {
        p->min_us = duration_us;
    }
    if (duration_us > p->max_us) {
        p->max_us = duration_us;
    }
    p->sum_us += duration_us;
    p->samples[p->write_idx % HARNESS_PROBE_WINDOW] = duration_us;
    p->write_idx = (p->write_idx + 1u) % HARNESS_PROBE_WINDOW;
    p->total_count++;
}

void harness_probe_begin_at(harness_probe_t *p, uint64_t now_us)
{
    if (!p) {
        return;
    }
    p->last_start_us = now_us;
    p->active = true;
}

uint32_t harness_probe_end_at(harness_probe_t *p, uint64_t now_us)
{
    if (!p || !p->active) {
        return 0;
    }
    p->active = false;
    uint32_t dt = (now_us >= p->last_start_us) ? (uint32_t)(now_us - p->last_start_us) : 0u;
    harness_probe_record(p, dt);
    return dt;
}

void harness_probe_stats(const harness_probe_t *p, harness_probe_stats_t *out)
{
    if (!out) {
        return;
    }
    memset(out, 0, sizeof(*out));
    if (!p || p->total_count == 0) {
        return;
    }

    uint32_t n = (p->total_count < HARNESS_PROBE_WINDOW) ? p->total_count : HARNESS_PROBE_WINDOW;
    uint32_t sorted[HARNESS_PROBE_WINDOW];
    memcpy(sorted, p->samples, n * sizeof(uint32_t));
    for (uint32_t i = 1; i < n; ++i) {
        uint32_t key = sorted[i];
        uint32_t j = i;
        while (j > 0 && sorted[j - 1] > key) {
            sorted[j] = sorted[j - 1];
            --j;
        }
        sorted[j] = key;
    }

    uint32_t p95_idx = (n > 1) ? ((n * 95u - 1u) / 100u) : 0u;
    if (p95_idx >= n) {
        p95_idx = n - 1u;
    }

    out->count = p->total_count;
    out->window_count = n;
    out->min_us = p->min_us;
    out->max_us = p->max_us;
    out->mean_us = (uint32_t)(p->sum_us / p->total_count);
    out->p95_us = sorted[p95_idx];
}

harness_probe_t *harness_probe_default(void)
{
    return &s_default_probe;
}

#ifdef ESP_PLATFORM
static int cmd_probe_query(const console_args_t *args)
{
    (void)args;
    harness_probe_stats_t st;
    harness_probe_stats(&s_default_probe, &st);
    char buf[160];
    snprintf(
        buf,
        sizeof(buf),
        "{\"count\":%lu,\"window\":%lu,\"min_us\":%lu,\"max_us\":%lu,\"mean_us\":%lu,\"p95_us\":%lu}",
        (unsigned long)st.count,
        (unsigned long)st.window_count,
        (unsigned long)st.min_us,
        (unsigned long)st.max_us,
        (unsigned long)st.mean_us,
        (unsigned long)st.p95_us);
    console_reply_ok("%s", buf);
    return 0;
}

static int cmd_probe_ctrl(const console_args_t *args)
{
    if (args && args->argc >= 2 && strcmp(args->argv[1], "reset") == 0) {
        harness_probe_reset(&s_default_probe);
        console_reply_ok("probe reset");
        return 0;
    }
    if (args && args->argc >= 2 && strcmp(args->argv[1], "mark") == 0) {
        uint64_t now = (uint64_t)esp_timer_get_time();
        if (!s_default_probe.active) {
            harness_probe_begin_at(&s_default_probe, now);
            console_reply_ok("{\"phase\":\"begin\",\"ts_us\":%llu}", (unsigned long long)now);
        } else {
            uint32_t dt = harness_probe_end_at(&s_default_probe, now);
            console_reply_ok("{\"phase\":\"end\",\"dt_us\":%lu}", (unsigned long)dt);
        }
        return 0;
    }
    console_reply_err("usage: probe reset | probe mark");
    return -1;
}

esp_err_t harness_probe_register_console(void)
{
    static const console_cmd_t q = {
        .name = "?probe",
        .fn = cmd_probe_query,
        .help = "Query latency probe statistics JSON",
    };
    static const console_cmd_t c = {
        .name = "probe",
        .fn = cmd_probe_ctrl,
        .help = "Control latency probe (probe reset | probe mark)",
    };
    console_protocol_register(&q);
    console_protocol_register(&c);
    return ESP_OK;
}
#else
esp_err_t harness_probe_register_console(void)
{
    return ESP_OK;
}
#endif
