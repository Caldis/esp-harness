/*
 * nvs_store.c — versioned, CRC32-checked, generation-CAS NVS blob store.
 */

#include "harness/nvs_store.h"

#include <stdlib.h>
#include <string.h>

#include "nvs.h"
#include "nvs_flash.h"

uint32_t harness_nvs_crc32(const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; ++i) {
        crc ^= p[i];
        for (int b = 0; b < 8; ++b) {
            uint32_t mask = -(crc & 1u);
            crc = (crc >> 1) ^ (0xEDB88320u & mask);
        }
    }
    return ~crc;
}

esp_err_t harness_nvs_load(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    uint32_t *out_gen)
{
    if (!ns || !key || !out_buf || expected_len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    nvs_handle_t h;
    esp_err_t err = nvs_open(ns, NVS_READONLY, &h);
    if (err != ESP_OK) {
        return err;
    }

    const size_t total = sizeof(harness_nvs_hdr_t) + expected_len;
    uint8_t *raw = (uint8_t *)malloc(total);
    if (!raw) {
        nvs_close(h);
        return ESP_ERR_NO_MEM;
    }

    size_t got = total;
    err = nvs_get_blob(h, key, raw, &got);
    nvs_close(h);
    if (err != ESP_OK) {
        free(raw);
        return err;
    }
    if (got != total) {
        free(raw);
        return ESP_ERR_INVALID_SIZE;
    }

    harness_nvs_hdr_t hdr;
    memcpy(&hdr, raw, sizeof(hdr));
    const uint8_t *payload = raw + sizeof(hdr);
    if (hdr.magic != HARNESS_NVS_MAGIC ||
        hdr.schema_ver != expected_schema_ver ||
        hdr.payload_len != (uint32_t)expected_len) {
        free(raw);
        return ESP_ERR_INVALID_VERSION;
    }
    if (harness_nvs_crc32(payload, expected_len) != hdr.crc32) {
        free(raw);
        return ESP_ERR_INVALID_CRC;
    }

    memcpy(out_buf, payload, expected_len);
    if (out_gen) {
        *out_gen = hdr.generation;
    }
    free(raw);
    return ESP_OK;
}

esp_err_t harness_nvs_save_cas(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    uint32_t *out_new_gen)
{
    if (!ns || !key || !payload || payload_len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    nvs_handle_t h;
    esp_err_t err = nvs_open(ns, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }

    uint32_t current_gen = 0;
    harness_nvs_hdr_t prev_hdr;
    size_t prev_len = sizeof(prev_hdr);
    esp_err_t probe = nvs_get_blob(h, key, &prev_hdr, &prev_len);
    if ((probe == ESP_OK || probe == ESP_ERR_NVS_INVALID_LENGTH) &&
        prev_len >= sizeof(prev_hdr) &&
        prev_hdr.magic == HARNESS_NVS_MAGIC) {
        /* Read full header via allocated buffer if needed */
        if (probe == ESP_ERR_NVS_INVALID_LENGTH) {
            uint8_t *tmp = (uint8_t *)malloc(prev_len);
            if (tmp) {
                size_t l = prev_len;
                if (nvs_get_blob(h, key, tmp, &l) == ESP_OK && l >= sizeof(prev_hdr)) {
                    memcpy(&prev_hdr, tmp, sizeof(prev_hdr));
                    if (prev_hdr.magic == HARNESS_NVS_MAGIC) {
                        current_gen = prev_hdr.generation;
                    }
                }
                free(tmp);
            }
        } else {
            current_gen = prev_hdr.generation;
        }
    }

    if (expected_gen != 0 && current_gen != expected_gen) {
        nvs_close(h);
        return ESP_ERR_INVALID_STATE;
    }

    const size_t total = sizeof(harness_nvs_hdr_t) + payload_len;
    uint8_t *raw = (uint8_t *)malloc(total);
    if (!raw) {
        nvs_close(h);
        return ESP_ERR_NO_MEM;
    }

    uint32_t next_gen = current_gen + 1u;
    if (next_gen == 0) {
        next_gen = 1u;
    }
    harness_nvs_hdr_t hdr = {
        .magic       = HARNESS_NVS_MAGIC,
        .schema_ver  = schema_ver,
        .reserved    = 0,
        .generation  = next_gen,
        .payload_len = (uint32_t)payload_len,
        .crc32       = harness_nvs_crc32(payload, payload_len),
    };
    memcpy(raw, &hdr, sizeof(hdr));
    memcpy(raw + sizeof(hdr), payload, payload_len);

    err = nvs_set_blob(h, key, raw, total);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    free(raw);

    if (err == ESP_OK && out_new_gen) {
        *out_new_gen = next_gen;
    }
    return err;
}
