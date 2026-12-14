"""Runtime BIAS power protocol, transport and authoritative GUI behavior."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import queue
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.p300_bias import (
    BiasControlClient, BiasFlags, BiasOperation, BiasProtocolError, BiasResultData,
    BiasSetOutcome, BiasStatus, BiasTimeoutError, build_bias_control_request,
    build_bias_control_result, parse_bias_control_request, parse_bias_control_result,
)
from tools.p300_common import EegBatch, batch_to_record, crc32c
from tools.p300_serial import SerialSession
from tools.p300_simulator import SelfTestControlServer, SignalGenerator
from tools import p300_monitor
from test_p300_dual_transport import FakePort

CAP = BiasFlags.VERIFIED | BiasFlags.POWER_CONTROL


class BiasPowerTests(unittest.TestCase):
    def test_explicit_disable_and_legacy_set_remain_distinct(self):
        packet = build_bias_control_request(15, BiasOperation.DISABLE)
        self.assertEqual(len(packet), 16)
        self.assertEqual(parse_bias_control_request(packet), (15, BiasOperation.DISABLE, 0))
        for op, mask in ((BiasOperation.SET, 0), (BiasOperation.DISABLE, 1)):
            with self.assertRaises(ValueError):
                build_bias_control_request(1, op, mask)
        bad = bytearray(packet)
        bad[10] = 1
        bad[12:] = crc32c(bad[:12]).to_bytes(4, 'big')
        with self.assertRaises(BiasProtocolError):
            parse_bias_control_request(bad)
        for flags in (BiasFlags.VERIFIED, CAP):
            response = build_bias_control_result(BiasResultData(15, BiasStatus.OK, 0, 0, flags, 10))
            if flags == CAP:
                self.assertIs(parse_bias_control_result(response).enabled, False)
            else:
                with self.assertRaises(BiasProtocolError):
                    parse_bias_control_result(response)

    def test_disable_timeout_reconciles_verified_off_but_not_failed_rollback(self):
        calls = []
        def exchange(packet, *args):
            rid, operation, mask = parse_bias_control_request(packet)
            calls.append(operation)
            if operation == BiasOperation.DISABLE:
                raise TimeoutError('reply lost')
            return build_bias_control_result(BiasResultData(rid, BiasStatus.OK, mask, 0, CAP, 77))
        outcome = BiasControlClient('TEST', exchange=exchange).disable(1)
        self.assertTrue(outcome.reconciled and outcome.applied)
        self.assertEqual(calls, [BiasOperation.DISABLE, BiasOperation.QUERY])
        failed = BiasResultData(2, BiasStatus.RESTORE_FAILED, 0, 0, BiasFlags.POWER_CONTROL, 0)
        self.assertIsNone(parse_bias_control_result(build_bias_control_result(failed)).enabled)
        self.assertFalse(BiasSetOutcome(failed, 0, 2).applied)

    def test_udp_disable_query_restore_and_cached_request(self):
        generator = SignalGenerator(seed=3)
        server = SelfTestControlServer(generator, 0)
        server.start()
        self.assertTrue(server.ready.wait(2))
        try:
            self.assertIsNone(server.error)
            client = BiasControlClient('127.0.0.1', server._socket.getsockname()[1])
            self.assertTrue(client.query().power_control_supported)
            self.assertTrue(client.set_mask(0x35).applied)
            first = client.disable(123)
            self.assertTrue(first.applied)
            self.assertTrue(client.disable(123).result.flags & BiasFlags.CACHED)
            self.assertEqual(first.result.stream_id, client.query().stream_id)
            self.assertIs(client.query().enabled, False)
            self.assertTrue(client.set_mask(0x35).applied)
            self.assertIs(client.query().enabled, True)
        finally:
            server.stop()
            server.join(2)

    def test_serial_single_owner_disable_query_and_reenable(self):
        session = SerialSession('TEST_ONLY', 921600, queue.Queue(), port_factory=FakePort)
        try:
            session.open()
            client = BiasControlClient('TEST_ONLY', exchange=session.control_exchange)
            self.assertTrue(client.query().power_control_supported)
            self.assertTrue(client.disable().applied)
            self.assertIs(client.query().enabled, False)
            self.assertTrue(client.set_mask(0x35).applied)
            self.assertEqual(client.query().actual_mask, 0x35)
        finally:
            session.close()

    def test_raw_record_carries_bias_state_and_samples_unchanged(self):
        batch = SignalGenerator(seed=3).next_batch()
        before = batch_to_record(batch)
        after = batch_to_record(batch, {'bias': 'disabled', 'bias_mask': 0, 'bias_verified': True})
        self.assertEqual(before['data'], after['data'])
        self.assertEqual(after['bias_mask'], 0)
        self.assertEqual(after['bias'], 'disabled')
        self.assertNotIn('bias', before)


@unittest.skipIf(p300_monitor.QtWidgets is None, 'Qt unavailable')
class BiasPowerGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = p300_monitor.QtWidgets.QApplication.instance() or p300_monitor.QtWidgets.QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.window = p300_monitor.MonitorWindow('127.0.0.1', 0,
            http_settings_path=Path(self.folder.name)/'http.json', auto_start=False)
        self.window.connected = True
        self.window.peer_ip = 'TEST'
        self.window.has_valid_eeg = True

    def tearDown(self):
        self.window.writer = self.window.http_sender = None
        self.window.close()
        self.app.processEvents()
        self.folder.cleanup()

    def deliver(self, mask, flags=CAP, status=BiasStatus.OK, outcome=False):
        self.window.bias_last_request_id = 55
        self.window.bias_pending = True
        result = BiasResultData(55, status, mask, mask, flags, 80)
        self.window._handle_bias_event({'state': 'result', 'request_id': 55,
            'result': BiasSetOutcome(result, mask, 55) if outcome else result})

    def test_draft_disable_is_explicit_and_applied_off_keeps_channels(self):
        self.deliver(0x35)
        self.assertTrue(self.window.bias_enabled_checkbox.isEnabled())
        client = Mock()
        client.start_disable.return_value = 55
        client.start_set.return_value = 56
        self.window._ensure_bias_client = lambda: client
        self.window.bias_enabled_checkbox.setChecked(False)
        self.assertEqual(self.window.bias_actual_mask, 0x35)
        self.assertEqual(self.window._bias_checkbox_mask(), 0x35)
        self.window._apply_bias_mask()
        client.start_disable.assert_called_once_with()
        self.deliver(0, outcome=True)
        self.assertEqual(self.window.bias_actual_mask, 0)
        self.assertIn('关闭', self.window.bias_actual_label.text())
        self.assertEqual(self.window._bias_checkbox_mask(), 0x35)
        self.window.bias_enabled_checkbox.setChecked(True)
        self.window._apply_bias_mask()
        client.start_set.assert_called_once_with(0x35)

    def test_legacy_firmware_has_mask_controls_and_cannot_disable(self):
        self.deliver(0x35, BiasFlags.VERIFIED)
        self.assertFalse(self.window.bias_enabled_checkbox.isEnabled())
        self.assertTrue(self.window.bias_apply_button.isEnabled())
        self.assertIn('升级', self.window.bias_status.text())
        client = Mock()
        self.window._ensure_bias_client = lambda: client
        self.window.bias_enabled_checkbox.setChecked(False)
        self.assertFalse(self.window.bias_apply_button.isEnabled())
        self.window._apply_bias_mask()
        client.start_disable.assert_not_called()

    def test_switch_interlocks_and_unknown_state(self):
        self.deliver(0x35)
        self.window.bias_enabled_checkbox.setChecked(False)
        for attribute in ('writer', 'http_sender', 'impedance_active', 'self_test_active', 'tx_pending'):
            saved = getattr(self.window, attribute)
            setattr(self.window, attribute, True)
            self.window._update_bias_controls()
            self.assertFalse(self.window.bias_apply_button.isEnabled(), attribute)
            setattr(self.window, attribute, saved)
        self.deliver(0, BiasFlags.POWER_CONTROL, BiasStatus.INTERNAL_ERROR)
        self.assertIsNone(self.window.bias_actual_mask)
        self.assertIn('未知', self.window.bias_actual_label.text())
        self.assertFalse(self.window.bias_apply_button.isEnabled())

    def _feed_live_contact(self, codes: np.ndarray, *, rate: int = 250, mask: int = 0xFF) -> None:
        config = {
            'sampling_rate': rate,
            'sample_rate_hz': rate,
            'pga_gain': 12,
            'vref_v': 4.5,
            'active_channel_mask': mask,
        }
        self.window.model.set_config(config)
        batch = EegBatch(
            1, 1, 0, 1_000_000, codes.astype(np.int32), np.zeros(len(codes), dtype=np.uint8)
        )
        self.window.live_contact.ingest(batch, config)
        self.window._refresh_live_contact()

    def test_bias_safeguard_banner_alerts_on_saturated_channel_and_one_click_excludes(self):
        self.deliver(0xFF)
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        n = np.arange(250, dtype=np.float64)
        uv = np.repeat((5.0 * np.sin(2.0 * np.pi * 10.0 * n / 250.0))[:, None], 8, axis=1)
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        codes[0, 3] = 8_388_607  # saturated CH4
        self._feed_live_contact(codes)

        self.assertFalse(self.window.bias_alert_banner.isHidden())
        self.assertFalse(self.window.bias_safeguard_hint.isHidden())
        self.assertIn('CH4', self.window.bias_alert_label.text())
        self.assertTrue(self.window.bias_alert_fix_button.isEnabled())

        client = Mock()
        client.start_set.return_value = 56
        self.window._ensure_bias_client = lambda: client
        self.window._apply_safe_bias_mask()
        client.start_set.assert_called_once_with(0xF7)

        self.window.bias_last_request_id = 56
        self.window.bias_pending = True
        result = BiasResultData(56, BiasStatus.OK, 0xF7, 0xF7, CAP, 80)
        self.window._handle_bias_event({
            'state': 'result',
            'request_id': 56,
            'result': BiasSetOutcome(result, 0xF7, 56),
        })
        self.assertTrue(self.window.bias_alert_banner.isHidden())
        self.assertTrue(self.window.bias_safeguard_hint.isHidden())

    def test_bias_safeguard_respects_recording_interlock_and_empty_safe_mask(self):
        self.deliver(0xFF)
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        n = np.arange(250, dtype=np.float64)
        uv = np.repeat((5.0 * np.sin(2.0 * np.pi * 10.0 * n / 250.0))[:, None], 8, axis=1)
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        codes[0, 3] = 8_388_607
        self._feed_live_contact(codes)

        self.window.writer = Mock()
        self.window._update_bias_controls()
        self.assertFalse(self.window.bias_alert_banner.isHidden())
        self.assertFalse(self.window.bias_alert_fix_button.isEnabled())
        self.assertIn('记录或 HTTP', self.window.bias_alert_label.text())

        self.window.writer = None
        self.deliver(0x08)  # Only CH4 in BIAS -> safe_mask == 0
        self.assertFalse(self.window.bias_alert_banner.isHidden())
        self.assertFalse(self.window.bias_alert_fix_button.isEnabled())
        self.assertIn('无剩余可用', self.window.bias_alert_fix_button.text())

    def test_live_contact_table_shows_m2_columns_and_alerts(self):
        self.assertEqual(self.window.live_contact_table.columnCount(), 8)
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        n = np.arange(250, dtype=np.float64)
        uv = np.zeros((250, 8), dtype=np.float64)
        uv += 5.0 * np.sin(2.0 * np.pi * 10.0 * n[:, None] / 250.0)
        # High EMG on CH2
        uv[:, 1] += 6.0 * np.sin(2.0 * np.pi * 73.0 * n / 250.0)
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        codes[0, 3] = 8_388_607  # saturated CH4
        self._feed_live_contact(codes)

        self.assertEqual(self.window.live_contact_table.item(0, 7).text(), '正常')
        self.assertIn('肌电', self.window.live_contact_table.item(1, 7).text())
        self.assertEqual(self.window.live_contact_table.item(3, 4).text(), '削顶')
        self.assertEqual(self.window.live_contact_table.item(3, 7).text(), '削顶')

    def test_one_arm_pga_railing_shows_amber_common_mode_banner_without_exclude_button(self):
        self.deliver(0xFF)
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        n = np.arange(250, dtype=np.float64)
        uv = np.repeat((5.0 * np.sin(2.0 * np.pi * 10.0 * n / 250.0))[:, None], 8, axis=1)
        cm = 600.0 * np.sin(2.0 * np.pi * 50.0 * n / 250.0) + 12.0 * np.sin(2.0 * np.pi * 15.0 * n / 250.0)
        uv[:, 0] = cm
        uv[:, 5] = -cm
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        self._feed_live_contact(codes)

        self.assertFalse(self.window.bias_alert_banner.isHidden())
        self.assertTrue(self.window.bias_alert_fix_button.isHidden())
        self.assertIn('单臂 PGA', self.window.bias_alert_label.text())
        self.assertIn('#8a4b08', self.window.bias_alert_banner.styleSheet())
        self.assertIn('单臂贴轨', self.window.live_contact_table.item(0, 7).text())
        self.assertIn('单臂贴轨', self.window.live_contact_table.item(5, 7).text())


if __name__ == '__main__':
    unittest.main()
