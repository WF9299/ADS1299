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


@dataclass(frozen=True)
class ContactChannel:
    state: str
    index: float | None = None
    amplitude_uv: float | None = None
    saturated_fraction: float | None = None


@dataclass(frozen=True)
class ContactSnapshot:
    state: str
    sample_count: int = 0
    rate_hz: int = 0
    channels: tuple[ContactChannel, ...] = ()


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

        channels = []
        for i in range(CHANNELS):
            if not mask & (1 << i):
                channels.append(ContactChannel("disabled"))
            elif saturated[i] > 0:
                channels.append(ContactChannel("saturated", amplitude_uv=float(amplitude_uv[i]),
                                               saturated_fraction=float(saturated[i])))
            elif flat[i]:
                channels.append(ContactChannel("flat"))
            else:
                amplitude = float(amplitude_uv[i])
                channels.append(ContactChannel("measured", 1 + amplitude / INDEX_SCALE_UV,
                                               amplitude, 0.0))
        return ContactSnapshot("ready", rate, rate, tuple(channels))
