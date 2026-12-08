#include "eeg_impedance_math.h"

#include <limits.h>
#include <math.h>
#include <string.h>
#include <stdlib.h>
#ifdef ESP_PLATFORM
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#define IMP_YIELD() vTaskDelay(1)
#else
#define IMP_YIELD() ((void)0)
#endif

#define EEG_IMPEDANCE_TWO_PI 6.283185307179586476925286766559
#define EEG_IMPEDANCE_PI 3.1415926535897932384626433832795
#define EEG_IMPEDANCE_PERIOD_US 32000ULL
#define EEG_IMPEDANCE_ADC_POSITIVE_FULL_SCALE 8388607.0

void eeg_impedance_accumulator_reset(eeg_impedance_accumulator_t *accumulator)
{
    if (accumulator != NULL) {
        memset(accumulator, 0, sizeof(*accumulator));
    }
}

void eeg_impedance_accumulator_add(eeg_impedance_accumulator_t *accumulator,
                                   uint64_t timestamp_us,
                                   const int32_t channel[EEG_IMPEDANCE_CHANNELS])
{
    if (accumulator == NULL || channel == NULL || accumulator->sample_count == UINT32_MAX) {
        return;
    }

    const uint64_t phase_us = timestamp_us % EEG_IMPEDANCE_PERIOD_US;
    const double phase = EEG_IMPEDANCE_TWO_PI * (double)phase_us /
                         (double)EEG_IMPEDANCE_PERIOD_US;
    const double cosine = cos(phase);
    const double sine = sin(phase);
    for (uint8_t index = 0; index < EEG_IMPEDANCE_CHANNELS; ++index) {
        const int32_t code = channel[index];
        accumulator->in_phase[index] += (double)code * cosine;
        accumulator->quadrature[index] += (double)code * sine;
        if (code <= -8388608 || code >= 8388607) {
            accumulator->clipped_mask |= (uint8_t)(1U << index);
        }
    }
    accumulator->sample_count++;
}

bool eeg_impedance_calculate(const eeg_impedance_accumulator_t *background,
                             const eeg_impedance_accumulator_t *excited,
                             uint8_t channel_mask,
                             eeg_impedance_result_t *result)
{
    if (background == NULL || excited == NULL || result == NULL || channel_mask == 0U ||
        background->sample_count == 0U || excited->sample_count == 0U) {
        return false;
    }

    memset(result, 0, sizeof(*result));
    result->clipped_mask = (uint8_t)((background->clipped_mask | excited->clipped_mask) &
                                     channel_mask);
    const double code_to_volts = EEG_IMPEDANCE_VREF_V /
                                 (EEG_IMPEDANCE_PGA_GAIN *
                                  EEG_IMPEDANCE_ADC_POSITIVE_FULL_SCALE);
    const double current_fundamental_peak = 4.0 * EEG_IMPEDANCE_CURRENT_A /
                                            EEG_IMPEDANCE_PI;

    for (uint8_t index = 0; index < EEG_IMPEDANCE_CHANNELS; ++index) {
        const uint8_t bit = (uint8_t)(1U << index);
        if ((channel_mask & bit) == 0U) {
            continue;
        }
        if ((result->clipped_mask & bit) != 0U) {
            result->reasons[index] = EEG_IMPEDANCE_CLIPPED;
            continue;
        }

        const double background_i = 2.0 * background->in_phase[index] /
                                    (double)background->sample_count;
        const double background_q = 2.0 * background->quadrature[index] /
                                    (double)background->sample_count;
        const double excited_i = 2.0 * excited->in_phase[index] /
                                 (double)excited->sample_count;
        const double excited_q = 2.0 * excited->quadrature[index] /
                                 (double)excited->sample_count;
        const double code_peak = hypot(excited_i - background_i,
                                       excited_q - background_q);
        const double voltage_peak = code_peak * code_to_volts;
        const double nominal_ohm = voltage_peak / current_fundamental_peak;
        if (!isfinite(voltage_peak) || !isfinite(nominal_ohm) ||
            voltage_peak < 0.0 || nominal_ohm < 0.0) {
            continue;
        }
        result->voltage_peak_v[index] = voltage_peak;
        result->nominal_ohm[index] = nominal_ohm;
        result->valid_mask |= bit;
    }
    return result->valid_mask != 0U;
}

