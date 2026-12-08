"""Regularized covariance CCA on the latest native-rate EEG window."""
from dataclasses import dataclass
import math
import re
import time

import numpy as np
from scipy import fft, linalg, signal

from .detection import Decision, DetectionSettings, FrequencyGate


DEFAULT_FREQUENCIES = tuple(float(hz) for hz in np.arange(14, 22.5, 0.5))
CHANNELS = tuple(range(1, 9))
UPDATE_SECONDS = 0.25
RAIL_FRACTION = 8_388_600 / 8_388_607
COVARIANCE_RIDGE = 1e-4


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
    detection: DetectionSettings = DetectionSettings()

    def __post_init__(self) -> None:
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


def standardize(data: np.ndarray) -> np.ndarray:
    return (data - data.mean(axis=0)) / data.std(axis=0)


def covariance_factor(data: np.ndarray) -> np.ndarray:
    covariance = data.T @ data / len(data)
    covariance.flat[::len(covariance) + 1] += COVARIANCE_RIDGE
    return linalg.cholesky(covariance, lower=True, check_finite=False)


class WindowCCA:
    """Cache the reference whitening for one sampling rate and configuration."""

    def __init__(self, settings: Settings, sampling_rate: int):
        self.count = round(sampling_rate * settings.window_s)
        self.harmonics = settings.harmonics
        frequencies = np.asarray(settings.frequencies)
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
        self.band = (min(6.0, float(frequencies.min()) / 2), high)
        filters = [signal.butter(4, self.band, fs=sampling_rate, btype="bandpass", output="sos")]
        notches = []
        for mains_hz in (50, 100):
            if mains_hz < sampling_rate / 2 and np.min(np.abs(harmonics - mains_hz)) > 2:
                num, den = signal.iirnotch(mains_hz, Q=28, fs=sampling_rate)
                filters.append(signal.tf2sos(num, den))
                notches.append(mains_hz)
        self.notches = tuple(notches)
        self.sos = np.vstack(filters)

        t = np.arange(self.count, dtype=float) / sampling_rate
        references = []
        for targets in harmonics:
            phase = 2 * np.pi * t[:, None] * targets
            reference = standardize(np.column_stack((np.sin(phase), np.cos(phase))))
            references.append(linalg.solve_triangular(
                covariance_factor(reference), reference.T, lower=True, check_finite=False
            ).T)
        self.whitened_refs = np.ascontiguousarray(np.hstack(references))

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
        filtered = signal.sosfiltfilt(self.sos, centered, axis=0)
        keep = filtered.std(axis=0) > 1e-4
        excluded.extend((channel, "有效频带内无变化") for channel, ok in zip(used, keep) if not ok)
        used = tuple(channel for channel, ok in zip(used, keep) if ok)
        if not used:
            return Result((), (), tuple(sorted(excluded)), self.band, self.notches)

        eeg = standardize(filtered[:, keep])
        cross_covariance = eeg.T @ self.whitened_refs / self.count
        if per_channel:
            # A standardized single EEG column has a scalar regularized covariance.
            projections = cross_covariance.reshape(len(used), len(self.frequencies), 2 * self.harmonics)
            correlations = np.linalg.norm(projections, axis=2) / math.sqrt(1 + COVARIANCE_RIDGE)
            snr = self._channel_snr(centered[:, keep])
            measurements = tuple(
                ChannelResult(channel, tuple(row), channel_snr)
                for channel, row, channel_snr in zip(used, np.clip(correlations, 0, 1).tolist(), snr)
            )
            return Result((), used, tuple(sorted(excluded)), self.band, self.notches, measurements)
        whitened = linalg.solve_triangular(
            covariance_factor(eeg), cross_covariance, lower=True, check_finite=False
        )
        blocks = whitened.T.reshape(-1, 2 * self.harmonics, len(used))
        gram = blocks @ np.swapaxes(blocks, 1, 2)
        scores = np.sqrt(np.clip(np.linalg.eigvalsh(gram)[:, -1], 0, 1))
        return Result(tuple(scores.tolist()), used, tuple(sorted(excluded)), self.band, self.notches)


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
        gate_channels = self.settings.channels if self.per_channel else (None,)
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
            self._result = self._model.analyze(
                self._data, columns, unavailable, fullscale, per_channel=self.per_channel
            )
            if self.per_channel:
                scores = {measurement.channel: measurement.scores for measurement in self._result.channels}
                self._channel_decisions = tuple(
                    (channel, gate.update(scores.get(channel, ())))
                    for channel, gate in self._gates.items()
                )
            else:
                self._decision = self._gates[None].update(self._result.scores)
            self._received_since_update = 0
        state = "ready" if self._result.used_channels else "invalid"
        detail = "实时分析" if state == "ready" else "当前窗口没有可分析的通道"
        return Snapshot(state, detail, rate, needed, needed, self._result, self._decision, self._channel_decisions)
