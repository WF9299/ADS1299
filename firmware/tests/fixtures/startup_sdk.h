#pragma once
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <setjmp.h>
typedef int esp_err_t;
enum { ESP_OK=0,ESP_FAIL=-1,ESP_ERR_INVALID_STATE=-2,ESP_ERR_INVALID_ARG=-3,
       ESP_ERR_INVALID_RESPONSE=-4,ESP_ERR_TIMEOUT=-5,ESP_ERR_NO_MEM=-6 };
#define ESP_RETURN_ON_ERROR(call,...) do { esp_err_t e_=(call); if(e_!=ESP_OK)return e_; } while(0)
#define ESP_RETURN_ON_FALSE(cond,err,...) do { if(!(cond))return(err); } while(0)
#define ESP_LOGI(tag,...) do { if(0)fprintf(stderr,__VA_ARGS__); } while(0)
#define ESP_LOGW ESP_LOGI
#define ESP_LOGE ESP_LOGI
#define ESP_ERROR_CHECK(call) assert((call)==ESP_OK)
#define BIT64(n) (UINT64_C(1)<<(n))
typedef int gpio_num_t;
typedef struct { uint64_t pin_bit_mask; int mode,pull_up_en,pull_down_en,intr_type; } gpio_config_t;
enum {GPIO_MODE_OUTPUT=1,GPIO_MODE_INPUT=2,GPIO_PULLUP_DISABLE=0,GPIO_PULLUP_ENABLE=1,
      GPIO_PULLDOWN_DISABLE=0,GPIO_INTR_DISABLE=0,GPIO_INTR_NEGEDGE=1};
esp_err_t gpio_set_level(int,uint32_t);
esp_err_t gpio_config(const gpio_config_t *);
int gpio_get_level(int);
esp_err_t gpio_set_intr_type(int,int);
esp_err_t gpio_install_isr_service(int);
esp_err_t gpio_isr_handler_add(int,void (*)(void *),void *);
esp_err_t gpio_isr_handler_remove(int);
esp_err_t gpio_intr_disable(int);
#define SPI2_HOST 2
#define SPI_DMA_CH_AUTO 0
typedef void *spi_device_handle_t;
typedef struct { size_t length; const void *tx_buffer; void *rx_buffer; } spi_transaction_t;
typedef struct {int mosi_io_num,miso_io_num,sclk_io_num,quadwp_io_num,quadhd_io_num,max_transfer_sz;} spi_bus_config_t;
typedef struct {int clock_speed_hz,mode,spics_io_num;uint8_t cs_ena_posttrans;int queue_size;} spi_device_interface_config_t;
esp_err_t spi_bus_initialize(int,const spi_bus_config_t *,int);
esp_err_t spi_bus_add_device(int,const spi_device_interface_config_t *,spi_device_handle_t *);
esp_err_t spi_device_transmit(spi_device_handle_t,spi_transaction_t *);
esp_err_t spi_device_polling_transmit(spi_device_handle_t,spi_transaction_t *);
#ifndef HOST_TICK_RATE
#define HOST_TICK_RATE 1000
#endif
#define configTICK_RATE_HZ HOST_TICK_RATE
typedef uint32_t TickType_t;
#define pdMS_TO_TICKS(ms) ((TickType_t)(((uint64_t)(ms)*configTICK_RATE_HZ)/1000U))
#define pdPASS 1
typedef int BaseType_t;
typedef void *TaskHandle_t;
void vTaskDelay(TickType_t);
void esp_rom_delay_us(uint32_t);
int64_t esp_timer_get_time(void);
const char *esp_err_to_name(esp_err_t);
BaseType_t xTaskCreate(void (*)(void *),const char *,uint32_t,void *,int,TaskHandle_t *);
void *heap_caps_calloc(size_t,size_t,unsigned);
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define MALLOC_CAP_INTERNAL 4
#define P300_ADS_CHANNEL_MASK 255
#define P300_SAMPLE_RATE_HZ 1000
#define P300_ADS1299_INTERNAL_TEST 0
#define P300_EEG_ACQ_TASK_PRIORITY 21U
