"""Build a seekable CCA time series using the same window and gate as HTTP live data."""
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from .core import CHANNELS, METHOD_HFB_DIPOLE_CCA, LiveStream, Settings, Snapshot
from .replay_files import Marker, Recording


PACKET_SAMPLES = 200
PACKET_CONTEXT = ("sampling_rate", "device", "active_channel_mask", "vref_v", "pga_gain")


class ReplayCancelled(Exception):
    pass


@dataclass(frozen=True)
class Timeline:
    duration_s: float
    times: tuple[float, ...]
    snapshots: tuple[Snapshot, ...]
    labels: tuple[str, ...]
    markers: tuple[Marker, ...]
    frequencies: tuple[float, ...]
    stimulus_markers: bool
    method: str = METHOD_HFB_DIPOLE_CCA

    def at(self, seconds: float) -> Snapshot:
        index = max(0, bisect_right(self.times, seconds) - 1)
        return self.snapshots[index]

    def series(self, channel: int, candidate: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rho = np.full(len(self.times), np.nan)
        snr = rho.copy()
        confirmed = np.zeros(len(self.times), dtype=bool)
        for index, snapshot in enumerate(self.snapshots):
            if snapshot.result is None:
                continue
            if channel == 0:
                if candidate >= len(snapshot.result.scores):
                    continue
                rho[index] = snapshot.result.scores[candidate]
                if candidate < len(snapshot.result.fused_snr_db):
                    noise_ratio = snapshot.result.fused_snr_db[candidate]
                    if noise_ratio is not None:
                        snr[index] = noise_ratio
                confirmed[index] = (
                    snapshot.decision is not None and snapshot.decision.confirmed_index == candidate
                )
                continue
            measure = next((item for item in snapshot.result.channels if item.channel == channel), None)
            if measure is None:
                continue
            rho[index] = measure.scores[candidate]
            noise_ratio = measure.snr_db[candidate]
            if noise_ratio is not None:
                snr[index] = noise_ratio
            confirmed[index] = dict(snapshot.channel_decisions)[channel].confirmed_index == candidate
        return rho, snr, confirmed


def analyze_recording(
    recording: Recording,
    settings: Settings,
    cancelled: Callable[[], bool] = lambda: False,
) -> Timeline:
    stream = LiveStream(settings, per_channel=True)
    times = [0.0]
    snapshots = [Snapshot("collecting", f"正在积累 {settings.window_s:g} 秒分析窗")]
    elapsed = 0.0
    pending_start = 0.0
    pending = np.empty((0, len(CHANNELS)))
    last_source_end = None
    context = None
    metadata = {}
    last_marker = ""
    marks = list(recording.markers)

    def feed(samples: np.ndarray, start: float) -> None:
        end = start + len(samples) / metadata["sampling_rate"]
        stream.ingest({**metadata, "data": samples, "timestamp": 1.0 + start, "received": end})
        snapshot = stream.snapshot(end)
        previous = snapshots[-1]
        if snapshot.result is not previous.result or (snapshot.result is None and snapshot != previous):
            times.append(end)
            snapshots.append(snapshot)

    for source in recording.packets:
        if cancelled():
            raise ReplayCancelled
        values = np.asarray(source["data"], dtype=float)
        rate = source["sampling_rate"]
        original = source["timestamp"]
        fields = {key: source[key] for key in PACKET_CONTEXT if key in source}
        fields["channel_map"] = tuple(source["channel_map"])
        if context is not None:
            gap = original - last_source_end
            tolerance = max(0.002, 1.5 / metadata["sampling_rate"])
            if abs(gap) > tolerance or context != fields:
                if len(pending):
                    feed(pending, pending_start)
                    pending = pending[:0]
                reason = "采集配置变化，重新积累数据"
                if gap > tolerance:
                    reason = "记录有缺口，等待后续数据"
                elif gap < -tolerance:
                    reason = "记录时间跳变，重新积累数据"
                times.append(max(times[-1], elapsed))
                snapshots.append(Snapshot("waiting", reason))
                stream.clear(reason)
                if gap > tolerance:
                    elapsed += gap
                last_marker = ""
        context = metadata = fields
        if not len(pending):
            pending_start = elapsed
        if "markers" in source:
            for index, raw in enumerate(source["markers"]):
                code = str(raw) if raw else ""
                if code and code != last_marker:
                    marks.append(Marker(elapsed + index / rate, code))
                last_marker = code
        samples = np.concatenate((pending, values))
        offset = 0
        while len(samples) - offset >= PACKET_SAMPLES:
            feed(samples[offset:offset + PACKET_SAMPLES], pending_start + offset / rate)
            offset += PACKET_SAMPLES
        pending = samples[offset:]
        pending_start += offset / rate
        elapsed += len(values) / rate
        last_source_end = original + len(values) / rate

    if not elapsed:
        raise ValueError("记录没有可以回放的数据")
    if cancelled():
        raise ReplayCancelled
    if len(pending):
        feed(pending, pending_start)
    duration = max(elapsed, times[-1])
    events = sorted({Marker(max(0.0, min(mark.seconds, duration)), mark.code)
                     for mark in marks if -0.01 <= mark.seconds <= duration + 0.01},
                    key=lambda mark: (mark.seconds, mark.code))
    return Timeline(duration, tuple(times), tuple(snapshots), recording.labels,
                    tuple(events), settings.frequencies, recording.stimulus_markers, settings.method)
