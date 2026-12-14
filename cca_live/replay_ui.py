"""Background file analysis and selectable rho/SNR replay timeline."""
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

from .core import METHOD_CLASSIC_CCA, METHOD_HFB_DIPOLE_CCA, Snapshot
from .replay import ReplayCancelled, Timeline, analyze_recording
from .replay_files import FileChoice, load_recording, recording_choices


class ReplayJob(QtCore.QThread):
    loaded = QtCore.pyqtSignal(object, object, object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, path: Path, settings, choices=(), selected: FileChoice | None = None, parent=None):
        super().__init__(parent)
        self.path = path
        self.settings = settings
        self.choices = choices
        self.selected = selected

    def run(self) -> None:
        try:
            choices = self.choices or recording_choices(self.path)
            selected = self.selected or choices[0]
            if self.isInterruptionRequested():
                return
            timeline = analyze_recording(load_recording(selected), self.settings, self.isInterruptionRequested)
            if not self.isInterruptionRequested():
                self.loaded.emit(choices, selected, timeline)
        except ReplayCancelled:
            return
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc) or exc.__class__.__name__)


class TimelineView(QtWidgets.QWidget):
    position_requested = QtCore.pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timeline = None
        self.channel = 0
        self._event_items = []
        self._snapshot = None

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(4, 5, 4, 0)
        layout.setSpacing(5)
        controls = QtWidgets.QHBoxLayout()
        controls.addWidget(QtWidgets.QLabel("跟踪频率"))
        self.frequency = QtWidgets.QComboBox()
        self.frequency.currentIndexChanged.connect(self._draw_curves)
        controls.addWidget(self.frequency)
        self.reading = QtWidgets.QLabel()
        controls.addWidget(self.reading, 1)
        self.legend = QtWidgets.QLabel("绿点为已检出")
        controls.addWidget(self.legend)
        layout.addLayout(controls)

        self.rho = pg.PlotWidget(background="#172333", enableMenu=False)
        self.snr = pg.PlotWidget(background="#172333", enableMenu=False)
        for plot in (self.rho, self.snr):
            plot.getAxis("left").setWidth(53)
            plot.setMouseEnabled(x=True, y=False)
            plot.hideButtons()
            plot.showGrid(x=True, y=True, alpha=0.16)
            plot.scene().sigMouseClicked.connect(lambda event, selected=plot: self._clicked(selected, event))
            layout.addWidget(plot, 1)
        self.rho.setLabel("left", "归一化比值 R")
        self.rho.hideAxis("bottom")
        self.rho.setYRange(0, 1, padding=0)
        self.snr.setLabel("left", "SNR (dB)")
        self.snr.setLabel("bottom", "记录时间（秒）")
        self.snr.setXLink(self.rho)
        self.rho_curve = self.rho.plot(pen=pg.mkPen("#4da3fb", width=1.6), connect="finite")
        self.snr_curve = self.snr.plot(pen=pg.mkPen("#b4a8fb", width=1.6), connect="finite")
        self.detected = pg.ScatterPlotItem(size=6, brush="#36e0bf", pen=None)
        self.rho.addItem(self.detected)
        self.cursors = []
        for plot in (self.rho, self.snr):
            cursor = pg.InfiniteLine(pen=pg.mkPen("#f0b772", width=1.4))
            cursor.setZValue(20)
            plot.addItem(cursor, ignoreBounds=True)
            self.cursors.append(cursor)

    def set_timeline(self, timeline: Timeline | None) -> None:
        previous = self.frequency.currentData()
        self.timeline = timeline
        shaded = timeline is not None and timeline.stimulus_markers
        self.legend.setText("绿点为已检出 · 蓝底为闪烁" if shaded else "绿点为已检出")
        is_classic = timeline is not None and timeline.method == METHOD_CLASSIC_CCA
        is_s2 = timeline is None or timeline.method == METHOD_HFB_DIPOLE_CCA
        self.rho.setLabel("left", "CCA ρ" if is_classic else ("加权比值 R" if is_s2 else "归一化比值 R"))
        self._snapshot = None
        for plot, item in self._event_items:
            plot.removeItem(item)
        self._event_items.clear()
        with QtCore.QSignalBlocker(self.frequency):
            self.frequency.clear()
            if timeline is not None:
                for value in timeline.frequencies:
                    self.frequency.addItem(f"{value:g} Hz", value)
                index = self.frequency.findData(previous if previous is not None else 18.0)
                self.frequency.setCurrentIndex(max(0, index))
        if timeline is not None:
            self.rho.setXRange(0, timeline.duration_s, padding=0)
            self._draw_events(timeline)
        self._draw_curves()

    def set_channel(self, channel: int) -> None:
        self.channel = channel
        self._draw_curves()

    def set_position(self, seconds: float, snapshot: Snapshot) -> None:
        for cursor in self.cursors:
            cursor.setValue(seconds)
        self._snapshot = snapshot
        self._update_reading()

    def _update_reading(self) -> None:
        index = self.frequency.currentIndex()
        result = self._snapshot.result if self._snapshot is not None else None
        if result is None or index < 0:
            self.reading.clear()
            return
        if self.channel == 0:
            if not result.scores or index >= len(result.scores):
                self.reading.clear()
                return
            score = result.scores[index]
            snr = result.fused_snr_db[index] if index < len(result.fused_snr_db) else None
        else:
            reading = next((data for data in result.channels if data.channel == self.channel), None)
            if reading is None:
                self.reading.clear()
                return
            score = reading.scores[index]
            snr = reading.snr_db[index]
        is_classic = self.timeline is not None and self.timeline.method == METHOD_CLASSIC_CCA
        metric_label = f"ρ {score:.4f}" if is_classic else f"比值 R {score:.2f}"
        snr_label = f"{snr:.1f} dB" if snr is not None else "—"
        self.reading.setText(f"{metric_label}    ·    邻频 SNR {snr_label}")

    def _draw_curves(self) -> None:
        index = self.frequency.currentIndex()
        if self.timeline is None or index < 0:
            self.rho_curve.setData([], [])
            self.snr_curve.setData([], [])
            self.detected.setData([], [])
            self._update_reading()
            return
        x = np.asarray(self.timeline.times)
        rho, snr, confirmed = self.timeline.series(self.channel, index)
        if self.timeline.method == METHOD_CLASSIC_CCA:
            self.rho.setYRange(0, 1, padding=0)
        else:
            finite = rho[np.isfinite(rho)]
            base = 3.0 if self.timeline.method == METHOD_HFB_DIPOLE_CCA else 4.0
            top = float(finite.max()) if len(finite) else base
            self.rho.setYRange(0, max(base, top * 1.15), padding=0)
        self.rho_curve.setData(x, rho)
        self.snr_curve.setData(x, snr)
        self.detected.setData(x[confirmed], rho[confirmed])
        self._update_reading()

    def _draw_events(self, timeline: Timeline) -> None:
        if timeline.stimulus_markers:
            events = [mark for mark in timeline.markers if mark.code in ("21", "102", "2")]
            for left, right in zip(events, events[1:]):
                if left.code == "21" and right.code == "102":
                    for plot in (self.rho, self.snr):
                        span = pg.LinearRegionItem((left.seconds, right.seconds), movable=False,
                                                   brush=pg.mkBrush(77, 163, 251, 34), pen=pg.mkPen(None))
                        span.setZValue(-12)
                        plot.addItem(span, ignoreBounds=True)
                        self._event_items.append((plot, span))
        if len(timeline.markers) <= 40:
            for mark in timeline.markers:
                for plot in (self.rho, self.snr):
                    line = pg.InfiniteLine(pos=mark.seconds, pen=pg.mkPen("#74869f", style=QtCore.Qt.DotLine),
                                           label=mark.code.replace("{", "{{").replace("}", "}}") if plot is self.rho else None,
                                           labelOpts={"position": 0.92, "color": "#a7bbd2"})
                    plot.addItem(line, ignoreBounds=True)
                    self._event_items.append((plot, line))
        elif timeline.markers:
            # Keep dense marker sets on one curve and avoid a label for each timestamp.
            x = np.column_stack(([m.seconds for m in timeline.markers], [m.seconds for m in timeline.markers])).ravel()
            y = np.tile([0., 1.], len(timeline.markers))
            lines = pg.PlotCurveItem(x, y, pen=pg.mkPen((116, 134, 159, 130)), connect="pairs")
            self.rho.addItem(lines, ignoreBounds=True)
            self._event_items.append((self.rho, lines))

    def _clicked(self, plot, event) -> None:
        if self.timeline is None or event.button() != QtCore.Qt.LeftButton:
            return
        view = plot.getViewBox()
        if view.sceneBoundingRect().contains(event.scenePos()):
            self.position_requested.emit(view.mapSceneToView(event.scenePos()).x())
