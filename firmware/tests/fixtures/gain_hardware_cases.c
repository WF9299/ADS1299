static void check_normal(uint8_t gain, uint8_t bias) {
    uint8_t bits;
    assert(ads1299_gain_bits(gain,&bits)==ESP_OK);
    for(int ch=0; ch<8; ++ch) assert(regs[ADS1299_REG_CH1SET+ch]==bits);
    assert(regs[ADS1299_REG_BIAS_SENSP]==bias);
    assert(regs[ADS1299_REG_CONFIG3]==(bias ? 0xec : 0xe8));
    assert(regs[ADS1299_REG_MISC1]==0x20);
    assert(s_normal_gain==gain && s_gain_verified);
}
static void initialize(uint8_t gain, uint8_t bias) {
    write_fail_reg=read_fail_reg=snapshot_fail_reg=-1;
    write_fail_count=read_fail_count=resume_fail_count=pause_error=0;
    s_paused=s_pause_requested=false; s_config_id=EEG_ACQ_CONFIG_NORMAL;
    s_normal_gain=gain; s_normal_bias_mask=bias; s_normal_bias_verified=true;
    s_discard_samples=EEG_ACQ_MODE_SETTLE_SAMPLES;
    assert(apply_ads1299_capture_config()==ESP_OK);
}
int main(void) {
    const uint8_t gains[]={1,2,4,6,8,12,24};
    const uint8_t masks[]={0,0x3f};
    for(unsigned b=0;b<2;++b) for(unsigned g=0;g<7;++g) {
        initialize(12,masks[b]);
        uint8_t bits=255;
        assert(ads1299_gain_bits(gains[g],&bits)==ESP_OK && bits==(g<<4));
        assert(eeg_acq_set_normal_gain(gains[g])==EEG_ACQ_GAIN_SWITCH_OK);
        check_normal(gains[g],masks[b]);
        int previous=resumes;
        assert(eeg_acq_set_normal_gain(gains[g])==EEG_ACQ_GAIN_SWITCH_OK);
        assert(resumes==previous);
        assert(eeg_acq_set_config_id(EEG_ACQ_CONFIG_INTERNAL_SHORT)==EEG_ACQ_MODE_SWITCH_OK);
        for(int ch=0;ch<8;++ch) assert(regs[ADS1299_REG_CH1SET+ch]==0x51);
        assert(s_normal_gain==gains[g]);
        assert(eeg_acq_set_config_id(EEG_ACQ_CONFIG_NORMAL)==EEG_ACQ_MODE_SWITCH_OK);
        check_normal(gains[g],masks[b]);
        /* BIAS apply and failed BIAS rollback both retain the chosen gain. */
        assert(eeg_acq_set_normal_bias_mask(masks[1-b])==EEG_ACQ_BIAS_SWITCH_OK);
        check_normal(gains[g],masks[1-b]);
        write_fail_reg=ADS1299_REG_BIAS_SENSP; write_fail_count=1;
        assert(eeg_acq_set_normal_bias_mask(masks[b])==EEG_ACQ_BIAS_SWITCH_APPLY_FAILED);
        check_normal(gains[g],masks[1-b]);
    }
    initialize(8,0x3f);
    uint8_t before[32];
    for(int ch=0;ch<8;++ch) regs[ADS1299_REG_CH1SET+ch]=0x40|(ch & 7)|((ch & 1)?0x88:0);
    memcpy(before,regs,sizeof(regs));
    assert(ads1299_set_gain_verified(24)==ESP_OK);
    for(int r=0;r<32;++r) {
        if(r>=ADS1299_REG_CH1SET && r<ADS1299_REG_CH1SET+8)
            assert(regs[r]==((before[r]&0x8f)|0x60));
        else assert(regs[r]==before[r]);
    }
    for(int ch=0;ch<8;++ch) {
        for(int phase=0;phase<3;++phase) {
            initialize(8,0x3f);
            if(phase==0) { write_fail_reg=ADS1299_REG_CH1SET+ch; write_fail_count=1; }
            if(phase==1) { read_fail_reg=ADS1299_REG_CH1SET+ch; read_fail_count=1; }
            if(phase==2) snapshot_fail_reg=ADS1299_REG_CH1SET+ch;
            assert(eeg_acq_set_normal_gain(24)==EEG_ACQ_GAIN_SWITCH_APPLY_FAILED);
            check_normal(8,0x3f);
            assert(!s_paused && !s_pause_requested);
        }
    }
    initialize(4,0);
    resume_fail_count=1;
    assert(eeg_acq_set_normal_gain(24)==EEG_ACQ_GAIN_SWITCH_APPLY_FAILED);
    check_normal(4,0);
    initialize(6,0x3f);
    write_fail_reg=ADS1299_REG_CH1SET+3; write_fail_count=10;
    assert(eeg_acq_set_normal_gain(24)==EEG_ACQ_GAIN_SWITCH_RESTORE_FAILED);
    assert(s_normal_gain==6 && !s_gain_verified && !s_normal_bias_verified);
    assert(s_paused && s_pause_requested);
    initialize(8,0x3f);
    pause_error=ESP_ERR_TIMEOUT;
    assert(eeg_acq_set_normal_gain(24)==EEG_ACQ_GAIN_SWITCH_APPLY_FAILED);
    check_normal(8,0x3f);
    uint8_t bits;
    assert(ads1299_gain_bits(3,&bits)==ESP_ERR_INVALID_ARG);
    assert(eeg_acq_set_normal_gain(0)==EEG_ACQ_GAIN_SWITCH_INVALID_REQUEST);
    for(unsigned g=0;g<7;++g) for(unsigned b=0;b<2;++b) for(unsigned profile=0;profile<2;++profile) {
        const int phases=profile ? 6 : 4;
        for(int failure=0;failure<=phases+1;++failure) {
            initialize(gains[g],masks[b]);
            measure_phase=0; fail_measure_phase=failure; fail_dc=(failure==phases+1);
            eeg_acq_impedance_result_t measured;
            assert(eeg_acq_measure_impedance_profile(0x3f,profile,&measured)==ESP_OK);
            assert(measured.status==(failure==0 ? EEG_ACQ_IMPEDANCE_STATUS_OK :
                (fail_dc ? EEG_ACQ_IMPEDANCE_STATUS_CONFIG_FAILED : EEG_ACQ_IMPEDANCE_STATUS_SAMPLE_TIMEOUT)));
            check_normal(gains[g],masks[b]);
            assert(!s_paused && !s_pause_requested);
        }
    }
    for(int low_case=0;low_case<5;++low_case) {
        initialize(2,0x3f);measure_phase=fail_measure_phase=fail_dc=0;low_response_case=low_case;
        eeg_acq_impedance_result_t measured;
        assert(eeg_acq_measure_impedance_profile(0x3f,1,&measured)==ESP_OK);
        assert(measured.enhanced[0]==(low_case==1 ? 2 : low_case==2 ? 3 : 1));
        assert(measured.valid_mask==(low_case==2 ? 0 : 0x3f));
        assert((measured.reasons[0]&256)==(low_case==2 ? 256 : 0));
        check_normal(2,0x3f);
    }
    initialize(2,0x3f);fake_open_mask=0xff;low_response_case=0;
    eeg_acq_impedance_result_t measured;
    assert(eeg_acq_measure_impedance_profile(0x3f,0,&measured)==ESP_OK);
    assert(measured.status==0 && measured.valid_mask==0 && measured.open_mask==0x3f);
    assert(measured.reasons[0]&1);check_normal(2,0x3f);
    /* v3: only the suspect channel is driven in the second pass; retain its
     * valid AC even when DC disagrees. Observe all enabled channels. */
    initialize(4,0x3f);measure_phase=drive_writes=0;fake_open_mask=4;low_response_case=0;
    assert(eeg_acq_measure_impedance_version(0x3f,0,3,&measured)==ESP_OK);
    assert(measured.status==0 && measured.valid_mask==0x3f && measured.open_mask==4);
    assert(measured.fitted_mask==0x3f && measured.quick_valid_mask==0x3b && measured.recheck_mask==4);
    assert(measured.dc_samples[4]==4 && measured.reasons[2]==1 && measured.nominal_ohm[2]==10000);
    assert(!measured.group_uncertain && !measured.common_mask && drive_writes==2);
    assert(drive_history[0]==0x3b && drive_history[1]==4);check_normal(4,0x3f);
    /* A single-finger-like common response is present in bystanders. */
    synthetic_witnesses=0xff; drive_writes=0;
    assert(eeg_acq_measure_impedance_version(0xff,0,3,&measured)==ESP_OK);
    assert(measured.common_mask==4 && measured.witness_mask[2]==0xfb && measured.witness_peak_nv[2]>0);
    synthetic_witnesses=0;drive_writes=0;fake_open_mask=0xff;
    assert(eeg_acq_measure_impedance_version(0xff,0,3,&measured)==ESP_OK);
    assert(measured.group_uncertain && measured.quick_valid_mask==0 && measured.recheck_mask==255);
    assert(drive_writes==8 && measured.valid_mask==255 && measured.open_mask==255);
    for (unsigned ch=0;ch<8;++ch) assert(drive_history[ch]==(1<<ch));
    /* Failure during recheck, not just during fast scan: no valid values leak out. */
    initialize(6,0);fake_open_mask=4;drive_writes=measure_phase=0;fail_measure_phase=7;
    assert(eeg_acq_measure_impedance_version(255,0,3,&measured)==ESP_OK);
    assert(measured.status==EEG_ACQ_IMPEDANCE_STATUS_SAMPLE_TIMEOUT && !measured.valid_mask);
    assert(measured.nominal_ohm[0]==UINT32_MAX && !(measured.flags&2));check_normal(6,0);
    fail_measure_phase=measure_phase=drive_writes=0;
    assert(eeg_acq_measure_impedance_version(255,0,3,&measured)==ESP_OK);
    assert(measured.group_uncertain && measured.diagnostic_bias_mask==0);check_normal(6,0);
    fail_restore=1;
    assert(eeg_acq_measure_impedance_version(255,0,3,&measured)==ESP_OK);
    assert(measured.status==6 && measured.valid_mask==0 && measured.nominal_ohm[2]==UINT32_MAX);
    initialize(2,0x3f);fake_open_mask=0;fail_restore=1;
    assert(eeg_acq_measure_impedance_profile(0x3f,0,&measured)==ESP_OK);
    assert(measured.status==6 && measured.valid_mask==0 && measured.nominal_ohm[0]==UINT32_MAX);
    puts("PASS: gain/BIAS restoration, capture failures, open inputs, enhanced states and failed restore");
    return 0;
}
