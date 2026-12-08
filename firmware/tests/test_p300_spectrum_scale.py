"""Physical amplitude and range controls exercised through the real Monitor."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from tools import p300_monitor as monitor
from tools.p300_common import EegBatch
from tools.p300_filters import FilterMode, SCIPY_AVAILABLE


@unittest.skipIf(monitor.QtWidgets is None, "Qt unavailable")
class SpectrumScaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = monitor.QtWidgets.QApplication.instance() or monitor.QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.w = monitor.MonitorWindow("127.0.0.1", 0, auto_start=False,
            calibration_path=Path(self.temp.name)/"calibration.json",
            http_settings_path=Path(self.temp.name)/"http.json")
        self.w.timer.stop()

    def tearDown(self):
        self.w.writer = self.w.http_sender = None
        self.w.close()
        self.app.processEvents()
        self.temp.cleanup()

    def signal(self, amplitude=100., count=2000):
        t = np.arange(count)/1000
        values = np.repeat((amplitude*np.sin(2*np.pi*17*t))[:, None], 8, axis=1)
        values[:, 1] *= .2
        return values

    def feed_display(self, values):
        self.w.model.clear_display_history()
        self.w.model.ingest(EegBatch(1, 1, 0, 1_000_000,
            np.zeros(values.shape, dtype=np.int32), np.zeros(len(values), dtype=np.uint16)),
            display_values=values)
        self.w._refresh_spectrum()

    def peak(self):
        f, a = self.w.spectrum_curve.getData()
        peak = int(np.argmax(a))
        return float(f[peak]), float(a[peak])

    def test_axis_uses_uv_without_relative_normalization_or_si_multiplier(self):
        self.assertEqual(self.w.fft_y_mode.currentData(), "auto")
        self.assertFalse(self.w.fft_y_max.isEnabled())
        axis = self.w.spectrum.getAxis("left")
        self.assertEqual(axis.labelUnits, "µV")
        self.assertFalse(axis.autoSIPrefix)
        self.assertFalse(axis.logMode)
        for amplitude in (.01, 100., 10_000.):
            self.feed_display(self.signal(amplitude))
            frequency, measured = self.peak()
            self.assertAlmostEqual(frequency, 17., places=6)
            self.assertAlmostEqual(measured, amplitude, delta=amplitude*.001)
            self.assertEqual(axis.autoSIPrefixScale, 1.)
            self.assertEqual(axis.labelUnitPrefix, "")
            self.assertEqual(float(axis.tickStrings([amplitude], 1., amplitude/5)[0]), amplitude)
            low, high = self.w.spectrum.viewRange()[1]
            self.assertEqual(low, 0.)
            self.assertGreater(high, measured)

    @unittest.skipUnless(SCIPY_AVAILABLE, "SciPy unavailable")
    def test_known_voltage_through_adc_conversion_and_all_filtered_modes(self):
        modes = (FilterMode.NOTCH_50, FilterMode.P300, FilterMode.P300_2_30, FilterMode.SSVEP)
        for gain in (2, 24):
            config = {"sampling_rate": 1000, "pga_gain": gain, "vref_v": 4.5}
            uv = self.signal(count=8000)
            scale = 4.5e6/(gain*8_388_607)
            codes = np.rint(uv/scale).astype(np.int32)
            for mode in modes:
                with self.subTest(gain=gain, mode=mode):
                    self.w.filter_combo.setCurrentIndex(self.w.filter_combo.findData(mode.value))
                    batch = EegBatch(100+gain, 1, 0, 1_000_000, codes, np.zeros(len(codes),dtype=np.uint16))
                    self.w.events.put(("batch", config, batch))
                    self.w._drain_events()
                    frequency, measured = self.peak()
                    self.assertAlmostEqual(frequency, 17., delta=.01)
                    self.assertAlmostEqual(measured, 100., delta=2.)

    def test_manual_limit_survives_updates_switches_and_no_data(self):
        self.feed_display(self.signal())
        self.w.fft_y_mode.setCurrentIndex(1)
        self.w.fft_y_max.setValue(50.)
        for _ in range(3):
            self.w._refresh_plots()
            np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,50.], atol=1e-8)
        self.assertAlmostEqual(self.peak()[1], 100., delta=.1)
        self.assertIn("100.00 µV", self.w.fft_peak.text())
        self.assertFalse(self.w.fft_y_notice.isHidden())
        self.w.fft_range_combo.setCurrentIndex(1)
        self.w.fft_channel.setCurrentIndex(1)
        self.assertTrue(self.w.fft_y_notice.isHidden())
        np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,50.])
        self.w.filter_combo.setCurrentIndex(self.w.filter_combo.findData(FilterMode.RAW_FULL.value))
        self.w._refresh_spectrum()
        frequencies, _ = self.w.spectrum_curve.getData()
        self.assertTrue(frequencies is None or len(frequencies) == 0)
        self.assertTrue(self.w.fft_y_notice.isHidden())
        np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,50.])
        self.w.fft_y_mode.setCurrentIndex(0)
        self.feed_display(self.signal(1000.))
        self.assertGreater(self.w.spectrum.viewRange()[1][1], 50.)

    def test_presets_and_manual_scale_leave_voltage_samples_and_outputs_intact(self):
        self.feed_display(self.signal())
        before = self.w.model.last_record
        before_values = self.w.model.plot_data()[1].copy()
        self.w.fft_y_mode.setCurrentIndex(1)
        for upper in (10,20,50,100,200,500,1000):
            self.w.fft_y_preset.setCurrentIndex(self.w.fft_y_preset.findData(upper))
            self.assertEqual(self.w.fft_y_max.value(), upper)
            np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,upper])
        self.w.fft_y_max.setValue(37.5)
        np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,37.5])
        np.testing.assert_array_equal(self.w.model.plot_data()[1], before_values)
        self.assertIs(self.w.model.last_record, before)
        writer = mock.Mock()
        self.w.writer = writer
        submitted = []
        self.w._submit_http_batch = lambda batch, record: submitted.append(record)
        codes = np.full((20,8), 12345,dtype=np.int32)
        batch = EegBatch(2,1,0,4_000_000,codes,np.zeros(20,dtype=np.uint16))
        self.w.events.put(("batch", {"sampling_rate":1000}, batch))
        self.w._drain_events()
        expected = codes*4.5e6/(12*8_388_607)
        np.testing.assert_allclose(writer.submit.call_args.args[0]["data"], expected)
        np.testing.assert_allclose(submitted[0]["data"], expected)
        np.testing.assert_allclose(self.w.spectrum.viewRange()[1], [0.,37.5])


if __name__ == "__main__":
    unittest.main()
