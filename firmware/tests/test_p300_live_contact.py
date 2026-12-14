"""Validate the demo's 50-Hz calculation on normal P300 streams."""
import unittest

import numpy as np

from tools.p300_common import EegBatch
from tools.p300_live_contact import (
    LiveContactAnalyzer,
    evaluate_bias_safeguard,
)


class LiveContactTests(unittest.TestCase):
    @staticmethod
    def feed(analyzer, rate, codes, *, start=0, stream=1, config_id=1,
             gain=12, mask=255, timestamp=10_000_000, arrival=1):
        batch = EegBatch(stream, config_id, start, timestamp, codes,
                         np.zeros(len(codes), dtype=np.uint8))
        analyzer.ingest(batch, dict(sample_rate_hz=rate, pga_gain=gain,
                                    vref_v=4.5, active_channel_mask=mask), now=arrival)

    def test_calibrated_adc_scale_ignores_dc_and_preserves_physical_channel_order(self):
        for rate, gain in ((250, 6), (500, 12), (1000, 24)):
            with self.subTest(rate=rate, gain=gain):
                analyzer = LiveContactAnalyzer()
                uv_per_code = 4.5e6/(gain*8_388_607)
                n = np.arange(rate)
                expected = np.array([10, 20, 30, 40, 50, 60, 70, 80])
                values = (15000 + np.cos(2*np.pi*50*n[:, None]/rate + np.arange(8))*expected
                          + 40*np.cos(2*np.pi*31*n[:, None]/rate))
                codes = np.rint(values/uv_per_code).astype(np.int32)
                start = 0xFFFFFFD0
                for i in range(0, rate, 20):
                    self.feed(analyzer, rate, codes[i:i+20], start=(start+i)&0xFFFFFFFF,
                              gain=gain, timestamp=10_000_000 + i * 1_000_000 // rate)
                result = analyzer.snapshot(now=1)
                self.assertEqual(result.sample_count, rate)
                np.testing.assert_allclose([c.amplitude_uv for c in result.channels],
                                           expected, atol=uv_per_code)
                np.testing.assert_allclose([c.index for c in result.channels],
                                           1+expected/50, atol=uv_per_code/50)

    def test_saturated_flat_and_disabled_channels_do_not_get_a_contact_index(self):
        analyzer = LiveContactAnalyzer()
        codes = np.zeros((1000, 8), dtype=np.int32)
        codes[0, 0] = -8_388_608
        codes[:, 1] = 131
        codes[:, 2] = np.arange(len(codes))
        self.feed(analyzer, 1000, codes, mask=3)
        ch1, ch2, ch3 = analyzer.snapshot(now=1).channels[:3]
        self.assertEqual((ch1.state, ch2.state, ch3.state), ("saturated", "flat", "disabled"))
        self.assertAlmostEqual(ch1.saturated_fraction, 0.001)
        self.assertTrue(all(channel.index is None for channel in (ch1, ch2, ch3)))

    def test_window_restarts_on_discontinuity_new_configuration_or_staleness(self):
        codes = np.tile(np.arange(1000, dtype=np.int32)[:, None], (1, 8))
        for changes in (
            dict(start=1010, timestamp=11_010_000),
            dict(start=1000, timestamp=11_300_000),
            dict(start=1000, timestamp=11_000_000, stream=2),
            dict(start=1000, timestamp=11_000_000, gain=6),
            dict(start=1000, timestamp=11_000_000, mask=0x0F),
            dict(start=1000, timestamp=11_000_000, arrival=4),
        ):
            with self.subTest(changes=changes):
                analyzer = LiveContactAnalyzer()
                self.feed(analyzer, 1000, codes)
                self.assertEqual(analyzer.snapshot(now=1).state, "ready")
                self.feed(analyzer, 1000, codes[:20], **changes)
                snapshot = analyzer.snapshot(now=changes.get("arrival", 1))
                self.assertEqual((snapshot.state, snapshot.sample_count), ("collecting", 20))
                self.assertEqual(analyzer.snapshot(now=7).state, "stale")

        analyzer = LiveContactAnalyzer()
        self.feed(analyzer, 1000, codes)
        self.feed(analyzer, 1000, codes, config_id=3)
        self.assertEqual(analyzer.snapshot(now=1).state, "diagnostic")

    def test_open_circuit_dc_ramp_warns_immediately_and_triggers_bias_fault_after_sustain(self):
        for rate in (1000, 250):
            with self.subTest(rate=rate):
                analyzer = LiveContactAnalyzer()
                uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
                total_samples = 3 * rate
                n = np.arange(total_samples, dtype=np.float64)
                uv = np.zeros((total_samples, 8), dtype=np.float64)
                uv += 5.0 * np.sin(2.0 * np.pi * 10.0 * n[:, None] / rate)
                uv[:, 3] = 1000.0 + 9800.0 * (n / rate)  # CH4: +9.8 mV/s open ramp
                codes = np.rint(uv / uv_per_code).astype(np.int32)

                batch_len = 25
                # Stream 1.0 s window (25 divides 250 and 1000 evenly)
                for off in range(0, rate, batch_len):
                    arr = (off + batch_len) / rate
                    self.feed(analyzer, rate, codes[off:off + batch_len], start=off,
                              timestamp=1_000_000 + off * 1_000_000 // rate, arrival=arr)
                snap1 = analyzer.snapshot(now=1.0)
                self.assertEqual(snap1.state, "ready")
                ch4_1 = snap1.channels[3]
                self.assertEqual(ch4_1.state, "measured")
                self.assertAlmostEqual(ch4_1.drift_mv_s, 9.8, delta=0.1)
                self.assertEqual(ch4_1.alert_level, "bad")
                self.assertIn("疑似开路漂移", ch4_1.alert_reasons)
                self.assertIsNone(ch4_1.bias_fault_reason)

                # Stream another 1.6 s continuously so sustain >= 1.5 s
                end_idx = int(2.6 * rate)
                for off in range(rate, end_idx, batch_len):
                    arr = (off + batch_len) / rate
                    self.feed(analyzer, rate, codes[off:off + batch_len], start=off,
                              timestamp=1_000_000 + off * 1_000_000 // rate, arrival=arr)
                snap2 = analyzer.snapshot(now=2.6)
                ch4_2 = snap2.channels[3]
                self.assertEqual(ch4_2.bias_fault_reason, "持续开路漂移")
                safeguard = evaluate_bias_safeguard(0xFF, 0xFF, snap2)
                self.assertTrue(safeguard.contaminated)
                self.assertEqual(safeguard.faulty_mask, 0x08)
                self.assertEqual(safeguard.safe_mask, 0xF7)

    def test_loose_contact_pop_detected_without_50hz_or_clipping(self):
        analyzer = LiveContactAnalyzer()
        rate = 1000
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        n = np.arange(rate, dtype=np.float64)
        uv = np.repeat((5.0 * np.cos(2.0 * np.pi * 50.0 * n / rate))[:, None], 8, axis=1)
        # Short electrode pop (~130 uV peak inside 15-45 Hz) at center of CH5
        t_center = 0.5
        t = n / rate
        uv[:, 4] += 180.0 * np.exp(-0.5 * ((t - t_center) / 0.008) ** 2)
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        self.feed(analyzer, rate, codes, arrival=1.0)
        snap = analyzer.snapshot(now=1.0)
        ch5 = snap.channels[4]
        self.assertEqual(ch5.state, "measured")
        self.assertLess(ch5.index, 1.2)
        self.assertGreaterEqual(ch5.pop_peak_uv, 60.0)
        self.assertEqual(ch5.alert_level, "bad")
        self.assertIn("接触突跳", ch5.alert_reasons)
        self.assertIsNone(ch5.bias_fault_reason)

    def test_eyes_closed_alpha_and_50hz_mains_stay_clean(self):
        for rate in (250, 1000):
            with self.subTest(rate=rate):
                analyzer = LiveContactAnalyzer()
                uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
                n = np.arange(rate, dtype=np.float64)
                wave = (
                    65.0 * np.sin(2.0 * np.pi * 10.0 * n / rate)
                    + 45.0 * np.sin(2.0 * np.pi * 50.0 * n / rate)
                )
                uv = np.repeat(wave[:, None], 8, axis=1)
                codes = np.rint(uv / uv_per_code).astype(np.int32)
                self.feed(analyzer, rate, codes, arrival=1.0)
                snap = analyzer.snapshot(now=1.0)
                for ch in snap.channels:
                    self.assertEqual(ch.alert_level, "ok")
                    self.assertEqual(ch.alert_reasons, ())
                    self.assertIsNone(ch.bias_fault_reason)

    def test_high_emg_detected_across_all_rates(self):
        for rate in (250, 500, 1000):
            with self.subTest(rate=rate):
                analyzer = LiveContactAnalyzer()
                uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
                n = np.arange(rate, dtype=np.float64)
                freqs_emg = np.array([61.0, 67.0, 73.0, 79.0, 87.0])
                basis_sum = np.sum(
                    np.sin(2.0 * np.pi * freqs_emg[None, :] * n[:, None] / rate), axis=1
                )
                rms_unit = float(np.sqrt(np.mean(basis_sum ** 2)))
                baseline = 8.0 * np.sin(2.0 * np.pi * 10.0 * n / rate)
                uv = np.repeat(baseline[:, None], 8, axis=1)
                uv[:, 1] += (3.5 / rms_unit) * basis_sum
                uv[:, 2] += (6.5 / rms_unit) * basis_sum
                codes = np.rint(uv / uv_per_code).astype(np.int32)
                self.feed(analyzer, rate, codes, arrival=1.0)
                snap = analyzer.snapshot(now=1.0)
                self.assertEqual(snap.channels[0].alert_level, "ok")
                self.assertEqual(snap.channels[1].alert_level, "warn")
                self.assertIn("肌电偏高", snap.channels[1].alert_reasons)
                self.assertEqual(snap.channels[2].alert_level, "bad")
                self.assertIn("强肌电", snap.channels[2].alert_reasons)

    def test_evaluate_bias_safeguard_edge_cases(self):
        analyzer = LiveContactAnalyzer()
        ramp = np.arange(250, dtype=np.int32)
        codes = np.repeat(ramp[:, None], 8, axis=1)
        codes[:, 1] = 100  # flat CH2
        codes[0, 3] = 8_388_607  # saturated CH4
        self.feed(analyzer, 250, codes, arrival=1.0)
        snap = analyzer.snapshot(now=1.0)

        res = evaluate_bias_safeguard(0xFF, 0xFF, snap)
        self.assertTrue(res.contaminated)
        self.assertEqual(res.faulty_mask, 0x0A)  # CH2 + CH4
        self.assertEqual(res.safe_mask, 0xF5)

        # Already excluded faulty channels -> clean
        clean = evaluate_bias_safeguard(0xF5, 0xFF, snap)
        self.assertFalse(clean.contaminated)

        # Unknown or disabled BIAS -> clean
        self.assertFalse(evaluate_bias_safeguard(None, 0xFF, snap).contaminated)
        self.assertFalse(evaluate_bias_safeguard(0, 0xFF, snap).contaminated)

        # Only faulty channels in BIAS -> contaminated with safe_mask == 0
        only_faulty = evaluate_bias_safeguard(0x08, 0xFF, snap)
        self.assertTrue(only_faulty.contaminated)
        self.assertEqual(only_faulty.safe_mask, 0)

    def test_one_arm_pga_railing_detects_high_50hz_and_mirrored_channels(self):
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        rate = 1000
        n = np.arange(rate, dtype=np.float64)
        rng = np.random.default_rng(77)

        # Case 1: CH1 & CH6 suffer one-arm PGA railing (600 uV 50Hz + opposite-sign mirrored 20Hz)
        analyzer = LiveContactAnalyzer()
        uv = rng.normal(0.0, 2.0, size=(rate, 8)) + 5.0 * np.sin(2.0 * np.pi * 10.0 * n[:, None] / rate)
        cm = 600.0 * np.sin(2.0 * np.pi * 50.0 * n / rate) + 12.0 * np.sin(2.0 * np.pi * 20.0 * n / rate)
        uv[:, 0] = cm
        uv[:, 5] = -cm
        codes = np.rint(uv / uv_per_code).astype(np.int32)
        self.feed(analyzer, rate, codes, arrival=1.0)
        snap = analyzer.snapshot(now=1.0)
        for bad_idx in (0, 5):
            ch = snap.channels[bad_idx]
            self.assertTrue(ch.pga_railed)
            self.assertEqual(ch.alert_level, "bad")
            self.assertIn("疑似单臂贴轨", ch.alert_reasons)
            self.assertIsNone(ch.bias_fault_reason)
        for clean_idx in (1, 2, 3, 4, 6, 7):
            self.assertFalse(snap.channels[clean_idx].pga_railed)

        sg = evaluate_bias_safeguard(0xFF, 0xFF, snap)
        self.assertFalse(sg.contaminated)
        self.assertEqual(sg.railed_mask, 0x21)
        self.assertIn("BIAS", sg.common_mode_warning)
        self.assertIn("CH1", sg.common_mode_warning)
        self.assertIn("CH6", sg.common_mode_warning)

        # Case 2: 100 uV identical 50 Hz + 20 Hz across all channels must NOT trigger pga_railed
        analyzer_ok = LiveContactAnalyzer()
        wave_ok = 100.0 * np.sin(2.0 * np.pi * 50.0 * n / rate) + 12.0 * np.sin(2.0 * np.pi * 20.0 * n / rate)
        uv_ok = np.repeat(wave_ok[:, None], 8, axis=1) + rng.normal(0.0, 1.5, size=(rate, 8))
        self.feed(analyzer_ok, rate, np.rint(uv_ok / uv_per_code).astype(np.int32), arrival=1.0)
        snap_ok = analyzer_ok.snapshot(now=1.0)
        self.assertTrue(all(not ch.pga_railed for ch in snap_ok.channels))
        self.assertEqual(evaluate_bias_safeguard(0xFF, 0xFF, snap_ok).common_mode_warning, "")

    def test_linear_common_mode_vs_nonlinear_pga_clipping_distinction(self):
        uv_per_code = 4.5e6 / (12.0 * 8_388_607.0)
        rate = 1000
        n = np.arange(rate, dtype=np.float64)
        rng = np.random.default_rng(88)

        # Case 1: Linear 450 uV 50 Hz + in-phase positive 20 Hz common-mode across channels
        analyzer_lin = LiveContactAnalyzer()
        wave_lin = 450.0 * np.sin(2.0 * np.pi * 50.0 * n / rate) + 12.0 * np.sin(2.0 * np.pi * 20.0 * n / rate)
        uv_lin = np.repeat(wave_lin[:, None], 8, axis=1) + rng.normal(0.0, 0.5, size=(rate, 8))
        self.feed(analyzer_lin, rate, np.rint(uv_lin / uv_per_code).astype(np.int32), arrival=1.0)
        snap_lin = analyzer_lin.snapshot(now=1.0)
        for ch in snap_lin.channels:
            self.assertTrue(ch.pga_railed)
            self.assertIn("强工频/共模异常", ch.alert_reasons)
            self.assertNotIn("疑似单臂贴轨", ch.alert_reasons)
        sg_lin = evaluate_bias_safeguard(0xFF, 0xFF, snap_lin)
        self.assertNotEqual(sg_lin.common_mode_warning, "")

        # Case 2: Nonlinear 300 uV 50 Hz + 45 uV 100 Hz (THD = 0.15) on CH1 & CH6
        analyzer_thd = LiveContactAnalyzer()
        uv_thd = rng.normal(0.0, 1.5, size=(rate, 8)) + 5.0 * np.sin(2.0 * np.pi * 10.0 * n[:, None] / rate)
        clipped = 300.0 * np.sin(2.0 * np.pi * 50.0 * n / rate) + 45.0 * np.sin(2.0 * np.pi * 100.0 * n / rate)
        uv_thd[:, 0] = clipped
        uv_thd[:, 5] = clipped
        self.feed(analyzer_thd, rate, np.rint(uv_thd / uv_per_code).astype(np.int32), arrival=1.0)
        snap_thd = analyzer_thd.snapshot(now=1.0)
        for bad_idx in (0, 5):
            ch = snap_thd.channels[bad_idx]
            self.assertTrue(ch.pga_railed)
            self.assertIn("疑似单臂贴轨", ch.alert_reasons)
        for clean_idx in (1, 2, 3, 4, 6, 7):
            self.assertFalse(snap_thd.channels[clean_idx].pga_railed)
