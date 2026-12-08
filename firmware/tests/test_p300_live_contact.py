"""Validate the demo's 50-Hz calculation on normal P300 streams."""
import unittest

import numpy as np

from tools.p300_common import EegBatch
from tools.p300_live_contact import LiveContactAnalyzer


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
