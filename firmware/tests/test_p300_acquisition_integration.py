"""Real local transports, downstream masks and diagnostic/EEG isolation."""
import json
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
import queue
import socket
import struct
import tempfile
import threading
import unittest
from unittest import mock
import numpy as np

from tools.p300_common import EegBatch, batch_to_record, crc32c, encode_eeg_batch, decode_eeg_batch
from tools.p300_config_control import ConfigClient, ConfigResult, build_request, parse_result
from tools.p300_serial import SerialSession
from tools.p300_serial_protocol import SerialParser, CONTROL, CONTROL_REPLY, CONFIG
from tools.p300_http_push import HttpPacketAggregator, HttpPushSettings, map_http_channels
from tools.p300_display_reference import DisplayReferenceProcessor, ReferenceMode
from tools.p300_signal_quality import SignalQualityAnalyzer, DisplaySignalQualityAnalyzer, QualityGrade
from tools import p300_monitor as monitor
from ssvep_realtime_test.receiver import validate_packet
from test_p300_dual_transport import FakePort


def metadata(rate=1000, mask=255, stream=100, config_id=1):
    return dict(sample_rate_hz=rate,active_channel_mask=mask,stream_id=stream,config_id=config_id,
        normal_sample_rate_hz=250,normal_channel_mask=63,normal_pga_gain=2,pga_gain=2 if config_id==1 else 12,
        acquisition_control=True,internal_signal_control=True,acquisition_verified=True,
        gain_control=True,gain_verified=True,vref_v=4.5,test_frequency_code=1,test_amplitude_code=0)


def response(rid, op=1, rate=250, mask=63, stream=101, mode=0, amplitude=0):
    prefix=struct.pack(">2sBBI4BHBBIH6B",b"\xa5\x51",1,19,rid,0,op,mode,1,rate,mask,2,stream,
        250,63,63,3 if mode else 1,12 if mode else 2,amplitude,0)
    return prefix+struct.pack(">I",crc32c(prefix))


def batch(stream=100, seq=0, config_id=1, rate=1000):
    return EegBatch(stream,config_id,seq,1800000000000000+seq*1000000//rate,
        np.tile(np.arange(8,dtype=np.int32),(20,1)),np.zeros(20,dtype=np.uint16))


class ConfigPort(FakePort):
    rate,mask=1000,255

    def config(self):
        self.reply(CONFIG,0,json.dumps(metadata(self.rate,self.mask,self.stream_id,self.config_id)).encode())

    def write(self,data):
        frames=SerialParser().feed(data)
        if len(frames)==1 and frames[0].kind==CONTROL and frames[0].payload[3]==18:
            frame=frames[0];p=frame.payload;op=p[8];mode=p[9]
            if op:
                self.rate=int.from_bytes(p[10:12],"big");self.mask=p[12]
                self.config_id=3 if mode else 1;self.stream_id+=1
            self.reply(CONTROL_REPLY,frame.request_id,response(frame.request_id,op,self.rate,self.mask,
                self.stream_id,mode,p[13]))
            if op:self.config()
            return len(data)
        return super().write(data)


class ConfigurationTransportTests(unittest.TestCase):
    def test_udp_retry_uses_same_id_and_ignores_corrupt_response(self):
        seen=[];errors=[]
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1",0));sock.settimeout(2)
            def server():
                try:
                    for i in range(2):
                        packet,addr=sock.recvfrom(128);seen.append(packet)
                        if i:
                            rid=int.from_bytes(packet[4:8],"big")
                            good=response(rid)
                            sock.sendto(good[:-1]+bytes([good[-1]^1]),addr)
                            sock.sendto(good,addr)
                except Exception as e:errors.append(e)
            worker=threading.Thread(target=server);worker.start()
            try:
                result,reconciled=ConfigClient("127.0.0.1",port=sock.getsockname()[1],timeout=.08,retries=1).execute(0,250,63,0,100)
                self.assertEqual((result.rate,result.mask,result.stream_id),(250,63,101))
                self.assertFalse(reconciled);self.assertEqual(seen[0],seen[1]);self.assertFalse(errors)
            finally:worker.join(3)

    def test_set_timeout_queries_state_without_second_set(self):
        seen=[]
        def exchange(packet,*args):
            seen.append(packet[8])
            if packet[8]:raise TimeoutError("ACK lost")
            return response(int.from_bytes(packet[4:8],"big"),op=0)
        result,reconciled=ConfigClient("unused",exchange=exchange).execute(0,250,63,0,100)
        self.assertTrue(reconciled);self.assertEqual(result.rate,250);self.assertEqual(seen,[1,0])

    def test_usb_configuration_uses_existing_serial_envelope(self):
        events=queue.Queue();session=SerialSession("TEST_ONLY",921600,events,port_factory=ConfigPort)
        try:
            session.open()
            client=ConfigClient("unused",exchange=session.control_exchange)
            result,reconciled=client.execute(0,500,31,0,session.port.stream_id)
            self.assertTrue(result.verified);self.assertEqual((result.rate,result.mask),(500,31))
            self.assertFalse(reconciled)
            result,_=client.execute(2,1000,255,1,result.stream_id)
            self.assertEqual((result.mode,result.config_id,result.gain),(2,3,12))
        finally:session.close()

    def test_invalid_types_and_corrupt_reply_are_rejected(self):
        for key,value in (("rate",250.0),("stream_id",True),("amplitude",False),("mode",1.0)):
            args=dict(request_id=1,operation=1,mode=0,rate=250,mask=63,amplitude=0,stream_id=100);args[key]=value
            with self.assertRaises(ValueError):build_request(**args)
        corrupt=bytearray(response(1));corrupt[12]^=1
        with self.assertRaises(ValueError):parse_result(corrupt,1)


