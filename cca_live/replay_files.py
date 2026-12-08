"""Local recording readers for the Monitor and the A/B experiment archives."""
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import zipfile

import numpy as np

from ssvep_realtime_test.receiver import validate_packet

from .core import CHANNELS


CHANNEL_LABELS = tuple(f"CH{channel}" for channel in CHANNELS)
BM_UV_PER_CODE = 4.5e6 / (54 * 8_388_607)


@dataclass(frozen=True)
class Marker:
    seconds: float
    code: str


@dataclass(frozen=True)
class FileChoice:
    path: Path
    member: str
    label: str


@dataclass(frozen=True)
class Recording:
    labels: tuple[str, ...]
    packets: Iterable[dict]
    markers: tuple[Marker, ...] = ()
    stimulus_markers: bool = False


def _tar(path: Path, option: str, member: str | None = None) -> bytes:
    command = ["tar", option, str(path)]
    if member is not None:
        command.extend(("--", member))
    try:
        return subprocess.check_output(
            command, stderr=subprocess.PIPE, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise ValueError("读取 7z 需要系统 tar 命令") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError("无法读取 7z 压缩包或成员") from exc


def recording_choices(path: Path) -> tuple[FileChoice, ...]:
    path = path.resolve()
    suffix = path.suffix.lower()
    if suffix in (".jsonl", ".json", ".bdf"):
        return (FileChoice(path, "", path.name),)
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    elif suffix == ".7z":
        names = _tar(path, "-tf").decode("utf-8").splitlines()
    else:
        raise ValueError("支持 Monitor JSONL/JSON、BDF 和 A/B 实验 ZIP/7z 压缩包")

    choices = []
    for name in sorted(set(names)):
        member = PurePosixPath(name)
        if name.endswith("/") or member.name == "evt.bdf":
            continue
        if member.suffix.lower() == ".bdf" or member.name == "eeg_raw.bin":
            label = str(member.parent) if member.name in ("data.bdf", "eeg_raw.bin") and member.parent.parts else str(member)
            choices.append(FileChoice(path, name, label))
    if not choices:
        raise ValueError("压缩包内没有 EEG BDF 或 BM 会话 eeg_raw.bin")
    return tuple(choices)


def _monitor_packets(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8-sig") as stream:
        if path.suffix.lower() == ".json":
            rows = json.load(stream)
            if isinstance(rows, dict) and "batches" in rows:
                rows = rows["batches"]
            elif isinstance(rows, dict) and "data" in rows:
                rows = [rows]
            if not isinstance(rows, list):
                raise ValueError("JSON 应包含 Monitor 的 batches 数组")
        else:
            rows = (line for line in stream if line.strip())
        for index, raw in enumerate(rows, 1):
            try:
                payload = json.loads(raw) if isinstance(raw, str) and path.suffix.lower() == ".jsonl" else raw
                yield validate_packet(payload)
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValueError(f"第 {index} 个数据批次无效：{exc}") from exc


def _samples_to_packets(samples: np.ndarray, rate: int, source: str, fullscale_uv: float | None) -> Iterator[dict]:
    base = {"sampling_rate": rate, "channel_map": CHANNELS, "device": source}
    if fullscale_uv is not None:
        base.update(vref_v=fullscale_uv / 1e6, pga_gain=1)
    for index in range(0, len(samples), 200):
        yield {**base, "data": samples[index:index + 200], "timestamp": 1 + index / rate}


def _bdf_data(content: bytes) -> tuple[dict, float, list[np.ndarray]]:
    if len(content) < 256 or not content.startswith(b"\xffBIOSEMI"):
        raise ValueError("无法识别 BDF 文件头")
    offset = 256
    records, duration, count = int(content[236:244]), float(content[244:252]), int(content[252:256])
    header_bytes = int(content[184:192])
    if count <= 0 or header_bytes != 256 + 256 * count or header_bytes >= len(content) or duration <= 0:
        raise ValueError("BDF 数据头不完整")
    fields = {}
    for name, width in (("name", 16), ("transducer", 80), ("unit", 8), ("pmin", 8), ("pmax", 8),
                        ("dmin", 8), ("dmax", 8), ("filter", 80), ("samples", 8), ("reserved", 32)):
        fields[name] = [content[offset + i * width:offset + (i + 1) * width].strip() for i in range(count)]
        offset += width * count
    counts = np.array([int(raw) for raw in fields["samples"]])
    if np.any(counts <= 0):
        raise ValueError("BDF 通道采样数无效")
    raw = np.frombuffer(content, dtype=np.uint8, offset=header_bytes)
    width = int(counts.sum()) * 3
    if raw.size % width or (records >= 0 and raw.size != records * width):
        raise ValueError("BDF 文件数据长度和头记录不一致")
    return fields, duration, np.split(raw.reshape(-1, width), np.cumsum(counts)[:-1] * 3, axis=1)


def _bdf_markers(fields: dict, records: list[np.ndarray]) -> list[Marker]:
    marks = []
    for name, packets in zip(fields["name"], records):
        if name != b"BDF Annotations":
            continue
        for record in packets:
            for token in record.tobytes().split(b"\0"):
                onset, *labels = token.split(b"\x14")
                if any(labels):
                    when = float(onset.split(b"\x15", 1)[0])
                    if np.isfinite(when):
                        marks.extend(Marker(when, label.decode("utf-8", "replace")) for label in labels if label)
    return marks


def _read_bdf(content: bytes, events: bytes | None, label: str) -> Recording:
    info, duration, data = _bdf_data(content)
    eeg = [index for index, name in enumerate(info["name"]) if name != b"BDF Annotations"]
    rates = {int(info["samples"][index]) / duration for index in eeg}
    if len(eeg) != len(CHANNELS) or len(rates) != 1 or next(iter(rates)) not in (250, 500, 1000, 2000):
        raise ValueError("BDF 需要 8 路等采样率 EEG，支持 250/500/1000/2000 SPS")
    samples, ranges = [], []
    for index in eeg:
        if info["unit"][index] not in (b"uV", b"?V", b"\xb5V", b"\xc2\xb5V", b"\xce\xbcV"):
            raise ValueError("BDF EEG 通道应以 µV 保存")
        raw = data[index].reshape(-1, 3).astype(np.int32)
        code = ((raw[:, 0] | raw[:, 1] << 8 | raw[:, 2] << 16) ^ 0x800000) - 0x800000
        dmin, dmax = (int(info[key][index]) for key in ("dmin", "dmax"))
        pmin, pmax = (float(info[key][index]) for key in ("pmin", "pmax"))
        if not np.isfinite((pmin, pmax)).all() or pmin >= pmax or dmin >= dmax:
            raise ValueError("BDF 数据量程无效")
        samples.append(pmin + (code - dmin) * ((pmax - pmin) / (dmax - dmin)))
        ranges.append((pmin, pmax))
    marks = _bdf_markers(info, data)
    if events is not None:
        marker_fields, _, marker_data = _bdf_data(events)
        marks.extend(_bdf_markers(marker_fields, marker_data))
    fullscale = ranges[0][1]
    if fullscale <= 0 or not np.allclose(ranges, (-fullscale, fullscale)):
        fullscale = None
    names = tuple(info["name"][i].decode("utf-8", "replace") for i in eeg)
    packets = _samples_to_packets(np.column_stack(samples), int(next(iter(rates))), label, fullscale)
    return Recording(names, packets, tuple(set(marks)), True)


def _bm_codes(content: bytes) -> np.ndarray:
    index = content.find(b"BM>")
    if not 0 <= index < 136:
        raise ValueError("无法找到 BM 串口包头")
    payload = bytearray()
    previous = None
    while index + 6 <= len(content):
        kind = content[index + 5]
        size = {1: 136, 2: 23}.get(kind)
        if not size or content[index:index + 3] != b"BM>":
            raise ValueError("BM 数据含无效包头")
        if index + size > len(content):
            break
        if kind == 1:
            sequence = int.from_bytes(content[index + 6:index + 10], "big")
            if previous is not None and sequence != (previous + 1) % 2**32:
                raise ValueError("BM 样本序号不连续，无法映射事件时间")
            previous = sequence
            payload.extend(content[index + 10:index + 135])
        index += size
    if not payload:
        raise ValueError("BM 会话没有完整 EEG 样本")
    raw = np.frombuffer(payload, dtype=np.uint8).reshape(-1, 25)[:, :24]
    raw = raw.reshape(-1, 8, 3).astype(np.int32)
    return ((raw[:, :, 0] << 16 | raw[:, :, 1] << 8 | raw[:, :, 2]) ^ 0x800000) - 0x800000


def _read_bm(read: Callable[[str], bytes], exists: Callable[[str], bool], label: str) -> Recording:
    data = _bm_codes(read("eeg_raw.bin"))
    config = json.loads(read("session_config.json").decode("utf-8-sig"))
    if config.get("sample_rate_hz") != 1000:
        raise ValueError("BM 会话预期 1000 SPS")
    rate = 1000
    events = [json.loads(raw) for raw in read("event_log.jsonl").splitlines() if raw.strip()] if exists("event_log.jsonl") else []
    events = [event for event in events if event.get("event") == "software_marker" and "flip_s" in event and "code" in event]
    marks = ()
    if events:
        offsets = []
        for name in ("eeg_phase_1.csv", "eeg_phase_3.csv"):
            if not exists(name):
                continue
            csv = read(name)
            rows = np.loadtxt(io.BytesIO(csv), delimiter=",", skiprows=1, ndmin=2)
            if rows.shape[1] != 9 or len(rows) == 0 or len(rows) % 5 or not np.all(rows[::5, 0] == rows[4::5, 0]):
                raise ValueError("BM 会话的带时间 EEG CSV 无效")
            observed = np.rint(rows[:, 1:] / BM_UV_PER_CODE).astype(np.int32)
            candidates = np.flatnonzero(np.all(data == observed[0], axis=1))
            matches = [idx for idx in candidates if idx % 5 == 0 and np.array_equal(data[idx:idx + len(observed)], observed)]
            if len(matches) != 1:
                raise ValueError("BM 的带时间 EEG CSV 无法唯一对齐原始数据")
            offsets.extend(rows[4::5, 0] - (matches[0] + np.arange(4, len(rows), 5)) / rate)
        if not offsets:
            raise ValueError("BM 的软件事件需要 eeg_phase_1.csv 或 eeg_phase_3.csv 作为时间锚点")
        origin = float(np.median(offsets))
        marks = tuple(Marker(float(event["flip_s"]) - origin, str(event["code"])) for event in events)
    packets = _samples_to_packets(data * BM_UV_PER_CODE, rate, label, 4.5e6 / 54)
    return Recording(CHANNEL_LABELS, packets, marks, True)


def _archive_recording(choice: FileChoice, read: Callable[[str], bytes], names: set[str]) -> Recording:
    parent = PurePosixPath(choice.member).parent
    companion = lambda name: str(parent / name)
    if PurePosixPath(choice.member).suffix.lower() == ".bdf":
        evt = companion("evt.bdf")
        return _read_bdf(read(choice.member), read(evt) if evt in names else None, choice.label)
    return _read_bm(lambda name: read(companion(name)), lambda name: companion(name) in names, choice.label)


def load_recording(choice: FileChoice) -> Recording:
    path = choice.path
    suffix = path.suffix.lower()
    if suffix in (".jsonl", ".json"):
        return Recording(CHANNEL_LABELS, _monitor_packets(path))
    if suffix == ".bdf":
        companion = path.with_name("evt.bdf")
        events = companion.read_bytes() if companion != path and companion.is_file() else None
        return _read_bdf(path.read_bytes(), events, path.name)
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            return _archive_recording(choice, archive.read, set(archive.namelist()))
    if suffix == ".7z":
        names = set(_tar(path, "-tf").decode("utf-8").splitlines())
        return _archive_recording(choice, lambda name: _tar(path, "-xOf", name), names)
    raise ValueError("不支持的回放文件格式")
