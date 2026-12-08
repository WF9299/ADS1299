#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define EEG_IMPEDANCE_CHANNELS 8U
#define EEG_IMPEDANCE_FREQUENCY_HZ 31.25
#define EEG_IMPEDANCE_VREF_V 4.5
#define EEG_IMPEDANCE_PGA_GAIN 12.0
#define EEG_IMPEDANCE_CURRENT_A 24.0e-9

typedef struct {
    double in_phase[EEG_IMPEDANCE_CHANNELS];
    double quadrature[EEG_IMPEDANCE_CHANNELS];
    uint32_t sample_count;
    uint8_t clipped_mask;
} eeg_impedance_accumulator_t;

typedef struct {
    double nominal_ohm[EEG_IMPEDANCE_CHANNELS];
    double voltage_peak_v[EEG_IMPEDANCE_CHANNELS];
    uint8_t valid_mask;
    uint8_t clipped_mask;
    uint16_t reasons[EEG_IMPEDANCE_CHANNELS];
    double stability[EEG_IMPEDANCE_CHANNELS];
    double uncertainty[EEG_IMPEDANCE_CHANNELS];
    double noise_v[EEG_IMPEDANCE_CHANNELS];
    double frequency_hz;
    double mains_hz;
} eeg_impedance_result_t;

enum {
    EEG_IMPEDANCE_OPEN = 1U << 0,
    EEG_IMPEDANCE_CLIPPED = 1U << 1,
    EEG_IMPEDANCE_LOW_SIGNAL = 1U << 2,
    EEG_IMPEDANCE_UNSTABLE = 1U << 3,
    EEG_IMPEDANCE_BACKGROUND = 1U << 4,
    EEG_IMPEDANCE_TIMING = 1U << 5,
    EEG_IMPEDANCE_FIT = 1U << 6,
    EEG_IMPEDANCE_MODEL = 1U << 7,
    EEG_IMPEDANCE_ENHANCED = 1U << 8,
    EEG_IMPEDANCE_DC_UNSTABLE = 1U << 9,
};

typedef struct {
    uint64_t timestamp_us;
    int32_t channel[EEG_IMPEDANCE_CHANNELS];
} eeg_impedance_frame_t;

/* Full transaction, including an invalid measurement, returns true. False means
 * invalid arguments or workspace allocation failure, not a valid low impedance. */
bool eeg_impedance_analyze(const eeg_impedance_frame_t *background, uint16_t background_count,
                           const eeg_impedance_frame_t *excited, uint16_t excited_count,
                           uint8_t channel_mask, double current_na,
                           eeg_impedance_result_t *result);

bool eeg_impedance_analyze_observed(const eeg_impedance_frame_t *background, uint16_t background_count,
                           const eeg_impedance_frame_t *excited, uint16_t excited_count,
                           uint8_t channel_mask, uint8_t mains_mask, double current_na,
                           eeg_impedance_result_t *result);

void eeg_impedance_accumulator_reset(eeg_impedance_accumulator_t *accumulator);
void eeg_impedance_accumulator_add(eeg_impedance_accumulator_t *accumulator,
                                   uint64_t timestamp_us,
                                   const int32_t channel[EEG_IMPEDANCE_CHANNELS]);
bool eeg_impedance_calculate(const eeg_impedance_accumulator_t *background,
                             const eeg_impedance_accumulator_t *excited,
                             uint8_t channel_mask,
                             eeg_impedance_result_t *result);

#ifdef __cplusplus
}
#endif
