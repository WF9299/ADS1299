/* Fake SDK/electrical peer. The driver and startup functions under test are
 * compiled unchanged from the product; elapsed time is simulated, not slept. */
#include "ads1299.h"
#include "ads1299_regs.h"
#include "eeg_acq.h"
static int64_t now_us,pwdn_high_us,reset_low_us=-1,reset_release_us,reference_on_us;
static int64_t next_drdy_us,device_available_us;
static uint8_t registers[32];
static unsigned gpio_levels[32],preloaded[32],resets,bus_calls,add_calls,devices;
static unsigned frames,allocations,task_calls,tasks,isrs,monitors,manager_calls,streams;
static unsigned retry_count,retry_ms[32],max_retries;
static bool bus_active,foreign_bus,isr_service,converting,reference_set;
static unsigned id_kind,id_reads;
static jmp_buf retry_escape;
enum { F_NONE,F_GPIO,F_BUS,F_ADD,F_TRANSFER,F_READBACK,F_NO_DRDY,F_LOW_DRDY,
       F_BAD_FRAME,F_TASK,F_ISR,F_INTR,F_HEAP,F_RDATAC };
static unsigned fault,budget;
static bool injected(unsigned where) { if(fault==where && budget) {--budget;return true;}return false; }
static unsigned period_us(void) {
    unsigned bits=registers[ADS1299_REG_CONFIG1]&7;
    return bits==6?4000:bits==5?2000:1000;
}
static void (*delay_observer)(void);
void vTaskDelay(TickType_t ticks) {
    assert(ticks>0);
    unsigned ms=(unsigned)((uint64_t)ticks*1000/HOST_TICK_RATE);
    now_us+=(int64_t)ticks*1000000/HOST_TICK_RATE;
    if(ms>=1000) {
        assert(retry_count<32);retry_ms[retry_count++]=ms;
        if(delay_observer)delay_observer();
        if(max_retries && retry_count>=max_retries)longjmp(retry_escape,1);
    }
}
void esp_rom_delay_us(uint32_t us) {now_us+=us;}
int64_t esp_timer_get_time(void) {return now_us;}
const char *esp_err_to_name(esp_err_t e) {(void)e;return "host injected";}
esp_err_t gpio_set_level(int pin,uint32_t level) {
    if(injected(F_GPIO))return ESP_FAIL;
    assert(pin>=0 && pin<32);preloaded[pin]=1;
    if(pin==1 && level)pwdn_high_us=now_us;
    if(pin==24 && !level) {
        assert(now_us-pwdn_high_us>=500000);
        reset_low_us=now_us;++resets;converting=false;reference_set=false;
        memset(registers,0,sizeof(registers));
    }
    if(pin==24 && level && reset_low_us>=0) {
        assert(now_us-reset_low_us>=2000);reset_release_us=now_us;reset_low_us=-1;
    }
    gpio_levels[pin]=level;return ESP_OK;
}
esp_err_t gpio_config(const gpio_config_t *cfg) {
    if(cfg->mode==GPIO_MODE_OUTPUT)
        for(unsigned i=0;i<32;i++)if(cfg->pin_bit_mask&BIT64(i))assert(preloaded[i]);
    return ESP_OK;
}
int gpio_get_level(int pin) {
    if(pin!=23)return gpio_levels[pin];
    if(fault==F_NO_DRDY)return 1;
    if(fault==F_LOW_DRDY)return 0;
    return converting && now_us>=next_drdy_us?0:1;
}
esp_err_t spi_bus_initialize(int host,const spi_bus_config_t *cfg,int dma) {
    (void)cfg;(void)dma;assert(host==SPI2_HOST);++bus_calls;
    if(injected(F_BUS))return ESP_FAIL;
    if(foreign_bus || bus_active)return ESP_ERR_INVALID_STATE;
    bus_active=true;return ESP_OK;
}
esp_err_t spi_bus_add_device(int host,const spi_device_interface_config_t *cfg,spi_device_handle_t *out) {
    assert(host==SPI2_HOST && bus_active);assert(cfg->mode==1 && cfg->cs_ena_posttrans>=3);++add_calls;
    if(injected(F_ADD))return ESP_ERR_NO_MEM;
    assert(devices==0);++devices;*out=(void *)(uintptr_t)1;return ESP_OK;
}
esp_err_t spi_device_polling_transmit(spi_device_handle_t dev,spi_transaction_t *t) {
    assert(dev && devices==1);assert(now_us-reset_release_us>=20000);
    if(injected(F_TRANSFER))return ESP_FAIL;
    const uint8_t *tx=t->tx_buffer;uint8_t *rx=t->rx_buffer;size_t n=t->length/8;
    if(rx)memset(rx,0,n);
    if(n==3 && (tx[0]&0xe0)==ADS1299_CMD_RREG) {
        uint8_t reg=tx[0]&31,value=registers[reg];
        if(reg==ADS1299_REG_ID) {
            value=now_us<device_available_us?0:0x3e;
            if(id_kind==1)value=0;
            if(id_kind==2)value=255;
            if(id_kind==3)value=(++id_reads&1)?0x3e:0x3f;
        } else if(reg==ADS1299_REG_CONFIG1 && injected(F_READBACK))value^=1;
        rx[2]=value;return ESP_OK;
    }
    if(n==3 && (tx[0]&0xe0)==ADS1299_CMD_WREG) {
        registers[tx[0]&31]=tx[2];
        if((tx[0]&31)==ADS1299_REG_CONFIG3) {reference_on_us=now_us;reference_set=true;}
        return ESP_OK;
    }
    if(n==1) {
        if(tx[0]==ADS1299_CMD_START) {
            assert(reference_set && now_us-reference_on_us>=160000);
            converting=true;next_drdy_us=now_us+4000;
        }
        if(tx[0]==ADS1299_CMD_STOP)converting=false;
        if(tx[0]==ADS1299_CMD_RDATAC && injected(F_RDATAC))return ESP_FAIL;
        return ESP_OK;
    }
    assert(n==27 || n==28);assert(converting);++frames;
    rx[n==28?1:0]=(fault==F_BAD_FRAME)?0:0xc0;
    next_drdy_us=now_us+period_us();return ESP_OK;
}
esp_err_t spi_device_transmit(spi_device_handle_t dev,spi_transaction_t *t) {
    return spi_device_polling_transmit(dev,t);
}
esp_err_t gpio_set_intr_type(int pin,int type) {(void)pin;(void)type;return injected(F_INTR)?ESP_FAIL:ESP_OK;}
esp_err_t gpio_install_isr_service(int flags) {(void)flags;if(isr_service)return ESP_ERR_INVALID_STATE;isr_service=true;return ESP_OK;}
esp_err_t gpio_isr_handler_add(int pin,void (*fn)(void *),void *arg) {
    (void)pin;(void)fn;(void)arg;if(injected(F_ISR))return ESP_FAIL;
    assert(isrs==0);++isrs;return ESP_OK;
}
esp_err_t gpio_isr_handler_remove(int pin) {(void)pin;assert(isrs==1);--isrs;return ESP_OK;}
esp_err_t gpio_intr_disable(int pin) {(void)pin;return ESP_OK;}
BaseType_t xTaskCreate(void (*fn)(void *),const char *name,uint32_t stack,void *arg,int priority,TaskHandle_t *out) {
    (void)fn;(void)name;(void)stack;(void)arg;(void)priority;++task_calls;
    if(injected(F_TASK))return 0;
    assert(tasks==0);++tasks;*out=(void *)(uintptr_t)1;return pdPASS;
}
void *heap_caps_calloc(size_t count,size_t size,unsigned caps) {
    (void)caps;if(injected(F_HEAP))return NULL;++allocations;return calloc(count,size);
}
esp_err_t eeg_drdy_monitor_init(int gpio) {(void)gpio;assert(monitors==0);++monitors;return ESP_OK;}
esp_err_t eeg_drdy_monitor_deinit(void) {assert(monitors==1);--monitors;return ESP_OK;}
board_config_t board_default_config(void) {
    return(board_config_t){.ads_drdy=23,.ads_reset=24,.ads_cs=10,.ads_sclk=6,.ads_mosi=8,.ads_miso=9,.ads_start=0,.ads_pwdn=1};
}
void board_log_config(const board_config_t *board) {(void)board;}
