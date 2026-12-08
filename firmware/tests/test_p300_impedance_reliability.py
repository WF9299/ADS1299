"""Quality protocol, common grading, real UI and firmware request idempotence."""
import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.p300_common import crc32c
from tools.p300_impedance import (ImpedanceResultData, ImpedanceStatus, ImpedanceFlags,
    ImpedanceCalibration, ImpedanceClient, ImpedanceProtocolError, build_impedance_request,
    parse_impedance_result, build_impedance_report)
from tools.p300_impedance_quality import assess_impedance
from tools.p300_bias import recommend_bias_mask
from tools import p300_monitor


def result(**kw):
    base = ImpedanceResultData(123, ImpedanceStatus.OK, 255, 128, ImpedanceFlags(15),
        3000, 1280, (9000, 14989, 34980, 51930, 100000, 34980, None, None),
        (275000,)*8, version=2, valid_mask=63, clipped_mask=64,
        reasons=(0,0,0,0,0,0,2,1), stability=(.01,)*8, uncertainty=(.01,)*8,
        noise_nv=(100,)*8)
    return replace(base, **kw)


class ContactGradingTests(unittest.TestCase):
    def test_good_critical_open_clipping_and_legacy_are_consistent(self):
        r=result();cal=ImpedanceCalibration.default()
        states=[assess_impedance(r,cal,ch).state for ch in range(8)]
        self.assertEqual(states, ['良好','临界','可用','临界','偏高','可用','不可信','开路'])
        self.assertEqual(recommend_bias_mask(r,cal),0x27)
        report=build_impedance_report(r,cal)
        self.assertEqual([ch['state'] for ch in report['channels']],states)
        self.assertIsNone(report['channels'][6]['display_ohm'])
        self.assertEqual(report['channels'][0]['display_ohm'],assess_impedance(r,cal,0).value_ohm)
        json.dumps(report,allow_nan=False)
        self.assertEqual(recommend_bias_mask(replace(r,version=1,flags=ImpedanceFlags(7)),cal),0)
        self.assertEqual(assess_impedance(replace(r,version=1),cal,0).state,'削顶')

    def test_zero_clamp_uncertainty_and_enhanced_do_not_fabricate_good(self):
        cal=ImpedanceCalibration.default()
        r=result(nominal_ohm=(4000,)*8)
        self.assertEqual(assess_impedance(r,cal,0).state,'低于分辨限')
        self.assertEqual(recommend_bias_mask(r,cal),0)
        for r in (result(stability=(.16,)*8),result(uncertainty=(.21,)*8),result(profile=1,enhanced=(3,)*8)):
            self.assertFalse(assess_impedance(r,cal,0).reliable)
        self.assertIn('未完成',assess_impedance(result(profile=1,enhanced=(2,)*8),cal,0).reason)
        self.assertFalse(any(ch.calibrated for ch in cal.channels))