/* Shared design matrix for all eight channels. A small, scaled normal system is
 * inverted with pivoting; ill-conditioned fits are rejected rather than used.
 * Trigonometric recurrences avoid per-sample transcendental calls on the C5. */
#define IMP_COLUMNS 21
#define IMP_AUGMENT (IMP_COLUMNS * 2 + 8)
#define IMP_WINDOW 320U
typedef struct { double period_us, first_us; } imp_clock_t;
typedef struct {
    double i[8], q[8], se[8], rms[8], mains_peak[8];
    uint8_t clipped;
} imp_fit_t;
typedef struct {
    double matrix[IMP_COLUMNS][IMP_AUGMENT];
    double energy[8];
    imp_fit_t fits[6];
    imp_fit_t trial;
} imp_work_t;

static bool imp_clock(const eeg_impedance_frame_t *frames, unsigned count, imp_clock_t *clock)
{
    if (count < 2U) return false;
    double sy = 0.0, sxy = 0.0;
    const double center = ((double)count - 1.0) / 2.0;
    const uint64_t origin = frames[0].timestamp_us;
    for (unsigned n = 0; n < count; ++n) {
        if (frames[n].timestamp_us < origin ||
            (n && frames[n].timestamp_us <= frames[n-1].timestamp_us)) return false;
        const double y = (double)(frames[n].timestamp_us - origin);
        sy += y;
        sxy += ((double)n - center) * y;
    }
    const double sx2 = (double)count * ((double)count * count - 1.0) / 12.0;
    clock->period_us = sxy / sx2;
    clock->first_us = (double)origin + sy / count - center * clock->period_us;
    if (!isfinite(clock->period_us) || clock->period_us < 950.0 || clock->period_us > 1050.0) return false;
    for (unsigned n = 0; n < count; ++n) {
        const double y = (double)(frames[n].timestamp_us - origin);
        const double predicted = clock->first_us - (double)origin + n * clock->period_us;
        if (fabs(y - predicted) > 0.4 * clock->period_us) return false;
        if (n) {
            const double dt = (double)(frames[n].timestamp_us - frames[n-1].timestamp_us);
            if (dt < 0.2 * clock->period_us || dt > 1.8 * clock->period_us) return false;
        }
    }
    return true;
}