class DownstreamMaskTests(unittest.TestCase):
    def test_all_rates_keep_physical_slots_masks_units_and_timestamps(self):
        for rate in (250,500,1000):
            aggregate=HttpPacketAggregator()
            for seq in range(0,200,20):
                b=batch(seq=seq,rate=rate);record=batch_to_record(b,metadata(rate,63))
                payload=aggregate.ingest(b,record)
            self.assertEqual(payload["sampling_rate"],rate)
            self.assertEqual(payload["active_channel_mask"],63)
            self.assertEqual(len(payload["data"]),200)
            self.assertEqual(validate_packet(payload)["active_channel_mask"],63)
            output=map_http_channels(payload,HttpPushSettings(channel_mode="six_to_eight"))
            self.assertEqual((output["source_active_channel_mask"],output["active_channel_mask"]),(63,255))
            self.assertEqual(validate_packet(output)["active_channel_mask"],255)
            self.assertEqual(output["data"][0][6:],payload["data"][0][4:6])
        payload["active_channel_mask"]=15
        with self.assertRaises(ValueError):map_http_channels(payload,HttpPushSettings(channel_mode="six_to_eight"))

    def test_disabled_channels_do_not_enter_reference_or_overall_quality(self):
        values=np.tile([10,30,100000,100000,100000,100000,100000,100000],(1000,1))
        reference=DisplayReferenceProcessor(ReferenceMode.CAR);reference.active_channel_mask=3
        out=reference.process(values,1)
        np.testing.assert_array_equal(out[:,:2],np.tile([-10,10],(1000,1)))
        self.assertFalse(out[:,2:].any())
        b=EegBatch(1,1,0,1,np.rint(values*12*8388607/4.5e6).astype(np.int32),np.zeros(1000,dtype=np.uint16))
        raw=SignalQualityAnalyzer();raw.ingest_batch(b,1000,active_channel_mask=3)
        display=DisplaySignalQualityAnalyzer();display.ingest_batch(b,1000,values,3)
        self.assertEqual(raw.snapshot(force=True).overall,QualityGrade.GOOD)
        self.assertEqual(raw.snapshot(force=True).channels[2].grade,QualityGrade.COLLECTING)
        self.assertEqual(display.snapshot(force=True).overall,QualityGrade.GOOD)


@unittest.skipIf(monitor.QtWidgets is None,"Qt unavailable")
class AcquisitionUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=monitor.QtWidgets.QApplication.instance() or monitor.QtWidgets.QApplication([])

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.patches=[
            mock.patch("tools.p300_connection_ui.ProtectedSettings"),
            mock.patch("tools.p300_connection_ui.serial_ports",return_value=[])]
        for patch in self.patches:patch.start()
        self.window=monitor.MonitorWindow("127.0.0.1",0,auto_start=False,discovery_port=1236,
            calibration_path=Path(self.temp.name)/"cal.json",http_settings_path=Path(self.temp.name)/"http.json")
        self.window.timer.stop();self.window.connected=True;self.window.peer_ip="127.0.0.1"
        self.window.has_valid_eeg=True

    def tearDown(self):
        self.window.writer=self.window.http_sender=None;self.window.close()
        for patch in self.patches:patch.stop()
        self.temp.cleanup()

    def test_ack_requires_matching_verified_metadata_and_stale_event_ignored(self):
        w=self.window;p=w.acquisition_panel
        w._apply_stream_config(metadata(1000,255))
        p.client=mock.Mock();w.acquisition_pending=True;p.deadline=float("inf")
        target=dict(mode=0,rate=250,mask=63,amplitude=0)
        p.handle(dict(source=object(),result=parse_result(response(1)),target=target))
        self.assertTrue(w.acquisition_pending)
        p.handle(dict(source=p.client,result=parse_result(response(1)),target=target))
        self.assertTrue(w.acquisition_pending)
        w._apply_stream_config(metadata(250,63,101))
        self.assertFalse(w.acquisition_pending)
        self.assertEqual(w.model.sampling_rate,250)
        self.assertFalse(w.bias_checkboxes[7].isEnabled())

    def test_internal_signal_never_enters_record_http_and_preserves_normal_context(self):
        w=self.window;normal=metadata(250,63)
        w._apply_stream_config(normal)
        writer=mock.Mock();sender=mock.Mock();w.writer=writer;w.http_sender=sender
        diagnostic=metadata(1000,255,101,3)
        b=batch(101,config_id=3)
        # Exercise the real parser as well as the Qt event path.
        b=decode_eeg_batch(encode_eeg_batch(b))
        w.events.put(("batch",diagnostic,b));w._drain_events()
        self.assertTrue(w.signal_active);self.assertIs(w.writer,writer);self.assertIs(w.http_sender,sender)
        writer.submit.assert_not_called();sender.submit.assert_not_called()
        self.assertEqual(w.http_aggregator.buffered_samples,0)
        self.assertEqual(len(w.signal_panel.analyzer.values),20)
        w.events.put(("batch",normal,batch(rate=250)));w._drain_events()
        writer.submit.assert_called_once();self.assertFalse(w.signal_active)

    def test_configuration_apply_locked_during_recording_and_diagnostic_stale_clears(self):
        w=self.window;w._apply_stream_config(metadata())
        w.writer=mock.Mock();w.acquisition_panel.refresh()
        self.assertFalse(w.acquisition_panel.apply.isEnabled())
        self.assertTrue(w.signal_panel.start.isEnabled())
        w.model.last_config_id=3;w.signal_panel.table.setItem(0,6,monitor.QtWidgets.QTableWidgetItem("PASS"))
        w.signal_panel.refresh_metrics()
        self.assertIsNone(w.signal_panel.table.item(0,6))
        self.assertIn("超时",w.signal_panel.status.text())