@unittest.skipIf(p300_monitor.QtWidgets is None,'Qt required')
class ContactGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=p300_monitor.QtWidgets.QApplication.instance() or p300_monitor.QtWidgets.QApplication([])
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.w=p300_monitor.MonitorWindow('127.0.0.1',0,auto_start=False,
            calibration_path=Path(self.tmp.name)/'cal.json',http_settings_path=Path(self.tmp.name)/'http.json')
        self.w.connected=self.w.has_valid_eeg=True;self.w.peer_ip='TEST'
    def tearDown(self):
        self.w.impedance_client=None; self.w.writer=self.w.http_sender=None
        self.w.close();self.app.processEvents();self.tmp.cleanup()
    def test_live_page_uses_raw_eeg_and_does_not_send_a_measurement(self):
        import numpy as np
        w = self.w
        rate = 250
        config = dict(sample_rate_hz=rate, pga_gain=12, vref_v=4.5, active_channel_mask=0x01)
        t = np.arange(rate)/rate
        codes = np.rint((1200 + 100*np.cos(2*np.pi*50*t))/(4.5e6/(12*8_388_607))).astype(np.int32)
        w.force_markers_enabled = True
        w.contact_tabs.setCurrentIndex(0)
        with patch.object(p300_monitor, "ImpedanceClient") as client:
            for start in range(0, rate, 20):
                values = np.tile(codes[start:start+20, None], (1,8))
                batch = p300_monitor.EegBatch(1, 1, start, 1_000_000 + start*4000,
                                               values, np.zeros(len(values), dtype=np.uint8))
                w.events.put(("batch", config, batch))
            w._drain_events()
            w._refresh_live_contact()
            self.assertAlmostEqual(float(w.live_contact_table.item(0,1).text()), 3, places=2)
            self.assertAlmostEqual(float(w.live_contact_table.item(0,2).text()), 100, places=1)
            self.assertEqual(w.live_contact_table.item(1,4).text(), "通道关闭")
            self.assertIsNone(w.last_impedance_result)
            client.assert_not_called()
        w._set_impedance_active(True)
        self.assertIn("诊断", w.live_contact_status.text())
        self.assertEqual(w.live_contact_table.item(0,1).text(), "—")
        w._set_impedance_active(False)
        self.assertIn("等待", w.live_contact_status.text())

    def test_capability_negotiation_and_outputs_interlock(self):
        self.w._apply_stream_config(dict(impedance_quality_version=2));self.w._update_impedance_button()
        self.assertTrue(self.w.impedance_enhanced.isEnabled())
        self.w.impedance_enhanced.setChecked(True)
        with patch.object(p300_monitor,'ImpedanceClient') as client:
            client.return_value.start.return_value=123
            self.w._start_impedance()
            self.assertEqual(client.call_args.kwargs['version'],2)
            self.assertEqual(client.call_args.kwargs['profile'],1)
            self.w._set_impedance_active(False)
            self.w._apply_stream_config(dict(impedance_quality_version=2,impedance_evidence_version=3))
            self.w._start_impedance()
            self.assertEqual(client.call_args.kwargs['version'],3)
            self.assertGreater(client.call_args.kwargs['timeout_s'],30)
            self.w._set_impedance_active(False)
            self.w._apply_stream_config({});self.w._update_impedance_button()
            self.assertFalse(self.w.impedance_enhanced.isEnabled())
            self.w._start_impedance()
            self.assertEqual(client.call_args.kwargs['version'],1)
            self.w._set_impedance_active(False)
            client.reset_mock();self.w.writer=object()
            self.w._start_impedance();client.assert_not_called()
    def test_v3_display_guard_at_model_limit_and_incomplete_dc(self):
        near_limit = result(version=3, tested_mask=3, valid_mask=3, open_mask=1,
            clipped_mask=0, reasons=(1,0,0,0,0,0,0,0),
            nominal_ohm=(940000,10000,None,None,None,None,None,None),
            dc_samples=(1,)*5, recheck_mask=1, diagnostic_bias_mask=2)
        self.w._handle_impedance_result(near_limit)
        self.assertEqual(self.w.impedance_table.item(0,1).text(), "疑似高阻/脱落")
        self.assertIn("DC 5/5", self.w.impedance_table.item(0,1).toolTip())
        failed = replace(near_limit, status=ImpedanceStatus.CONFIG_FAILED, flags=ImpedanceFlags(0))
        self.w._handle_impedance_result(failed)
        self.assertIn("DC 未完成", self.w.impedance_table.item(0,1).toolTip())
        report = build_impedance_report(failed, self.w.calibration)
        self.assertIsNone(report['channels'][0]['dc_votes'])
        self.assertIsNone(report['channels'][0]['dc_alarm'])

    def test_shared_assessment_trend_duplicates_and_config_boundary(self):
        self.w._handle_impedance_result(result())
        self.assertEqual(self.w.impedance_table.item(0,1).text(),'良好')
        self.assertEqual(self.w.impedance_table.item(6,1).text(),'不可信')
        self.assertEqual(self.w.impedance_table.item(6,2).text(),'--')
        self.assertEqual(self.w.impedance_table.item(0,8).text(),'--')
        self.w._handle_impedance_result(result(request_id=124,nominal_ohm=(9500,)*8))
        trend=self.w.impedance_table.item(0,8).text()
        self.assertTrue(trend.startswith('+'))
        self.w._handle_impedance_result(result(request_id=124,nominal_ohm=(9500,)*8))
        self.assertEqual(self.w.impedance_table.item(0,8).text(),trend)
        self.w.bias_actual_mask=0x3f
        self.w._handle_impedance_result(result(request_id=125))
        self.assertEqual(self.w.impedance_table.item(0,8).text(),'--')
        self.assertTrue(self.w.calibration_group.isHidden())


