"""No real COM/hotspot access: Qt controls plus loopback authenticated discovery/TCP."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from tools import p300_monitor as monitor
from tools.p300_common import EegBatch, encode_eeg_batch
from tools.p300_discovery import new_pairing, valid_pairing, sign, make_discovery_reply
from tools.p300_marker_client import P300MarkerClient
from test_p300_wifi_sync import UdpClockPeer
from test_p300_board_restart import tcp_payload


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PairingValidationTests(unittest.TestCase):
    def test_corrupt_pairing_is_rejected_without_overwriting_or_bypassing_auth(self):
        good = new_pairing()
        self.assertTrue(valid_pairing(good))
        nonce = "10"*16
        request = dict(type="P300_DISCOVER", version=1, monitor_id=good["monitor_id"], nonce=nonce)
        request["signature"] = sign(good["pair_key"], f"P300_DISCOVER|1|{good['monitor_id']}|{nonce}")
        self.assertIsNotNone(make_discovery_reply(request, good, 1234))
        for bad in (None, "broken", [], {}, good | {"pair_key": "not-hex"},
                    good | {"monitor_id": ""}, good | {"monitor_id": 123}, good | {"pair_key": None},
                    good | {"monitor_id": "embedded\x00null"}):
            self.assertFalse(valid_pairing(bad))
            self.assertIsNone(make_discovery_reply(request, bad, 1234))
        self.assertIsNone(make_discovery_reply(request, new_pairing(), 1234))


@unittest.skipIf(monitor.QtWidgets is None, "Qt unavailable")
class DirectWifiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = monitor.QtWidgets.QApplication.instance() or monitor.QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.pairing = new_pairing()
        self.store_patch = mock.patch("tools.p300_connection_ui.ProtectedSettings")
        self.store = self.store_patch.start().return_value
        self.store.load.return_value = {"pairing": self.pairing}
        self.ports_patch = mock.patch("tools.p300_connection_ui.serial_ports", return_value=[])
        self.ports_patch.start()
        self.serial_patch = mock.patch("tools.p300_connection_ui.SerialSession")
        self.serial = self.serial_patch.start()
        self.window = self.create_window()

    def create_window(self, **kw):
        w = monitor.MonitorWindow("127.0.0.1", 0, auto_start=kw.get("auto_start", False),
            discovery_port=kw.get("discovery_port", free_udp_port()),
            calibration_path=Path(self.temp.name)/"cal.json",
            http_settings_path=Path(self.temp.name)/"http.json")
        w.timer.stop()
        return w

    def tearDown(self):
        self.window.writer = self.window.http_sender = None
        self.window.close()
        self.app.processEvents()
        self.serial_patch.stop(); self.ports_patch.stop(); self.store_patch.stop()
        self.temp.cleanup()

    def pump(self, predicate, timeout=3):
        until = time.monotonic()+timeout
        while time.monotonic() < until:
            self.app.processEvents()
            self.window._drain_events()
            if predicate():
                return True
            time.sleep(.01)
        return bool(predicate())

    def choose_wifi(self):
        p = self.window.network_panel
        p.mode.setCurrentIndex(p.mode.findData("wifi"))
        p.mode.activated.emit(p.mode.currentIndex())

    def test_all_three_entries_allow_wifi_without_usb_or_new_pairing(self):
        w, p = self.window, self.window.network_panel
        self.assertTrue(p.wifi_activate_button.isEnabled())
        self.assertEqual(p.pairing, self.pairing)
        for trigger in (self.choose_wifi, p.apply_mode, p.wifi_activate_button.click):
            with mock.patch.object(w, "_activate_transport") as activate, mock.patch.object(w, "_pause_transport_output") as pause:
                trigger()
                activate.assert_called_once_with("wifi")
                pause.assert_called_once()
        self.serial.assert_not_called()
        self.store.save.assert_not_called()

    def test_missing_corrupt_or_unreadable_pairing_gives_recovery_not_false_success(self):
        for stored in ({}, {"pairing": {"monitor_id": "broken"}}, ValueError("private read failure")):
            self.window.close()
            if isinstance(stored, Exception):
                self.store.load.side_effect = stored
            else:
                self.store.load.side_effect = None
                self.store.load.return_value = stored
            self.window = self.create_window()
            w, p = self.window, self.window.network_panel
            self.assertFalse(p.pairing_ready)
            with mock.patch.object(w, "_pause_transport_output") as pause, mock.patch.object(w, "_activate_transport") as activate:
                p.wifi_activate_button.click()
                pause.assert_not_called(); activate.assert_not_called()
            self.assertIn("USB", p.operation_status.text())
            self.assertNotIn("private read failure", p.operation_status.text())
            self.assertFalse(w.connected)
        self.serial.assert_not_called()

    def test_live_wifi_reselection_keeps_record_http_receiver_and_epoch(self):
        w, p = self.window, self.window.network_panel
        receiver = mock.Mock()
        w.receiver = receiver; w.connected = w.has_valid_eeg = True
        w.active_receiver_epoch = epoch = object()
        w.writer = writer = mock.Mock(); w.http_sender = sender = mock.Mock()
        with mock.patch.object(w, "_pause_transport_output") as pause, mock.patch.object(w, "_start_receiver") as start:
            self.choose_wifi(); p.apply_mode(); p.wifi_activate_button.click()
            pause.assert_not_called(); start.assert_not_called()
        self.assertIs(w.receiver, receiver)
        self.assertIs(w.active_receiver_epoch, epoch)
        self.assertIs(w.writer, writer); self.assertIs(w.http_sender, sender)
        self.assertIn("EEG 接收正常", p.wifi_status.text())
        w.receiver = None

    def test_serial_selection_without_usb_preserves_current_wifi(self):
        w, p = self.window, self.window.network_panel
        with mock.patch.object(w, "_pause_transport_output") as pause:
            p.mode.setCurrentIndex(p.mode.findData("serial"))
            p.mode.activated.emit(p.mode.currentIndex())
            pause.assert_not_called()
        self.assertEqual(p.mode.currentData(), "wifi")
        self.assertIn("当前无线接收保持不变", p.operation_status.text())

    def test_usb_mode_confirmation_then_activation_and_late_session_reply(self):
        w, p = self.window, self.window.network_panel
        w.data_transport = "serial"
        session = mock.Mock(connected=True, last_status={"mode": "serial"})
        session.manage.return_value = {"mode": "wifi"}
        p.session = session
        results = []
        def work(label, action):
            results.append(action())
        with mock.patch.object(p, "work", side_effect=work), mock.patch.object(w, "_pause_transport_output"), mock.patch.object(w, "_activate_transport") as activate:
            self.choose_wifi()
            session.manage.assert_called_once_with("mode", mode="wifi", timeout=4)
            activate.assert_not_called()
            p.handle("network_done", dict(label="切换数据模式", result=results[-1]))
            activate.assert_called_once_with("wifi")
            activate.reset_mock()
            p.session = mock.Mock(connected=True)
            p.handle("network_done", dict(label="切换数据模式", result=results[-1]))
            activate.assert_not_called()
            self.assertIn("原 USB 会话已失效", p.operation_status.text())

    def test_usb_mode_mismatch_and_failure_never_claim_success(self):
        w, p = self.window, self.window.network_panel
        w.data_transport = "serial"
        p.session = mock.Mock(connected=True, last_status={"mode": "serial"})
        p.session.manage.return_value = {"mode": "serial"}
        with mock.patch.object(w, "_pause_transport_output"), mock.patch.object(w, "_activate_transport") as activate:
            self.choose_wifi()
            self.assertTrue(self.pump(lambda: not p.busy))
            activate.assert_not_called()
        self.assertIn("未确认", p.operation_status.text())
        self.assertEqual(p.mode.currentData(), "serial")

    def test_usb_already_in_wifi_does_not_send_another_mode_command(self):
        w, p = self.window, self.window.network_panel
        p.session = mock.Mock(connected=True, last_status={"mode": "wifi"})
        with mock.patch.object(w, "_pause_transport_output"), mock.patch.object(w, "_activate_transport") as activate:
            self.choose_wifi()
            activate.assert_called_once_with("wifi")
        p.session.manage.assert_not_called()

    def test_wait_timeout_and_old_epoch_do_not_claim_device_connected(self):
        w, p = self.window, self.window.network_panel
        w.active_receiver_epoch = object()
        p.begin_wifi_wait(w.active_receiver_epoch)
        p._wifi_wait_elapsed()
        self.assertIn("后台继续等待", p.wifi_status.text())
        self.assertFalse(w.connected)
        p.handle_wifi_event("discovery", dict(host="192.0.2.4", synchronized=False))
        self.assertIn("正在同步", p.wifi_status.text())
        p._wifi_wait_elapsed()
        self.assertIn("UDP 1235",p.operation_status.text())
        text = p.wifi_status.text()
        w.active_receiver_epoch = object()
        p._wifi_wait_elapsed()
        self.assertEqual(p.wifi_status.text(), text)

    def test_tcp_bind_failure_preserves_error_and_retry_works(self):
        w, p = self.window, self.window.network_panel
        with socket.socket() as blocker:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            blocker.bind(("127.0.0.1",0)); blocker.listen(1)
            w.port_edit.setValue(blocker.getsockname()[1])
            self.choose_wifi()
            self.assertTrue(self.pump(lambda: p.wifi_start_error and not w.receiver.is_alive()))
            self.assertIn("TCP服务启动失败", p.operation_status.text())
            self.assertIsNone(w.discovery)
            self.assertIn("ERROR", w.big_status.text())
        self.choose_wifi()
        self.assertTrue(self.pump(lambda: w.discovery is not None and w.discovery.ready.is_set()))
        self.assertFalse(p.wifi_start_error)

    def test_sync_timeout_and_rtt_rejection_have_actionable_status(self):
        w, p = self.window, self.window.network_panel
        w.active_receiver_epoch = object()
        p.begin_wifi_wait(w.active_receiver_epoch)
        for error in ("UDP 1235 校时回复超时；自动重试", "已收到回复，RTT 25 ms 未通过质量检查"):
            p.handle_wifi_event("discovery", dict(host="192.0.2.5", synchronized=False,
                error=error, sync_details={"local_address":"192.0.2.1"}))
            self.assertIn(error, p.wifi_status.text())
            self.assertIn("192.0.2.1", p.wifi_status.text())
            self.assertIn("自动重试", p.wifi_status.text())
            self.assertFalse(w.connected)
            p._wifi_wait_elapsed()
            self.assertIn(error, p.operation_status.text())
            self.assertIn("UDP 1235", p.operation_status.text())

    def test_real_udp_clock_result_and_anchor_unlock_tcp_eeg_after_old_reply(self):
        w, p = self.window, self.window.network_panel
        with UdpClockPeer(old_first=True) as peer:
            def clock_client(host, **kwargs):
                return P300MarkerClient(host, peer.address[1], **kwargs)
            with mock.patch("tools.p300_discovery.P300MarkerClient", side_effect=clock_client), \
                    mock.patch.object(w, "_query_bias_mask"):
                self.choose_wifi()
                self.assertTrue(self.pump(lambda: w.discovery is not None and w.discovery.ready.is_set()))
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as device:
                    device.settimeout(1)
                    nonce, identity = "a5"*16, self.pairing["monitor_id"]
                    request = dict(type="P300_DISCOVER", version=1, monitor_id=identity, nonce=nonce)
                    request["signature"] = sign(self.pairing["pair_key"], f"P300_DISCOVER|1|{identity}|{nonce}")
                    device.sendto(json.dumps(request).encode(), ("127.0.0.1", w.discovery.bound_port))
                    reply = json.loads(device.recvfrom(1024)[0])
                # The fake board opens TCP only after receiving the actual
                # four-timestamp result and TIME_ANCHOR over real UDP.
                self.assertTrue(self.pump(peer.anchored.is_set))
                self.assertTrue(peer.results)
                config = dict(type="STREAM_CONFIG", sample_rate_hz=1000,
                              pga_gain=12, vref_v=4.5, channel_mask=255)
                encoded = json.dumps(config).encode()
                samples = np.arange(160, dtype=np.int32).reshape(20, 8)-80
                packet = encode_eeg_batch(EegBatch(1234, 1, 0, 1_000_000, samples,
                    np.zeros(20, dtype=np.uint16)))
                with socket.create_connection(("127.0.0.1", reply["port"]), timeout=1) as tcp:
                    tcp.sendall(struct.pack(">I",len(encoded))+encoded+packet)
                    self.assertTrue(self.pump(lambda: w.has_valid_eeg))
                    self.assertIn("EEG 接收正常", p.wifi_status.text())
                    np.testing.assert_allclose(w.model.last_record["data"], samples*4.5e6/(12*8388607))
                w._stop_receiver()

    def test_hard_restart_releases_old_peer_and_reuses_monitor_listener(self):
        w, p = self.window, self.window.network_panel
        with mock.patch.object(w, "_query_bias_mask"):
            self.choose_wifi()
            self.assertTrue(self.pump(lambda: w.discovery is not None and w.discovery.ready.is_set()))
            receiver, epoch = w.receiver, w.active_receiver_epoch
            receiver.idle_timeout_s = .2
            old = socket.create_connection(("127.0.0.1", receiver.bound_port), timeout=1)
            new = None
            try:
                old.sendall(tcp_payload(111))
                self.assertTrue(self.pump(lambda: w.has_valid_eeg and w.model.last_stream_id == 111))
                new = socket.create_connection(("127.0.0.1", receiver.bound_port), timeout=1)
                new.sendall(tcp_payload(222))
                self.assertTrue(self.pump(lambda: w.has_valid_eeg and w.model.last_stream_id == 222))
                self.assertIs(w.receiver, receiver)
                self.assertIs(w.active_receiver_epoch, epoch)
                self.assertIn("EEG 接收正常", p.wifi_status.text())
                self.serial.assert_not_called()
            finally:
                old.close()
                if new is not None:
                    new.close()

    def test_udp_bind_failure_retries_without_restarting_tcp_and_old_event_is_ignored(self):
        w, p = self.window, self.window.network_panel
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as blocker:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                blocker.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            blocker.bind(("0.0.0.0", w.discovery_port))
            self.choose_wifi()
            self.assertTrue(self.pump(lambda: p.wifi_stage == "error"),
                (p.wifi_stage,p.wifi_status.text(),p.operation_status.text(),w.discovery))
            old_discovery, receiver = w.discovery, w.receiver
            self.assertIn("UDP", p.operation_status.text())
            self.assertTrue(receiver.is_alive())
        self.choose_wifi()
        self.assertTrue(self.pump(lambda: w.discovery is not old_discovery and w.discovery.ready.is_set()))
        w.events.put(("receiver_epoch",w.active_receiver_epoch,("discovery_error",
            dict(error="obsolete",discovery_source=old_discovery))))
        w._drain_events()
        self.assertNotIn("obsolete",p.operation_status.text())
        self.assertIs(w.receiver,receiver)

    def test_default_start_uses_saved_pairing_without_usb(self):
        self.window.close()
        self.window = self.create_window(auto_start=True)
        w = self.window
        self.assertTrue(self.pump(lambda: w.discovery is not None and w.discovery.ready.is_set()))
        self.assertEqual(w.discovery.pairing, self.pairing)
        self.serial.assert_not_called()
        self.assertFalse(w.connected)

    def test_loopback_authenticated_discovery_sync_events_eeg_and_reconnect(self):
        w, p = self.window, self.window.network_panel
        with mock.patch("tools.p300_discovery.P300MarkerClient") as clocks, mock.patch.object(w,"_query_bias_mask"):
            clock = clocks.return_value
            clock.synchronized = False; clock.last_sync_error = None
            self.choose_wifi()
            self.assertTrue(self.pump(lambda: w.discovery is not None and w.discovery.ready.is_set()))
            self.assertIsNone(p.session)
            with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as device:
                device.settimeout(.1)
                nonce = "42"*16
                identity = self.pairing["monitor_id"]
                request = dict(type="P300_DISCOVER",version=1,monitor_id=identity,nonce=nonce)
                request["signature"] = sign(self.pairing["pair_key"],f"P300_DISCOVER|1|{identity}|{nonce}")
                target = ("127.0.0.1",w.discovery.bound_port)
                device.sendto(json.dumps(request | {"signature":"00"*32}).encode(),target)
                with self.assertRaises(TimeoutError): device.recvfrom(1024)
                self.assertTrue(self.pump(lambda: p.wifi_stage == "pairing_mismatch"))
                self.assertIn("USB 连接并配对", p.operation_status.text())
                clocks.assert_not_called()
                device.sendto(json.dumps(request).encode(),target)
                reply = json.loads(device.recvfrom(1024)[0])
                self.assertEqual(reply["signature"],sign(self.pairing["pair_key"],f"P300_MONITOR|1|{identity}|{nonce}|{reply['port']}"))
                self.assertEqual(reply["port"], w.receiver.bound_port)
                self.assertTrue(self.pump(lambda: "正在同步" in p.wifi_status.text()))
                self.assertFalse(w.connected)
                with mock.patch.object(p, "begin_wifi_wait") as reset_wait:
                    p.wifi_activate_button.click()
                    reset_wait.assert_not_called()
                self.assertEqual(p.wifi_stage, "sync")
                self.assertIn("UDP 1235", p.operation_status.text())
                clock.synchronized = True
                device.sendto(json.dumps(request).encode(),target);device.recvfrom(1024)
                self.assertTrue(self.pump(lambda: "已同步" in p.wifi_status.text()))
            config = dict(type="STREAM_CONFIG",sample_rate_hz=1000,pga_gain=12,vref_v=4.5,channel_mask=255)
            encoded = json.dumps(config).encode()
            samples = np.arange(160,dtype=np.int32).reshape(20,8)-80
            packet = encode_eeg_batch(EegBatch(1234,1,0,1_000_000,samples,np.zeros(20,dtype=np.uint16)))
            for connection_number in range(2):
                with socket.create_connection(("127.0.0.1",reply["port"]),timeout=1) as tcp:
                    tcp.sendall(struct.pack(">I",len(encoded))+encoded+packet)
                    self.assertTrue(self.pump(lambda: w.connected and w.has_valid_eeg))
                    self.assertIn("EEG 接收正常",p.wifi_status.text())
                    np.testing.assert_allclose(w.model.last_record["data"],samples*4.5e6/(12*8388607))
                    receiver = w.receiver
                    with mock.patch.object(w,"_pause_transport_output") as pause:
                        self.choose_wifi();pause.assert_not_called()
                    self.assertIs(w.receiver,receiver)
                self.assertTrue(self.pump(lambda: not w.connected))
                self.assertTrue(w.receiver.is_alive())
            self.serial.assert_not_called()
            clock.start.assert_called_once()
            w._stop_receiver()
            clock.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
