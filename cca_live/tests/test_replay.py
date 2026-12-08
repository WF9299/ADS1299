import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from cca_live.core import CHANNELS, Settings
from cca_live.replay import analyze_recording
from cca_live.replay_files import Marker, Recording, load_recording, recording_choices


def batches(starts):
    for start in starts:
        t = (start + np.arange(20)) / 1000
        samples = np.tile((8 * np.sin(2 * np.pi * 18 * t))[:, None], (1, 8))
        flags = [0] * len(samples)
        if start == 500:
            flags[:3] = [21] * 3
        if start == 1500:
            flags[0] = 102
        yield {
            "data": samples.tolist(), "markers": flags, "timestamp": 1000 + start / 1000,
            "device": "test", "sampling_rate": 1000, "channel_map": list(CHANNELS),
        }


class ReplayTests(unittest.TestCase):
    def test_jsonl_and_exported_json_use_the_same_seekable_analysis(self):
        with TemporaryDirectory() as temp:
            paths = [Path(temp) / "capture.jsonl", Path(temp) / "capture.json"]
            rows = list(batches(range(0, 2500, 20)))
            paths[0].write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            paths[1].write_text(json.dumps({"batches": rows}), encoding="utf-8")
            timelines = [
                analyze_recording(load_recording(recording_choices(path)[0]), Settings(window_s=1))
                for path in paths
            ]
        timeline = timelines[0]
        self.assertEqual(timeline, timelines[1])
        self.assertAlmostEqual(timeline.duration_s, 2.5)
        self.assertEqual(tuple(mark.code for mark in timeline.markers), ("21", "102"))
        self.assertAlmostEqual(timeline.markers[0].seconds, 0.5)
        self.assertIsNone(timeline.at(0.8).result)
        self.assertIsNone(dict(timeline.at(1.2).channel_decisions)[1].confirmed_index)
        self.assertEqual(dict(timeline.at(1.8).channel_decisions)[1].confirmed_index, 8)
        rho, snr, confirmed = timeline.series(1, 8)
        self.assertTrue(np.isfinite(rho[confirmed]).all() and np.isfinite(snr[confirmed]).all())
        self.assertFalse(timeline.stimulus_markers)

    def test_seek_into_data_gap_clears_confirmations_and_rewarms(self):
        labels = tuple(f"CH{i}" for i in CHANNELS)
        packets = batches((*range(0, 2000, 20), *range(3000, 5000, 20)))
        timeline = analyze_recording(Recording(labels, packets, (Marker(3.0, "restart"),)), Settings(window_s=1))
        self.assertAlmostEqual(timeline.duration_s, 5.0)
        self.assertIsNotNone(timeline.at(1.8).result)
        self.assertIn("缺口", timeline.at(2.5).detail)
        self.assertIsNone(timeline.at(3.8).result)
        self.assertIsNotNone(timeline.at(4.2).result)
        self.assertIsNone(dict(timeline.at(4.2).channel_decisions)[1].confirmed_index)
        self.assertEqual(dict(timeline.at(4.5).channel_decisions)[1].confirmed_index, 8)
        self.assertTrue(any(a <= 2.1 and s.result is None for a, s in zip(timeline.times, timeline.snapshots) if a >= 2))