def function(source,name):
    match=re.search(r'^(?:static )?[\w]+\s+'+name+r'\([^;]+?\)\s*\{',source,re.M)
    if not match: raise AssertionError(name)
    end=source.index('{',match.start())+1;depth=1
    while depth:
        depth+=(source[end]=='{')-(source[end]=='}');end+=1
    return source[match.start():end]+'\n'


@unittest.skipUnless(shutil.which('gcc'),'gcc required')
class ContactProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();folder=Path(cls.tmp.name)
        source=folder/'quality.c'
        source.write_text('''#include "p300_protocol.h"
#include <string.h>
int parse(const uint8_t *p) {
    p300_impedance_request_t r={0};
    int s=p300_parse_impedance_request(p,16,&r);
    return s==P300_IMPEDANCE_PARSE_OK ? r.version*100+r.profile*10+r.channel_mask : -1;
}
int build(uint8_t profile,uint8_t *p) {
    p300_impedance_result_t r={.request_id=123,.version=2,.profile=profile,
      .tested_mask=255,.open_mask=128,.clipped_mask=64,.valid_mask=63,.flags=15,
      .sample_count=1280,.duration_ms=3000,.frequency_millihz=31250,.mains_millihz=49960};
    for(int ch=0;ch<8;++ch) {
      r.nominal_ohm[ch]=ch<6 ? 9000U+(unsigned)ch*1000U : UINT32_MAX;
      r.excitation_nv_peak[ch]=275000; r.stability_permille[ch]=10;
      r.uncertainty_permille[ch]=20; r.noise_nv[ch]=100;
      r.low_excitation_nv[ch]=profile ? 68750 : UINT32_MAX;
      r.enhanced[ch]=profile && ch<6 ? 1 : 0;
    }
    r.reasons[6]=2;r.reasons[7]=1;
    return p300_build_impedance_result(&r,p,216);
}
int build_v3(uint8_t alarms,uint8_t bias,uint8_t common,uint32_t ch3_ohm,uint8_t *p) {
    p300_impedance_result_t r={.request_id=123,.version=3,.tested_mask=255,.observed_mask=255,
        .flags=7,.valid_mask=255,.fitted_mask=255,.recheck_mask=alarms,.quick_valid_mask=(uint8_t)~alarms,
        .diagnostic_bias_mask=bias,.open_mask=alarms,.group_uncertain=!bias || alarms==255,
        .sample_count=1280,.frequency_millihz=31250,.mains_millihz=50000,.common_mask=common};
    memset(r.dc_samples, alarms, 5);
    for (int i=0;i<8;++i) { r.nominal_ohm[i]=i==2 ? ch3_ohm : 9000;
        r.excitation_nv_peak[i]=275000; r.reasons[i]=!!(alarms&(1<<i));
        r.witness_peak_nv[i]=UINT32_MAX; }
    if(common==4) {r.witness_mask[2]=2;r.witness_peak_nv[2]=280000;}
    return p300_build_impedance_result(&r,p,268);
}

''')
        cls.includes=['-I'+str(ROOT/'components/p300_stream/include'),'-I'+str(ROOT/'tests/fixtures')]
        target=folder/'quality.dll'
        built=subprocess.run(['gcc','-std=c11','-Wall','-Wextra','-Werror','-shared',*cls.includes,
            str(source),str(ROOT/'components/p300_stream/p300_protocol.c'),'-o',str(target)],capture_output=True,text=True)
        if built.returncode: raise AssertionError(built.stderr)
        cls.dll=ctypes.CDLL(str(target))
    @classmethod
    def tearDownClass(cls):
        import _ctypes
        _ctypes.FreeLibrary(cls.dll._handle);cls.tmp.cleanup()
    def packet(self,profile=0):
        packet=ctypes.create_string_buffer(216)
        self.assertEqual(self.dll.build(profile,packet),216)
        return packet.raw
    def test_c_python_v3_dc_ac_conflict_and_faults(self):
        cal=ImpedanceCalibration.default()
        self.assertEqual(self.dll.parse(build_impedance_request(123,63,version=3,profile=1)),373)
        def decode(alarms,bias=63,common=0,ch3=9000):
            out=ctypes.create_string_buffer(268)
            self.assertEqual(self.dll.build_v3(alarms,bias,common,ch3,out),268)
            return parse_impedance_result(out.raw,123)
        r=decode(4)
        self.assertEqual(assess_impedance(r,cal,2).state,'DC告警，AC可测')
        self.assertGreater(assess_impedance(r,cal,2).value_ohm,0)
        self.assertEqual(recommend_bias_mask(r,cal),0xfb)
        self.assertEqual(assess_impedance(decode(4,ch3=120000),cal,2).state,'疑似高阻/脱落')
        self.assertEqual(assess_impedance(decode(4,common=4),cal,2).state,'共同响应')
        for unknown in (decode(255),decode(0,bias=0)):
            self.assertEqual(assess_impedance(unknown,cal,0).state,'整体不可判')
            self.assertEqual(recommend_bias_mask(unknown,cal),0)
        report=build_impedance_report(r,cal)
        self.assertIsNone(report['channels'][2]['open'])
        self.assertEqual(report['channels'][2]['dc_votes'],5)
        self.assertTrue(report['channels'][2]['ac_valid'])
        raw=ctypes.create_string_buffer(268);self.dll.build_v3(4,63,0,9000,raw)
        for byte in (217,218,223):
            data=bytearray(raw.raw);data[byte]^=255
            data[-4:]=struct.pack('>I',crc32c(data[:-4]))
            with self.assertRaises(ImpedanceProtocolError):parse_impedance_result(data,123)

    def test_c_python_v2_golden_and_request_validation(self):
        for profile in (0,1):
            request=build_impedance_request(123,63,version=2,profile=profile)
            self.assertEqual(self.dll.parse(request),263+profile*10)
            r=parse_impedance_result(self.packet(profile),123)
            self.assertEqual((r.version,r.profile,r.valid_mask,r.clipped_mask),(2,profile,63,64))
            self.assertEqual(r.mains_hz,49.96)
            client=ImpedanceClient('unused',version=2,profile=profile,exchange=lambda *a:self.packet(profile))
            self.assertEqual(client.measure(request_id=123).version,2)
        self.assertEqual(self.dll.parse(build_impedance_request(123,63)),163)
        request=bytearray(build_impedance_request(123,63,version=2));request[10]=1
        request[-4:]=struct.pack('>I',crc32c(request[:-4]));self.assertEqual(self.dll.parse(bytes(request)),-1)
    def test_bad_crc_masks_diagnostics_and_version_mismatch_are_rejected(self):
        for offset,value in ((88,255),(90,1),(92,1),(108,255),(204,3)):
            packet=bytearray(self.packet(1));packet[offset]=value
            packet[-4:]=struct.pack('>I',crc32c(packet[:-4]))
            with self.assertRaises(ImpedanceProtocolError):parse_impedance_result(packet)
        packet=bytearray(self.packet());packet[-1]^=1
        with self.assertRaises(ImpedanceProtocolError):parse_impedance_result(packet)
        client=ImpedanceClient('unused',exchange=lambda *a:self.packet())
        with self.assertRaises(ImpedanceProtocolError):client.measure(request_id=123)
    def test_production_handler_retries_cache_failure_and_parameter_collision(self):
        source=(ROOT/'components/p300_stream/p300_stream.c').read_text()
        code='''#include "p300_protocol.h"
#include <assert.h>
#include <string.h>
#define portENTER_CRITICAL(x) ((void)0)
#define portEXIT_CRITICAL(x) ((void)0)
#define EEG_ACQ_CONFIG_NORMAL 1
typedef int socklen_t;
struct sockaddr_in {int port;};
typedef struct {bool active,pending;p300_impedance_request_t request;
    int64_t received_us;struct sockaddr_in source;socklen_t source_len;} pending_impedance_t;
static pending_impedance_t s_impedance;
static struct {bool pending,active;} s_cfg_state;
static p300_impedance_result_t s_impedance_cache;
static p300_impedance_request_t s_impedance_cache_request;
static bool s_impedance_cache_valid,s_ads_fault,s_fault_recovery_exhausted;
static struct {bool active,pending;} s_self_test,s_bias_state,s_gain_state,s_tx_control_state;
static struct {int impedance_requests,impedance_active,impedance_runs;} s_stats;
static int sent;static bool was_cached;static p300_impedance_result_t reply;
static int64_t esp_timer_get_time(void){return 1;}
static bool eeg_acq_is_settling(void){return false;}
static int eeg_acq_get_config_id(void){return 1;}
static void send_impedance_result(const struct sockaddr_in *a,socklen_t n,
    const p300_impedance_result_t *r,bool cached){(void)a;(void)n;sent++;reply=*r;was_cached=cached;}
'''
        for name in ('impedance_status_result','handle_impedance_request','complete_impedance_request'):
            code+=function(source,name)
        code+='''int main(void){
    uint8_t p[16]={0xa5,0x51,2,6,0,0,0,123,0x3f,0,0,0};
    struct sockaddr_in a={1};
    for(int scenario=0;scenario<5;scenario++){
      uint32_t c=p300_crc32c(p,12);p[12]=c>>24;p[13]=c>>16;p[14]=c>>8;p[15]=c;
      handle_impedance_request(p,16,&a,sizeof(a));
      if(scenario==0){assert(s_impedance.pending && sent==0);}
      if(scenario==1){
        assert(sent==0); /* Same pending request, no duplicate capture. */
        pending_impedance_t run=s_impedance;run.active=true;
        p300_impedance_result_t failed={.request_id=123,.version=2,.tested_mask=0,.status=7};
        complete_impedance_request(&run,&failed);s_impedance.pending=false;
        assert(sent==1 && s_stats.impedance_runs==1);
      }
      if(scenario==2){assert(sent==2 && was_cached && reply.status==7);p[9]=1;}
      if(scenario==3){assert(sent==3 && !was_cached && reply.status==2);p[9]=0;p[8]=1;}
      if(scenario==4){assert(sent==4 && reply.status==2 && s_stats.impedance_runs==1);}
    }
    return 0;
}'''
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'state.c';p.write_text(code);exe=Path(folder)/'state.exe'
            built=subprocess.run(['gcc','-std=c11','-Wall','-Wextra','-Werror',*self.includes,
                str(p),str(ROOT/'components/p300_stream/p300_protocol.c'),'-o',str(exe)],capture_output=True,text=True)
            self.assertEqual(built.returncode,0,built.stderr)
            done=subprocess.run([str(exe)],capture_output=True,text=True)
            self.assertEqual(done.returncode,0,done.stderr)
