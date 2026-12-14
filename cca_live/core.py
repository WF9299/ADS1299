"""Regularized covariance CCA on the latest native-rate EEG window."""
from dataclasses import dataclass, replace
import math
import re
import time

import numpy as np
from scipy import fft, linalg, signal

from .detection import Decision, DetectionSettings, FrequencyGate, default_detection


DEFAULT_FREQUENCIES = tuple(float(hz) for hz in np.arange(14, 22.5, 0.5))
CHANNELS = tuple(range(1, 9))
UPDATE_SECONDS = 0.25
RAIL_FRACTION = 8_388_600 / 8_388_607
COVARIANCE_RIDGE = 1e-4
METHOD_HFB_DIPOLE_CCA = "hfb_dipole_cca"
METHOD_NORM_CCA = "norm_cca"
METHOD_CLASSIC_CCA = "classic_cca"
METHODS = (METHOD_HFB_DIPOLE_CCA, METHOD_NORM_CCA, METHOD_CLASSIC_CCA)
NORM_BG_FLOOR = 0.015
NORM_RATIO_CAP = 20.0
FUSED_TOP_K = 3
HFB_HARMONIC_WEIGHTS = (1.0, 0.55, 0.25, 0.15)
HFB_BG_POWER_FLOOR = 1e-6
HFB_RATIO_CAP = 10.0
HFB_EMA_ALPHA = 0.35
HFB_POP_SCALE_UV = 35.0
HFB_EMG_SCALE_UV = 2.5
HFB_TUKEY_ALPHA = 0.15
HFB_MIN_CLEAN_CHANNELS = 3
MAINS_GUARD_HZ = 1.0
PGA_RAIL_50HZ_UV = 700.0
PGA_THD_50HZ_UV = 200.0
PGA_THD_100_RATIO = 0.08
PGA_MIRROR_50HZ_UV = 120.0
PGA_MIRROR_CORR = 0.96
PGA_MIRROR_MIN_STD_UV = 1.0


def parse_frequencies(text: str) -> tuple[float, ...]:
    tokens = re.split(r"[\s,，]+", text.strip())
    try:
        return tuple(sorted(set(map(float, tokens))))
    except ValueError as exc:
        raise ValueError("请输入候选频率，用逗号或空格分隔") from exc


@dataclass(frozen=True)
class Settings:
    frequencies: tuple[float, ...] = DEFAULT_FREQUENCIES
    channels: tuple[int, ...] = CHANNELS
    window_s: float = 3.0
    harmonics: int = 2
    detection: DetectionSettings | None = None
    method: str = METHOD_HFB_DIPOLE_CCA

    def __post_init__(self) -> None:
        if self.method not in METHODS:
            raise ValueError("不支持的分析算法")
        if self.detection is None:
            object.__setattr__(self, "detection", default_detection(self.method))
        if not 1 <= len(self.frequencies) <= 60 or any(
            not math.isfinite(hz) or not 1 <= hz <= 100 for hz in self.frequencies
        ):
            raise ValueError("请输入 1–60 个候选频率，每个须在 1–100 Hz 内")
        if not self.channels or any(ch not in CHANNELS for ch in self.channels):
            raise ValueError("请至少选一个物理通道")
        if not 1 <= self.window_s <= 10 or not 1 <= self.harmonics <= 4:
            raise ValueError("分析窗口须为 1–10 秒，谐波数须为 1–4")


@dataclass(frozen=True)
class ChannelResult:
    channel: int
    scores: tuple[float, ...]
    snr_db: tuple[float | None, ...]


@dataclass(frozen=True)
class Result:
    scores: tuple[float, ...]
    used_channels: tuple[int, ...]
    excluded_channels: tuple[tuple[int, str], ...]
    band: tuple[float, float]
    notches: tuple[int, ...]
    channels: tuple[ChannelResult, ...] = ()
    fused_snr_db: tuple[float | None, ...] = ()
    railed_channels: tuple[int, ...] = ()


def standardize(data: np.ndarray) -> np.ndarray:
    return (data - data.mean(axis=0)) / data.std(axis=0)


def covariance_factor(data: np.ndarray) -> np.ndarray:
    covariance = data.T @ data / len(data)
    covariance.flat[::len(covariance) + 1] += COVARIANCE_RIDGE
    return linalg.cholesky(covariance, lower=True, check_finite=False)