static bool imp_fit(const eeg_impedance_frame_t *frames, unsigned count,
                    const imp_clock_t *clock, double origin_us,
                    double target_hz, double mains_hz, unsigned harmonics,
                    imp_fit_t *fit, imp_work_t *work)
{
    const unsigned columns = 5U + 2U * harmonics;
    if (columns > IMP_COLUMNS || count <= columns) return false;
    memset(work->matrix, 0, sizeof(work->matrix));
    memset(work->energy, 0, sizeof(work->energy));
    memset(fit, 0, sizeof(*fit));
    double c[9], s[9], dc[9], ds[9];
    for (unsigned k = 0; k <= harmonics; ++k) {
        const double f = k ? k * mains_hz : target_hz;
        const double phase = EEG_IMPEDANCE_TWO_PI * f * (clock->first_us - origin_us) / 1.0e6;
        const double step = EEG_IMPEDANCE_TWO_PI * f * clock->period_us / 1.0e6;
        c[k] = cos(phase); s[k] = sin(phase); dc[k] = cos(step); ds[k] = sin(step);
    }
    const double scale = EEG_IMPEDANCE_VREF_V /
                         (EEG_IMPEDANCE_PGA_GAIN * EEG_IMPEDANCE_ADC_POSITIVE_FULL_SCALE);
    for (unsigned n = 0; n < count; ++n) {
        const double u = (2.0 * n - ((double)count - 1.0)) / count;
        double basis[IMP_COLUMNS] = {1.0, u, u * u};
        for (unsigned k = 0; k <= harmonics; ++k) {
            basis[3U + 2U*k] = c[k]; basis[4U + 2U*k] = s[k];
        }
        for (unsigned j = 0; j < columns; ++j) {
            for (unsigned k = j; k < columns; ++k) work->matrix[j][k] += basis[j] * basis[k];
        }
        for (unsigned ch = 0; ch < 8U; ++ch) {
            const int32_t code = frames[n].channel[ch];
            if (code <= -8220835 || code >= 8220835) fit->clipped |= (uint8_t)(1U << ch);
            const double v = code * scale;
            work->energy[ch] += v * v;
            for (unsigned j = 0; j < columns; ++j) work->matrix[j][columns + ch] += basis[j] * v;
        }
        for (unsigned k = 0; k <= harmonics; ++k) {
            const double next = c[k]*dc[k] - s[k]*ds[k];
            s[k] = s[k]*dc[k] + c[k]*ds[k]; c[k] = next;
        }
    }
    double rhs[IMP_COLUMNS][8];
    for (unsigned j = 0; j < columns; ++j) {
        for (unsigned k = 0; k < j; ++k) work->matrix[j][k] = work->matrix[k][j];
        for (unsigned ch = 0; ch < 8; ++ch) rhs[j][ch] = work->matrix[j][columns + ch];
        work->matrix[j][columns + 8U + j] = 1.0;
    }
    for (unsigned pivot = 0; pivot < columns; ++pivot) {
        unsigned selected = pivot;
        for (unsigned row = pivot + 1; row < columns; ++row) {
            if (fabs(work->matrix[row][pivot]) > fabs(work->matrix[selected][pivot])) selected = row;
        }
        if (fabs(work->matrix[selected][pivot]) < 1.0e-8 * count) return false;
        if (selected != pivot) {
            for (unsigned k = 0; k < columns*2U + 8U; ++k) {
                const double v = work->matrix[pivot][k];
                work->matrix[pivot][k] = work->matrix[selected][k]; work->matrix[selected][k] = v;
            }
        }
        const double divisor = work->matrix[pivot][pivot];
        for (unsigned k = 0; k < columns*2U + 8U; ++k) work->matrix[pivot][k] /= divisor;
        for (unsigned row = 0; row < columns; ++row) {
            if (row == pivot) continue;
            const double factor = work->matrix[row][pivot];
            for (unsigned k = 0; k < columns*2U + 8U; ++k) work->matrix[row][k] -= factor * work->matrix[pivot][k];
        }
    }
    for (unsigned ch = 0; ch < 8; ++ch) {
        double sse = work->energy[ch];
        for (unsigned j = 0; j < columns; ++j) sse -= work->matrix[j][columns + ch] * rhs[j][ch];
        if (!isfinite(sse)) return false;
        const double variance = fmax(sse / (count - columns), scale * scale / 12.0);
        fit->i[ch] = work->matrix[3][columns + ch];
        fit->q[ch] = work->matrix[4][columns + ch];
        fit->rms[ch] = sqrt(variance);
        const double inverse = fmax(work->matrix[3][columns + 8U + 3U],
                                    work->matrix[4][columns + 8U + 4U]);
        fit->se[ch] = sqrt(fmax(variance * inverse, 0.0));
        fit->mains_peak[ch] = hypot(work->matrix[5][columns + ch], work->matrix[6][columns + ch]);
    }
    return true;
}

