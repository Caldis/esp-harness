/*
 * bsp_rtc.c — PCF85063A/TP hardware RTC driver (I2C 0x51).
 */

#include "bsp/rtc.h"
#include "bsp/esp-bsp.h"

#include <time.h>

#include "driver/i2c_master.h"
#include "esp_log.h"

static const char *TAG = "bsp_rtc";

#define PCF85063_ADDR      0x51
#define PCF85063_REG_SEC   0x04
#define RTC_I2C_TIMEOUT_MS 50
#define MIN_VALID_EPOCH    1704067200u /* 2024-01-01 00:00:00 UTC */

static i2c_master_dev_handle_t s_rtc_dev = NULL;
static bool                    s_present = false;

static uint8_t bcd_to_bin(uint8_t v)
{
    return (uint8_t)(((v >> 4) * 10u) + (v & 0x0Fu));
}

static uint8_t bin_to_bcd(uint8_t v)
{
    return (uint8_t)(((v / 10u) << 4) | (v % 10u));
}

static int64_t days_from_civil(int y, unsigned m, unsigned d)
{
    y -= (m <= 2) ? 1 : 0;
    int era = (y >= 0 ? y : y - 399) / 400;
    unsigned yoe = (unsigned)(y - era * 400);
    unsigned doy = (153u * (m + (m > 2 ? (unsigned)-3 : 9u)) + 2u) / 5u + d - 1u;
    unsigned doe = yoe * 365u + yoe / 4u - yoe / 100u + doy;
    return (int64_t)era * 146097 + (int64_t)doe - 719468;
}

bool bsp_rtc_init(void)
{
    if (s_rtc_dev != NULL) {
        return s_present;
    }
    i2c_master_bus_handle_t bus = bsp_i2c_get_handle();
    if (bus == NULL) {
        ESP_LOGW(TAG, "no I2C bus — PCF85063 disabled");
        return false;
    }
    if (i2c_master_probe(bus, PCF85063_ADDR, RTC_I2C_TIMEOUT_MS) != ESP_OK) {
        ESP_LOGW(TAG, "PCF85063 not found at 0x%02X", PCF85063_ADDR);
        return false;
    }
    i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address  = PCF85063_ADDR,
        .scl_speed_hz    = 100000,
    };
    if (i2c_master_bus_add_device(bus, &cfg, &s_rtc_dev) != ESP_OK) {
        ESP_LOGW(TAG, "failed to attach PCF85063 I2C device");
        s_rtc_dev = NULL;
        return false;
    }
    s_present = true;
    ESP_LOGI(TAG, "PCF85063 RTC online at 0x%02X", PCF85063_ADDR);
    return true;
}

bool bsp_rtc_is_present(void)
{
    return s_present;
}

bool bsp_rtc_read_epoch(uint32_t *out_epoch, bool *out_os_flag)
{
    if (out_os_flag) {
        *out_os_flag = true;
    }
    if (!s_present || s_rtc_dev == NULL) {
        return false;
    }

    uint8_t reg = PCF85063_REG_SEC;
    uint8_t raw[7] = {0};
    if (i2c_master_transmit_receive(s_rtc_dev, &reg, 1, raw, sizeof(raw),
                                    RTC_I2C_TIMEOUT_MS) != ESP_OK) {
        return false;
    }

    bool os_stop = (raw[0] & 0x80u) != 0;
    if (out_os_flag) {
        *out_os_flag = os_stop;
    }
    if (os_stop) {
        return false;
    }

    unsigned sec  = bcd_to_bin(raw[0] & 0x7Fu);
    unsigned min  = bcd_to_bin(raw[1] & 0x7Fu);
    unsigned hour = bcd_to_bin(raw[2] & 0x3Fu);
    unsigned day  = bcd_to_bin(raw[3] & 0x3Fu);
    unsigned mon  = bcd_to_bin(raw[5] & 0x1Fu);
    unsigned year = 2000u + bcd_to_bin(raw[6]);

    if (year < 2024u || year > 2099u || mon < 1u || mon > 12u ||
        day < 1u || day > 31u || hour > 23u || min > 59u || sec > 59u) {
        return false;
    }

    int64_t days = days_from_civil((int)year, mon, day);
    int64_t epoch = days * 86400 + (int64_t)hour * 3600 + (int64_t)min * 60 + (int64_t)sec;
    if (epoch < (int64_t)MIN_VALID_EPOCH) {
        return false;
    }

    if (out_epoch) {
        *out_epoch = (uint32_t)epoch;
    }
    return true;
}

bool bsp_rtc_write_epoch(uint32_t epoch_utc)
{
    if (!s_present || s_rtc_dev == NULL || epoch_utc < MIN_VALID_EPOCH) {
        return false;
    }

    time_t tt = (time_t)epoch_utc;
    struct tm tmv;
    gmtime_r(&tt, &tmv);

    int yr = tmv.tm_year + 1900;
    if (yr < 2000 || yr > 2099) {
        return false;
    }

    uint8_t buf[8];
    buf[0] = PCF85063_REG_SEC;
    buf[1] = bin_to_bcd((uint8_t)tmv.tm_sec) & 0x7Fu;
    buf[2] = bin_to_bcd((uint8_t)tmv.tm_min);
    buf[3] = bin_to_bcd((uint8_t)tmv.tm_hour);
    buf[4] = bin_to_bcd((uint8_t)tmv.tm_mday);
    buf[5] = (uint8_t)(tmv.tm_wday & 0x07);
    buf[6] = bin_to_bcd((uint8_t)(tmv.tm_mon + 1));
    buf[7] = bin_to_bcd((uint8_t)(yr - 2000));

    esp_err_t err = i2c_master_transmit(s_rtc_dev, buf, sizeof(buf), RTC_I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "PCF85063 write failed: %s", esp_err_to_name(err));
        return false;
    }
    return true;
}
