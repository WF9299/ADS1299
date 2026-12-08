"""Production register transactions, cross-language codec and raw diagnostics."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import numpy as np
from tools.p300_config_control import build_request, parse_result
from tools.p300_common import EegBatch, codes_to_uv
from tools.p300_internal_signal import InternalSignalAnalyzer
from test_p300_bias_hardware import function_body
import test_p300_gain_hardware as gain_tests


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class AcquisitionHardwareTests(unittest.TestCase):
    def test_dc_votes_keep_conversions_running(self):
        root=Path(__file__).resolve().parents[1]
        driver=(root/"components/ads1299/ads1299.c").read_text(encoding="utf8")
        code=(root/"tests/fixtures/bias_hardware_prefix.h").read_text()
        code+='''
typedef struct {uint8_t tested_channel_mask,loff_statp,loff_statn;} ads1299_leadoff_result_t;
static bool s_rdatac=true;static unsigned commands;
static int ads1299_send_cmd(uint8_t command) {assert(command==ADS1299_CMD_SDATAC);++commands;return ESP_OK;}
static int ads1299_read_reg(uint8_t reg,uint8_t *out) {*out=regs[reg];return ESP_OK;}
'''
        code+=function_body(driver,"ads1299_read_leadoff_status")
        code+='''int main(void) {
    regs[ADS1299_REG_LOFF_STATP]=0x81;
    ads1299_leadoff_result_t result;
    for(unsigned i=0;i<5;i++) {
        assert(ads1299_read_leadoff_status(0x3f,&result)==ESP_OK);
        assert(result.loff_statp==1 && result.loff_statn==0);
    }
    assert(commands==5 && !s_rdatac);return 0;
}'''
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"dc.c";path.write_text(code)
            gain_tests.GainHardwareTests().compile_run([path],[root/"components/ads1299/include"])

    def test_actual_rates_masks_readback_failure_rollback_and_diagnostic_restore(self):
        root=Path(__file__).resolve().parents[1]
        driver=(root/"components/ads1299/ads1299.c").read_text(encoding="utf8")
        acq=(root/"components/eeg_acq/eeg_acq.c").read_text(encoding="utf8")
        fixtures=root/"tests/fixtures"
        code=(fixtures/"bias_hardware_prefix.h").read_text()+ (fixtures/"gain_hardware_prefix.h").read_text()
        for name in ("ads1299_rate_config1","ads1299_set_acquisition_config","ads1299_gain_bits",
                     "ads1299_set_gain_verified","ads1299_apply_verified_reference_config_impl",
                     "ads1299_apply_normal_config","ads1299_set_bias_sensp_verified",
                     "ads1299_apply_internal_short_config","ads1299_apply_internal_test_options"):
            code+=function_body(driver,name)
        for name in ("apply_normal_config","apply_diagnostic_config","apply_ads1299_capture_config",
                     "eeg_acq_set_config_id","eeg_acq_set_acquisition","eeg_acq_set_internal_test"):
            code+=function_body(acq,name)
        code+=(fixtures/"gain_impedance_stubs.h").read_text()
        for name in ("apply_impedance_capture_config","impedance_permille","capture_excitation",
                     'capture_impedance_background', 'store_impedance_channel', 'store_impedance_witnesses', 'eeg_acq_measure_impedance_version', "eeg_acq_measure_impedance_profile"):
            code+=function_body(acq,name)
        code+='''
static void reset_case(void) {
    memset(regs,0,sizeof(regs)); s_config.enabled_channel_mask=255; s_config.sample_rate_hz=1000;
    s_normal_channel_mask=255; s_normal_rate=s_capture_rate=1000; s_normal_gain=8;
    s_normal_bias_mask=255; s_config_id=1; s_paused=s_pause_requested=false;
    s_gain_verified=s_normal_bias_verified=true;
    write_fail_reg=read_fail_reg=-1; write_fail_count=read_fail_count=0;
    pause_error=resume_fail_count=0; measure_phase=fail_measure_phase=fail_dc=fail_restore=0;
    fake_open_mask=low_response_case=0; use_dc_script=0; dc_read_index=0;
    assert(apply_normal_config(255)==ESP_OK);
}
int main(void) {
    const uint16_t rates[]={250,500,1000}; const uint8_t masks[]={1,0x3f,0xff};
    for(unsigned i=0;i<3;i++) for(unsigned j=0;j<3;j++) {
        reset_case();
        assert(eeg_acq_set_acquisition(rates[i],masks[j])==0);
        assert(regs[ADS1299_REG_CONFIG1]==ads1299_rate_config1(rates[i]));
        assert(s_normal_rate==rates[i] && s_capture_rate==rates[i]);
        assert(s_normal_channel_mask==masks[j] && s_normal_bias_mask==masks[j]);
        assert(regs[ADS1299_REG_MISC1]==0x20);
        for(unsigned ch=0;ch<8;ch++)
            assert(regs[ADS1299_REG_CH1SET+ch]==((masks[j]&(1U<<ch))?0x40:0xc1));
        assert(eeg_acq_set_config_id(2)==0 && s_capture_rate==1000);
        assert(eeg_acq_set_config_id(1)==0 && s_capture_rate==rates[i]);
        assert(eeg_acq_set_internal_test(0,0)==0 && s_capture_rate==1000);
        assert(regs[ADS1299_REG_CONFIG2]==0xd0);
        assert(eeg_acq_set_config_id(1)==0 && s_capture_rate==rates[i]);
        assert(regs[ADS1299_REG_CONFIG1]==ads1299_rate_config1(rates[i]));
        eeg_acq_impedance_result_t result;
        assert(eeg_acq_measure_impedance_profile(255,0,&result)==ESP_OK);
        assert(result.tested_mask==masks[j] && result.status==0);
        assert(s_capture_rate==rates[i] && s_normal_gain==8 && s_normal_bias_mask==masks[j]);
    }
    reset_case(); assert(eeg_acq_set_acquisition(250,0x3f)==0);
    assert(eeg_acq_set_acquisition(123,1)==2 && eeg_acq_set_acquisition(500,0)==2);
    assert(eeg_acq_set_acquisition(500,0xc0)==2); /* would remove the last BIAS inputs */
    read_fail_reg=ADS1299_REG_CONFIG1; read_fail_count=1;
    assert(eeg_acq_set_acquisition(500,7)==4);
    assert(s_normal_rate==250 && s_normal_channel_mask==0x3f && !s_paused);
    assert(regs[ADS1299_REG_CONFIG1]==0xd6 && s_gain_verified);
    write_fail_reg=ADS1299_REG_CONFIG1; write_fail_count=2;
    assert(eeg_acq_set_acquisition(1000,7)==5);
    assert(s_paused && !s_gain_verified && !s_normal_bias_verified);
    reset_case(); use_dc_script=1;
    dc_script[0]=1;dc_script[1]=0;dc_script[2]=1;dc_script[3]=0;dc_script[4]=0;
    eeg_acq_impedance_result_t result;
    assert(eeg_acq_measure_impedance_profile(255,0,&result)==ESP_OK);
    assert(dc_read_index==5 && !(result.valid_mask&1));
    assert(result.reasons[0]&EEG_IMPEDANCE_DC_UNSTABLE);
    assert(!(result.open_mask&1));
    reset_case(); use_dc_script=1;
    dc_script[0]=dc_script[1]=dc_script[2]=dc_script[3]=1;dc_script[4]=0;
    assert(eeg_acq_measure_impedance_profile(255,0,&result)==ESP_OK);
    assert(result.open_mask&1);
    return 0;
}'''
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"acquisition.c";path.write_text(code)
            gain_tests.GainHardwareTests().compile_run([path],
                [root/"components/ads1299/include",root/"components/eeg_acq/include"])

    def test_c_protocol_matches_python_and_retries_are_session_bound(self):
        root=Path(__file__).resolve().parents[1]
        packet=build_request(123,1,0,250,63,0,777)
        code='''#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "p300_config_control.h"
int main(void) {
uint8_t packet[]={'''+','.join(map(str,packet))+'''};
int64_t offline=0;
assert(!p300_cfg_diagnostic_expired(1,true,false,&offline));
assert(!p300_cfg_diagnostic_expired(9999999,true,false,&offline));
assert(p300_cfg_diagnostic_expired(10000001,true,false,&offline));
assert(!p300_cfg_diagnostic_expired(10000002,true,true,&offline) && !offline);
assert(!p300_cfg_diagnostic_expired(10000003,false,false,&offline) && !offline);
p300_cfg_request_t req; assert(p300_cfg_parse(packet,24,&req)==2);
p300_cfg_state_t state={0}; p300_cfg_result_t actual={.stream_id=777,.flags=1,.rate=1000,
.mask=255,.normal_gain=12,.normal_rate=1000,.normal_mask=255,.normal_bias=255,.config_id=1,.gain=12};
p300_cfg_result_t reply; assert(p300_cfg_handle(&state,&req,true,false,&actual,&reply)==1);
p300_cfg_request_t pending; assert(p300_cfg_take(&state,&pending));
assert(p300_cfg_handle(&state,&req,true,true,&actual,&reply)==2);
actual.stream_id=778;actual.rate=actual.normal_rate=250;actual.mask=actual.normal_mask=63;
actual.request_id=123;actual.operation=1;actual.flags=3;
p300_cfg_complete(&state,&actual);
assert(p300_cfg_handle(&state,&req,true,false,&actual,&reply)==0 && (reply.flags&4));
req.mask=1; assert(!p300_cfg_handle(&state,&req,true,false,&actual,&reply) && reply.status==2);
req.request_id++;req.expected_stream=777;
assert(!p300_cfg_handle(&state,&req,true,false,&actual,&reply) && reply.status==2);
assert(!p300_cfg_handle(&state,&req,false,false,&actual,&reply) && reply.status==3);
uint8_t output[32];p300_cfg_build(&actual,output,32);
for(unsigned i=0;i<32;i++)printf("%02x",output[i]);
packet[10]^=1;assert(p300_cfg_parse(packet,24,&req)==0);
return 0;}'''
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"protocol.c";path.write_text(code)
            binary=Path(temp)/"protocol.exe"
            command=['gcc','-std=c11','-Wall','-Wextra','-Werror',
                '-I'+str(root/'tests/fixtures'),'-I'+str(root/'components/p300_stream/include'),
                str(path),str(root/'components/p300_stream/p300_protocol.c'),
                str(root/'components/p300_stream/p300_config_control.c'),'-lm','-o',str(binary)]
            result=subprocess.run(command,capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            decoded=parse_result(bytes.fromhex(result.stdout),123)
            self.assertEqual((decoded.rate,decoded.mask,decoded.stream_id),(250,63,778))


class InternalSignalTests(unittest.TestCase):
    def test_square_plateau_spikes_cannot_pass_as_clean_signal(self):
        analyzer=InternalSignalAnalyzer()
        analyzer.config=dict(acquisition_verified=True,test_frequency_code=1)
        t=np.arange(8192)/1000
        analyzer.values=np.tile((1875*np.where(np.sin(2*np.pi*1.953125*t)>=0,1,-1))[:,None],(1,8))
        analyzer.values[::20,3]+=3000
        rows=analyzer.snapshot()["rows"]
        self.assertEqual(rows[0]["grade"],"PASS")
        self.assertEqual(rows[3]["grade"],"WARN")

    def test_dc_relative_amplitude_and_clipping_fail_independently(self):
        analyzer=InternalSignalAnalyzer()
        analyzer.config=dict(acquisition_verified=True,test_frequency_code=3,test_amplitude_code=1)
        analyzer.values=np.full((8192,8),-3750.0)
        analyzer.values[:,1]*=2
        analyzer.values[:,2]=375000
        result=analyzer.snapshot()
        self.assertEqual(result["rows"][0]["grade"],"PASS")
        self.assertEqual(result["rows"][1]["grade"],"WARN")
        self.assertTrue(result["rows"][2]["clipped"])
        self.assertEqual(result["rows"][2]["grade"],"WARN")

    def test_square_wave_frequency_units_and_dc_ignore_display_filters(self):
        for frequency,code in ((.9765625,0),(1.953125,1)):
            analyzer=InternalSignalAnalyzer()
            t=np.arange(8200)/1000
            uv=1875*np.where(np.sin(2*np.pi*frequency*t)>=0,1,-1)
            config=dict(sample_rate_hz=1000,pga_gain=12,vref_v=4.5,
                acquisition_verified=True,test_frequency_code=code,test_amplitude_code=0)
            for start in range(0,8200,20):
                codes=np.rint(uv[start:start+20]*12*8388607/4.5e6).astype(np.int32)
                batch=EegBatch(123,3,start,1,np.tile(codes[:,None],(1,8)),np.zeros(20,dtype=np.uint16))
                analyzer.ingest(batch,config)
            result=analyzer.snapshot()
            self.assertTrue(result["ready"])
            self.assertAlmostEqual(result["rows"][0]["frequency"],frequency,places=3)
            self.assertAlmostEqual(result["rows"][0]["pp"],3750,delta=.1)
            self.assertEqual(result["rows"][0]["grade"],"PASS")
            batch=EegBatch(124,3,0,1,np.zeros((20,8),dtype=np.int32),np.zeros(20,dtype=np.uint16))
            analyzer.ingest(batch,config)
            self.assertFalse(analyzer.snapshot()["ready"])

    def test_unverified_and_incomplete_signal_never_pass(self):
        analyzer=InternalSignalAnalyzer()
        self.assertFalse(analyzer.snapshot()["ready"])
        analyzer.values=np.zeros((8192,8))
        analyzer.config={"acquisition_verified":False}
        self.assertFalse(analyzer.snapshot()["ready"])
        analyzer.config={"acquisition_verified":True,"test_frequency_code":3}
        result=analyzer.snapshot()
        self.assertTrue(all(r["grade"]=="WARN" and r["frequency"] is None for r in result["rows"]))