static double imp_mains(const eeg_impedance_frame_t *frames, unsigned count,
                        const imp_clock_t *clock, double origin, double target,
                        uint8_t mask, imp_work_t *work)
{
    unsigned chosen = 8U;
    double largest = -1.0;
    if (!imp_fit(frames, count, clock, origin, target, 50.0, 2, &work->trial, work)) return 50.0;
    for (unsigned ch = 0; ch < 8; ++ch) {
        if ((mask & (1U << ch)) && !(work->trial.clipped & (1U << ch)) && work->trial.mains_peak[ch] > largest) {
            largest = work->trial.mains_peak[ch]; chosen = ch;
        }
    }
    if (chosen == 8U || largest < 5.0e-6) return 50.0;
    double best = 50.0;
    for (unsigned pass = 0; pass < 3; ++pass) {
        const double step = pass == 0 ? 0.2 : (pass == 1 ? 0.04 : 0.008);
        const double center = best;
        double cost = HUGE_VAL;
        for (int k = -5; k <= 5; ++k) {
            IMP_YIELD();
            const double f = center + k * step;
            if (f < 49.0 || f > 51.0) continue;
            if (imp_fit(frames, count, clock, origin, target, f, 2, &work->trial, work) &&
                work->trial.rms[chosen] < cost) {
                cost = work->trial.rms[chosen]; best = f;
            }
        }
    }
    return best;
}

static double imp_median(double values[4], unsigned n)
{
    for (unsigned j = 1; j < n; ++j) {
        const double v = values[j]; unsigned k = j;
        while (k && values[k-1] > v) { values[k] = values[k-1]; --k; }
        values[k] = v;
    }
    return n & 1U ? values[n/2] : 0.5 * (values[n/2-1] + values[n/2]);
}