def _hfb_quality_weights(raw_matrix: np.ndarray, sampling_rate: int) -> np.ndarray:
    """Compute M2-aligned inverse-variance channel quality weights from 15-45 Hz pop peak and 55-95 Hz EMG."""
    n_samples, n_cols = raw_matrix.shape
    if n_cols == 0 or n_samples < 4:
        return np.ones(n_cols, dtype=float)
    t_axis = np.arange(n_samples, dtype=float) / float(sampling_rate)
    tc = t_axis - t_axis.mean()
    tden = float(np.dot(tc, tc))
    xc = raw_matrix - raw_matrix.mean(axis=0)
    slopes = (tc @ xc) / tden if tden > 0 else np.zeros(n_cols, dtype=float)
    xd = xc - np.outer(tc, slopes)

    freqs = np.fft.rfftfreq(n_samples, d=1.0 / sampling_rate)
    hann = np.hanning(n_samples)[:, None]
    hann_pow = float(np.sum(hann * hann))
    psd_scale = 2.0 / (n_samples * hann_pow) if hann_pow > 0 else 0.0
    pb = psd_scale * (np.abs(np.fft.rfft(xd * hann, axis=0)) ** 2)
    m_emg = (freqs >= 55.0) & (freqs <= 95.0)
    emg = np.sqrt(np.sum(pb[m_emg], axis=0)) if np.any(m_emg) else np.zeros(n_cols, dtype=float)

    m_hf = (freqs >= 15.0) & (freqs <= 45.0)
    if np.any(m_hf):
        xr = np.fft.rfft(xd, axis=0)
        xbp = np.zeros_like(xr)
        xbp[m_hf] = xr[m_hf]
        pad = max(1, min(n_samples // 20, (n_samples - 2) // 2))
        y = np.fft.irfft(xbp, n=n_samples, axis=0)[pad:-pad]
        pop_pk = np.max(np.abs(y), axis=0) if len(y) else np.zeros(n_cols, dtype=float)
    else:
        pop_pk = np.zeros(n_cols, dtype=float)
    return 1.0 / (1.0 + (pop_pk / HFB_POP_SCALE_UV) ** 2 + (emg / HFB_EMG_SCALE_UV) ** 2)


def _build_mains_projector(count: int, sampling_rate: int, notches: tuple[int, ...]) -> np.ndarray:
    """Build an orthonormal narrowband Taylor sinusoid projector for zero-ringing mains subtraction."""
    if not notches or count < 8:
        return np.empty((count, 0), dtype=float)
    t_axis = np.arange(count, dtype=float) / float(sampling_rate)
    duration = count / float(sampling_rate)
    tc = (t_axis - t_axis.mean()) / max(duration / 2.0, 1e-6)
    order = 3 if duration >= 3.0 else 2
    cols: list[np.ndarray] = []
    for mains_hz in notches:
        if mains_hz >= sampling_rate / 2.0 - 0.5:
            continue
        ang = 2.0 * np.pi * float(mains_hz) * t_axis
        c = np.cos(ang)
        s = np.sin(ang)
        for p in range(order + 1):
            tpow = tc ** p
            cols.append(tpow * c)
            cols.append(tpow * s)
    if not cols:
        return np.empty((count, 0), dtype=float)
    q_mat, _ = np.linalg.qr(np.column_stack(cols), mode="reduced")
    return np.ascontiguousarray(q_mat)


def _detect_pga_railed(raw_matrix: np.ndarray, sampling_rate: int) -> np.ndarray:
    """Flag channels showing one-arm PGA common-mode railing (overload, 100 Hz clipping THD, or anti-phase mirroring)."""
    n_samples, n_cols = raw_matrix.shape
    railed = np.zeros(n_cols, dtype=bool)
    if n_cols == 0 or n_samples < 8 or sampling_rate <= 100:
        return railed
    t_axis = np.arange(n_samples, dtype=float) / float(sampling_rate)
    a50 = 2.0 * np.abs(np.exp(-2j * np.pi * 50.0 * t_axis) @ raw_matrix) / float(n_samples)
    railed |= a50 >= PGA_RAIL_50HZ_UV
    if sampling_rate > 200:
        a100 = 2.0 * np.abs(np.exp(-2j * np.pi * 100.0 * t_axis) @ raw_matrix) / float(n_samples)
        railed |= (a50 >= PGA_THD_50HZ_UV) & (a100 >= PGA_THD_100_RATIO * a50)
    if n_cols >= 2:
        freqs = np.fft.rfftfreq(n_samples, d=1.0 / sampling_rate)
        m_cm = (freqs >= 10.0) & (freqs <= 45.0)
        if np.any(m_cm):
            spec = np.fft.rfft(raw_matrix, axis=0)
            spec_bp = np.zeros_like(spec)
            spec_bp[m_cm] = spec[m_cm]
            xbp = np.fft.irfft(spec_bp, n=n_samples, axis=0)
            stds = xbp.std(axis=0)
            valid = (a50 >= PGA_MIRROR_50HZ_UV) & (stds > PGA_MIRROR_MIN_STD_UV)
            if int(np.sum(valid)) >= 2:
                corr = np.corrcoef(xbp[:, valid].T)
                np.fill_diagonal(corr, 0.0)
                mirrored = np.min(corr, axis=1) <= -PGA_MIRROR_CORR
                railed[np.where(valid)[0][mirrored]] = True
    return railed


class WindowCCA:
    """Cache the reference whitening for one sampling rate and configuration."""

    def __init__(self, settings: Settings, sampling_rate: int):
        self.count = round(sampling_rate * settings.window_s)
        self.sampling_rate = sampling_rate
        self.harmonics = settings.harmonics
        self.method = settings.method
        frequencies = np.asarray(settings.frequencies, dtype=float)
        self.frequencies = frequencies
        self.snr_window = signal.windows.hann(self.count, sym=False)[:, None]
        self.snr_fft_size = fft.next_fast_len(8 * self.count, real=True)
        self.snr_bins = fft.rfftfreq(self.snr_fft_size, 1 / sampling_rate)
        # Keep the noise estimates outside the Hann main lobe at every window length.
        offsets = np.array([0, -4, -3, -2, 2, 3, 4]) * sampling_rate / self.count
        self.snr_targets = frequencies[:, None] + offsets
        self.snr_targets[(self.snr_targets <= 0) | (self.snr_targets >= sampling_rate / 2)] = np.nan
        harmonics = frequencies[:, None] * np.arange(1, self.harmonics + 1)
        highest = float(harmonics.max())
        high = min(0.48 * sampling_rate, max(45.0, highest + 3.0))
        if highest >= high:
            raise ValueError(f"{sampling_rate} SPS 下无法分析 {highest:g} Hz 谐波；请减少谐波数或候选频率")

        notches = []
        for mains_hz in (50, 100):
            if mains_hz < sampling_rate / 2 and np.min(np.abs(harmonics - mains_hz)) > MAINS_GUARD_HZ:
                notches.append(mains_hz)
        self.notches = tuple(notches)

        self.bg_freqs = None
        self.bg_index_map: tuple[tuple[int, ...], ...] = ()
        self.whitened_bg_refs = None
        self._hfb_weights = np.empty(0, dtype=float)
        self._hfb_tables: tuple[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, tuple[tuple[int, ...], ...]], ...] = ()
        if self.method == METHOD_NORM_CCA:
            df = sampling_rate / self.count
            bg_offsets = np.array([-4, -3, -2, 2, 3, 4], dtype=float) * df
            raw_bgs: list[list[float]] = []
            valid_pool: list[float] = []
            h_mult = np.arange(1, self.harmonics + 1, dtype=float)
            for freq in frequencies:
                row_bgs: list[float] = []
                for offset in bg_offsets:
                    cand = round(float(freq + offset), 6)
                    if cand <= 2.0 or cand * self.harmonics >= high - 0.5:
                        continue
                    if self.notches and any(
                        np.min(np.abs(cand * h_mult - mains_hz)) <= 1.5 for mains_hz in self.notches
                    ):
                        continue
                    row_bgs.append(cand)
                    valid_pool.append(cand)
                raw_bgs.append(row_bgs)
            if valid_pool:
                bg_freqs = np.unique(np.asarray(valid_pool, dtype=float))
                self.bg_freqs = bg_freqs
                self.bg_index_map = tuple(
                    tuple(int(np.searchsorted(bg_freqs, val)) for val in row)
                    for row in raw_bgs
                )
                low = max(4.0, float(bg_freqs.min()) - 1.5)
                if float(frequencies.min()) < 8.0:
                    low = min(low, float(frequencies.min()) / 2)
                low = min(low, high - 2.0)
            else:
                low = min(6.0, float(frequencies.min()) / 2)
        elif self.method == METHOD_HFB_DIPOLE_CCA:
            df = sampling_rate / float(self.count)
            bg_offsets = np.array([-4, -3, -2, 2, 3, 4], dtype=float) * df
            raw_h1_pool: list[float] = []
            for freq in frequencies:
                for offset in bg_offsets:
                    cand = round(float(freq + offset), 6)
                    if cand <= 2.0 or cand >= high - 0.5:
                        continue
                    if self.notches and any(abs(cand - mains_hz) <= 1.8 for mains_hz in self.notches):
                        continue
                    raw_h1_pool.append(cand)
            if raw_h1_pool:
                low = max(4.0, float(min(raw_h1_pool)) - 1.5)
                if float(frequencies.min()) < 8.0:
                    low = min(low, float(frequencies.min()) / 2)
                low = min(low, high - 2.0)
            else:
                low = min(6.0, float(frequencies.min()) / 2)
        else:
            low = min(6.0, float(frequencies.min()) / 2)

        self.band = (low, high)
        self.sos = signal.butter(4, self.band, fs=sampling_rate, btype="bandpass", output="sos")
        self._mains_q = _build_mains_projector(self.count, sampling_rate, self.notches)
        self._hfb_taper = signal.windows.tukey(self.count, HFB_TUKEY_ALPHA)[:, None]

        t = np.arange(self.count, dtype=float) / sampling_rate
        if self.method == METHOD_HFB_DIPOLE_CCA:
            weights = np.asarray(HFB_HARMONIC_WEIGHTS[:self.harmonics], dtype=float)
            self._hfb_weights = weights / float(weights.sum())
            df = sampling_rate / float(self.count)
            bg_offsets = np.array([-4, -3, -2, 2, 3, 4], dtype=float) * df
            tables = []
            for h in range(1, self.harmonics + 1):
                target_freqs = h * frequencies
                ang_t = 2.0 * np.pi * t[:, None] * target_freqs[None, :]
                cos_t = np.ascontiguousarray(np.cos(ang_t))
                sin_t = np.ascontiguousarray(np.sin(ang_t))
                row_bgs_h: list[list[float]] = []
                pool_h: list[float] = []
                for fh in target_freqs:
                    row_bgs = []
                    for offset in bg_offsets:
                        cand = round(float(fh + offset), 6)
                        if cand <= 2.0 or cand >= high - 0.5:
                            continue
                        if self.notches and any(abs(cand - mains_hz) <= 0.9 for mains_hz in self.notches):
                            continue
                        row_bgs.append(cand)
                        pool_h.append(cand)
                    row_bgs_h.append(row_bgs)
                if pool_h:
                    uniq_b = np.unique(np.asarray(pool_h, dtype=float))
                    ang_b = 2.0 * np.pi * t[:, None] * uniq_b[None, :]
                    cos_b = np.ascontiguousarray(np.cos(ang_b))
                    sin_b = np.ascontiguousarray(np.sin(ang_b))
                    bg_map = tuple(
                        tuple(int(np.searchsorted(uniq_b, val)) for val in row)
                        for row in row_bgs_h
                    )
                else:
                    cos_b = np.empty((self.count, 0), dtype=float)
                    sin_b = np.empty((self.count, 0), dtype=float)
                    bg_map = tuple(() for _ in target_freqs)
                tables.append((cos_t, sin_t, cos_b, sin_b, bg_map))
            self._hfb_tables = tuple(tables)
            self.whitened_refs = np.empty((self.count, 0), dtype=float)
        else:
            self.whitened_refs = self._build_whitened_refs(frequencies, t)
            if self.bg_freqs is not None and len(self.bg_freqs):
                self.whitened_bg_refs = self._build_whitened_refs(self.bg_freqs, t)

    def _build_whitened_refs(self, freqs: np.ndarray, t: np.ndarray) -> np.ndarray:
        """Build and Cholesky-whiten sinusoidal harmonic references for each frequency."""
        harmonics = freqs[:, None] * np.arange(1, self.harmonics + 1)
        references = []
        for targets in harmonics:
            phase = 2 * np.pi * t[:, None] * targets
            reference = standardize(np.column_stack((np.sin(phase), np.cos(phase))))
            references.append(linalg.solve_triangular(
                covariance_factor(reference), reference.T, lower=True, check_finite=False
            ).T)
        return np.ascontiguousarray(np.hstack(references))

    def _per_channel_cca(self, eeg: np.ndarray, refs: np.ndarray, n_freqs: int) -> np.ndarray:
        """Compute per-channel regularized CCA scores against pre-whitened references."""
        cross_covariance = eeg.T @ refs / self.count
        projections = cross_covariance.reshape(eeg.shape[1], n_freqs, 2 * self.harmonics)
        correlations = np.linalg.norm(projections, axis=2) / math.sqrt(1 + COVARIANCE_RIDGE)
        return np.clip(correlations, 0, 1)

    def _joint_classic_cca(self, eeg: np.ndarray) -> np.ndarray:
        """Compute multi-channel regularized CCA scores across selected channels."""
        cross_covariance = eeg.T @ self.whitened_refs / self.count
        whitened = linalg.solve_triangular(
            covariance_factor(eeg), cross_covariance, lower=True, check_finite=False
        )
        blocks = whitened.T.reshape(-1, 2 * self.harmonics, eeg.shape[1])
        gram = blocks @ np.swapaxes(blocks, 1, 2)
        return np.sqrt(np.clip(np.linalg.eigvalsh(gram)[:, -1], 0, 1))

    def _remove_mains(self, data: np.ndarray) -> np.ndarray:
        if self._mains_q.shape[1] == 0:
            return data
        return data - self._mains_q @ (self._mains_q.T @ data)

    def _hfb_harmonic_scores(self, eeg_std: np.ndarray) -> np.ndarray:
        """Compute harmonic-decayed locally normalized amplitude ratios per column."""
        n_cols = eeg_std.shape[1]
        n_freqs = len(self.frequencies)
        total = np.zeros((n_cols, n_freqs), dtype=float)
        inv_count = 1.0 / float(self.count)
        for h_idx, (cos_t, sin_t, cos_b, sin_b, bg_map) in enumerate(self._hfb_tables):
            ct = (eeg_std.T @ cos_t) * inv_count
            st = (eeg_std.T @ sin_t) * inv_count
            p_t = ct * ct + st * st
            if cos_b.shape[1] > 0:
                cb = (eeg_std.T @ cos_b) * inv_count
                sb = (eeg_std.T @ sin_b) * inv_count
                p_b_all = cb * cb + sb * sb
            else:
                p_b_all = None
            ratios_h = np.empty((n_cols, n_freqs), dtype=float)
            for ci, bg_indices in enumerate(bg_map):
                if p_b_all is not None and bg_indices:
                    p_b = np.mean(p_b_all[:, bg_indices], axis=1)
                else:
                    p_b = np.full(n_cols, HFB_BG_POWER_FLOOR, dtype=float)
                ratios_h[:, ci] = np.minimum(
                    np.sqrt(p_t[:, ci] / np.maximum(p_b, HFB_BG_POWER_FLOOR)),
                    HFB_RATIO_CAP,
                )
            total += float(self._hfb_weights[h_idx]) * ratios_h
        return total

    def _channel_snr(self, data: np.ndarray) -> tuple[tuple[float | None, ...], ...]:
        # Estimate base-frequency power from the detrended input before the CCA bandpass.
        spectrum = fft.rfft(data * self.snr_window, n=self.snr_fft_size, axis=0)
        power = np.abs(spectrum)**2
        targets = self.snr_targets.ravel()
        result = []
        for column in power.T:
            sampled = np.interp(targets, self.snr_bins, column).reshape(self.snr_targets.shape)
            reference = np.nanmean(sampled[:, 1:], axis=1)
            result.append(tuple(
                float(10 * (np.log10(fundamental) - np.log10(background)))
                if fundamental > 0 and background > 0 else None
                for fundamental, background in zip(sampled[:, 0], reference)
            ))
        return tuple(result)

    def analyze(
        self, data: np.ndarray, columns: tuple[tuple[int, int], ...],
        unavailable: tuple[int, ...], fullscale_uv: float | None, *, per_channel: bool = False,
    ) -> Result:
        excluded = [(channel, "未启用或未传输") for channel in unavailable]
        indices, used = [], []
        for channel, column in columns:
            series = data[:, column]
            if not np.all(np.isfinite(series)):
                excluded.append((channel, "非有限值"))
            elif fullscale_uv is not None and np.mean(np.abs(series) >= RAIL_FRACTION * fullscale_uv) >= 0.001:
                excluded.append((channel, "削顶"))
            elif np.ptp(series) <= 0.05:
                excluded.append((channel, "无变化"))
            else:
                indices.append(column)
                used.append(channel)
        if not used:
            return Result((), (), tuple(sorted(excluded)), self.band, self.notches)

        centered = signal.detrend(data[:, indices], axis=0)
        demains = self._remove_mains(centered)
        filtered = signal.sosfiltfilt(self.sos, demains, axis=0)
        keep = filtered.std(axis=0) > 1e-4
        excluded.extend((channel, "有效频带内无变化") for channel, ok in zip(used, keep) if not ok)
        used = tuple(channel for channel, ok in zip(used, keep) if ok)
        if not used:
            return Result((), (), tuple(sorted(excluded)), self.band, self.notches)

        eeg = standardize(filtered[:, keep])
        if self.method == METHOD_HFB_DIPOLE_CCA:
            raw_clean_pre_mains = centered[:, keep]
            raw_clean = demains[:, keep]
            filt_clean = filtered[:, keep]
            railed_mask = _detect_pga_railed(raw_clean_pre_mains, self.sampling_rate)
            railed_channels = tuple(channel for channel, is_r in zip(used, railed_mask) if is_r)
            eeg_tapered = standardize(filt_clean * self._hfb_taper)
            phys_scores = self._hfb_harmonic_scores(eeg_tapered)
            n_phys = raw_clean.shape[1]
            fusion_indices = np.where(~railed_mask)[0]
            if len(fusion_indices) < min(HFB_MIN_CLEAN_CHANNELS, n_phys):
                fusion_indices = np.arange(n_phys)
            fusion_base = raw_clean[:, fusion_indices]
            fusion_filt = filt_clean[:, fusion_indices]
            n_fus = fusion_base.shape[1]
            if n_fus >= 2:
                qw_phys = _hfb_quality_weights(fusion_base, self.sampling_rate)
                _, _, vt = np.linalg.svd(fusion_filt * np.sqrt(qw_phys)[None, :], full_matrices=False)
                v1 = vt[0]
                pc1_f = fusion_filt @ v1
                pc1_r = fusion_base @ v1
                pc1_den = float(np.dot(pc1_f, pc1_f)) + 1e-9
                betas = (pc1_f @ fusion_filt) / pc1_den
                def_r = fusion_base - np.outer(pc1_r, betas)
                def_f = fusion_filt - np.outer(pc1_f, betas)

                norms2 = np.sum(fusion_filt * fusion_filt, axis=0) + 1e-9
                gram = fusion_filt.T @ fusion_filt
                ols_r_list, ols_f_list, bip_r_list, bip_f_list = [], [], [], []
                for i in range(n_fus):
                    for j in range(i + 1, n_fus):
                        bij = float(gram[i, j] / norms2[j])
                        bji = float(gram[i, j] / norms2[i])
                        if abs(bij) <= abs(bji):
                            ols_r_list.append(fusion_base[:, i] - bij * fusion_base[:, j])
                            ols_f_list.append(fusion_filt[:, i] - bij * fusion_filt[:, j])
                        else:
                            ols_r_list.append(fusion_base[:, j] - bji * fusion_base[:, i])
                            ols_f_list.append(fusion_filt[:, j] - bji * fusion_filt[:, i])
                        bip_r_list.append(fusion_base[:, i] - fusion_base[:, j])
                        bip_f_list.append(fusion_filt[:, i] - fusion_filt[:, j])

                virtual_raw = np.hstack((
                    fusion_base,
                    def_r,
                    np.column_stack(ols_r_list),
                    np.column_stack(bip_r_list),
                ))
                virtual_filtered = np.hstack((
                    fusion_filt,
                    def_f,
                    np.column_stack(ols_f_list),
                    np.column_stack(bip_f_list),
                ))
            else:
                virtual_raw = fusion_base
                virtual_filtered = fusion_filt
            keep_v = virtual_filtered.std(axis=0) > 1e-4
            if np.any(keep_v):
                virt_eeg = standardize(virtual_filtered[:, keep_v] * self._hfb_taper)
                virt_scores = self._hfb_harmonic_scores(virt_eeg)
                if virt_scores.shape[0] == 1:
                    fused_scores = virt_scores[0]
                else:
                    qw = _hfb_quality_weights(virtual_raw[:, keep_v], self.sampling_rate)
                    qw_sum = float(np.sum(qw))
                    qw_norm = (qw / qw_sum) if qw_sum > 0 else np.full(len(qw), 1.0 / len(qw), dtype=float)
                    fused_scores = np.sqrt(qw_norm @ (virt_scores ** 2))
            else:
                fused_scores = np.mean(phys_scores[fusion_indices], axis=0)
            if not per_channel:
                return Result(
                    tuple(fused_scores.tolist()), used, tuple(sorted(excluded)),
                    self.band, self.notches, railed_channels=railed_channels,
                )
            snr = self._channel_snr(raw_clean)
            qw_fus = _hfb_quality_weights(fusion_base, self.sampling_rate)
            fused_snr = []
            for freq_idx in range(len(self.frequencies)):
                pairs_snr = [
                    (float(qw_fus[pos]), snr[int(ch_idx)][freq_idx])
                    for pos, ch_idx in enumerate(fusion_indices)
                    if snr[int(ch_idx)][freq_idx] is not None
                ]
                if not pairs_snr:
                    fused_snr.append(None)
                else:
                    w_tot = sum(w for w, _ in pairs_snr)
                    if w_tot > 0:
                        fused_snr.append(sum(w * v for w, v in pairs_snr) / w_tot)
                    else:
                        fused_snr.append(sum(v for _, v in pairs_snr) / len(pairs_snr))
            measurements = tuple(
                ChannelResult(channel, tuple(row), channel_snr)
                for channel, row, channel_snr in zip(used, phys_scores.tolist(), snr)
            )
            return Result(
                tuple(fused_scores.tolist()), used, tuple(sorted(excluded)),
                self.band, self.notches, measurements, tuple(fused_snr), railed_channels,
            )

        if self.method == METHOD_NORM_CCA:
            rt = self._per_channel_cca(eeg, self.whitened_refs, len(self.frequencies))
            if self.whitened_bg_refs is not None and self.bg_freqs is not None:
                rb = self._per_channel_cca(eeg, self.whitened_bg_refs, len(self.bg_freqs))
                score_mat = np.empty_like(rt)
                for idx, bg_indices in enumerate(self.bg_index_map):
                    if bg_indices:
                        bg_rms = np.sqrt(np.mean(rb[:, bg_indices] ** 2, axis=1))
                    else:
                        bg_rms = np.full(eeg.shape[1], NORM_BG_FLOOR)
                    score_mat[:, idx] = np.minimum(
                        rt[:, idx] / np.maximum(bg_rms, NORM_BG_FLOOR),
                        NORM_RATIO_CAP,
                    )
            else:
                score_mat = rt
            top_k = min(FUSED_TOP_K, score_mat.shape[0])
            top_order = np.argsort(score_mat, axis=0)[-top_k:]
            fused_scores = np.mean(np.take_along_axis(score_mat, top_order, axis=0), axis=0)
            if not per_channel:
                return Result(tuple(fused_scores.tolist()), used, tuple(sorted(excluded)), self.band, self.notches)
            snr = self._channel_snr(demains[:, keep])
            fused_snr = tuple(
                float(np.mean(vals)) if (vals := [
                    snr[int(ch_idx)][freq_idx]
                    for ch_idx in top_order[:, freq_idx]
                    if snr[int(ch_idx)][freq_idx] is not None
                ]) else None
                for freq_idx in range(len(self.frequencies))
            )
            measurements = tuple(
                ChannelResult(channel, tuple(row), channel_snr)
                for channel, row, channel_snr in zip(used, score_mat.tolist(), snr)
            )
            return Result(
                tuple(fused_scores.tolist()), used, tuple(sorted(excluded)),
                self.band, self.notches, measurements, fused_snr,
            )

        joint_scores = self._joint_classic_cca(eeg)
        if per_channel:
            correlations = self._per_channel_cca(eeg, self.whitened_refs, len(self.frequencies))
            snr = self._channel_snr(demains[:, keep])
            fused_snr = tuple(
                float(np.mean(vals)) if (vals := [
                    channel_snr[freq_idx]
                    for channel_snr in snr
                    if channel_snr[freq_idx] is not None
                ]) else None
                for freq_idx in range(len(self.frequencies))
            )
            measurements = tuple(
                ChannelResult(channel, tuple(row), channel_snr)
                for channel, row, channel_snr in zip(used, correlations.tolist(), snr)
            )
            return Result(
                tuple(joint_scores.tolist()), used, tuple(sorted(excluded)),
                self.band, self.notches, measurements, fused_snr,
            )
        return Result(tuple(joint_scores.tolist()), used, tuple(sorted(excluded)), self.band, self.notches)


@dataclass(frozen=True)
class Snapshot:
    state: str
    detail: str
    sampling_rate: int = 0
    samples: int = 0
    required: int = 0
    result: Result | None = None
    decision: Decision | None = None
    channel_decisions: tuple[tuple[int, Decision], ...] = ()


class LiveStream:
    """Track one continuous acquisition window before producing correlations."""

    def __init__(self, settings: Settings, *, per_channel: bool = False):
        self.per_channel = per_channel
        self.configure(settings)

    def configure(self, settings: Settings) -> None:
        self.settings = settings
        self.clear()

    def clear(self, detail: str = "等待 Monitor 的 EEG 数据") -> None:
        self._context = None
        self._data = np.empty((0, len(CHANNELS)))
        self._received = None
        self._expected_time = None
        self._duration = 0.0
        self._model = None
        self._result = None
        self._ema_scores: np.ndarray | None = None
        gate_channels = (None, *self.settings.channels) if self.per_channel else (None,)
        self._gates = {channel: FrequencyGate(self.settings.detection) for channel in gate_channels}
        self._decision = None
        self._channel_decisions = ()
        self._received_since_update = 0
        self._detail = detail

    def ingest(self, packet: dict) -> None:
        values = np.asarray(packet["data"], dtype=float)
        rate = packet["sampling_rate"]
        timestamp = packet["timestamp"]
        received = packet["received"]
        mapping = tuple(packet["channel_map"])
        mask = packet.get("active_channel_mask", 255)
        context = (rate, str(packet["device"]), mapping, mask, packet.get("vref_v"), packet.get("pga_gain"))
        if self._context is None:
            self._detail = "正在积累连续 EEG"
        else:
            if context != self._context:
                self.clear("采集配置变化，重新积累数据")
            elif abs(timestamp - self._expected_time) > max(0.002, 1.5 / rate):
                self.clear("采样时间不连续，重新积累数据")
            elif received - self._received > self._stale_seconds:
                self.clear("数据恢复，重新积累窗口")

        self._context = context
        self._received = received
        self._duration = len(values) / rate
        self._expected_time = timestamp + self._duration
        needed = round(self.settings.window_s * rate)
        self._data = np.concatenate((self._data, values))[-needed:]
        self._received_since_update += len(values)

    @property
    def _stale_seconds(self) -> float:
        return max(2.0, 2.5 * self._duration)

    def snapshot(self, now: float | None = None) -> Snapshot:
        now = time.monotonic() if now is None else now
        if self._received is not None and now - self._received > self._stale_seconds:
            self.clear("数据已中断，等待新的 EEG")
        if self._context is None:
            return Snapshot("waiting", self._detail)
        rate, _, mapping, mask, vref, gain = self._context
        needed = round(self.settings.window_s * rate)
        if len(self._data) < needed:
            return Snapshot("collecting", f"{self._detail} · {len(self._data)}/{needed} 点", rate, len(self._data), needed)
        if self._model is None:
            try:
                self._model = WindowCCA(self.settings, rate)
            except ValueError as exc:
                return Snapshot("invalid", str(exc), rate, needed, needed)
        if self._result is None or self._received_since_update >= round(UPDATE_SECONDS * rate):
            active_columns = {}
            for index, channel in enumerate(mapping):
                if mask & (1 << index):
                    active_columns.setdefault(channel, index)
            columns = tuple((ch, active_columns[ch]) for ch in self.settings.channels if ch in active_columns)
            unavailable = tuple(ch for ch in self.settings.channels if ch not in active_columns)
            fullscale = vref * 1e6 / gain if vref is not None and gain is not None else None
            raw_result = self._model.analyze(
                self._data, columns, unavailable, fullscale, per_channel=self.per_channel
            )
            if self.settings.method == METHOD_HFB_DIPOLE_CCA and raw_result.scores:
                current_scores = np.asarray(raw_result.scores, dtype=float)
                if self._ema_scores is None or len(self._ema_scores) != len(current_scores):
                    self._ema_scores = current_scores.copy()
                else:
                    self._ema_scores = (
                        HFB_EMA_ALPHA * current_scores + (1.0 - HFB_EMA_ALPHA) * self._ema_scores
                    )
                self._result = replace(raw_result, scores=tuple(self._ema_scores.tolist()))
            else:
                self._result = raw_result
            self._decision = self._gates[None].update(self._result.scores)
            if self.per_channel:
                scores = {measurement.channel: measurement.scores for measurement in self._result.channels}
                self._channel_decisions = tuple(
                    (channel, self._gates[channel].update(scores.get(channel, ())))
                    for channel in self.settings.channels
                )
            else:
                self._channel_decisions = ()
            self._received_since_update = 0
        state = "ready" if self._result.used_channels else "invalid"
        detail = "实时分析" if state == "ready" else "当前窗口没有可分析的通道"
        return Snapshot(state, detail, rate, needed, needed, self._result, self._decision, self._channel_decisions)
