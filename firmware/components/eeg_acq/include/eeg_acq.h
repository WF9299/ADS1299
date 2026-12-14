#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "ads1299.h"
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define EEG_ACQ_CHANNEL_COUNT 8
#define EEG_ACQ_CONFIG_NORMAL 1U
#define EEG_ACQ_CONFIG_INTERNAL_SHORT 2U
#define EEG_ACQ_CONFIG_INTERNAL_TEST 3U
#define EEG_ACQ_MODE_SETTLE_SAMPLES 200U

typedef enum {
    EEG_ACQ_MODE_SWITCH_OK = 0,
    EEG_ACQ_MODE_SWITCH_INVALID_REQUEST = 2,
    EEG_ACQ_MODE_SWITCH_PAUSE_TIMEOUT = 4,
    EEG_ACQ_MODE_SWITCH_CONFIG_FAILED = 5,
    EEG_ACQ_MODE_SWITCH_RESTORE_FAILED = 6,
    EEG_ACQ_MODE_SWITCH_INTERNAL_ERROR = 7,
} eeg_acq_mode_switch_status_t;

typedef enum {
    EEG_ACQ_BIAS_SWITCH_OK = 0,
    EEG_ACQ_BIAS_SWITCH_INVALID_REQUEST = 2,
    EEG_ACQ_BIAS_SWITCH_PAUSE_TIMEOUT = 3,
    EEG_ACQ_BIAS_SWITCH_APPLY_FAILED = 4,
    EEG_ACQ_BIAS_SWITCH_RESTORE_FAILED = 5,
    EEG_ACQ_BIAS_SWITCH_INTERNAL_ERROR = 6,
} eeg_acq_bias_switch_status_t;

typedef enum {
    EEG_ACQ_IMPEDANCE_STATUS_OK = 0,
    EEG_ACQ_IMPEDANCE_STATUS_BUSY = 1,
    EEG_ACQ_IMPEDANCE_STATUS_INVALID_REQUEST = 2,
    EEG_ACQ_IMPEDANCE_STATUS_PAUSE_TIMEOUT = 3,
    EEG_ACQ_IMPEDANCE_STATUS_CONFIG_FAILED = 4,
    EEG_ACQ_IMPEDANCE_STATUS_SAMPLE_TIMEOUT = 5,
    EEG_ACQ_IMPEDANCE_STATUS_RESTORE_FAILED = 6,
    EEG_ACQ_IMPEDANCE_STATUS_INTERNAL_ERROR = 7,
} eeg_acq_impedance_status_t;

enum {
    EEG_ACQ_IMPEDANCE_FLAG_DC_VALID = 1U << 0,
    EEG_ACQ_IMPEDANCE_FLAG_AC_VALID = 1U << 1,
    EEG_ACQ_IMPEDANCE_FLAG_BACKGROUND_SUBTRACTED = 1U << 2,
    EEG_ACQ_IMPEDANCE_FLAG_CLIPPED = 1U << 3,
};

typedef struct {
    eeg_acq_impedance_status_t status;
    uint8_t tested_mask;
    uint8_t open_mask;
    uint8_t flags;
    uint16_t duration_ms;
    uint16_t sample_count;
    uint32_t nominal_ohm[EEG_ACQ_CHANNEL_COUNT];
    uint32_t excitation_nv_peak[EEG_ACQ_CHANNEL_COUNT];
    uint8_t profile;
    uint8_t valid_mask;
    uint8_t clipped_mask;
    uint32_t frequency_millihz;
    uint32_t mains_millihz;
    uint16_t reasons[8];
    uint16_t stability_permille[8];
    uint16_t uncertainty_permille[8];
    uint32_t noise_nv[8];
    uint32_t low_excitation_nv[8];
    uint8_t enhanced[8];
    /* v3 evidence: fitted != trustworthy, and a DC alarm need not invalidate the AC fit. */
    uint8_t dc_samples[5], fitted_mask, recheck_mask, diagnostic_bias_mask;
    uint8_t group_uncertain, common_mask, quick_valid_mask, observed_mask;
    uint8_t witness_mask[8];
    uint32_t witness_peak_nv[8];
} eeg_acq_impedance_result_t;

typedef struct {
    uint32_t seq;
    uint64_t timestamp_us;
    int32_t channel[EEG_ACQ_CHANNEL_COUNT];
} eeg_acq_sample_t;

typedef struct {
    uint32_t drdy_count;
    uint32_t acquired_count;
    uint32_t missed_drdy;
    uint32_t spi_fail;
    uint32_t ring_drop;
    uint32_t low_level_recovery;
    uint32_t reinit_count;
    uint32_t buffered;
    uint32_t torn_frames;
} eeg_acq_stats_t;

esp_err_t eeg_acq_start(const board_config_t *board);
esp_err_t eeg_acq_pause_ads1299_stream(void);
esp_err_t eeg_acq_resume_ads1299_stream(void);
bool eeg_acq_pop(eeg_acq_sample_t *sample);
void eeg_acq_clear_buffer(void);
void eeg_acq_get_stats(eeg_acq_stats_t *stats);
bool eeg_acq_is_running(void);
uint8_t eeg_acq_get_config_id(void);
eeg_acq_mode_switch_status_t eeg_acq_set_config_id(uint8_t target_config_id);
uint8_t eeg_acq_get_normal_bias_mask(void);
bool eeg_acq_normal_bias_is_verified(void);
bool eeg_acq_is_settling(void);
eeg_acq_bias_switch_status_t eeg_acq_set_normal_bias_mask(uint8_t target_mask);
typedef enum {
    EEG_ACQ_GAIN_SWITCH_OK = 0,
    EEG_ACQ_GAIN_SWITCH_INVALID_REQUEST = 2,
    EEG_ACQ_GAIN_SWITCH_APPLY_FAILED = 4,
    EEG_ACQ_GAIN_SWITCH_RESTORE_FAILED = 5,
    EEG_ACQ_GAIN_SWITCH_INTERNAL_ERROR = 6,
} eeg_acq_gain_switch_status_t;
uint16_t eeg_acq_get_sample_rate(void);
uint16_t eeg_acq_get_normal_sample_rate(void);
uint8_t eeg_acq_get_active_mask(void);
uint8_t eeg_acq_get_normal_channel_mask(void);
uint8_t eeg_acq_get_test_frequency(void);
uint8_t eeg_acq_get_test_amplitude(void);
eeg_acq_gain_switch_status_t eeg_acq_set_acquisition(uint16_t rate, uint8_t mask);
eeg_acq_mode_switch_status_t eeg_acq_set_internal_test(uint8_t frequency, uint8_t amplitude);
uint8_t eeg_acq_get_normal_gain(void);
uint8_t eeg_acq_get_gain(void);
bool eeg_acq_gain_is_verified(void);
eeg_acq_gain_switch_status_t eeg_acq_set_normal_gain(uint8_t target_gain);
esp_err_t eeg_acq_measure_impedance(uint8_t channel_mask,
                                    eeg_acq_impedance_result_t *result);
esp_err_t eeg_acq_measure_impedance_version(uint8_t channel_mask, uint8_t profile, uint8_t version,
                                            eeg_acq_impedance_result_t *result);
esp_err_t eeg_acq_measure_impedance_profile(uint8_t channel_mask, uint8_t profile,
                                            eeg_acq_impedance_result_t *result);

#ifdef __cplusplus
}
#endif
