import unittest

import numpy as np

from cca_live.core import CHANNELS, LiveStream, Settings, WindowCCA
from cca_live.detection import DetectionSettings


class PerChannelTests(unittest.TestCase):
    def test_scores_match_independent_cca_with_separate_snr(self):
        rate = 500
        frequencies = (14, 15, 16, 17, 18, 19, 20, 21)
        model = WindowCCA(Settings(frequencies), rate)
        t = np.arange(model.count) / rate
        rng = np.random.default_rng(42)
        values = 8 * np.sin(2 * np.pi * t[:, None] * frequencies)
        values += rng.normal(0, 0.3, size=values.shape)
        values[:, 3] = 375_000
        columns = tuple((ch, index) for index, ch in enumerate(CHANNELS))
        result = model.analyze(values, columns, (), 375_000, per_channel=True)
        self.assertEqual(result.excluded_channels, ((4, "削顶"),))
        for measurement in result.channels:
            channel = measurement.channel
            golden = model.analyze(values, ((channel, channel - 1),), (), 375_000)
            np.testing.assert_allclose(measurement.scores, golden.scores, atol=1e-14)
            target = int(np.argmax(measurement.scores))
            self.assertEqual(frequencies[target], frequencies[channel - 1])
            self.assertGreater(measurement.snr_db[target], 20)

    def test_stream_gates_and_missing_channel_are_independent(self):
        rate, burst = 1000, 200
        settings = Settings((16, 18, 20), window_s=1, harmonics=1,
                            detection=DetectionSettings(0.7, 0.1, 2))
        stream = LiveStream(settings, per_channel=True)

        def send(start, flat=False):
            t = (start + np.arange(burst)) / rate
            values = np.column_stack((np.sin(2*np.pi*18*t), np.sin(2*np.pi*20*t)))
            if flat:
                values[:, 0] = 0
            now = (start + burst) / rate
            stream.ingest({
                "data": np.tile(values, (1, 4)),
                "sampling_rate": rate,
                "channel_map": (1, 2, 3, 4, 5, 6, 1, 2),
                "active_channel_mask": 0b11000011,
                "device": "test",
                "timestamp": 1 + start / rate,
                "received": now,
            })
            return stream.snapshot(now)

        for start in range(0, 1000, burst):
            data = send(start)
        first = dict(data.channel_decisions)
        self.assertEqual(first[1].consecutive, 1)
        self.assertEqual(first[2].consecutive, 1)
        self.assertEqual([measured.channel for measured in data.result.channels], [1, 2])
        self.assertEqual(data.result.excluded_channels[-2:], ((7, "未启用或未传输"), (8, "未启用或未传输")))
        self.assertIsNone(first[1].confirmed_index)

        send(1000)
        confirmed = dict(send(1200).channel_decisions)
        self.assertEqual((confirmed[1].confirmed_index, confirmed[2].confirmed_index), (1, 2))

        for start in range(1400, 2600, burst):
            data = send(start, flat=True)
        updated = dict(data.channel_decisions)
        self.assertEqual((updated[1].consecutive, updated[1].confirmed_index), (0, None))
        self.assertEqual(updated[2].confirmed_index, 2)
        self.assertEqual(dict(data.result.excluded_channels)[1], "无变化")

        stream.configure(Settings(window_s=2))
        self.assertEqual(stream.snapshot(now=3).channel_decisions, ())
        self.assertEqual(send(2600).required, 2000)
