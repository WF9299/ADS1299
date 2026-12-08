import unittest

import numpy as np

from cca_live.core import LiveStream, Settings
from cca_live.detection import DetectionSettings, FrequencyGate


class FrequencyGateTests(unittest.TestCase):
    def test_same_frequency_must_qualify_in_consecutive_windows(self):
        gate = FrequencyGate(DetectionSettings(0.30, 0.125, 2))
        self.assertIsNone(gate.update((0.5, 0.375)).confirmed_index)
        self.assertEqual(gate.update((0.55, 0.375)).confirmed_index, 0)
        changed = gate.update((0.3, 0.5))
        self.assertIsNone(changed.confirmed_index)
        self.assertEqual(changed.consecutive, 1)
        self.assertEqual(gate.update((0.2, 0.5)).confirmed_index, 1)
        rejected = gate.update((0.24, 0.28))
        self.assertTrue(rejected.below_rho)
        self.assertTrue(rejected.below_margin)
        self.assertEqual(rejected.consecutive, 0)
        self.assertIsNone(gate.update((0.2, 0.5)).confirmed_index)
        gate.update(())
        self.assertIsNone(gate.update((0.2, 0.5)).confirmed_index)

    def test_single_candidate_uses_only_rho_and_window_count(self):
        gate = FrequencyGate(DetectionSettings(0.5, 1, 2))
        self.assertIsNone(gate.update((0.5,)).margin)
        self.assertEqual(gate.update((0.5,)).confirmed_index, 0)
        self.assertIsNone(gate.update((0.49,)).confirmed_index)

    def test_repeated_snapshots_and_post_gap_do_not_count_as_new_windows(self):
        stream = LiveStream(Settings((17, 18), window_s=1, harmonics=1))
        rate, burst = 1000, 200

        def send(start):
            t = (start + np.arange(burst)) / rate
            values = 7 * np.sin(2 * np.pi * 18 * t)
            now = (start + burst) / rate
            stream.ingest({
                "data": np.tile(values[:, None], (1, 8)),
                "sampling_rate": rate,
                "channel_map": tuple(range(1, 9)),
                "device": "test",
                "timestamp": 1 + start / rate,
                "received": now,
            })
            return stream.snapshot(now)

        for start in range(0, 1000, 200):
            first = send(start)
        self.assertEqual(first.decision.consecutive, 1)
        self.assertIsNone(first.decision.confirmed_index)
        for now in (1.01, 1.06, 1.12):
            self.assertIs(stream.snapshot(now).decision, first.decision)
        self.assertIs(send(1000).decision, first.decision)
        self.assertEqual(send(1200).decision.confirmed_index, 1)
        self.assertIsNone(send(1800).decision)
        for start in range(2000, 2800, 200):
            after_gap = send(start)
        self.assertEqual(after_gap.decision.consecutive, 1)
        self.assertIsNone(after_gap.decision.confirmed_index)
        self.assertIsNone(stream.snapshot(5.1).decision)
