/* Acquisition state owned by eeg_acq.c; only SDK IO and worker execution are
 * substituted. Production register configuration and startup are appended. */
#define EEG_ACQ_RING_SIZE 128
static board_config_t s_board_storage;
static const board_config_t *s_board;
static TaskHandle_t s_task,s_measurement_task;
static eeg_acq_sample_t *s_ring;
static const char *s_ring_mem_name="none";
static uint16_t s_write_index,s_read_index,s_discard_samples;
static uint32_t s_next_seq,s_drdy_isr_count,s_bad_status_frames;
static eeg_acq_stats_t s_stats;
static bool s_running,s_first_frame_logged,s_pause_requested,s_paused;
static bool s_health_window_suppressed,s_health_reset_requested;
static uint8_t s_normal_bias_mask=255,s_normal_gain=12,s_normal_channel_mask=255,s_config_id=1;
static uint8_t s_test_frequency=1,s_test_amplitude;
static uint16_t s_normal_rate=1000,s_capture_rate=1000;
static bool s_normal_bias_verified,s_gain_verified;
static void drdy_isr(void *arg) {(void)arg;}
static void acq_task(void *arg) {(void)arg;}
static esp_err_t init_nvs(void) {return ESP_OK;}
static esp_err_t runtime_config_init(void) {return ESP_OK;}
static esp_err_t device_manager_start(void) {++manager_calls;return ESP_OK;}
static esp_err_t p300_stream_start(void) {assert(s_running && tasks==1);++streams;return ESP_OK;}
