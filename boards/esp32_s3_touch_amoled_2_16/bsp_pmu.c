/*
 * bsp_pmu.c — AXP2101 PWR key + battery telemetry driver (I2C 0x34).
 */

#include "bsp/pmu.h"
#include "bsp/esp-bsp.h"

#include "driver/i2c_master.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "bsp_pmu";

#define AXP2101_ADDR         0x34
#define AXP2101_REG_STATUS1  0x00 /* bit5=VBUS_GOOD, bit3=BATT_PRESENT */
#define AXP2101_REG_STATUS2  0x01 /* bits6:5: 01=charging */
#define AXP2101_REG_INTEN2   0x41
#define AXP2101_REG_INTSTS2  0x49
#define AXP2101_REG_BATT_PCT 0xA4 /* 0..100% fuel gauge */
#define AXP2101_PKEY_SHORT   (1u << 3)

#define PWR_POLL_MS          150
#define PWR_BATT_POLL_TICKS  33 /* ~5 s */
#define PWR_I2C_TIMEOUT_MS   50

static i2c_master_dev_handle_t s_dev = NULL;
static bool                    s_present = false;
static bool                    s_warned = false;

static bsp_pmu_pwr_cb_t        s_pwr_cb = NULL;
static void                   *s_pwr_data = NULL;
static bsp_pmu_battery_cb_t    s_batt_cb = NULL;
static void                   *s_batt_data = NULL;

static portMUX_TYPE            s_batt_mux = portMUX_INITIALIZER_UNLOCKED;
static bsp_pmu_battery_t       s_batt = { .batt_pct = -1, .charging = false, .vbus_present = false };

static esp_err_t reg_read(uint8_t reg, uint8_t *val)
{
    return i2c_master_transmit_receive(s_dev, &reg, 1, val, 1, PWR_I2C_TIMEOUT_MS);
}

static esp_err_t reg_write(uint8_t reg, uint8_t val)
{
    uint8_t buf[2] = { reg, val };
    return i2c_master_transmit(s_dev, buf, sizeof(buf), PWR_I2C_TIMEOUT_MS);
}

static void sample_battery(void)
{
    uint8_t st1 = 0, st2 = 0, pct = 0;
    if (reg_read(AXP2101_REG_STATUS1, &st1) != ESP_OK) {
        return;
    }
    bsp_pmu_battery_t info = {
        .batt_pct     = -1,
        .charging     = false,
        .vbus_present = (st1 & 0x20u) != 0,
    };
    bool batt_present = (st1 & 0x08u) != 0;
    if (batt_present) {
        if (reg_read(AXP2101_REG_STATUS2, &st2) == ESP_OK) {
            info.charging = (((st2 >> 5) & 0x03u) == 0x01u);
        }
        if (reg_read(AXP2101_REG_BATT_PCT, &pct) == ESP_OK && pct <= 100u) {
            info.batt_pct = (int8_t)pct;
        }
    }

    portENTER_CRITICAL(&s_batt_mux);
    s_batt = info;
    portEXIT_CRITICAL(&s_batt_mux);

    bsp_pmu_battery_cb_t cb = s_batt_cb;
    if (cb) {
        cb(&info, s_batt_data);
    }
}

static void poll_task(void *arg)
{
    (void)arg;
    int batt_tick = 0;
    sample_battery();
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(PWR_POLL_MS));
        if (++batt_tick >= PWR_BATT_POLL_TICKS) {
            batt_tick = 0;
            sample_battery();
        }
        uint8_t sts = 0;
        esp_err_t err = reg_read(AXP2101_REG_INTSTS2, &sts);
        if (err != ESP_OK) {
            if (!s_warned) {
                s_warned = true;
                ESP_LOGW(TAG, "INTSTS2 read failed: %s (will keep trying)", esp_err_to_name(err));
            }
            continue;
        }
        s_warned = false;
        if (sts == 0) {
            continue;
        }
        reg_write(AXP2101_REG_INTSTS2, sts);
        if (sts & AXP2101_PKEY_SHORT) {
            bsp_pmu_pwr_cb_t cb = s_pwr_cb;
            if (cb) {
                cb(s_pwr_data);
            }
        }
    }
}

bool bsp_pmu_init(void)
{
    if (s_dev != NULL) {
        return s_present;
    }
    i2c_master_bus_handle_t bus = bsp_i2c_get_handle();
    if (bus == NULL) {
        ESP_LOGW(TAG, "no I2C bus — AXP2101 PMU disabled");
        return false;
    }
    if (i2c_master_probe(bus, AXP2101_ADDR, PWR_I2C_TIMEOUT_MS) != ESP_OK) {
        ESP_LOGW(TAG, "AXP2101 not responding at 0x%02X", AXP2101_ADDR);
        return false;
    }
    i2c_device_config_t cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address  = AXP2101_ADDR,
        .scl_speed_hz    = 100000,
    };
    if (i2c_master_bus_add_device(bus, &cfg, &s_dev) != ESP_OK) {
        ESP_LOGW(TAG, "add_device failed for AXP2101");
        s_dev = NULL;
        return false;
    }

    uint8_t en = 0;
    if (reg_read(AXP2101_REG_INTEN2, &en) == ESP_OK) {
        reg_write(AXP2101_REG_INTEN2, en | AXP2101_PKEY_SHORT);
    }
    reg_write(AXP2101_REG_INTSTS2, 0xFF);

    if (xTaskCreate(poll_task, "bsp_pmu", 3072, NULL, 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "bsp_pmu poll task create failed");
        return false;
    }
    s_present = true;
    ESP_LOGI(TAG, "AXP2101 PMU online (poll every %dms)", PWR_POLL_MS);
    return true;
}

bool bsp_pmu_is_present(void)
{
    return s_present;
}

void bsp_pmu_set_pwr_handler(bsp_pmu_pwr_cb_t cb, void *usr_data)
{
    s_pwr_data = usr_data;
    s_pwr_cb = cb;
}

void bsp_pmu_set_battery_handler(bsp_pmu_battery_cb_t cb, void *usr_data)
{
    s_batt_data = usr_data;
    s_batt_cb = cb;
    if (cb && s_present) {
        bsp_pmu_battery_t snap;
        bsp_pmu_get_battery(&snap);
        cb(&snap, usr_data);
    }
}

void bsp_pmu_get_battery(bsp_pmu_battery_t *out)
{
    if (!out) {
        return;
    }
    portENTER_CRITICAL(&s_batt_mux);
    *out = s_batt;
    portEXIT_CRITICAL(&s_batt_mux);
}
