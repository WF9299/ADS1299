from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.p300_recording import CAPTURE_DIR, eeg_record, start_recording


class RecordingTests(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 14, 54, 22)

    def test_names_and_exclusive_creation(self):
        self.assertEqual(CAPTURE_DIR.name, "capture")
        with TemporaryDirectory() as root:
            path = Path(root) / "capture"
            first = start_recording(" _zxy ", "18HZ", directory=path, now=self.NOW)
            try:
                second = start_recording("zxy", "18HZ", directory=path, now=self.NOW)
                try:
                    self.assertEqual(first.path, path / "261208_145422_zxy_18HZ.jsonl")
                    self.assertEqual(second.path, path / "261208_145422_zxy_18HZ_02.jsonl")
                finally:
                    second.close()
            finally:
                first.close()

    def test_invalid_names_do_not_create_a_capture_file(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "capture"
            for subject, project in (("", "18HZ"), ("zxy", " _ "), ("..\\x", "18HZ")):
                with self.assertRaises(ValueError):
                    start_recording(subject, project, directory=path, now=self.NOW)
            self.assertFalse(path.exists())

    def test_closing_flushes_records_and_keeps_routing_metadata(self):
        packet = {
            "data": [[1.] * 8], "sampling_rate": 1000, "timestamp": 1.5,
            "device": "seu", "markers": [21], "eeg_type": 0, "received": 4,
            "channel_mode": "six_to_eight", "channel_map": [1, 2, 3, 4, 5, 6, 5, 6],
            "source_active_channel_mask": 63, "active_channel_mask": 255,
            "vref_v": 4.5, "pga_gain": 24, "bias": "enabled", "bias_mask": 63, "bias_verified": True,
        }
        with TemporaryDirectory() as root:
            writer = start_recording("zxy", "18HZ", directory=Path(root), now=self.NOW)
            for _ in range(5):
                writer.submit(packet)
            writer.close()
            self.assertIsNone(writer.error)
            self.assertEqual(writer.written, 5)
            saved = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(saved, [eeg_record(packet)] * 5)
            self.assertEqual(saved[0]["eeg_type"], 1)
            self.assertNotIn("received", saved[0])
            self.assertEqual(saved[0]["channel_map"], packet["channel_map"])
            self.assertEqual(saved[0]["bias_mask"], 63)
