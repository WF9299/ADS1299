/* IO and measurement timing only. Compile the production impedance transaction
 * below and assert its register gain at every measurement phase. */
#include <stdlib.h>
#include <math.h>
#include "eeg_impedance_math.h"
#define ESP_ERR_NO_MEM -5
#define P300_SAMPLE_RATE_HZ 1000
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_INTERNAL 2
#define MALLOC_CAP_8BIT 4
static void *heap_caps_calloc(size_t n, size_t s, int caps) { (void)caps; return calloc(n,s); }
#define EEG_ACQ_CHANNEL_COUNT 8
#define P300_IMPEDANCE_DC_SETTLE_MS 1
#define P300_IMPEDANCE_BACKGROUND_SAMPLES 1000
#define P300_IMPEDANCE_SETTLE_SAMPLES 200
#define P300_IMPEDANCE_MEASURE_SAMPLES 1000
enum { EEG_ACQ_IMPEDANCE_STATUS_OK=0, EEG_ACQ_IMPEDANCE_STATUS_BUSY=1,
       EEG_ACQ_IMPEDANCE_STATUS_INVALID_REQUEST=2, EEG_ACQ_IMPEDANCE_STATUS_PAUSE_TIMEOUT=3,
       EEG_ACQ_IMPEDANCE_STATUS_CONFIG_FAILED=4, EEG_ACQ_IMPEDANCE_STATUS_SAMPLE_TIMEOUT=5,
       EEG_ACQ_IMPEDANCE_STATUS_RESTORE_FAILED=6, EEG_ACQ_IMPEDANCE_STATUS_INTERNAL_ERROR=7 };
enum { EEG_ACQ_IMPEDANCE_FLAG_DC_VALID=1, EEG_ACQ_IMPEDANCE_FLAG_AC_VALID=2,
       EEG_ACQ_IMPEDANCE_FLAG_BACKGROUND_SUBTRACTED=4, EEG_ACQ_IMPEDANCE_FLAG_CLIPPED=8 };
typedef struct {
    int status;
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
typedef struct { uint8_t tested_channel_mask,loff_statp,loff_statn; } ads1299_leadoff_result_t;
static int use_dc_script, dc_read_index;
static uint8_t dc_script[5];
static unsigned drive_writes;
static uint8_t drive_history[32], synthetic_witnesses;
static int measure_phase, fail_measure_phase, fail_dc, fake_open_mask, low_response_case, fail_restore;
static int64_t esp_timer_get_time(void) { return 1000; }
static void assert_diagnostic_gain(void) {
    for(int ch=0;ch<8;++ch) assert((regs[ADS1299_REG_CH1SET+ch]&0x70)==0x50);
}
static esp_err_t ads1299_start_continuous(void) { return ESP_OK; }
static esp_err_t ads1299_configure_leadoff_dc(uint8_t m) {
    (void)m; assert_diagnostic_gain(); return fail_dc ? ESP_FAIL : ESP_OK;
}
static esp_err_t ads1299_configure_leadoff_ac_current(uint8_t m, uint8_t current) {
    if (drive_writes < 32) drive_history[drive_writes++]=m;
    assert(current==6 || current==24); assert_diagnostic_gain(); return ESP_OK;
}
static esp_err_t ads1299_read_leadoff_status(uint8_t m,ads1299_leadoff_result_t *r) {
    r->tested_channel_mask=m; r->loff_statp=(use_dc_script ? dc_script[dc_read_index++%5] : fake_open_mask) & m; return ESP_OK;
}
static esp_err_t begin_measurement_capture(void) { assert_diagnostic_gain(); return ESP_OK; }
static esp_err_t end_measurement_capture(void) { return ESP_OK; }
static esp_err_t capture_measurement_frames(unsigned n,eeg_impedance_frame_t *a) {
    (void)n; (void)a; assert_diagnostic_gain(); ++measure_phase;
    return measure_phase==fail_measure_phase ? ESP_FAIL : ESP_OK;
}
bool eeg_impedance_analyze(const eeg_impedance_frame_t *a,uint16_t na,
    const eeg_impedance_frame_t *b,uint16_t nb,uint8_t m,double current,eeg_impedance_result_t *r) {
    (void)a; (void)b; assert(na==640 && nb==1280);
    memset(r,0,sizeof(*r)); r->valid_mask=m; r->frequency_hz=31.25; r->mains_hz=50;
    for(int ch=0;ch<8;++ch) {r->voltage_peak_v[ch]=current*1e-5; r->nominal_ohm[ch]=10000;}
    if(current==6 && low_response_case==1) r->valid_mask=0;
    if(current==6 && low_response_case==2) for(int ch=0;ch<8;++ch) r->voltage_peak_v[ch]*=4;
    if(current==6 && low_response_case==3) for(int ch=0;ch<8;++ch) r->voltage_peak_v[ch]*=2.0/3.0;
    if(current==6 && low_response_case==4) for(int ch=0;ch<8;++ch) r->voltage_peak_v[ch]*=1.5;
    return true;
}
bool eeg_impedance_analyze_observed(const eeg_impedance_frame_t *a,uint16_t na,
    const eeg_impedance_frame_t *b,uint16_t nb,uint8_t observed,uint8_t mains,double current,eeg_impedance_result_t *r) {
    assert(mains && !(mains & ~observed));
    uint8_t measured=(synthetic_witnesses|drive_history[drive_writes-1]) & observed;
    return eeg_impedance_analyze(a,na,b,nb,measured,current,r);
}
static uint32_t impedance_u32(double value,bool *clipped) { (void)clipped; return (uint32_t)value; }
static esp_err_t eeg_acq_resume_ads1299_stream(void) {
    if(fail_restore) return ESP_FAIL;
    esp_err_t err=apply_ads1299_capture_config();
    if(err!=ESP_OK) return err;
    return resume_after_mode_config();
}
