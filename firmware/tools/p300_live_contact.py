"""Passive contact metrics derived from one second of raw ADS1299 EEG."""
from __future__ import annotations

from dataclasses import dataclass
import time

import numpy as np

from tools.p300_channels import active_mask
from tools.p300_common import CHANNELS, EegBatch, codes_to_uv
from tools.p300_self_test import CONFIG_NORMAL

MAINS_HZ = 50.0
INDEX_SCALE_UV = 50.0
# Match the reference demo's near-rail threshold for signed int24.
SATURATION_CODE = 8_388_600
STALE_SECONDS = 2.0

DRIFT_WARN_MV_S = 2.0
DRIFT_BAD_MV_S = 5.0
OPEN_DRIFT_MV_S = 3.0
OPEN_DRIFT_R2 = 0.85
OPEN_DRIFT_SUSTAIN_S = 1.5
LOW_BAND_HZ = (1.0, 4.0)
LOW_WARN_UV = 60.0
LOW_BAD_UV = 120.0
POP_BAND_HZ = (15.0, 45.0)
POP_WARN_UV = 30.0
POP_BAD_UV = 60.0
EMG_BAND_HZ = (55.0, 95.0)
EMG_WARN_UV = 2.2
EMG_BAD_UV = 5.0
PGA_RAIL_50HZ_UV = 350.0
PGA_THD_50HZ_UV = 200.0
PGA_THD_100_RATIO = 0.08
PGA_MIRROR_50HZ_UV = 120.0
PGA_MIRROR_CORR = 0.96
PGA_MIRROR_MIN_STD_UV = 1.0
PGA_MIRROR_BAND_HZ = (10.0, 45.0)


@dataclass(frozen=True)
class ContactChannel:
    state: str
    index: float | None = None
    amplitude_uv: float | None = None
    saturated_fraction: float | None = None
    drift_mv_s: float | None = None
    drift_r2: float | None = None
    low_uv: float | None = None
    pop_peak_uv: float | None = None
    emg_uv: float | None = None
    alert_level: str = "ok"
    alert_reasons: tuple[str, ...] = ()
    open_drift_seconds: float = 0.0
    bias_fault_reason: str | None = None
    pga_railed: bool = False


@dataclass(frozen=True)
class BiasSafeguardResult:
    contaminated: bool = False
    faulty_mask: int = 0
    safe_mask: int = 0
    faulty_channels: tuple[tuple[int, str], ...] = ()
    summary: str = ""
    railed_mask: int = 0
    common_mode_warning: str = ""


@dataclass(frozen=True)
class ContactSnapshot:
    state: str
    sample_count: int = 0
    rate_hz: int = 0
    channels: tuple[ContactChannel, ...] = ()


