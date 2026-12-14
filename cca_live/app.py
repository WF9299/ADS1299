"""Qt analysis display and the shared Monitor HTTP transport."""
import argparse
import math
from pathlib import Path
import queue
import sys
import threading
import time

import pyqtgraph as pg
from PyQt5 import QtCore, QtGui, QtWidgets

from firmware.tools.p300_recording import CAPTURE_DIR, start_recording
from ssvep_realtime_test.receiver import HTTP_PATH, create_server

from .core import (
    CHANNELS,
    METHOD_CLASSIC_CCA,
    METHOD_HFB_DIPOLE_CCA,
    METHOD_NORM_CCA,
    LiveStream,
    Settings,
    parse_frequencies,
)
from .detection import DetectionSettings, default_detection
from .replay_ui import ReplayJob, TimelineView


BLUE = "#4da3fb"
TEAL = "#36e0bf"
AMBER = "#f0b772"
MUTED = "#a7bbd2"
PANEL = "#172333"


class AnalyzerWindow(QtWidgets.QMainWindow):
    def __init__(self, port: int = 25001):
        super().__init__()
        self.setWindowTitle("实时 CCA 分析")
        self.resize(1180, 820)
        self.setMinimumSize(940, 700)
        self.settings = Settings()
        self.stream = LiveStream(self.settings, per_channel=True)
        self.receiver = self.receiver_thread = self.packets = None
        self.writer = None
        self._last_result = None
        self._last_decision = None
        self._measurements = {}
        self._decisions = {}
        self._job = None
        self._closing = False
        self._file_mode = False
        self._file_path = None
        self._choices = ()
        self._selected_recording = None
        self._timeline = None
        self._position = 0.0
        self._slider_scale = 1000.0
        self._playing = False
        self._last_tick = 0.0
        self._build_window(port)
        self._configure_chart()
        self._show_result(None)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(80)
        self.start_receiver()

    def _build_window(self, port: int) -> None:
        root = QtWidgets.QWidget()
        self.setCentralWidget(root)
        outer = QtWidgets.QVBoxLayout(root)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)

        network = QtWidgets.QHBoxLayout()
        network.addWidget(QtWidgets.QLabel("本机 HTTP"))
        self.port = QtWidgets.QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(port)
        network.addWidget(self.port)
        self.listen = QtWidgets.QPushButton("开始接收")
        self.listen.clicked.connect(self._toggle_receiver)
        network.addWidget(self.listen)
        self.endpoint = QtWidgets.QLabel()
        self.endpoint.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        network.addWidget(self.endpoint, 1)
        self.port.valueChanged.connect(self._update_endpoint)
        self._update_endpoint()
        self.open_button = QtWidgets.QPushButton("导入记录…")
        self.open_button.clicked.connect(self._choose_file)
        network.addWidget(self.open_button)
        outer.addLayout(network)

        self.record_controls = QtWidgets.QWidget()
        record = QtWidgets.QHBoxLayout(self.record_controls)
        record.setContentsMargins(0, 0, 0, 0)
        record.addWidget(QtWidgets.QLabel("被试"))
        self.record_subject = QtWidgets.QLineEdit()
        self.record_subject.setPlaceholderText("例如 zxy")
        self.record_subject.setMaximumWidth(145)
        record.addWidget(self.record_subject)
        record.addWidget(QtWidgets.QLabel("项目"))
        self.record_project = QtWidgets.QLineEdit()
        self.record_project.setPlaceholderText("例如 18HZ")
        self.record_project.setMaximumWidth(145)
        record.addWidget(self.record_project)
        self.record_button = QtWidgets.QPushButton("开始 JSONL 记录")
        self.record_button.setEnabled(False)
        self.record_button.clicked.connect(self._toggle_recording)
        record.addWidget(self.record_button)
        self.record_status = QtWidgets.QLabel("保存至 capture")
        self.record_status.setToolTip(str(CAPTURE_DIR))
        self.record_status.setWordWrap(True)
        self.record_status.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        record.addWidget(self.record_status, 1)
        outer.addWidget(self.record_controls)

        self.replay_controls = QtWidgets.QWidget()
        transport = QtWidgets.QHBoxLayout(self.replay_controls)
        transport.setContentsMargins(0, 0, 0, 0)
        self.live_button = QtWidgets.QPushButton("返回实时")
        self.live_button.clicked.connect(self._return_live)
        transport.addWidget(self.live_button)
        self.session = QtWidgets.QComboBox()
        self.session.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.session.setMinimumContentsLength(12)
        self.session.setMaximumWidth(200)
        self.session.currentIndexChanged.connect(self._switch_recording)
        transport.addWidget(self.session)
        self.play_button = QtWidgets.QPushButton("播放")
        self.play_button.clicked.connect(self._toggle_playback)
        transport.addWidget(self.play_button)
        self.speed = QtWidgets.QComboBox()
        for rate in (0.5, 1.0, 2.0, 4.0, 8.0):
            self.speed.addItem(f"{rate:g}×", rate)
        self.speed.setCurrentIndex(1)
        transport.addWidget(self.speed)
        self.seek_bar = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.seek_bar.valueChanged.connect(lambda pos: self._seek_from_user(pos / self._slider_scale))
        transport.addWidget(self.seek_bar, 1)
        self.position_label = QtWidgets.QLabel("— / — 秒")
        transport.addWidget(self.position_label)
        outer.addWidget(self.replay_controls)
        self.replay_controls.hide()

        body = QtWidgets.QHBoxLayout()
        body.setSpacing(14)
        outer.addLayout(body, 1)
        config = QtWidgets.QGroupBox("分析设置")
        config.setMaximumWidth(290)
        controls = QtWidgets.QVBoxLayout(config)
        controls.addWidget(QtWidgets.QLabel("候选频率（Hz）"))
        self.freq_preset = QtWidgets.QComboBox()
        presets = (
            ("14–22 Hz 精细扫描 (0.5 Hz)", ", ".join(f"{14 + 0.5 * i:g}" for i in range(17))),
            ("11–24 Hz 常见 6 目标", "12, 14, 16, 18, 20, 22"),
            ("11–24 Hz 宽带扫描 (1 Hz)", ", ".join(str(hz) for hz in range(11, 25))),
            ("11–24 Hz 精细扫描 (0.5 Hz)", ", ".join(f"{11 + 0.5 * i:g}" for i in range(27))),
        )
        for label, value in presets:
            self.freq_preset.addItem(label, value)
        self.freq_preset.currentIndexChanged.connect(self._apply_freq_preset)
        controls.addWidget(self.freq_preset)
        self.frequencies = QtWidgets.QPlainTextEdit(", ".join(f"{hz:g}" for hz in self.settings.frequencies))
        self.frequencies.setPlaceholderText("例如 12, 14, 16, 18, 20, 22")
        self.frequencies.setMaximumHeight(85)
        controls.addWidget(self.frequencies)

        parameters = QtWidgets.QFormLayout()
        self.method = QtWidgets.QComboBox()
        self.method.addItem("双极质量加权谐波 CCA（S2 推荐）", METHOD_HFB_DIPOLE_CCA)
        self.method.addItem("抗 1/f 归一化 CCA (Top-3)", METHOD_NORM_CCA)
        self.method.addItem("经典标准 CCA", METHOD_CLASSIC_CCA)
        self.method.setToolTip(
            "S2 在物理单极与两两双极差分的基础上，新增宽带 PC1 去共模与 OLS 增益匹配差分以对抗耳夹不均等共模噪声，"
            "按 1:0.55:0.25:0.15 谐波衰减、M2 质量 L2 加权融合，并剔除非线性贴轨通道；"
            "也可切换至 Top-3 归一化 CCA 或经典 CCA 对比。"
        )
        parameters.addRow("分析算法", self.method)
        self.window_s = QtWidgets.QDoubleSpinBox()
        self.window_s.setRange(1, 10)
        self.window_s.setDecimals(1)
        self.window_s.setSingleStep(0.5)
        self.window_s.setValue(self.settings.window_s)
        self.window_s.setSuffix(" 秒")
        parameters.addRow("分析窗时长", self.window_s)
        self.harmonics = QtWidgets.QSpinBox()
        self.harmonics.setRange(1, 4)
        self.harmonics.setValue(self.settings.harmonics)
        parameters.addRow("谐波数", self.harmonics)
        self.min_rho_label = QtWidgets.QLabel("比值门限")
        self.min_rho = QtWidgets.QDoubleSpinBox()
        self.min_rho.setRange(0, 20)
        self.min_rho.setDecimals(2)
        self.min_rho.setSingleStep(0.10)
        self.min_rho.setValue(self.settings.detection.min_rho)
        parameters.addRow(self.min_rho_label, self.min_rho)
        self.min_margin_label = QtWidgets.QLabel("Δ比值门限")
        self.min_margin = QtWidgets.QDoubleSpinBox()
        self.min_margin.setRange(0, 20)
        self.min_margin.setDecimals(2)
        self.min_margin.setSingleStep(0.01)
        self.min_margin.setValue(self.settings.detection.min_margin)
        self.min_margin.setToolTip("第一名与第二名的指标之差。只有一个候选时无需比较。")
        parameters.addRow(self.min_margin_label, self.min_margin)
        self.min_windows = QtWidgets.QSpinBox()
        self.min_windows.setRange(1, 20)
        self.min_windows.setValue(self.settings.detection.min_windows)
        self.min_windows.setToolTip("同一频率连续多少个新窗口排名第一且达到门限。")
        parameters.addRow("连续窗口", self.min_windows)
        self.method.currentIndexChanged.connect(self._on_method_changed)
        controls.addLayout(parameters)
        controls.addWidget(QtWidgets.QLabel("物理通道"))
        boxes = QtWidgets.QGridLayout()
        self.channels = {}
        for index, channel in enumerate(CHANNELS):
            checkbox = QtWidgets.QCheckBox(f"CH{channel}")
            checkbox.setChecked(True)
            self.channels[channel] = checkbox
            boxes.addWidget(checkbox, index // 4, index % 4)
        controls.addLayout(boxes)
        self.apply_button = QtWidgets.QPushButton("应用分析设置")
        self.apply_button.clicked.connect(self.apply_settings)
        controls.addWidget(self.apply_button)
        self.setting_message = QtWidgets.QLabel()
        self.setting_message.setWordWrap(True)
        controls.addWidget(self.setting_message)
        controls.addStretch(1)
        body.addWidget(config)

        results = QtWidgets.QVBoxLayout()
        body.addLayout(results, 1)
        self.table = QtWidgets.QTableWidget(len(CHANNELS) + 1, 7)
        self.table.setHorizontalHeaderLabels(("通道", "检出频率", "最高候选", "比值 R", "ΔR", "邻频 SNR (dB)", "状态"))
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setMinimumSectionSize(24)
        self.table.verticalHeader().setDefaultSectionSize(24)
        self.table.horizontalHeader().setFixedHeight(28)
        self.table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setFixedHeight(250)
        self.table.horizontalHeaderItem(5).setToolTip("同一分析窗内，最高候选的基频相对邻近频率的功率比。")
        for row in range(len(CHANNELS) + 1):
            first = self._row_label(row)
            for column in range(self.table.columnCount()):
                item = QtWidgets.QTableWidgetItem(first if column == 0 else "—")
                item.setTextAlignment(QtCore.Qt.AlignCenter)
                self.table.setItem(row, column, item)
        self.table.selectRow(0)
        results.addWidget(self.table)

        self.headline = QtWidgets.QLabel("双极加权融合 归一化比值")
        self.headline.setObjectName("headline")
        results.addWidget(self.headline)
        self.chart = pg.PlotWidget(background=PANEL, enableMenu=False)
        self.chart.setMouseEnabled(x=False, y=False)
        self.chart.hideButtons()
        self.chart.showGrid(y=True, alpha=0.18)
        self.chart.setLabel("left", "加权比值 R")
        self.chart.setLabel("bottom", "候选频率（Hz）")
        self.chart.setYRange(0, 3.0, padding=0.03)
        self.chart.scene().sigMouseMoved.connect(self._hover_bar)
        self.plots = QtWidgets.QTabWidget()
        self.plots.addTab(self.chart, "候选频率")
        self.timeline_view = TimelineView()
        self.timeline_view.position_requested.connect(self._seek_from_user)
        self.plots.addTab(self.timeline_view, "时间轴")
        self.plots.setTabVisible(1, False)
        results.addWidget(self.plots, 1)
        self.table.currentCellChanged.connect(self._select_channel)
        self.hover = QtWidgets.QLabel("")
        self.hover.setMinimumHeight(23)
        results.addWidget(self.hover)

        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.quality = QtWidgets.QLabel()
        self.quality.setWordWrap(True)
        outer.addWidget(self.quality)

        self.setStyleSheet("""
            QMainWindow, QWidget { background: #101927; color: #e8f1fc; font-size: 13px; }
            QGroupBox { background: #172333; border: 1px solid #2e4056; border-radius: 6px;
                        margin-top: 12px; padding: 9px; }
            QGroupBox::title { subcontrol-origin: margin; left: 9px; padding: 0 4px; }
            QGroupBox QWidget { background: #172333; }
            QPushButton, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QComboBox, QLineEdit {
                background: #20344b; border: 1px solid #3b5874; border-radius: 4px; padding: 6px; }
            QSpinBox, QDoubleSpinBox { padding: 4px 6px; min-height: 18px; }
            QPushButton:hover { background: #2a4764; }
            QPushButton:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus {
                border-color: #4da3fb; }
            QPushButton:disabled, QSpinBox:disabled { color: #a0b0bf; }
            QTableWidget { background: #172333; alternate-background-color: #1b2a3c;
                           gridline-color: #26384d; selection-background-color: #284e70; selection-color: #e8f1fc; }
            QHeaderView::section { background: #20344b; color: #e8f1fc; padding: 4px 8px;
                                   border: 0; border-right: 1px solid #2e4056; }
            QTabWidget::pane { border: 1px solid #2e4056; }
            QTabBar::tab { background: #172333; padding: 4px 13px; }
            QTabBar::tab:selected { background: #284866; }
            QLabel#headline { font-size: 17px; font-weight: bold; color: #73ecda; }
        """)
        for label in (self.endpoint, self.hover, self.status, self.quality, self.setting_message):
            label.setStyleSheet(f"color: {MUTED};")

    def _update_endpoint(self) -> None:
        self.endpoint.setText(f"http://127.0.0.1:{self.port.value()}{HTTP_PATH}")

    def _row_label(self, row: int, method: str | None = None) -> str:
        active_method = method or self.settings.method
        if row == 0:
            if active_method == METHOD_CLASSIC_CCA:
                return "联合 CCA"
            if active_method == METHOD_NORM_CCA:
                return "融合 (Top-3)"
            return "双极加权融合"
        return f"CH{CHANNELS[row - 1]}"

    def _apply_freq_preset(self, index: int) -> None:
        preset = self.freq_preset.itemData(index)
        if preset:
            self.frequencies.setPlainText(preset)

    def _selected_channel(self) -> int:
        row = max(0, self.table.currentRow())
        return 0 if row == 0 else CHANNELS[row - 1]

    def _on_method_changed(self) -> None:
        method = self.method.currentData()
        is_classic = method == METHOD_CLASSIC_CCA
        self.min_rho_label.setText("ρ 门限" if is_classic else "比值门限")
        self.min_margin_label.setText("Δρ 门限" if is_classic else "Δ比值门限")
        self.min_rho.setDecimals(3 if is_classic else 2)
        self.min_rho.setSingleStep(0.010 if is_classic else 0.10)
        self.min_margin.setDecimals(3 if is_classic else 2)
        self.min_margin.setSingleStep(0.005 if is_classic else 0.01)
        defaults = default_detection(method)
        self.min_rho.setValue(defaults.min_rho)
        self.min_margin.setValue(defaults.min_margin)
        self.min_windows.setValue(defaults.min_windows)

    def _configure_chart(self) -> None:
        self.chart.clear()
        n = len(self.settings.frequencies)
        step = max(1, math.ceil(n / 12))
        ticks = [(index, f"{hz:g}") for index, hz in enumerate(self.settings.frequencies)
                 if index % step == 0 or index == n - 1]
        self.chart.getAxis("bottom").setTicks([ticks])
        self.chart.setXRange(-0.65, n - 0.35, padding=0)
        self.bars = pg.BarGraphItem(x=list(range(n)), height=[0.0] * n, width=0.77, brush=BLUE, pen=None)
        self.chart.addItem(self.bars)
        self.threshold_line = pg.InfiniteLine(
            angle=0, pos=self.settings.detection.min_rho,
            pen=pg.mkPen(AMBER, style=QtCore.Qt.DashLine, width=1.2),
        )
        self.chart.addItem(self.threshold_line, ignoreBounds=True)
        is_classic = self.settings.method == METHOD_CLASSIC_CCA
        is_s2 = self.settings.method == METHOD_HFB_DIPOLE_CCA
        self.chart.setLabel("left", "CCA ρ" if is_classic else ("加权比值 R" if is_s2 else "归一化比值 R"))
        self.table.setHorizontalHeaderLabels((
            "通道", "检出频率", "最高候选",
            "ρ" if is_classic else "比值 R",
            "Δρ" if is_classic else "ΔR",
            "邻频 SNR (dB)", "状态",
        ))

    def _hover_bar(self, scene_point) -> None:
        channel = self._selected_channel()
        if channel == 0:
            scores = self._last_result.scores if self._last_result else ()
            snrs = self._last_result.fused_snr_db if self._last_result else ()
            title = self._row_label(0)
        else:
            measurement = self._measurements.get(channel)
            scores = measurement.scores if measurement else ()
            snrs = measurement.snr_db if measurement else ()
            title = f"CH{channel}"
        if not scores or not self.chart.plotItem.sceneBoundingRect().contains(scene_point):
            self.hover.clear()
            return
        index = round(self.chart.plotItem.vb.mapSceneToView(scene_point).x())
        if 0 <= index < len(self.settings.frequencies):
            snr = snrs[index] if index < len(snrs) else None
            level = f"{snr:.1f} dB" if snr is not None else "—"
            is_classic = self.settings.method == METHOD_CLASSIC_CCA
            metric = f"ρ {scores[index]:.4f}" if is_classic else f"比值 R {scores[index]:.2f}"
            self.hover.setText(
                f"{title}    {self.settings.frequencies[index]:g} Hz    "
                f"{metric}    邻频 SNR {level}"
            )
        else:
            self.hover.clear()

    def apply_settings(self) -> None:
        try:
            settings = Settings(
                parse_frequencies(self.frequencies.toPlainText()),
                tuple(ch for ch, checkbox in self.channels.items() if checkbox.isChecked()),
                self.window_s.value(), self.harmonics.value(),
                detection=DetectionSettings(
                    self.min_rho.value(), self.min_margin.value(), self.min_windows.value(),
                ),
                method=self.method.currentData(),
            )
        except ValueError as exc:
            self.setting_message.setText(str(exc))
            return
        self.settings = settings
        self.stream.configure(settings)
        self._set_channel_labels(self._timeline.labels if self._file_mode and self._timeline else ())
        self._configure_chart()
        self._show_result(None)
        self.setting_message.setText("设置已应用")
        if self._file_mode:
            self._load_file(self._file_path, self._choices, self._selected_recording, self._position)
        elif self.receiver is not None:
            self.poll()

    def _choose_file(self) -> None:
        if self._job is not None:
            return
        name, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "打开 EEG 记录", str(self._file_path.parent if self._file_path else CAPTURE_DIR),
            "EEG 记录 (*.jsonl *.json *.bdf *.zip *.7z);;所有文件 (*)",
        )
        if name:
            self._load_file(Path(name))

    def _load_file(self, path: Path, choices=(), selected=None, position: float = 0.0) -> None:
        if self._job is not None:
            return
        self._finish_recording()
        self.record_controls.hide()
        self._file_mode = True
        self._file_path = path
        self._choices = choices
        self._selected_recording = selected
        self._position = position
        self._timeline = None
        self._set_playing(False)
        self.listen.setEnabled(False)
        self.port.setEnabled(False)
        self.timeline_view.set_timeline(None)
        self.plots.setTabVisible(1, True)
        self.plots.setCurrentIndex(1)
        self.replay_controls.show()
        for widget in (self.play_button, self.seek_bar, self.speed, self.session, self.open_button, self.apply_button):
            widget.setEnabled(False)
        if not choices:
            with QtCore.QSignalBlocker(self.session):
                self.session.clear()
        self.position_label.setText("— / — 秒")
        self._set_channel_labels()
        self._show_result(None)
        self.status.setText(f"正在分析 {path.name}…")
        job = ReplayJob(path, self.settings, choices, selected, parent=self)
        job.loaded.connect(self._file_loaded)
        job.failed.connect(self._file_failed)
        job.finished.connect(self._file_job_finished)
        self._job = job
        job.start()

    def _file_loaded(self, choices, selected, timeline) -> None:
        if not self._file_mode or self._closing:
            return
        self._choices = choices
        self._selected_recording = selected
        self._timeline = timeline
        with QtCore.QSignalBlocker(self.session):
            self.session.clear()
            for choice in choices:
                self.session.addItem(choice.label)
            self.session.setCurrentIndex(choices.index(selected))
        self.session.setToolTip(f"{selected.path.name} · {selected.label}")
        self._slider_scale = min(1000.0, 2_000_000_000 / timeline.duration_s)
        with QtCore.QSignalBlocker(self.seek_bar):
            self.seek_bar.setRange(0, max(1, round(timeline.duration_s * self._slider_scale)))
        self._set_channel_labels(timeline.labels)
        self.timeline_view.set_timeline(timeline)
        self._set_position(self._position)

    def _file_failed(self, error: str) -> None:
        if self._file_mode and not self._closing:
            self.status.setText(f"无法导入记录。{error}")

    def _file_job_finished(self) -> None:
        job, self._job = self._job, None
        job.deleteLater()
        if self._closing:
            self.close()
            return
        self.open_button.setEnabled(True)
        self.apply_button.setEnabled(True)
        self.session.setEnabled(self._file_mode and len(self._choices) > 1)
        available = self._file_mode and self._timeline is not None
        for widget in (self.play_button, self.seek_bar, self.speed):
            widget.setEnabled(available)

    def _switch_recording(self, index: int) -> None:
        if self._file_mode and 0 <= index < len(self._choices):
            self._load_file(self._file_path, self._choices, self._choices[index])

    def _set_channel_labels(self, labels=()) -> None:
        self.table.item(0, 0).setText(self._row_label(0))
        for index, channel in enumerate(CHANNELS):
            name = f"CH{channel}"
            label = labels[index] if index < len(labels) else name
            self.table.item(index + 1, 0).setText(name if label == name else f"{name} {label}")

    def _return_live(self) -> None:
        if self._job is not None:
            self._job.requestInterruption()
        self._set_playing(False)
        self._file_mode = False
        self._timeline = None
        self.replay_controls.hide()
        self.record_controls.show()
        self.record_button.setEnabled(self.receiver is not None)
        self.plots.setCurrentIndex(0)
        self.plots.setTabVisible(1, False)
        self.timeline_view.set_timeline(None)
        self.listen.setEnabled(True)
        self.port.setEnabled(self.receiver is None)
        self.stream.clear()
        self._set_channel_labels()
        self._show_result(None)
        self._drain_packets(discard=True)
        if self.receiver is None:
            self.status.setText("实时接收未开启")
        else:
            self.poll()

    def _set_playing(self, playing: bool) -> None:
        self._playing = playing
        self._last_tick = time.monotonic()
        self.play_button.setText("暂停" if playing else "播放")

    def _toggle_playback(self) -> None:
        if self._timeline is None:
            return
        if not self._playing and self._position >= self._timeline.duration_s:
            self._set_position(0.0)
        self._set_playing(not self._playing)

    def _seek_from_user(self, seconds: float) -> None:
        if self._timeline is not None:
            self._set_playing(False)
            self._set_position(seconds)

    def _set_position(self, seconds: float) -> None:
        if self._timeline is None:
            return
        self._position = min(self._timeline.duration_s, max(0.0, seconds))
        with QtCore.QSignalBlocker(self.seek_bar):
            self.seek_bar.setValue(round(self._position * self._slider_scale))
        self.position_label.setText(f"{self._position:.2f} / {self._timeline.duration_s:.2f} 秒")
        snapshot = self._timeline.at(self._position)
        prefix = f"{self._selected_recording.path.name}  ·  "
        self._render_snapshot(snapshot, prefix)
        self.timeline_view.set_position(self._position, snapshot)

    def _select_channel(self, _row: int, *_args) -> None:
        self._show_channel_chart()
        self.timeline_view.set_channel(self._selected_channel())

    def _toggle_recording(self) -> None:
        if self.writer is not None:
            self._finish_recording()
            return
        if self._file_mode or self.receiver is None:
            return
        self._drain_packets()
        try:
            self.writer = start_recording(self.record_subject.text(), self.record_project.text())
        except (ValueError, OSError) as error:
            self.record_status.setText(f"无法开始记录：{error}")
            return
        self.record_subject.setEnabled(False)
        self.record_project.setEnabled(False)
        self.record_button.setText("停止记录")
        self.record_status.setToolTip(str(self.writer.path))
        self.record_status.setText(f"{self.writer.path.name} · 等待 EEG 数据")

    def _finish_recording(self) -> None:
        writer = self.writer
        if writer is None:
            return
        self._drain_packets()
        self.writer = None
        writer.close()
        detail = f"{writer.path.name} · {writer.written} 批 · 丢弃 {writer.dropped}"
        self.record_status.setText(f"写入失败：{writer.error} · {detail}" if writer.error else f"已保存 {detail}")
        self.record_subject.setEnabled(True)
        self.record_project.setEnabled(True)
        self.record_button.setText("开始 JSONL 记录")

    def _toggle_receiver(self) -> None:
        if self.receiver is None:
            self.start_receiver()
        else:
            self.stop_receiver()

    def start_receiver(self) -> None:
        self.packets = queue.Queue(maxsize=32)
        try:
            self.receiver = create_server(self.port.value(), self.packets)
        except OSError as exc:
            self.status.setText(f"无法监听端口 {self.port.value()}。可更换端口，并同步修改 Monitor。{exc}")
            return
        self.receiver_thread = threading.Thread(
            target=self.receiver.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        self.receiver_thread.start()
        self.listen.setText("停止接收")
        self.record_button.setEnabled(True)
        self.port.setEnabled(False)
        self.stream.clear()
        self.poll()

    def stop_receiver(self) -> None:
        self._finish_recording()
        self.record_button.setEnabled(False)
        if self.receiver is not None:
            self.receiver.shutdown()
            self.receiver.server_close()
            self.receiver_thread.join(timeout=1)
        self.receiver = self.receiver_thread = self.packets = None
        self.listen.setText("开始接收")
        self.port.setEnabled(True)
        self.stream.clear()
        self._show_result(None)
        self.status.setText("已停止接收")

    def _drain_packets(self, discard: bool = False) -> None:
        if self.packets is None:
            return
        for _ in range(self.packets.maxsize):
            try:
                packet = self.packets.get_nowait()
            except queue.Empty:
                break
            if not discard:
                if self.writer is not None:
                    self.writer.submit(packet)
                self.stream.ingest(packet)

    def poll(self) -> None:
        if self._file_mode:
            self._drain_packets(discard=True)
            if self._playing and self._timeline is not None:
                current = time.monotonic()
                delta = current - self._last_tick
                self._last_tick = current
                self._set_position(self._position + delta * self.speed.currentData())
                if self._position >= self._timeline.duration_s:
                    self._set_playing(False)
            return
        if self.receiver is not None:
            self._drain_packets()
            self._render_snapshot(self.stream.snapshot())
            if self.writer is not None:
                if self.writer.error:
                    self._finish_recording()
                else:
                    self.record_status.setText(
                        f"{self.writer.path.name} · {self.writer.written} 批 · 丢弃 {self.writer.dropped}"
                    )

    def _render_snapshot(self, snapshot, prefix: str = "") -> None:
        rate = f"  ·  {snapshot.sampling_rate} SPS" if snapshot.sampling_rate else ""
        detail = "回放分析" if self._file_mode and snapshot.state == "ready" else snapshot.detail
        self.status.setText(f"{prefix}{detail}{rate}  ·  分析窗 {self.settings.window_s:g} 秒")
        if snapshot.result is not self._last_result:
            self._show_result(snapshot.result, snapshot.channel_decisions, snapshot.decision)

    def _gate_state(self, decision) -> str:
        is_classic = self.settings.method == METHOD_CLASSIC_CCA
        reasons = []
        if decision.below_rho:
            reasons.append("ρ" if is_classic else "比值")
        if decision.below_margin:
            reasons.append("Δρ" if is_classic else "Δ比值")
        if reasons:
            return "、".join(reasons) + " 低于门限"
        if decision.confirmed_index is not None:
            return f"连续 {decision.consecutive} 窗达标"
        return f"待确认 {decision.consecutive}/{self.settings.detection.min_windows} 窗"

    def _format_score(self, score: float) -> str:
        return f"{score:.4f}" if self.settings.method == METHOD_CLASSIC_CCA else f"{score:.2f}"

    def _show_result(self, result, decisions=(), fused_decision=None) -> None:
        self._last_result = result
        self._last_decision = fused_decision
        self._measurements = {item.channel: item for item in result.channels} if result else {}
        self._decisions = dict(decisions)
        excluded = dict(result.excluded_channels) if result else {}

        # Row 0: fused / multi-channel summary
        fused_confirmed = False
        if result is None or not result.scores or fused_decision is None or not fused_decision.order:
            fused_state = "无可用通道" if result is not None else "等待数据"
            fused_cells = ("—", "—", "—", "—", "—", fused_state)
        else:
            best = fused_decision.order[0]
            frequency = f"{self.settings.frequencies[best]:g} Hz"
            margin = self._format_score(fused_decision.margin) if fused_decision.margin is not None else "—"
            snr = result.fused_snr_db[best] if best < len(result.fused_snr_db) else None
            fused_confirmed = fused_decision.confirmed_index is not None
            fused_cells = (
                frequency if fused_confirmed else "未检出",
                frequency,
                self._format_score(result.scores[best]),
                margin,
                f"{snr:.1f}" if snr is not None else "—",
                self._gate_state(fused_decision),
            )
        for column, value in enumerate(fused_cells, 1):
            self.table.item(0, column).setText(value)
        self.table.item(0, 1).setForeground(QtGui.QColor(TEAL if fused_confirmed else MUTED))

        # Rows 1..8: per-channel CH1..CH8
        for index, channel in enumerate(CHANNELS):
            row = index + 1
            measurement = self._measurements.get(channel)
            confirmed = False
            if measurement is None:
                state = "已停用" if channel not in self.settings.channels else excluded.get(channel, "等待数据")
                cells = ("—", "—", "—", "—", "—", state)
            else:
                decision = self._decisions[channel]
                best = decision.order[0]
                frequency = f"{self.settings.frequencies[best]:g} Hz"
                margin = self._format_score(decision.margin) if decision.margin is not None else "—"
                snr = measurement.snr_db[best]
                confirmed = decision.confirmed_index is not None
                cells = (
                    frequency if confirmed else "未检出",
                    frequency,
                    self._format_score(measurement.scores[best]),
                    margin,
                    f"{snr:.1f}" if snr is not None else "—",
                    self._gate_state(decision),
                )
            for column, value in enumerate(cells, 1):
                self.table.item(row, column).setText(value)
            self.table.item(row, 1).setForeground(QtGui.QColor(TEAL if confirmed else MUTED))

        self._show_channel_chart()
        if result is None:
            self.quality.clear()
        else:
            low, high = result.band
            notches = "/".join(map(str, result.notches))
            algo_label = (
                "经典 CCA"
                if self.settings.method == METHOD_CLASSIC_CCA
                else ("双极质量加权谐波 CCA" if self.settings.method == METHOD_HFB_DIPOLE_CCA else "抗 1/f 归一化 CCA")
            )
            text = f"{algo_label}    ·    有数据通道 {len(result.used_channels)}/{len(CHANNELS)}    ·    带通 {low:g}–{high:g} Hz"
            if notches:
                text += f"    ·    精确去工频 {notches} Hz"
            if result.railed_channels:
                railed_text = ", ".join(f"CH{ch}" for ch in result.railed_channels)
                text += f"    ·    单臂贴轨已降权排除：{railed_text}"
            self.quality.setText(text)

    def _show_channel_chart(self) -> None:
        channel = self._selected_channel()
        is_classic = self.settings.method == METHOD_CLASSIC_CCA
        metric_title = "相关系数" if is_classic else "归一化比值"
        self.headline.setText(f"{self._row_label(self.table.currentRow())} {metric_title}")
        self.hover.clear()
        if channel == 0:
            scores = self._last_result.scores if self._last_result else ()
            decision = self._last_decision
        else:
            measurement = self._measurements.get(channel)
            scores = measurement.scores if measurement else ()
            decision = self._decisions.get(channel)
        self.threshold_line.setValue(self.settings.detection.min_rho)
        default_top = (
            1.0
            if is_classic
            else (max(3.0, self.settings.detection.min_rho * 1.35) if self.settings.method == METHOD_HFB_DIPOLE_CCA else max(4.0, self.settings.detection.min_rho * 1.25))
        )
        if not scores or decision is None or not decision.order:
            self.chart.setYRange(0, default_top, padding=0.03)
            self.bars.setOpts(height=[0.0] * len(self.settings.frequencies), brush=BLUE, brushes=None)
            return
        best = decision.order[0]
        highlight = TEAL if decision.confirmed_index is not None else AMBER
        top = 1.0 if is_classic else max(default_top, max(scores) * 1.15)
        self.chart.setYRange(0, top, padding=0.03)
        self.bars.setOpts(
            height=scores,
            brushes=[highlight if i == best else BLUE for i in range(len(scores))],
        )

    def closeEvent(self, event) -> None:
        if self._job is not None:
            self._closing = True
            self._job.requestInterruption()
            self.status.setText("正在结束文件分析…")
            event.ignore()
            return
        self.timer.stop()
        self.stop_receiver()
        super().closeEvent(event)


def main() -> int:
    parser = argparse.ArgumentParser(description="通过本机 HTTP 接收 EEG 并进行实时 CCA")
    parser.add_argument("--port", type=int, default=25001)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("端口必须在 1024–65535 范围内")
    app = QtWidgets.QApplication(sys.argv[:1])
    window = AnalyzerWindow(args.port)
    window.show()
    return app.exec_()
