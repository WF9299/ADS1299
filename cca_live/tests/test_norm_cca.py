import os
import unittest

import numpy as np

from cca_live.core import (
    CHANNELS,
    METHOD_CLASSIC_CCA,
    METHOD_HFB_DIPOLE_CCA,
    METHOD_NORM_CCA,
    LiveStream,
    Settings,
    WindowCCA,
)
from cca_live.detection import DetectionSettings, default_detection
from cca_live.replay import analyze_recording
from cca_live.replay_files import Recording


def _pink_noise(rng: np.random.Generator, n_samples: int, n_channels: int, fs: int = 1000) -> np.ndarray:
    white = rng.normal(0.0, 1.0, size=(n_samples, n_channels))
    spec = np.fft.rfft(white, axis=0)
    freqs = np.fft.rfftfreq(n_samples, 1.0 / fs)
    scale = 1.0 / np.maximum(freqs, 1.0)
    scale[0] = 0.0
    pink = np.fft.irfft(spec * scale[:, None], n=n_samples, axis=0)
    return pink / np.std(pink, axis=0, keepdims=True) * 12.0


class NormCcaTests(unittest.TestCase):
    def test_norm_cca_eliminates_1_over_f_low_frequency_bias(self):
        rng = np.random.default_rng(2026)
        fs = 1000
        win_s = 3.0
        n_total = 35_000
        pink = _pink_noise(rng, n_total, len(CHANNELS), fs)
        classic_stream = LiveStream(Settings(window_s=win_s, method=METHOD_CLASSIC_CCA), per_channel=True)
        norm_stream = LiveStream(Settings(window_s=win_s, method=METHOD_NORM_CCA), per_channel=True)

        classic_low = 0
        norm_low = 0
        classic_fa = 0
        norm_fa = 0
        total = 0
        freqs = Settings().frequencies
        burst = 250
        for start in range(0, n_total, burst):
            now = (start + burst) / fs
            pkt = {
                "data": pink[start:start + burst],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            }
            classic_stream.ingest(pkt)
            norm_stream.ingest(pkt)
            sc = classic_stream.snapshot(now)
            sn = norm_stream.snapshot(now)
            if sc.result and sn.result and sc.decision and sn.decision:
                total += 1
                if freqs[sc.decision.order[0]] <= 15.0:
                    classic_low += 1
                if freqs[sn.decision.order[0]] <= 15.0:
                    norm_low += 1
                if sc.decision.confirmed_index is not None:
                    classic_fa += 1
                if sn.decision.confirmed_index is not None:
                    norm_fa += 1

        # 1/f^2 noise biases classic CCA strongly toward 14-15 Hz and causes heavy false alarms;
        # norm_cca eliminates low-frequency bias and keeps k=2 false alarms low.
        self.assertGreater(total, 50)
        self.assertGreater(classic_low, norm_low)
        self.assertLessEqual(norm_low / total, 0.30)
        self.assertLessEqual(norm_fa / total, 0.05)
        self.assertLess(norm_fa, classic_fa)

    def test_norm_cca_detects_weak_18hz_across_window_lengths(self):
        rng = np.random.default_rng(7)
        fs = 1000
        columns = tuple((ch, ch - 1) for ch in CHANNELS)
        for win_s in (2.0, 3.0, 4.0, 5.0):
            with self.subTest(win_s=win_s):
                settings = Settings(window_s=win_s, method=METHOD_NORM_CCA)
                stream = LiveStream(settings, per_channel=True)
                n_total = round((win_s + 1.0) * fs)
                t = np.arange(n_total) / fs
                bg = _pink_noise(rng, n_total, len(CHANNELS), fs)
                alpha = 4.0 * np.sin(2 * np.pi * 10.0 * t)[:, None]
                ssvep = 1.6 * np.sin(2 * np.pi * 18.0 * t)[:, None]
                data = bg + alpha + ssvep
                burst = 250
                snap = None
                for start in range(0, n_total, burst):
                    stream.ingest({
                        "data": data[start:start + burst],
                        "sampling_rate": fs,
                        "channel_map": tuple(CHANNELS),
                        "device": "test",
                        "timestamp": 1.0 + start / fs,
                        "received": (start + burst) / fs,
                    })
                    snap = stream.snapshot((start + burst) / fs)
                self.assertIsNotNone(snap)
                self.assertIsNotNone(snap.decision)
                idx18 = settings.frequencies.index(18.0)
                self.assertEqual(snap.decision.confirmed_index, idx18)
                self.assertEqual(columns[0][0], 1)

    def test_top3_fusion_resists_loose_contact_channels(self):
        rng = np.random.default_rng(11)
        fs = 1000
        n_total = 4000
        t = np.arange(n_total) / fs
        data = _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.4
        # Only 3 occipital channels carry 18 Hz; 4 other channels carry massive loose-contact 1/f burst.
        for ch_idx in (4, 5, 7):
            data[:, ch_idx] += 2.2 * np.sin(2 * np.pi * 18.0 * t)
        for ch_idx in (0, 1, 2, 3):
            data[:, ch_idx] += _pink_noise(rng, n_total, 1, fs)[:, 0] * 12.0 + 30.0 * np.sin(2 * np.pi * 2.5 * t)

        settings = Settings(window_s=3.0, method=METHOD_NORM_CCA)
        stream = LiveStream(settings, per_channel=True)
        for start in range(0, n_total, 250):
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": (start + 250) / fs,
            })
            snap = stream.snapshot((start + 250) / fs)
        idx18 = settings.frequencies.index(18.0)
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, idx18)

    def test_classic_cca_mode_and_fused_replay_series(self):
        settings = Settings(window_s=1.0, method=METHOD_CLASSIC_CCA)
        self.assertEqual(settings.detection, default_detection(METHOD_CLASSIC_CCA))
        t = np.arange(2000) / 1000.0
        samples = np.tile((8.0 * np.sin(2 * np.pi * 18.0 * t))[:, None], (1, 8))
        packets = [
            {
                "data": samples[start:start + 200].tolist(),
                "timestamp": 100.0 + start / 1000.0,
                "device": "test",
                "sampling_rate": 1000,
                "channel_map": list(CHANNELS),
            }
            for start in range(0, 2000, 200)
        ]
        timeline = analyze_recording(Recording(tuple(f"CH{c}" for c in CHANNELS), packets, ()), settings)
        self.assertEqual(timeline.method, METHOD_CLASSIC_CCA)
        idx18 = settings.frequencies.index(18.0)
        rho, snr, confirmed = timeline.series(0, idx18)
        self.assertTrue(confirmed.any())
        self.assertTrue(np.all((rho[np.isfinite(rho)] >= 0.0) & (rho[np.isfinite(rho)] <= 1.0)))
        self.assertTrue(np.isfinite(snr[confirmed]).all())

    def test_qt_window_switches_method_and_renders_fused_row(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5 import QtWidgets
        from cca_live.app import AnalyzerWindow

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        window = AnalyzerWindow(port=0)
        try:
            self.assertEqual(window.table.rowCount(), len(CHANNELS) + 1)
            self.assertEqual(window.settings.method, METHOD_HFB_DIPOLE_CCA)
            self.assertEqual(window.table.item(0, 0).text(), "双极加权融合")
            self.assertAlmostEqual(window.settings.detection.min_rho, 1.60, places=2)

            norm_idx = window.method.findData(METHOD_NORM_CCA)
            self.assertGreaterEqual(norm_idx, 0)
            window.method.setCurrentIndex(norm_idx)
            window.apply_settings()
            self.assertEqual(window.settings.method, METHOD_NORM_CCA)
            self.assertEqual(window.table.item(0, 0).text(), "融合 (Top-3)")
            self.assertAlmostEqual(window.settings.detection.min_rho, 2.20, places=2)

            classic_idx = window.method.findData(METHOD_CLASSIC_CCA)
            self.assertGreaterEqual(classic_idx, 0)
            window.method.setCurrentIndex(classic_idx)
            window.apply_settings()
            self.assertEqual(window.settings.method, METHOD_CLASSIC_CCA)
            self.assertEqual(window.table.item(0, 0).text(), "联合 CCA")
            self.assertAlmostEqual(window.settings.detection.min_rho, 0.240, places=3)

            s2_idx = window.method.findData(METHOD_HFB_DIPOLE_CCA)
            window.method.setCurrentIndex(s2_idx)
            preset_idx = window.freq_preset.findText("11–24 Hz 常见 6 目标")
            self.assertGreaterEqual(preset_idx, 0)
            window.freq_preset.setCurrentIndex(preset_idx)
            window.apply_settings()
            self.assertEqual(window.settings.method, METHOD_HFB_DIPOLE_CCA)
            self.assertEqual(window.settings.frequencies, (12.0, 14.0, 16.0, 18.0, 20.0, 22.0))
            self.assertEqual(window.table.item(0, 0).text(), "双极加权融合")
            self.assertAlmostEqual(window.settings.detection.min_rho, 1.60, places=2)
            app.processEvents()
        finally:
            window.close()
            app.processEvents()

    def test_s2_cancels_ref_pollution_and_boosts_antiphase_dipole(self):
        rng = np.random.default_rng(42)
        fs = 1000
        win_s = 4.0
        n_total = 4500
        t = np.arange(n_total) / fs
        # Simulate REF carrying both 18 Hz common-mode leakage and strong 16.5 Hz interference,
        # while visual SSVEP creates opposite-sign potentials on two halves of the 2x5 array.
        ref = 1.8 * np.sin(2 * np.pi * 18.0 * t) + 12.0 * np.sin(2 * np.pi * 16.5 * t)
        ssvep_occ = 2.6 * np.sin(2 * np.pi * 18.0 * t)
        ssvep_top = 0.8 * np.sin(2 * np.pi * 18.0 * t)
        raw = np.zeros((n_total, len(CHANNELS)), dtype=float)
        for idx in (4, 5, 7):
            raw[:, idx] = ssvep_occ - ref
        for idx in (0, 1, 2, 3, 6):
            raw[:, idx] = ssvep_top - ref
        data = raw + _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.45

        settings = Settings(window_s=win_s, method=METHOD_HFB_DIPOLE_CCA)
        stream = LiveStream(settings, per_channel=True)
        snap = None
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
        idx18 = settings.frequencies.index(18.0)
        idx165 = settings.frequencies.index(16.5)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, idx18)
        # Monopolar physical channels alone suffer from REF's 16.5 Hz interference, while S2 suppresses it
        phys_mean_165 = float(np.mean([ch.scores[idx165] for ch in snap.result.channels]))
        self.assertLess(snap.result.scores[idx165], phys_mean_165)
        self.assertGreater(snap.result.scores[idx18], snap.result.scores[idx165])

    def test_s2_downweights_loose_contact_and_detects_11_to_24hz_with_harmonics(self):
        rng = np.random.default_rng(19)
        fs = 1000
        n_total = 4500
        t = np.arange(n_total) / fs
        freqs_11_24 = tuple(float(hz) for hz in range(11, 25))
        data = _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.35
        # Clean occipital signal at 12 Hz + 2nd harmonic 24 Hz (dipolar across REF)
        for ch_idx in (4, 5, 7):
            data[:, ch_idx] += 2.2 * np.sin(2 * np.pi * 12.0 * t) + 1.0 * np.sin(2 * np.pi * 24.0 * t)
        for ch_idx in (0, 6):
            data[:, ch_idx] -= 1.0 * np.sin(2 * np.pi * 12.0 * t)
        # Corrupt CH2, CH3, CH4 with severe 15-45 Hz electrode pops + 55-95 Hz EMG
        emg = (
            6.0 * np.sin(2 * np.pi * 67.0 * t)
            + 6.0 * np.sin(2 * np.pi * 79.0 * t)
            + 6.0 * np.sin(2 * np.pi * 89.0 * t)
        )
        pop = 160.0 * np.exp(-0.5 * ((t - 2.2) / 0.008) ** 2) + 140.0 * np.exp(-0.5 * ((t - 3.6) / 0.008) ** 2)
        for bad_idx in (1, 2, 3):
            data[:, bad_idx] += emg + pop

        settings = Settings(frequencies=freqs_11_24, window_s=3.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA)
        stream = LiveStream(settings, per_channel=True)
        snap = None
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, freqs_11_24.index(12.0))

    def test_s2_suppresses_1_over_f_pink_noise_false_alarms(self):
        rng = np.random.default_rng(2027)
        fs = 1000
        n_total = 35_000
        pink = _pink_noise(rng, n_total, len(CHANNELS), fs)
        s2_stream = LiveStream(Settings(window_s=3.0, method=METHOD_HFB_DIPOLE_CCA), per_channel=True)
        freqs = s2_stream.settings.frequencies
        low_wins = 0
        false_alarms = 0
        total = 0
        burst = 250
        for start in range(0, n_total, burst):
            now = (start + burst) / fs
            s2_stream.ingest({
                "data": pink[start:start + burst],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = s2_stream.snapshot(now)
            if snap.result and snap.decision:
                total += 1
                if freqs[snap.decision.order[0]] <= 15.0:
                    low_wins += 1
                if snap.decision.confirmed_index is not None:
                    false_alarms += 1
        self.assertGreater(total, 50)
        self.assertLessEqual(low_wins / total, 0.30)
        self.assertLessEqual(false_alarms / total, 0.05)

    def test_s2_replay_and_single_channel_fallback(self):
        t = np.arange(3000) / 1000.0
        samples = np.tile((6.0 * np.sin(2 * np.pi * 18.0 * t))[:, None], (1, 8))
        packets = [
            {
                "data": samples[start:start + 200].tolist(),
                "timestamp": 100.0 + start / 1000.0,
                "device": "test",
                "sampling_rate": 1000,
                "channel_map": list(CHANNELS),
            }
            for start in range(0, 3000, 200)
        ]
        for ch_sel in (CHANNELS, (6,)):
            settings = Settings(window_s=1.0, channels=ch_sel, method=METHOD_HFB_DIPOLE_CCA)
            timeline = analyze_recording(Recording(tuple(f"CH{c}" for c in CHANNELS), packets, ()), settings)
            self.assertEqual(timeline.method, METHOD_HFB_DIPOLE_CCA)
            idx18 = settings.frequencies.index(18.0)
            rho, snr, confirmed = timeline.series(0, idx18)
            self.assertTrue(confirmed.any())
            self.assertTrue(np.all(rho[np.isfinite(rho)] > 0.0))
            self.assertTrue(np.isfinite(snr[confirmed]).all())

    def test_zero_ringing_mains_removal_preserves_17hz_and_24hz_under_1800uv_50hz(self):
        rng = np.random.default_rng(101)
        fs = 1000
        cands = (16.0, 17.0, 18.0, 19.0, 20.0, 24.0)
        for target_hz in (17.0, 24.0):
            with self.subTest(target_hz=target_hz):
                settings = Settings(frequencies=cands, window_s=4.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA)
                stream = LiveStream(settings, per_channel=True)
                n_total = 4500
                t = np.arange(n_total) / fs
                data = _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.25
                mains = 1800.0 * np.sin(2 * np.pi * 49.95 * t)[:, None]
                ssvep = (1.5 * np.sin(2 * np.pi * target_hz * t) + 0.6 * np.sin(2 * np.pi * (2 * target_hz) * t))[:, None]
                data = data + mains + ssvep
                snap = None
                for start in range(0, n_total, 250):
                    now = (start + 250) / fs
                    stream.ingest({
                        "data": data[start:start + 250],
                        "sampling_rate": fs,
                        "channel_map": tuple(CHANNELS),
                        "device": "test",
                        "timestamp": 1.0 + start / fs,
                        "received": now,
                    })
                    snap = stream.snapshot(now)
                self.assertIsNotNone(snap)
                self.assertIn(50, snap.result.notches)
                self.assertIsNotNone(snap.decision)
                self.assertEqual(snap.decision.confirmed_index, cands.index(target_hz))

    def test_s2_excludes_one_arm_pga_railed_channels_from_fusion(self):
        rng = np.random.default_rng(202)
        fs = 1000
        cands = (16.0, 17.0, 18.0, 19.0, 20.0, 24.0)
        settings = Settings(frequencies=cands, window_s=4.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA)
        stream = LiveStream(settings, per_channel=True)
        n_total = 4500
        t = np.arange(n_total) / fs
        data = _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.30
        for ch_idx in (2, 3, 4, 5):  # CH3..CH6 carry clean 17 Hz SSVEP
            data[:, ch_idx] += 1.6 * np.sin(2 * np.pi * 17.0 * t)
        # Corrupt CH1 & CH8 with massive mirrored 50 Hz + 20 Hz one-arm PGA railing
        cm = 1800.0 * np.sin(2 * np.pi * 49.95 * t) + 35.0 * np.sin(2 * np.pi * 20.0 * t)
        data[:, 0] = cm + rng.normal(0.0, 0.5, size=n_total)
        data[:, 7] = -cm + rng.normal(0.0, 0.5, size=n_total)

        snap = None
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.result.railed_channels, (1, 8))
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, cands.index(17.0))

    def test_s2_does_not_over_exclude_linear_earclip_50hz_and_keeps_rest_fpr_low(self):
        rng = np.random.default_rng(303)
        fs = 1000
        n_total = 25_000
        t = np.arange(n_total) / fs
        gains = np.array([0.82, 0.90, 0.96, 1.00, 0.98, 0.85, 0.92])
        mains = 520.0 * np.sin(2 * np.pi * 49.95 * t)
        cm_10_45 = 14.0 * _pink_noise(rng, n_total, 1, fs)[:, 0]
        data = np.zeros((n_total, len(CHANNELS)), dtype=float)
        active = (0, 1, 2, 4, 5, 6, 7)
        for pos, ch_idx in enumerate(active):
            data[:, ch_idx] = gains[pos] * (mains + cm_10_45) + _pink_noise(rng, n_total, 1, fs)[:, 0] * 0.25

        cands = (16.0, 17.0, 18.0, 19.0, 20.0, 24.0)
        stream = LiveStream(Settings(frequencies=cands, window_s=4.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA))
        total = 0
        false_alarms = 0
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "active_channel_mask": 0xF7,
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
            if snap.result and snap.decision:
                total += 1
                self.assertEqual(snap.result.railed_channels, ())
                if snap.decision.confirmed_index is not None:
                    false_alarms += 1
        self.assertGreater(total, 50)
        self.assertLessEqual(false_alarms / total, 0.05)

    def test_s2_suppresses_unequal_gain_common_mode_noise_under_earclip_ref(self):
        rng = np.random.default_rng(404)
        fs = 1000
        n_total = 5500
        t = np.arange(n_total) / fs
        gains = np.array([0.20, 0.80, 0.90, 1.00, 0.95, 0.25, 0.80, 0.85])
        # Build broadband rank-1 10-45 Hz common-mode interference (~12 uV RMS at unit gain).
        raw_cm = rng.normal(0.0, 1.0, size=n_total)
        spec = np.fft.rfft(raw_cm)
        freqs = np.fft.rfftfreq(n_total, 1.0 / fs)
        spec[(freqs < 10.0) | (freqs > 45.0)] = 0.0
        cm_wave = np.fft.irfft(spec, n=n_total)
        cm_wave = cm_wave / np.std(cm_wave) * 12.0

        ssvep = 1.0 * np.sin(2 * np.pi * 18.0 * t) + 0.5 * np.sin(2 * np.pi * 36.0 * t)
        data = gains[None, :] * cm_wave[:, None] + ssvep[:, None] + _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.20
        cands = (16.0, 17.0, 18.0, 19.0, 20.0, 24.0)
        stream = LiveStream(Settings(frequencies=cands, window_s=4.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA), per_channel=True)
        snap = None
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, cands.index(18.0))

    def test_s2_detects_nonlinear_100hz_even_harmonic_pga_clipping(self):
        rng = np.random.default_rng(505)
        fs = 1000
        n_total = 4500
        t = np.arange(n_total) / fs
        cands = (16.0, 17.0, 18.0, 19.0, 20.0, 24.0)
        data = _pink_noise(rng, n_total, len(CHANNELS), fs) * 0.25
        for ch_idx in (1, 2, 3, 4, 6, 7):
            data[:, ch_idx] += 1.6 * np.sin(2 * np.pi * 17.0 * t)
        clipped = (
            300.0 * np.sin(2 * np.pi * 49.95 * t)
            + 45.0 * np.sin(2 * np.pi * 99.90 * t)
            + 25.0 * np.sin(2 * np.pi * 20.0 * t)
        )
        data[:, 0] = clipped + rng.normal(0.0, 0.3, size=n_total)
        data[:, 5] = clipped + rng.normal(0.0, 0.3, size=n_total)

        stream = LiveStream(Settings(frequencies=cands, window_s=4.0, harmonics=2, method=METHOD_HFB_DIPOLE_CCA), per_channel=True)
        snap = None
        for start in range(0, n_total, 250):
            now = (start + 250) / fs
            stream.ingest({
                "data": data[start:start + 250],
                "sampling_rate": fs,
                "channel_map": tuple(CHANNELS),
                "device": "test",
                "timestamp": 1.0 + start / fs,
                "received": now,
            })
            snap = stream.snapshot(now)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.result.railed_channels, (1, 6))
        self.assertIsNotNone(snap.decision)
        self.assertEqual(snap.decision.confirmed_index, cands.index(17.0))
