"""Regressions for mains harmonics and unmodified raw display values."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from tools import p300_monitor as monitor
from tools.p300_common import EegBatch, batch_to_record
from tools.p300_display_reference import ReferenceMode
from tools.p300_filters import FilterMode, RealtimeEegFilter, SCIPY_AVAILABLE, scipy_signal


FILTERED_MODES = (FilterMode.NOTCH_50, FilterMode.P300, FilterMode.P300_2_30, FilterMode.SSVEP)


class RawAndNotchTests(unittest.TestCase):
    @unittest.skipUnless(SCIPY_AVAILABLE, "SciPy unavailable")
    def test_harmonic_response_and_nyquist_guard(self):
        for rate in (250, 500, 1000, 2000):
            for mode in FILTERED_MODES:
                with self.subTest(rate=rate, mode=mode):
                    sos = RealtimeEegFilter._design_sos(mode, rate)
                    _, response = scipy_signal.sosfreqz(sos, worN=[10., 50., 99., 100., 101.], fs=rate)
                    gain = np.abs(response)
                    self.assertGreater(gain[0], .98)
                    self.assertLess(gain[1], .0001)
                    self.assertLess(gain[2], .1)
                    self.assertLess(gain[3], .0001)
                    self.assertLess(gain[4], .1)
            # Outside the new stopband the wideband mode retains useful components.
            sos = RealtimeEegFilter._design_sos(FilterMode.NOTCH_50, rate)
            _, response = scipy_signal.sosfreqz(sos, worN=[17., 30., 90., 110.], fs=rate)
            self.assertTrue(np.all(np.abs(response) > .99))
        for mode in FILTERED_MODES:
            for rate in (160, 200, 204, float("nan")):
                with self.subTest(mode=mode, invalid_rate=rate):
                    with self.assertRaisesRegex(ValueError, "204"):
                        RealtimeEegFilter._design_sos(mode, rate)

    @unittest.skipUnless(SCIPY_AVAILABLE, "SciPy unavailable")
    def test_all_filtered_modes_streaming_suppression(self):
        t = np.arange(8000) / 1000.0
        x = 10000 + 20 * np.sin(2*np.pi*10*t) + 800 * np.sin(2*np.pi*50*t) + 500 * np.sin(2*np.pi*100*t)
        data = np.repeat(x[:, None], 8, axis=1)
        original = data.copy()
        for mode in FILTERED_MODES:
            with self.subTest(mode=mode):
                whole = RealtimeEegFilter(mode).process(data, sample_rate_hz=1000, stream_id=1, config_id=1, start_seq=0)
                stream = RealtimeEegFilter(mode)
                chunks = [stream.process(data[i:i+20], sample_rate_hz=1000, stream_id=1, config_id=1, start_seq=i)
                          for i in range(0, len(data), 20)]
                np.testing.assert_allclose(np.concatenate(chunks), whole, atol=1e-9, rtol=1e-9)
                steady = whole[4000:, 0]
                for hz, maximum in ((50, .1), (100, .1)):
                    amplitude = 2 * abs(np.mean(steady * np.exp(-2j*np.pi*hz*t[4000:])))
                    self.assertLess(amplitude, maximum)
                bypass = stream.process(data[:20], sample_rate_hz=1000, stream_id=2, config_id=2, start_seq=0)
                np.testing.assert_array_equal(bypass, data[:20])
                self.assertFalse(stream.active)
        np.testing.assert_array_equal(data, original)

    def test_raw_modes_without_scipy_preserve_dc_and_do_not_alias(self):
        data = np.arange(160, dtype=float).reshape(20, 8) + 10000
        for mode in (FilterMode.RAW, FilterMode.RAW_FULL):
            with mock.patch("tools.p300_filters.scipy_signal", None):
                output = RealtimeEegFilter(mode).process(data, sample_rate_hz=1000, stream_id=1, config_id=1, start_seq=0)
            np.testing.assert_array_equal(output, data)
            self.assertFalse(np.shares_memory(output, data))


@unittest.skipIf(monitor.QtWidgets is None, "Qt unavailable")
class RawDisplayTests(unittest.TestCase):
    def setUp(self):
        self.app = monitor.QtWidgets.QApplication.instance() or monitor.QtWidgets.QApplication([])
        self.temp = tempfile.TemporaryDirectory()
        self.window = monitor.MonitorWindow("127.0.0.1", 0, auto_start=False,
            http_settings_path=Path(self.temp.name) / "settings.json")
        self.window.timer.stop()

    def tearDown(self):
        self.window.close()
        self.app.processEvents()
        self.temp.cleanup()

    def test_raw_full_plot_fft_and_output_isolation_then_reference_restoration(self):
        window = self.window
        window.reference_combo.setCurrentIndex(window.reference_combo.findData(ReferenceMode.CAR.value))
        window.filter_combo.setCurrentIndex(window.filter_combo.findData(FilterMode.RAW_FULL.value))
        self.assertFalse(window.reference_combo.isEnabled())
        self.assertNotIn("显示参考=CAR", window.filter_status.text())
        # Eight distinct DC levels ensure accidentally applying CAR is observable.
        codes = np.tile(np.arange(1, 9, dtype=np.int32) * 100000, (2000, 1))
        codes[:, 0] += np.rint(1000*np.sin(2*np.pi*17*np.arange(2000)/1000)).astype(np.int32)
        batch = EegBatch(1, 1, 0, 1000000, codes, np.zeros(2000, dtype=np.uint16))
        config = {"sampling_rate": 1000, "channels": 8, "device": "raw-test"}
        window.model.set_config(config)
        expected = np.asarray(batch_to_record(batch, window.model.config)["data"])
        records = []
        window._submit_http_batch = lambda _batch, record: records.append(record)
        writer = mock.Mock()
        window.writer = writer
        window.events.put(("batch", config, batch))
        window._drain_events()
        window._refresh_plots()
        np.testing.assert_array_equal(window.model.plot_data()[1], expected)
        np.testing.assert_array_equal(window.curves[0].getData()[1], expected[:, 0])
        np.testing.assert_array_equal(window.model.last_record["data"], expected)
        np.testing.assert_array_equal(records[0]["data"], expected)
        np.testing.assert_array_equal(writer.submit.call_args.args[0]["data"], expected)
        self.assertIn("DC retained", window.plots[0].getPlotItem().titleLabel.text)
        self.assertIn("DC retained", window.spectrum.getPlotItem().titleLabel.text)
        # Constant CH2 gives an exact DC spectral amplitude, not a doubled one.
        window.fft_channel.setCurrentIndex(1)
        self.assertAlmostEqual(window.spectrum_curve.getData()[1][0], expected[0, 1], places=8)
        self.assertIn("DC：", window.fft_peak.text())
        y_low, y_high = window.plots[0].viewRange()[1]
        self.assertLessEqual(y_low, expected[:, 0].min())
        self.assertGreaterEqual(y_high, expected[:, 0].max())
        window.writer = None

        window.filter_combo.setCurrentIndex(window.filter_combo.findData(FilterMode.RAW.value))
        self.assertTrue(window.reference_combo.isEnabled())
        self.assertEqual(window.display_reference.mode, ReferenceMode.CAR)
        self.assertEqual(len(window.model.plot_data()[0]), 0)
        reference = expected - expected.mean(axis=1, keepdims=True)
        np.testing.assert_allclose(window._filter_display_values(batch, {"data": expected}), reference)
        self.assertIn("DC removed", window.plots[0].getPlotItem().titleLabel.text)

    def test_no_scipy_ui_still_allows_both_raw_modes(self):
        with mock.patch.object(monitor, "SCIPY_AVAILABLE", False):
            other = monitor.MonitorWindow("127.0.0.1", 0, auto_start=False,
                http_settings_path=Path(self.temp.name) / "other.json")
            try:
                for mode in (FilterMode.RAW, FilterMode.RAW_FULL):
                    index = other.filter_combo.findData(mode.value)
                    self.assertTrue(other.filter_combo.model().item(index).isEnabled())
                    other.filter_combo.setCurrentIndex(index)
                    self.assertEqual(other.display_filter.mode, mode)
                for mode in FILTERED_MODES:
                    self.assertFalse(other.filter_combo.model().item(other.filter_combo.findData(mode.value)).isEnabled())
            finally:
                other.close()


if __name__ == "__main__":
    unittest.main()
