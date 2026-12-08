#include <stdint.h>

#include "esp_err.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"

#include "ads1299.h"
#include "app_config.h"
#include "board_config.h"
#include "eeg_acq.h"
#include "native_wifi.h"
#include "p300_stream.h"
#include "runtime_config.h"
#include "device_manager.h"

static const char *TAG = "p300_acq";

static esp_err_t init_nvs(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    return err;
}

/* Keep management alive while only the ADS startup is retried. Do not reset
 * the ESP or re-enter this path after normal acquisition has started. */
static void start_acquisition_with_retry(const board_config_t *board)
{
    const ads1299_config_t ads = ads1299_default_config(board);
    uint32_t attempt = 0;
    while (true) {
        if (attempt != UINT32_MAX) ++attempt;
        const char *stage = "ADS ID/transport";
        esp_err_t err = ads1299_init(&ads);
        if (err == ESP_OK) {
            stage = "registers/DRDY/acquisition";
            err = eeg_acq_start(board);
        }
        if (err == ESP_OK) {
            ESP_LOGI(TAG, "ADS1299 acquisition ready after %lu attempt(s)", (unsigned long)attempt);
            return;
        }
        const uint32_t wait_ms = attempt < 3U ? 1000U : 5000U;
        ESP_LOGW(TAG, "ADS1299 boot attempt %lu failed at %s: %s; retry in %lu ms (USB management available)",
                 (unsigned long)attempt, stage, esp_err_to_name(err), (unsigned long)wait_ms);
        /* Round above the requested minimum, including non-kHz RTOS ticks. */
        vTaskDelay(pdMS_TO_TICKS(wait_ms) + 1U);
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "ADS1299 P300 firmware: 8ch %u SPS USB/Wi-Fi EEG_BATCH v1",
             (unsigned)P300_SAMPLE_RATE_HZ);
    ESP_ERROR_CHECK(init_nvs());
    ESP_ERROR_CHECK(runtime_config_init());
    ESP_ERROR_CHECK(device_manager_start());

    const board_config_t board = board_default_config();
    board_log_config(&board);
    start_acquisition_with_retry(&board);

    ESP_ERROR_CHECK(p300_stream_start());
}
