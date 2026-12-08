"""Common raw EEG JSONL capture used by Monitor and realtime CCA."""
from datetime import datetime
from pathlib import Path
import json
import queue
import threading
from typing import TextIO


CAPTURE_DIR = Path(__file__).resolve().parents[2] / "capture"
EEG_METADATA = ("vref_v", "pga_gain", "bias", "bias_mask", "bias_verified")


def _filename_field(text: str, label: str) -> str:
    value = text.strip().lstrip("_").strip()
    if not value:
        raise ValueError(f"请填写{label}")
    if value in (".", "..") or any(ch in '<>:"/\\|?*' or ord(ch) < 32 for ch in value):
        raise ValueError(f"{label}含有文件名不支持的字符")
    return value


def eeg_record(packet: dict) -> dict:
    """Use the same on-disk fields for acquired and HTTP-forwarded normal EEG."""
    data = packet["data"]
    row = {
        "data": data, "timestamp": packet["timestamp"], "sampling_rate": packet["sampling_rate"],
        "channels": len(data[0]), "device": packet.get("device", "unknown"), "batch": True,
        "markers": packet.get("markers", [0] * len(data)), "eeg_type": 1, "units": "uV",
        "active_channel_mask": packet.get("active_channel_mask", 255),
    }
    row.update({key: packet[key] for key in EEG_METADATA if key in packet})
    if packet.get("channel_mode", "raw8") != "raw8":
        row.update({key: packet[key] for key in ("channel_mode", "channel_map", "source_active_channel_mask")
                    if key in packet})
    return row


class JsonlWriter(threading.Thread):
    def __init__(self, path: Path, output: TextIO) -> None:
        super().__init__(name="eeg-jsonl-writer", daemon=True)
        self.path = path
        self._output = output
        self.queue: queue.Queue[dict | None] = queue.Queue(maxsize=2000)
        self._stop_requested = threading.Event()
        self._lock = threading.Lock()
        self.written = 0
        self.dropped = 0
        self.error: str | None = None

    def submit(self, packet: dict) -> None:
        with self._lock:
            if self._stop_requested.is_set() or self.error:
                return
            try:
                self.queue.put_nowait(packet)
            except queue.Full:
                self.dropped += 1

    def close(self) -> None:
        with self._lock:
            if not self._stop_requested.is_set():
                self._stop_requested.set()
                try:
                    self.queue.put_nowait(None)
                except queue.Full:
                    pass
        self.join()

    def run(self) -> None:
        try:
            with self._output as output:
                while not (self._stop_requested.is_set() and self.queue.empty()):
                    packet = self.queue.get()
                    if packet is None:
                        break
                    row = eeg_record(packet)
                    output.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
                    self.written += 1
        except (OSError, ValueError, TypeError, IndexError, KeyError) as exc:
            self.error = str(exc) or type(exc).__name__


def start_recording(
    subject: str, project: str, *, directory: Path | None = None, now: datetime | None = None,
) -> JsonlWriter:
    subject = _filename_field(subject, "被试")
    project = _filename_field(project, "项目")
    stamp = (now or datetime.now()).strftime("%y%m%d_%H%M%S")
    root = CAPTURE_DIR if directory is None else Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    stem = f"{stamp}_{subject}_{project}"
    duplicate = 1
    while True:
        suffix = f"_{duplicate:02d}" if duplicate > 1 else ""
        path = root / f"{stem}{suffix}.jsonl"
        try:
            output = path.open("x", encoding="utf-8")
        except FileExistsError:
            duplicate += 1
            continue
        writer = JsonlWriter(path, output)
        try:
            writer.start()
        except RuntimeError:
            output.close()
            raise
        return writer