bool eeg_impedance_analyze_observed(const eeg_impedance_frame_t *background, uint16_t background_count,
                           const eeg_impedance_frame_t *excited, uint16_t excited_count,
                           uint8_t channel_mask, uint8_t mains_mask, double current_na,
                           eeg_impedance_result_t *result)
{
    if (!background || !excited || !result || !channel_mask || !mains_mask || (mains_mask & ~channel_mask) ||
        background_count != 640U || excited_count != 1280U ||
        !isfinite(current_na) || (current_na != 6.0 && current_na != 24.0)) return false;
    memset(result, 0, sizeof(*result));
    result->frequency_hz = EEG_IMPEDANCE_FREQUENCY_HZ;
    result->mains_hz = 50.0;
    imp_clock_t bg_clock, ex_clock;
    if (!imp_clock(background, background_count, &bg_clock) ||
        !imp_clock(excited, excited_count, &ex_clock) ||
        fabs(bg_clock.period_us / ex_clock.period_us - 1.0) > 0.005 ||
        excited[0].timestamp_us <= background[background_count-1].timestamp_us) {
        for (unsigned ch=0; ch<8; ++ch) if (channel_mask & (1U<<ch)) result->reasons[ch]=EEG_IMPEDANCE_TIMING;
        return true;
    }
    imp_work_t *work = calloc(1, sizeof(*work));
    if (!work) return false;
    const double origin = (double)background[0].timestamp_us;
    const double target = 1.0e6 / (ex_clock.period_us * 32.0);
    const double mains = imp_mains(excited, excited_count, &ex_clock, origin, target, mains_mask, work);
    result->frequency_hz = target; result->mains_hz = mains;
    bool fits_ok = true;
    for (unsigned win = 0; win < 6; ++win) {
        IMP_YIELD();
        imp_clock_t clock = win < 2 ? bg_clock : ex_clock;
        const unsigned offset = (win < 2 ? win : win-2) * IMP_WINDOW;
        clock.first_us += offset * clock.period_us;
        const eeg_impedance_frame_t *frames = win < 2 ? background + offset : excited + offset;
        if (!imp_fit(frames, IMP_WINDOW, &clock, origin, target, mains, 8, &work->fits[win], work)) fits_ok=false;
        result->clipped_mask |= work->fits[win].clipped & channel_mask;
    }
    const double current_peak = 4.0 * current_na * 1.0e-9 / EEG_IMPEDANCE_PI;
    for (unsigned ch = 0; ch < 8; ++ch) {
        const uint8_t bit = (uint8_t)(1U << ch);
        if (!(channel_mask & bit)) continue;
        if (!fits_ok) { result->reasons[ch] |= EEG_IMPEDANCE_FIT; continue; }
        if (result->clipped_mask & bit) result->reasons[ch] |= EEG_IMPEDANCE_CLIPPED;
        const imp_fit_t *b0=&work->fits[0], *b1=&work->fits[1];
        const double bi=(b0->i[ch]+b1->i[ch])*0.5, bq=(b0->q[ch]+b1->q[ch])*0.5;
        double ri[4], rq[4], amp[4], errors[4], sum_i=0, sum_q=0, noise=0;
        unsigned valid=0;
        for (unsigned win=0; win<4; ++win) {
            const imp_fit_t *fit=&work->fits[win+2];
            ri[win]=fit->i[ch]-bi; rq[win]=fit->q[ch]-bq;
            amp[win]=hypot(ri[win],rq[win]);
            /* Include frequency-grid leakage as model error, not just white-noise SE. */
            const double grid_error=0.008 * fit->mains_peak[ch] / fmax(fabs(mains-target),1.0);
            errors[win]=sqrt(fit->se[ch]*fit->se[ch]+0.25*(b0->se[ch]*b0->se[ch]+b1->se[ch]*b1->se[ch]))+grid_error;
            if (amp[win] > fmax(3.0*errors[win], 1.8e-7)) ++valid;
            sum_i+=ri[win];sum_q+=rq[win];noise+=fit->rms[ch]*fit->rms[ch];
        }
        const double mean_i=sum_i/4,mean_q=sum_q/4;
        double ordered[4]; memcpy(ordered,amp,sizeof(amp));
        const double magnitude=imp_median(ordered,4);
        double scatter=0,max_error=0;
        for(unsigned win=0;win<4;++win) {
            scatter+=(ri[win]-mean_i)*(ri[win]-mean_i)+(rq[win]-mean_q)*(rq[win]-mean_q);
            max_error=fmax(max_error,errors[win]);
        }
        result->voltage_peak_v[ch]=magnitude;
        result->nominal_ohm[ch]=magnitude/current_peak;
        result->noise_v[ch]=sqrt(noise/4);
        result->stability[ch]=sqrt(scatter/4)/fmax(magnitude,1e-15);
        result->uncertainty[ch]=max_error/fmax(magnitude,1e-15);
        if(valid<3 || result->uncertainty[ch]>.20) result->reasons[ch]|=EEG_IMPEDANCE_LOW_SIGNAL;
        if(result->stability[ch]>.15) result->reasons[ch]|=EEG_IMPEDANCE_UNSTABLE;
        if(hypot(b0->i[ch]-b1->i[ch],b0->q[ch]-b1->q[ch]) > fmax(.25*magnitude,4*max_error) ||
           hypot(bi,bq)>.5*magnitude) result->reasons[ch]|=EEG_IMPEDANCE_BACKGROUND;
        if(!isfinite(result->nominal_ohm[ch]) || !isfinite(result->uncertainty[ch])) result->reasons[ch]|=EEG_IMPEDANCE_FIT;
        /* R8 4.7 nF parallel input model becomes ill-conditioned near its limit. */
        if(result->nominal_ohm[ch] >= .9/(EEG_IMPEDANCE_TWO_PI*target*4.7e-9)) result->reasons[ch]|=EEG_IMPEDANCE_MODEL;
        if(result->reasons[ch]==0) result->valid_mask|=bit;
    }
    free(work);
    return true;
}

bool eeg_impedance_analyze(const eeg_impedance_frame_t *background, uint16_t background_count,
                           const eeg_impedance_frame_t *excited, uint16_t excited_count,
                           uint8_t channel_mask, double current_na,
                           eeg_impedance_result_t *result)
{
    return eeg_impedance_analyze_observed(background, background_count, excited, excited_count,
                                          channel_mask, channel_mask, current_na, result);
}
