#pragma once

/*
 * harness/nvs_store — versioned, CRC32-checked, generation-CAS NVS blob store.
 *
 * v4.0 additions:
 *   - Non-destructive write-protection: unknown future schema versions or
 *     corrupted records report an explicit `harness_nvs_state_t` without ever
 *     erasing or resetting NVS.
 *   - `harness_nvs_save_cas_verified()` commits and reads back raw bytes to
 *     confirm flash persistence byte-for-byte, refusing writes when
 *     `write_protected` is set.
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

typedef enum {
    HARNESS_NVS_OK = 0,
    HARNESS_NVS_NOT_FOUND = 1,
    HARNESS_NVS_SCHEMA_OLDER = 2,
    HARNESS_NVS_SCHEMA_NEWER = 3,
    HARNESS_NVS_CORRUPTED = 4,
    HARNESS_NVS_WRITE_PROTECTED = 5,
} harness_nvs_state_t;

typedef struct {
    harness_nvs_state_t state;
    uint16_t found_schema_ver;
    uint32_t generation;
    uint32_t payload_len;
    bool write_protected;
} harness_nvs_info_t;

/* Pure CRC32 (IEEE 802.3 polynomial 0xEDB88320). Host-portable. */
uint32_t harness_nvs_crc32(const void *data, size_t len);

/* Host-portable header/CRC verification over an in-memory raw NVS blob. */
harness_nvs_state_t harness_nvs_verify_blob(
    const void *raw_blob,
    size_t raw_len,
    uint16_t expected_schema_ver,
    size_t expected_payload_len,
    harness_nvs_info_t *out_info);

/* Load a versioned blob. On ESP_OK, fills `out_buf` and optional `*out_gen`. */
esp_err_t harness_nvs_load(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    uint32_t *out_gen);

/* Extended load reporting exact state and setting `out_info->write_protected=true`
 * whenever an unknown newer schema or corrupted record is encountered. */
esp_err_t harness_nvs_load_ex(
    const char *ns,
    const char *key,
    uint16_t expected_schema_ver,
    void *out_buf,
    size_t expected_len,
    harness_nvs_info_t *out_info);

/* Save a versioned blob with optional generation CAS. */
esp_err_t harness_nvs_save_cas(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    uint32_t *out_new_gen);

/* Save with CAS + post-commit byte-for-byte readback check. Refuses writes when
 * `write_protected` is true (returns ESP_ERR_NOT_ALLOWED) or when an unknown
 * newer schema already exists in NVS. */
esp_err_t harness_nvs_save_cas_verified(
    const char *ns,
    const char *key,
    uint16_t schema_ver,
    const void *payload,
    size_t payload_len,
    uint32_t expected_gen,
    bool write_protected,
    uint32_t *out_new_gen);

#ifdef __cplusplus
}
#endif
