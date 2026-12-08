#pragma once

/*
 * harness/nvs_store — versioned, CRC32-checked, generation-CAS NVS blob store.
 *
 * Wraps ESP-IDF NVS blobs in a small fixed header:
 *   magic (0x484E5653 = "HNVS"), schema_ver, generation, payload_len, crc32.
 *
 * Load rejects missing, truncated, schema-mismatched, or CRC-corrupted blobs
 * cleanly. Save supports optimistic compare-and-swap (expected_gen == 0 skips
 * CAS; non-zero fails with ESP_ERR_INVALID_STATE if NVS moved on).
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define HARNESS_NVS_MAGIC 0x484E5653u /* "HNVS" */

typedef struct {
    uint32_t magic;
    uint16_t schema_ver;
    uint16_t reserved;
    uint32_t generation;
    uint32_t payload_len;
    uint32_t crc32;
} harness_nvs_hdr_t;

/* Pure CRC32 (IEEE 802.3 polynomial 0xEDB88320). Host-portable. */
uint32_t harness_nvs_crc32(const void *data, size_t len);

/* Load a versioned blob. On ESP_OK, fills `out_buf` (must be >= payload_len)
 * and optionally writes `*out_gen` (monotonic generation >= 1). */
esp_err_t harness_nvs_load(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    uint32_t *out_gen);

/* Save a versioned blob with optional generation CAS:
 *   - expected_gen == 0: unconditional overwrite (increments current generation)
 *   - expected_gen >  0: fails with ESP_ERR_INVALID_STATE unless stored gen == expected_gen
 * On ESP_OK, writes the new generation to `*out_new_gen` if non-NULL. */
esp_err_t harness_nvs_save_cas(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    uint32_t *out_new_gen);

#ifdef __cplusplus
}
#endif
