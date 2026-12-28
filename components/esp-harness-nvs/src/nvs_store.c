/*
 * nvs_store.c — versioned, CRC32-checked, generation-CAS NVS blob store.
 */

#include "harness/nvs_store.h"

#include <stdlib.h>
#include <string.h>

#ifdef ESP_PLATFORM
#include "nvs.h"
#include "nvs_flash.h"
#endif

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

harness_nvs_state_t harness_nvs_verify_blob(
    const void *raw_blob,
    size_t raw_len,
    uint16_t expected_schema_ver,
    size_t expected_payload_len,
    harness_nvs_info_t *out_info)
{
    harness_nvs_info_t info;
    memset(&info, 0, sizeof(info));

    if (!raw_blob || raw_len < sizeof(harness_nvs_hdr_t)) {
        info.state = HARNESS_NVS_CORRUPTED;
        info.write_protected = true;
        if (out_info) {
            *out_info = info;
        }
        return info.state;
    }

    harness_nvs_hdr_t hdr;
    memcpy(&hdr, raw_blob, sizeof(hdr));
    info.found_schema_ver = hdr.schema_ver;
    info.generation = hdr.generation;
    info.payload_len = hdr.payload_len;

    if (hdr.magic != HARNESS_NVS_MAGIC ||
        raw_len != sizeof(harness_nvs_hdr_t) + (size_t)hdr.payload_len) {
        info.state = HARNESS_NVS_CORRUPTED;
        info.write_protected = true;
        if (out_info) {
            *out_info = info;
        }
        return info.state;
    }

    const uint8_t *payload = (const uint8_t *)raw_blob + sizeof(hdr);
    if (harness_nvs_crc32(payload, hdr.payload_len) != hdr.crc32) {
        info.state = HARNESS_NVS_CORRUPTED;
        info.write_protected = true;
        if (out_info) {
            *out_info = info;
        }
        return info.state;
    }

    if (hdr.schema_ver > expected_schema_ver) {
        info.state = HARNESS_NVS_SCHEMA_NEWER;
        info.write_protected = true;
    } else if (hdr.schema_ver < expected_schema_ver) {
        info.state = HARNESS_NVS_SCHEMA_OLDER;
        info.write_protected = false;
    } else if (hdr.payload_len != (uint32_t)expected_payload_len) {
        info.state = HARNESS_NVS_CORRUPTED;
        info.write_protected = true;
    } else {
        info.state = HARNESS_NVS_OK;
        info.write_protected = false;
    }

    if (out_info) {
        *out_info = info;
    }
    return info.state;
}

#ifdef ESP_PLATFORM

esp_err_t harness_nvs_load_ex(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    harness_nvs_info_t *out_info)
{
    harness_nvs_info_t info;
    memset(&info, 0, sizeof(info));

    if (!ns || !key || !out_buf || expected_len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    nvs_handle_t h;
    esp_err_t err = nvs_open(ns, NVS_READONLY, &h);
    if (err != ESP_OK) {
        if (err == ESP_ERR_NVS_NOT_FOUND) {
            info.state = HARNESS_NVS_NOT_FOUND;
            if (out_info) {
                *out_info = info;
            }
        }
        return err;
    }

    size_t got = 0;
    err = nvs_get_blob(h, key, NULL, &got);
    if (err != ESP_OK) {
        nvs_close(h);
        if (err == ESP_ERR_NVS_NOT_FOUND) {
            info.state = HARNESS_NVS_NOT_FOUND;
            if (out_info) {
                *out_info = info;
            }
        }
        return err;
    }

    uint8_t *raw = (uint8_t *)malloc(got);
    if (!raw) {
        nvs_close(h);
        return ESP_ERR_NO_MEM;
    }

    err = nvs_get_blob(h, key, raw, &got);
    nvs_close(h);
    if (err != ESP_OK) {
        free(raw);
        return err;
    }

    harness_nvs_state_t st = harness_nvs_verify_blob(raw, got, expected_schema_ver, expected_len, &info);
    if (out_info) {
        *out_info = info;
    }

    if (st == HARNESS_NVS_OK) {
        memcpy(out_buf, raw + sizeof(harness_nvs_hdr_t), expected_len);
        free(raw);
        return ESP_OK;
    }

    free(raw);
    if (st == HARNESS_NVS_SCHEMA_NEWER || st == HARNESS_NVS_SCHEMA_OLDER) {
        return ESP_ERR_INVALID_VERSION;
    }
    return ESP_ERR_INVALID_CRC;
}

esp_err_t harness_nvs_load(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    uint32_t *out_gen)
{
    harness_nvs_info_t info;
    esp_err_t err = harness_nvs_load_ex(ns, key, expected_schema_ver, out_buf, expected_len, &info);
    if (err == ESP_OK && out_gen) {
        *out_gen = info.generation;
    }
    return err;
}

static esp_err_t nvs_save_impl(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    bool write_protected,
    bool readback_verify,
    uint32_t *out_new_gen)
{
    if (!ns || !key || !payload || payload_len == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (write_protected) {
        return ESP_ERR_NOT_ALLOWED;
    }

    nvs_handle_t h;
    esp_err_t err = nvs_open(ns, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }

    uint32_t current_gen = 0;
    size_t prev_len = 0;
    if (nvs_get_blob(h, key, NULL, &prev_len) == ESP_OK && prev_len >= sizeof(harness_nvs_hdr_t)) {
        uint8_t *tmp = (uint8_t *)malloc(prev_len);
        if (tmp) {
            size_t l = prev_len;
            if (nvs_get_blob(h, key, tmp, &l) == ESP_OK && l >= sizeof(harness_nvs_hdr_t)) {
                harness_nvs_hdr_t prev_hdr;
                memcpy(&prev_hdr, tmp, sizeof(prev_hdr));
                if (prev_hdr.magic == HARNESS_NVS_MAGIC) {
                    if (readback_verify && prev_hdr.schema_ver > schema_ver) {
                        free(tmp);
                        nvs_close(h);
                        return ESP_ERR_NOT_ALLOWED;
                    }
                    current_gen = prev_hdr.generation;
                }
            }
            free(tmp);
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
        .magic = HARNESS_NVS_MAGIC,
        .schema_ver = schema_ver,
        .reserved = 0,
        .generation = next_gen,
        .payload_len = (uint32_t)payload_len,
        .crc32 = harness_nvs_crc32(payload, payload_len),
    };
    memcpy(raw, &hdr, sizeof(hdr));
    memcpy(raw + sizeof(hdr), payload, payload_len);

    err = nvs_set_blob(h, key, raw, total);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    if (err == ESP_OK && readback_verify) {
        uint8_t *rb = (uint8_t *)malloc(total);
        if (!rb) {
            err = ESP_ERR_NO_MEM;
        } else {
            size_t rb_len = total;
            err = nvs_get_blob(h, key, rb, &rb_len);
            if (err == ESP_OK && (rb_len != total || memcmp(rb, raw, total) != 0)) {
                err = ESP_FAIL;
            }
            free(rb);
        }
    }

    nvs_close(h);
    free(raw);

    if (err == ESP_OK && out_new_gen) {
        *out_new_gen = next_gen;
    }
    return err;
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
    return nvs_save_impl(ns, key, schema_ver, payload, payload_len, expected_gen, false, false, out_new_gen);
}

esp_err_t harness_nvs_save_cas_verified(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    bool write_protected,
    uint32_t *out_new_gen)
{
    return nvs_save_impl(ns, key, schema_ver, payload, payload_len, expected_gen, write_protected, true, out_new_gen);
}

#endif /* ESP_PLATFORM */
