/* Host timing model for the unchanged production acquisition loop.
 * UART blocking is injected; this is not an electrical/SPI timing simulation. */
#include <assert.h>
#include <inttypes.h>
#include <setjmp.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "eeg_acq.h"
#include "eeg_drdy_health.h"

#define P300_ADS1299_INTERNAL_TEST 0
#define EEG_ACQ_WAIT_TIMEOUT_MS 5
#define EEG_ACQ_RESTART_TIMEOUT_MS 50
#define EEG_ACQ_MAX_LOW_DRDY_READS 4
#define EEG_ACQ_STATS_INTERVAL_US 5000000LL
#define pdTRUE 1
#define pdMS_TO_TICKS(ms) (ms)
#define portENTER_CRITICAL(mux) ((void)(mux))
#define portEXIT_CRITICAL(mux) ((void)(mux))

static const char *TAG = "eeg_acq";
static int s_mux;
static board_config_t board = {.ads_drdy = 23};
static const board_config_t *s_board = &board;
static eeg_acq_stats_t s_stats;
static uint32_t s_drdy_isr_count, s_next_seq, s_bad_status_frames;
static uint16_t s_discard_samples;
static uint8_t s_config_id = EEG_ACQ_CONFIG_NORMAL, s_normal_channel_mask = 255;
static bool s_first_frame_logged, s_pause_requested, s_paused;
static bool s_health_reset_requested, s_health_window_suppressed;
static int64_t s_last_acq_us, s_last_stats_log_us, s_health_window_start_us;
static uint32_t s_health_last_isr_count, s_health_last_acquired_count;
static uint32_t s_health_last_low_recovery, s_health_last_reinit_count;
static int64_t clock_us, previous_timestamp, max_sample_interval;
static uint32_t last_edge, hardware_edges, health_reads, health_resets;
static uint32_t pending_notifications;
static int drdy_level = 1;
static uint32_t periodic_logs, first_logs, warnings, frames, pushed, restarts;
static jmp_buf done;

static void host_log(const char *tag, const char *format, ...)
{
    (void)tag;
    if (strstr(format, "acq stats:") || strstr(format, "DRDY health:")) periodic_logs++;
    else if (strstr(format, "first data frame:")) first_logs++;
    else warnings++;
    /* Two periodic messages block 12ms total, like the measured time deficit. */
    clock_us += 6000;
}
#define ESP_LOGI host_log
#define ESP_LOGW host_log
#define ESP_LOGE host_log

static int64_t esp_timer_get_time(void) {return clock_us;}
static int gpio_get_level(int pin) {return pin==23 ? drdy_level : 1;}
uint16_t eeg_acq_get_sample_rate(void) {return HOST_RATE;}
static void vTaskDelay(unsigned ticks) {clock_us += ticks*1000;}
static uint32_t ulTaskNotifyTake(int clear, unsigned wait)
{
    (void)clear;
    if (wait == 0U) {
        uint32_t count = pending_notifications;
        pending_notifications = 0;
        return count;
    }
    if (clock_us >= 21000000) longjmp(done, 1);
    if (pending_notifications > 0U) {
        uint32_t count = pending_notifications;
        pending_notifications = 0;
        return count;
    }
    if (HOST_CASE == 3 && clock_us >= 2000000 && clock_us < 2060000) {
        clock_us += wait*1000;
        last_edge = (uint32_t)(clock_us/(1000000/HOST_RATE));
        return 0;
    }
    const int period = 1000000/HOST_RATE;
    uint32_t edge = (uint32_t)(clock_us/period);
    if (edge <= last_edge) {edge=last_edge+1; clock_us=(int64_t)edge*period;}
    uint32_t count = edge-last_edge;
    last_edge=edge; s_drdy_isr_count+=count; hardware_edges+=count;
    return count;
}
esp_err_t ads1299_read_frame(ads1299_frame_t *frame)
{
    frames++; clock_us+=30;
    drdy_level = 1;
    if ((HOST_CASE==4 || HOST_CASE==5) && frames==200) {
        last_edge++;
        s_drdy_isr_count++;
        hardware_edges++;
        pending_notifications++;
        clock_us = (int64_t)last_edge * (1000000/HOST_RATE) + (HOST_CASE==4 ? 30 : 0);
        drdy_level = (HOST_CASE==4) ? 1 : 0;
        frame->status[0] = 0xC0;
        for (unsigned ch=0; ch<8; ch++) frame->channel[ch] = 0x3FFFFF;
        return ESP_OK;
    }
    frame->status[0]=(HOST_CASE==1 && frames==200)?0:0xC0;
    for (unsigned ch=0; ch<8; ch++) frame->channel[ch]=(int32_t)(frames+ch);
    return HOST_CASE==2 && frames==200 ? ESP_FAIL : ESP_OK;
}
static void restart_ads_stream(const char *reason)
{
    assert(strcmp(reason,"notify-timeout")==0);
    restarts++; s_stats.reinit_count++; s_last_acq_us=clock_us;
}
static uint16_t ring_count_locked(void) {return 0;}
static void ring_push(const eeg_acq_sample_t *sample)
{
    assert(sample->channel[0] != 0x3FFFFF);
    assert(sample->seq==pushed);
    if (pushed) {
        int64_t interval=(int64_t)sample->timestamp_us-previous_timestamp;
        assert(interval>0);
        if (interval>max_sample_interval) max_sample_interval=interval;
    }
    previous_timestamp=(int64_t)sample->timestamp_us;
    pushed++;
}
static bool eeg_drdy_monitor_is_available(void) {return true;}
static esp_err_t eeg_drdy_monitor_reset(void) {hardware_edges=0; health_resets++; return ESP_OK;}
static esp_err_t eeg_drdy_monitor_take_count(uint32_t *count)
{*count=hardware_edges; hardware_edges=0; health_reads++; return ESP_OK;}
static const char *esp_err_to_name(esp_err_t err) {(void)err; return "host error";}

/* Production get_stats/reset/log/capture/acq functions are appended here. */