def _band_rms_uv(pow_bins: np.ndarray, freqs: np.ndarray, band_hz: tuple[float, float]) -> np.ndarray:
    mask = (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    if not np.any(mask):
        return np.zeros(pow_bins.shape[1], dtype=np.float64)
    return np.sqrt(np.sum(pow_bins[mask], axis=0))


def evaluate_bias_safeguard(
    bias_actual_mask: int | None,
    active_channel_mask: int,
    snapshot: ContactSnapshot,
) -> BiasSafeguardResult:
    """Detect whether firmware active BIAS mask includes faulty channels or PGA common-mode railing."""
    if snapshot.state != "ready" or len(snapshot.channels) != CHANNELS:
        return BiasSafeguardResult()

    active = int(active_channel_mask)
    railed = [
        ch_idx
        for ch_idx in range(CHANNELS)
        if (active & (1 << ch_idx)) and snapshot.channels[ch_idx].pga_railed
    ]
    railed_mask = sum(1 << ch_idx for ch_idx in railed)
    common_mode_warning = ""
    if railed and (
        len(railed) >= 2
        or any((snapshot.channels[ch_idx].amplitude_uv or 0.0) >= PGA_RAIL_50HZ_UV for ch_idx in railed)
    ):
        peak_50 = max((snapshot.channels[ch_idx].amplitude_uv or 0.0) for ch_idx in railed)
        names = "、".join(f"CH{ch_idx + 1}" for ch_idx in railed)
        common_mode_warning = (
            f"单臂 PGA 贴轨 / 共模异常告警：{names} 出现超大工频或反相镜像（50 Hz 最高 {peak_50:.0f} µV），"
            "疑似 BIAS 电极接触不良或直流偏置过大；请按压/补膏 BIAS 与 REF 电极（或改用耳夹），而非移出通道"
        )

    if bias_actual_mask is None or bias_actual_mask == 0:
        return BiasSafeguardResult(
            railed_mask=railed_mask,
            common_mode_warning=common_mode_warning,
        )
    current_mask = int(bias_actual_mask) & active
    if current_mask == 0:
        return BiasSafeguardResult(
            railed_mask=railed_mask,
            common_mode_warning=common_mode_warning,
        )
    faulty: list[tuple[int, str]] = []
    for ch_idx in range(CHANNELS):
        if current_mask & (1 << ch_idx):
            reason = snapshot.channels[ch_idx].bias_fault_reason
            if reason:
                faulty.append((ch_idx, reason))
    if not faulty:
        return BiasSafeguardResult(
            False,
            0,
            current_mask,
            (),
            "",
            railed_mask=railed_mask,
            common_mode_warning=common_mode_warning,
        )
    faulty_mask = sum(1 << ch_idx for ch_idx, _ in faulty)
    safe_mask = current_mask & ~faulty_mask
    detail = "、".join(f"CH{ch_idx + 1}（{reason}）" for ch_idx, reason in faulty)
    if safe_mask == 0:
        summary = (
            f"BIAS 异常通道告警：{detail} 仍在固件 BIAS 回路（0x{current_mask:02X}）中；"
            "移出后将无剩余通道，请先处理电极或关闭 BIAS"
        )
    else:
        summary = (
            f"BIAS 异常通道告警：{detail} 仍在固件 BIAS 回路（0x{current_mask:02X}）中，"
            f"建议移出并应用 0x{safe_mask:02X}"
        )
    return BiasSafeguardResult(
        True,
        faulty_mask,
        safe_mask,
        tuple(faulty),
        summary,
        railed_mask=railed_mask,
        common_mode_warning=common_mode_warning,
    )


class LiveContactAnalyzer:
    """Track one contiguous second within one stream and acquisition setup."""

    def __init__(self) -> None:
        self.reset()

    def reset(self, state: str = "waiting") -> None:
        self._context = None
        self._next_seq = None
        self._last_timestamp_us = None
        self._last_batch_size = 0
        self._last_arrival = None
        self._codes = np.empty((0, CHANNELS), dtype=np.int32)
        self._state = state
        self._open_drift_since: list[float | None] = [None] * CHANNELS

    def ingest(self, batch: EegBatch, config: dict, *, now: float | None = None) -> None:
        if batch.config_id != CONFIG_NORMAL:
            self.reset("diagnostic")
            return

        try:
            rate = int(config.get("sampling_rate", config.get("sample_rate_hz", 1000)))
            gain = float(config.get("pga_gain", 12.0))
            vref = float(config.get("vref_v", 4.5))
            mask = active_mask(config)
        except (ValueError, TypeError, OverflowError):
            self.reset("config")
            return
        if (rate <= 2 * MAINS_HZ or not np.isfinite(gain) or gain <= 0
                or not np.isfinite(vref) or vref <= 0):
            self.reset("config")
            return

        current = time.monotonic() if now is None else now
        codes = batch.samples
        context = (batch.stream_id, rate, gain, vref, mask)
        if self._context != context or self._next_seq != batch.start_seq:
            self.reset()
        elif self._last_arrival is not None and current - self._last_arrival > STALE_SECONDS:
            self.reset()
        elif self._last_timestamp_us and batch.timestamp_us:
            expected_us = self._last_batch_size * 1_000_000 / rate
            delta_us = batch.timestamp_us - self._last_timestamp_us
            if delta_us <= 0 or abs(delta_us - expected_us) > max(2_000, expected_us / 4):
                self.reset()

        self._context = context
        self._next_seq = (batch.start_seq + len(codes)) & 0xFFFFFFFF
        self._last_timestamp_us = batch.timestamp_us
        self._last_batch_size = len(codes)
        self._last_arrival = current
        self._codes = np.concatenate((self._codes, codes))[-rate:]
        self._state = "collecting"

    def snapshot(self, *, now: float | None = None) -> ContactSnapshot:
        current = time.monotonic() if now is None else now
        if self._last_arrival is not None and current - self._last_arrival > STALE_SECONDS:
            self.reset("stale")
        if self._context is None:
            return ContactSnapshot(self._state)
        _, rate, gain, vref, mask = self._context
        if len(self._codes) < rate:
            return ContactSnapshot("collecting", len(self._codes), rate)

        values_uv = codes_to_uv(self._codes, vref, gain)
        centered = values_uv - values_uv.mean(axis=0)
        basis = np.exp(-2j * np.pi * MAINS_HZ * np.arange(rate) / rate)
        amplitude_uv = 2.0 * np.abs(np.sum(centered * basis[:, None], axis=0)) / rate
        saturated = np.mean(np.abs(self._codes) >= SATURATION_CODE, axis=0)
        flat = np.ptp(self._codes, axis=0) == 0

        # Vectorized M2 passive metrics over the 1-second window.
        t_axis = np.arange(rate, dtype=np.float64) / float(rate)
        tc = t_axis - t_axis.mean()
        tden = float(np.dot(tc, tc))
        slopes_uv_s = (tc @ centered) / tden if tden > 0 else np.zeros(CHANNELS, dtype=np.float64)
        drift_mv_s = np.abs(slopes_uv_s) / 1000.0
        detrended = centered - np.outer(tc, slopes_uv_s)
        ss_tot = np.sum(centered * centered, axis=0)
        ss_res = np.sum(detrended * detrended, axis=0)
        drift_r2 = np.where(
            ss_tot > 1e-6,
            np.clip(1.0 - ss_res / np.maximum(ss_tot, 1e-12), 0.0, 1.0),
            0.0,
        )

        freqs = np.fft.rfftfreq(rate, d=1.0 / rate)
        hann = np.hanning(rate)
        hann_power = float(np.sum(hann * hann))
        psd_scale = 2.0 / (rate * hann_power) if hann_power > 0 else 0.0
        pow_bins = psd_scale * (np.abs(np.fft.rfft(detrended * hann[:, None], axis=0)) ** 2)
        low_uv = _band_rms_uv(pow_bins, freqs, LOW_BAND_HZ)
        emg_uv = _band_rms_uv(pow_bins, freqs, EMG_BAND_HZ)

        spec_r = np.fft.rfft(detrended, axis=0)
        m_pop = (freqs >= POP_BAND_HZ[0]) & (freqs <= POP_BAND_HZ[1])
        if np.any(m_pop):
            spec_pop = np.zeros_like(spec_r)
            spec_pop[m_pop] = spec_r[m_pop]
            pad = max(1, min(rate // 20, (rate - 2) // 2))
            pop_wave = np.fft.irfft(spec_pop, n=rate, axis=0)[pad:-pad]
            pop_peak_uv = np.max(np.abs(pop_wave), axis=0) if len(pop_wave) else np.zeros(CHANNELS, dtype=np.float64)
        else:
            pop_peak_uv = np.zeros(CHANNELS, dtype=np.float64)

        # Detect one-arm PGA railing (clipping THD / anti-phase mirroring) vs linear common-mode coupling.
        pga_railed = [False] * CHANNELS
        pga_mirrored = [False] * CHANNELS
        measured_flags = [
            bool(mask & (1 << i)) and saturated[i] == 0 and not flat[i]
            for i in range(CHANNELS)
        ]
        if rate > 200:
            basis100 = np.exp(-2j * np.pi * (2.0 * MAINS_HZ) * np.arange(rate) / rate)
            amp100_uv = 2.0 * np.abs(np.sum(centered * basis100[:, None], axis=0)) / rate
        else:
            amp100_uv = np.zeros(CHANNELS, dtype=np.float64)
        for i in range(CHANNELS):
            if not measured_flags[i]:
                continue
            if amplitude_uv[i] >= PGA_RAIL_50HZ_UV:
                pga_railed[i] = True
            if amplitude_uv[i] >= PGA_THD_50HZ_UV and amp100_uv[i] >= PGA_THD_100_RATIO * amplitude_uv[i]:
                pga_railed[i] = True
                pga_mirrored[i] = True
        m_cm = (freqs >= PGA_MIRROR_BAND_HZ[0]) & (freqs <= PGA_MIRROR_BAND_HZ[1])
        if np.any(m_cm):
            spec_cm = np.zeros_like(spec_r)
            spec_cm[m_cm] = spec_r[m_cm]
            cm_wave = np.fft.irfft(spec_cm, n=rate, axis=0)
            cm_std = cm_wave.std(axis=0)
            mirror_candidates = [
                i for i in range(CHANNELS)
                if measured_flags[i]
                and amplitude_uv[i] >= PGA_MIRROR_50HZ_UV
                and cm_std[i] > PGA_MIRROR_MIN_STD_UV
            ]
            if len(mirror_candidates) >= 2:
                corr = np.corrcoef(cm_wave[:, mirror_candidates].T)
                np.fill_diagonal(corr, 0.0)
                min_corr = np.min(corr, axis=1)
                max_pos_corr = np.max(corr, axis=1)
                for idx_pos, ch_idx in enumerate(mirror_candidates):
                    if min_corr[idx_pos] <= -PGA_MIRROR_CORR:
                        pga_railed[ch_idx] = True
                        pga_mirrored[ch_idx] = True
                    elif max_pos_corr[idx_pos] >= PGA_MIRROR_CORR:
                        pga_railed[ch_idx] = True

        sample_time = current if self._last_arrival is None else self._last_arrival
        channels = []
        for i in range(CHANNELS):
            if not mask & (1 << i):
                self._open_drift_since[i] = None
                channels.append(ContactChannel("disabled", alert_level="disabled"))
            elif saturated[i] > 0:
                self._open_drift_since[i] = None
                channels.append(
                    ContactChannel(
                        "saturated",
                        amplitude_uv=float(amplitude_uv[i]),
                        saturated_fraction=float(saturated[i]),
                        alert_level="bad",
                        alert_reasons=("削顶",),
                        bias_fault_reason="削顶",
                    )
                )
            elif flat[i]:
                self._open_drift_since[i] = None
                channels.append(
                    ContactChannel(
                        "flat",
                        alert_level="bad",
                        alert_reasons=("无变化",),
                        bias_fault_reason="无变化",
                    )
                )
            else:
                amplitude = float(amplitude_uv[i])
                drift_i = float(drift_mv_s[i])
                r2_i = float(drift_r2[i])
                low_i = float(low_uv[i])
                pop_i = float(pop_peak_uv[i])
                emg_i = float(emg_uv[i])

                open_drift = (drift_i >= DRIFT_BAD_MV_S) or (
                    drift_i >= OPEN_DRIFT_MV_S and r2_i >= OPEN_DRIFT_R2
                )
                if open_drift:
                    if self._open_drift_since[i] is None:
                        self._open_drift_since[i] = sample_time
                    open_drift_s = max(0.0, float(sample_time - self._open_drift_since[i]))
                else:
                    self._open_drift_since[i] = None
                    open_drift_s = 0.0

                level = "ok"
                reasons: list[str] = []
                if open_drift:
                    level = "bad"
                    reasons.append("疑似开路漂移")
                elif drift_i >= DRIFT_WARN_MV_S:
                    level = "warn"
                    reasons.append("基线漂移")

                if pop_i >= POP_BAD_UV:
                    level = "bad"
                    reasons.append("接触突跳")
                elif low_i >= LOW_BAD_UV:
                    level = "bad"
                    reasons.append("剧烈晃动")
                elif pop_i >= POP_WARN_UV:
                    if level == "ok":
                        level = "warn"
                    reasons.append("接触抖动")
                elif low_i >= LOW_WARN_UV:
                    if level == "ok":
                        level = "warn"
                    reasons.append("低频晃动")

                if emg_i >= EMG_BAD_UV:
                    level = "bad"
                    reasons.append("强肌电")
                elif emg_i >= EMG_WARN_UV:
                    if level == "ok":
                        level = "warn"
                    reasons.append("肌电偏高")

                if pga_railed[i]:
                    level = "bad"
                    reasons.append("疑似单臂贴轨" if pga_mirrored[i] else "强工频/共模异常")

                bias_fault = (
                    "持续开路漂移"
                    if (open_drift and open_drift_s >= OPEN_DRIFT_SUSTAIN_S)
                    else None
                )
                channels.append(
                    ContactChannel(
                        "measured",
                        1 + amplitude / INDEX_SCALE_UV,
                        amplitude,
                        0.0,
                        drift_mv_s=drift_i,
                        drift_r2=r2_i,
                        low_uv=low_i,
                        pop_peak_uv=pop_i,
                        emg_uv=emg_i,
                        alert_level=level,
                        alert_reasons=tuple(reasons),
                        open_drift_seconds=open_drift_s,
                        bias_fault_reason=bias_fault,
                        pga_railed=pga_railed[i],
                    )
                )
        return ContactSnapshot("ready", rate, rate, tuple(channels))
