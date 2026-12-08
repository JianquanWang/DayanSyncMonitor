#!/usr/bin/env python3
"""Local, timestamp-driven MJPEG and sensor recording player."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from decimal import Decimal, InvalidOperation

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QImageReader, QKeySequence
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QSpinBox, QSplitter, QStatusBar, QTableWidget, QMenu,
    QTableWidgetItem, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from mjpeg import MjpegSource, TIMESTAMP_FIELDS
from timeline import (SyncSession, Track, detect_timestamp_column, format_unix_us,
                      inspect_csv, load_csv_tracks)
from widgets import ChannelGrid, SensorPlot, VideoCanvas
from timeline_view import TimelineView
from platform_support import APP_NAME, APP_VERSION, downloads_directory, find_default_video, ui_font


DEFAULT_VIDEO = find_default_video()
FIELD_LABELS = {
    'left_exposure_start_pts_us': '左相机 · 曝光开始',
    'right_exposure_start_pts_us': '右相机 · 曝光开始',
    'left_start_line_rx_pts_us': '左相机 · 首行接收',
    'right_start_line_rx_pts_us': '右相机 · 首行接收',
    'pwm_rise_pts_us': 'PWM · 上升沿',
}
from theme import STYLE, THEME, apply_theme


def label(text='', name=None):
    w = QLabel(text)
    if name:
        w.setObjectName(name)
    w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return w


def panel():
    w = QFrame()
    w.setObjectName('panel')
    layout = QVBoxLayout(w)
    layout.setContentsMargins(10, 7, 10, 7)
    layout.setSpacing(6)
    return w, layout


def configure_package_menu(button, import_callback):
    """Keep strict device-clock import separate from explicit receive playback."""
    menu = QMenu(button)
    for title, clock in (
        ('按设备采集时间导入（严格，不回退）', 'device'),
        ('按电脑接收时间回放（不检验采样同步）', 'host'),
    ):
        action = menu.addAction(title)
        action.setData(clock)
        action.triggered.connect(lambda _checked=False, clock=clock: import_callback(clock=clock))
    button.setMenu(menu)
    button.setToolTip('设备时间导入严格检查采集时间；电脑接收时间只用于回放，不检验采样同步。')


class PreciseOffsetEdit(QLineEdit):
    """Decimal milliseconds, including a full epoch anchor without float loss."""
    def __init__(self):
        super().__init__('0.000')

    def setValue(self,value):
        self.setText(format(Decimal(str(value)),'.3f'))

    def set_us(self,value):
        self.setText(format(Decimal(value)/1000,'.3f'))

    def value(self):
        value=Decimal(self.text().strip())
        if not value.is_finite():
            raise ValueError('偏移必须是有限数值')
        return value


class LoadWorker(QThread):
    progress = pyqtSignal(str, int)
    loaded = pyqtSignal(object, object, object)
    failed = pyqtSignal(str)
    package_loaded = pyqtSignal(object)

    def __init__(self, video_path=None, csv_specs=None, glove_paths=None, package_manifest=None, package_clock='device'):
        super().__init__()
        self.video_path = video_path
        self.csv_specs = csv_specs or []
        self.glove_paths = glove_paths or []
        self.package_manifest = package_manifest
        if package_clock not in ('device', 'host'):
            raise ValueError('同步数据包时间源应为 device 或 host')
        self.package_clock = package_clock

    def run(self):
        source = None
        try:
            tracks, warnings = [], []
            package = None
            if self.package_manifest:
                from clock_evidence import load_package
                package = dict(load_package(self.package_manifest), playback_clock=self.package_clock,
                               playback_only=self.package_clock == 'host')
                self.glove_paths = [(item['path'], {'clock': self.package_clock}) for item in package['recordings']]
                if self.package_clock == 'host':
                    warnings.append('电脑接收时间回放：不检验采样同步；原始设备时间、质量及证据保留。')
                else:
                    warnings.append('同步数据包明确使用设备采集时间；无效行不会用主机时钟补齐。请打开离线校时检验查看覆盖、无效行及原始倒退。')
            if self.video_path:
                key = hashlib.sha256(str(Path(self.video_path).resolve()).encode()).hexdigest()[:20]
                cache = Path(tempfile.gettempdir())/APP_NAME/'frame_indexes'/f'{key}.json'
                source = MjpegSource(self.video_path, cache_path=cache,
                    progress=lambda n: self.progress.emit('建立视频帧索引', n),
                    cancelled=self.isInterruptionRequested)
                if source.nonmonotonic_count:
                    raise ValueError('视频原始时间戳发生倒退，无法安全建立同步轴；请检查采集时钟或时间字段。原文件未修改。')
                warnings.extend(source.errors)
                warnings.extend(source.timing_warnings)
            for path, options in self.csv_specs:
                self.progress.emit(f'读取 {Path(path).name}', 100)
                result = load_csv_tracks(path, **options)
                tracks.extend(result.tracks)
                warnings.extend(result.warnings)
                if result.skipped_rows:
                    warnings.append(f'{Path(path).name}：跳过 {result.skipped_rows} 行无效时间')
            for spec in self.glove_paths:
                path,options=spec if isinstance(spec,tuple) else (spec,{})
                self.progress.emit(f'读取 GloveStudio {Path(path).name}', 100)
                from glove import load_glovestudio_tracks
                result = load_glovestudio_tracks(path,**options)
                tracks.extend(result.tracks)
                warnings.extend(result.warnings)
            if package:
                self.package_loaded.emit(package)
            self.loaded.emit(source, tracks, warnings)
        except Exception as exc:
            if source:
                source.close()
            self.failed.emit(str(exc))


class Decoder(QThread):
    decoded = pyqtSignal(int, int, object, str)

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.condition = threading.Condition()
        self.pending = None
        self.stopping = False

    def request(self, index, generation):
        with self.condition:
            self.pending = (index, generation)
            self.condition.notify()

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify()
        self.wait()

    def run(self):
        while True:
            with self.condition:
                while self.pending is None and not self.stopping:
                    self.condition.wait()
                if self.stopping:
                    return
                index, generation = self.pending
                self.pending = None
            try:
                data = QByteArray(self.source.read_jpeg(index))
                buf = QBuffer(data)
                buf.open(QIODevice.OpenModeFlag.ReadOnly)
                reader = QImageReader(buf, b'jpeg')
                # Keep original pixels available for inspection at 1:1 and above.
                image = reader.read()
                error = reader.errorString() if image.isNull() else ''
                self.decoded.emit(index, generation, image, error)
            except Exception as exc:
                self.decoded.emit(index, generation, None, str(exc))


class CSVDialog(QDialog):
    def __init__(self, path, parent):
        super().__init__(parent)
        self.setWindowTitle('导入传感器 CSV')
        self.resize(650, 360)
        columns, preview = inspect_csv(path)
        layout = QVBoxLayout(self)
        layout.addWidget(label(Path(path).name, 'eyebrow'))
        intro = label('选择本文件实际记录的时间列。所有设备需使用同一 Unix 时钟基准；\n相对时间数据请通过人工偏移建立 Unix 时间对应。', 'subtle')
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.column = QComboBox()
        self.column.addItems(columns)
        detected = detect_timestamp_column(columns)
        if detected:
            self.column.setCurrentText(detected)
        self.unit = QComboBox()
        for text, value in [('自动识别', 'auto'), ('Unix 秒 s', 's'), ('毫秒 ms', 'ms'), ('微秒 μs', 'us'), ('纳秒 ns', 'ns')]:
            self.unit.addItem(text, value)
        self.split = QComboBox()
        self.split.addItem('自动（sample_type）', 'auto')
        self.split.addItem('不拆分设备', None)
        for c in columns:
            self.split.addItem(c, c)
        form.addRow('时间戳列', self.column)
        form.addRow('时间单位', self.unit)
        form.addRow('按列分为设备轨道', self.split)
        layout.addLayout(form)
        sample = label(json.dumps(preview[:1], ensure_ascii=False)[:550], 'subtle')
        sample.setWordWrap(True)
        layout.addWidget(sample)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def options(self):
        return dict(timestamp_column=self.column.currentText(), unit=self.unit.currentData(), split_column=self.split.currentData())


class GloveDialog(QDialog):
    def __init__(self,path,current_us,parent):
        super().__init__(parent)
        self.setWindowTitle('GloveStudio 传感器采集 · 时间源')
        self.resize(680,330)
        layout=QVBoxLayout(self)
        layout.addWidget(label(Path(path).name,'eyebrow'))
        note=label('直接读取“传感器数据采集”按钮导出的 CSV，保留手背 12 路、手心 210 路及来源帧号。\n自动选择已通过本机校时状态检查的设备时间，否则使用主机 Unix 接收时间。','subtle')
        note.setWordWrap(True)
        layout.addWidget(note)
        form=QFormLayout()
        self.clock=QComboBox()
        for title,value in [('自动选择（推荐）','auto'),('电脑接收时间（优先 host_receive_utc_ns）','host'),
                            ('设备采集时间 device_timestamp_ns','device'),('旧文件单调时间 timestamp_s + 人工锚点','monotonic')]:
            self.clock.addItem(title,value)
        self.anchor_frame=QSpinBox()
        self.anchor_frame.setRange(1,2_147_483_647)
        self.anchor_time=QLineEdit(str(current_us) if current_us else '')
        self.anchor_time.setPlaceholderText('该 CSV 行对应的整数 Unix 微秒')
        form.addRow('时间源',self.clock)
        form.addRow('锚点：CSV 第几条数据行',self.anchor_frame)
        form.addRow('锚点：Unix 微秒',self.anchor_time)
        layout.addLayout(form)
        self.clock.currentIndexChanged.connect(lambda *_:self._enable_anchor())
        columns,preview=inspect_csv(path)
        def positive(value):
            try:return Decimal(str(value or '0')).is_finite() and Decimal(str(value or '0'))>0
            except InvalidOperation:return False
        def valid_device(row):
            try:valid=json.loads(row.get('host_time_sync_json') or '{}').get('valid') is True
            except (ValueError,AttributeError):valid=False
            return positive(row.get('device_timestamp_ns')) and row.get('device_time_quality')=='1' and valid
        has_receive=bool(preview) and all(positive(r.get('host_receive_utc_ns')) for r in preview)
        has_host=has_receive or any(positive(r.get('timestamp_unix_s')) for r in preview)
        has_device=bool(preview) and all(valid_device(r) for r in preview)
        if not has_host and not has_device and 'timestamp_s' in columns:
            self.clock.setCurrentIndex(3)
        self._enable_anchor()
        warn=label('设备时间质量和校时状态会一并保留；主机接收时间包含传输延迟。人工锚点只设置常量偏移。','subtle')
        warn.setWordWrap(True)
        layout.addWidget(warn)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _enable_anchor(self):
        enabled=self.clock.currentData()=='monotonic'
        self.anchor_frame.setEnabled(enabled)
        self.anchor_time.setEnabled(enabled)

    def _accept(self):
        if self.clock.currentData()=='monotonic':
            try:int(self.anchor_time.text())
            except ValueError:
                QMessageBox.warning(self,'需要时间锚点','请输入所选手套数据行对应的整数 Unix 微秒时间。')
                return
        self.accept()

    def options(self):
        result={'clock':self.clock.currentData()}
        if result['clock']=='monotonic':
            result.update(anchor_unix_us=int(self.anchor_time.text()),anchor_sample_index=self.anchor_frame.value()-1)
        return result


class MainWindow(QMainWindow):
    sync_package_imported = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'{APP_NAME} · 多设备时间轴监控')
        self.resize(1530, 1020)
        self.session = SyncSession()
        self.source = None
        self.decoder = None
        self.loader = None
        self.current_us = 0
        self.playing = False
        self.generation = 0
        self.requested_video = -1
        self.displayed_video = -1
        self._last_ui_ns = 0
        self._exact_sample = None
        self._closing = False
        self.screen_analysis_rows = {}
        self.clock_log = None
        self.clock_run = None
        self.clock_compensation_enabled = False
        self.evidence_dialog = None
        self.quick_sync_dialog = None
        self._quick_sync_context = None
        self.shared_clock_paths = []
        self._sync_picker = None
        self._build_ui()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(8)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        self.last_tick_ns = time.monotonic_ns()
        self._speed_remainder = 0

    def _build_ui(self):
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(14, 10, 14, 8)
        root.setSpacing(8)
        heading = QHBoxLayout()
        names = QVBoxLayout()
        names.addWidget(label('多设备时间轴监控  /  本地数据', 'eyebrow'))
        names.addWidget(label(APP_NAME, 'title'))
        heading.addLayout(names)
        heading.addStretch()
        self.open_button = QPushButton('打开 MJPEG')
        self.open_button.clicked.connect(self.open_video)
        self.csv_button = QPushButton('导入传感器 CSV')
        self.csv_button.clicked.connect(self.import_csv)
        self.glove_button = QPushButton('导入 GloveStudio')
        self.glove_button.clicked.connect(self.import_glove)
        self.sync_button = QPushButton('拍屏时间域核对')
        self.sync_button.setEnabled(False)
        self.sync_button.clicked.connect(self.open_sync_validation)
        self.clock_button = QPushButton('日志偏移补偿')
        self.clock_button.setEnabled(False)
        self.clock_button.clicked.connect(self.open_clock_compensation)
        for b in (self.open_button,self.csv_button,self.glove_button,self.clock_button,self.sync_button):
            heading.addWidget(b)
        root.addLayout(heading)
        self.package_button = QPushButton('导入同步数据包…')
        configure_package_menu(self.package_button, self.import_sync_package)
        self.quick_sync_button = QToolButton()
        quick_action = QAction('一键验时…', self)
        quick_action.triggered.connect(lambda: self.open_quick_sync())
        self.quick_sync_button.setDefaultAction(quick_action)
        self.quick_sync_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.quick_sync_button.setToolTip('自动识别录制文件，汇总软件时钟偏差、证据覆盖与条件不确定范围。')
        evidence_menu = QMenu(self.quick_sync_button)
        evidence_menu.addAction('离线校时检验 · 原始证据…', lambda: self.open_clock_evidence())
        self.quick_sync_button.setMenu(evidence_menu)
        heading.addWidget(self.package_button)
        heading.addWidget(self.quick_sync_button)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        left, lv = panel()
        video_head = QHBoxLayout()
        self.file_label = label('视频', 'eyebrow')
        video_head.addWidget(self.file_label, 1)
        self.basis = QComboBox()
        for field in TIMESTAMP_FIELDS:
            self.basis.addItem(FIELD_LABELS[field], field)
        self.basis.setToolTip('视频对齐使用的时间字段；画面左右两相机时间分别保留')
        self.basis.currentIndexChanged.connect(self.change_basis)
        video_head.addWidget(self.basis)
        lv.addLayout(video_head)
        self.clock_status = label('日志补偿：未启用', 'subtle')
        self.clock_status.setWordWrap(True)
        self.canvas = VideoCanvas()
        lv.addWidget(self.canvas, 1)
        zoom_controls=QHBoxLayout()
        self.video_frame_label = label('画面帧 —  /  —', 'eyebrow')
        self.video_frame_label.setToolTip('滚轮缩放 · 左键拖动画面 · 双击适应窗口')
        zoom_controls.addWidget(self.video_frame_label, 1)
        self.zoom_label=label('适应','subtle')
        zoom_controls.addWidget(self.zoom_label)
        for text,callback,tip in [
            ('−',self.canvas.zoom_out,'缩小画面'),
            ('+',self.canvas.zoom_in,'放大画面'),
            ('1:1',self.canvas.actual_size,'按原始像素大小显示'),
            ('适应',self.canvas.fit_to_window,'完整画面适应窗口')]:
            button=QPushButton(text)
            button.setToolTip(tip)
            button.setMaximumWidth(58)
            button.clicked.connect(callback)
            zoom_controls.addWidget(button)
        self.canvas.zoom_changed.connect(lambda scale,fit:self.zoom_label.setText(('适应 · ' if fit else '')+f'{scale*100:.0f}%'))
        lv.addLayout(zoom_controls)
        self.video_timestamp = label('— μs', 'time')
        self.video_date = label('等待录制数据', 'subtle')
        self.video_aligned_timestamp = label('', 'time')
        self.video_aligned_timestamp.setWordWrap(True)
        self.video_aligned_timestamp.setStyleSheet('font-size:18px;font-weight:600;')
        self.video_aligned_timestamp.hide()
        self.video_correction = label('', 'subtle')
        self.video_correction.setWordWrap(True)
        self.video_correction.hide()
        self.video_meta = label('左曝光 —\n右曝光 —\n首行接收 —', 'subtle')
        self.video_meta.setWordWrap(True)
        self.ocr_overlay = label('', 'subtle')
        self.ocr_overlay.setWordWrap(True)
        self.ocr_overlay.hide()
        self.video_warning = label('', 'subtle')
        self.video_warning.setWordWrap(True)
        for w in (self.video_aligned_timestamp, self.video_correction, self.video_warning):
            lv.addWidget(w)
        self.raw_details_button = QToolButton()
        self.raw_details_button.setText('原始时间与元数据')
        self.raw_details_button.setCheckable(True)
        self.raw_details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.raw_details_button.setArrowType(Qt.ArrowType.RightArrow)
        lv.addWidget(self.raw_details_button)
        self.raw_video_details = QWidget()
        raw_layout = QVBoxLayout(self.raw_video_details)
        raw_layout.setContentsMargins(4, 0, 4, 0)
        raw_layout.setSpacing(4)
        for w in (self.clock_status, self.video_timestamp, self.video_date, self.video_meta, self.ocr_overlay):
            raw_layout.addWidget(w)
        lv.addWidget(self.raw_video_details)
        self.raw_video_details.hide()
        self.raw_details_button.toggled.connect(self.raw_video_details.setVisible)
        self.raw_details_button.toggled.connect(lambda checked: self.raw_details_button.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow))
        self.splitter.addWidget(left)

        right, rv = panel()
        rv.addWidget(label('DEVICE ALIGNMENT  /  各设备最近帧', 'eyebrow'))
        self.devices = QTableWidget(0, 5)
        self.devices.setHorizontalHeaderLabels(['设备 / 样本数','样本序号','原始时间 μs','Δ ms','状态'])
        self.devices.verticalHeader().hide()
        self.devices.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.devices.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.devices.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.devices.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.devices.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.devices.setMinimumHeight(140)
        self.devices.verticalHeader().setMinimumSectionSize(23)
        self.devices.verticalHeader().setDefaultSectionSize(25)
        self.devices.cellClicked.connect(lambda row, _: self.active_device.setCurrentIndex(row))
        rv.addWidget(self.devices, 2)
        hint = label('Δ = 设备帧对齐时间 − 统一时间轴；按实际时间选取最近帧', 'subtle')
        hint.setWordWrap(True)
        rv.addWidget(hint)
        self.detail_label = label('选择设备查看样本', 'eyebrow')
        rv.addWidget(self.detail_label)
        self.detail_timestamp = label('—', 'subtle')
        self.detail_timestamp.setWordWrap(True)
        source_seek=QHBoxLayout()
        self.source_id_edit=QLineEdit()
        self.source_id_edit.setPlaceholderText('来源帧编号，例如 GloveStudio frame_number')
        self.source_id_edit.returnPressed.connect(self.seek_source_id)
        source_seek.addWidget(self.source_id_edit,1)
        source_seek_button=QPushButton('按来源编号定位')
        source_seek_button.clicked.connect(self.seek_source_id)
        source_seek.addWidget(source_seek_button)
        self.device_details_button = QToolButton()
        self.device_details_button.setText('样本时间与来源编号定位')
        self.device_details_button.setCheckable(True)
        self.device_details_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.device_details_button.setArrowType(Qt.ArrowType.RightArrow)
        rv.addWidget(self.device_details_button)
        self.device_details = QWidget()
        details_layout = QVBoxLayout(self.device_details)
        details_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.setSpacing(4)
        details_layout.addWidget(self.detail_timestamp)
        details_layout.addLayout(source_seek)
        rv.addWidget(self.device_details)
        self.device_details.hide()
        self.device_details_button.toggled.connect(self.device_details.setVisible)
        self.device_details_button.toggled.connect(lambda checked: self.device_details_button.setArrowType(
            Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow))
        tabs = QTabWidget()
        self.plot = SensorPlot()
        self.plot.setMinimumHeight(120)
        self.grid = ChannelGrid()
        self.grid.setMinimumHeight(120)
        self.detail_table = QTableWidget(0, 2)
        self.detail_table.setHorizontalHeaderLabels(['原始字段','当前值'])
        self.detail_table.verticalHeader().hide()
        self.detail_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.detail_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tabs.addTab(self.plot, '采样曲线')
        tabs.addTab(self.grid, '数值通道')
        tabs.addTab(self.detail_table, '全部字段')
        tabs.setMinimumHeight(170)
        rv.addWidget(tabs, 3)
        self.splitter.addWidget(right)
        self.splitter.setSizes([850,620])
        root.addWidget(self.splitter, 1)

        controls, cv = panel()
        # The timeline footer already shows the current integer Unix time.
        # Keep the existing label updated for snapshots without a duplicate row.
        self.master_timestamp = label('— μs', 'time')
        self.master_timestamp.setParent(controls)
        self.master_timestamp.hide()
        self.elapsed_label = label('00:00.000 / 00:00.000', 'subtle')
        timeline_zoom = []
        self.timeline = TimelineView()
        self.timeline.seekRequested.connect(self._timeline_seek)
        self.timeline.frameRequested.connect(self._timeline_frame_seek)
        for text, callback in [('−', self.timeline.zoom_out), ('+', self.timeline.zoom_in),
                               ('显示全部', self.timeline.fit_all)]:
            button = QPushButton(text)
            button.setMaximumWidth(88)
            button.clicked.connect(callback)
            timeline_zoom.append(button)
        self.timeline.setFixedHeight(179)
        cv.addWidget(self.timeline)
        transport = QHBoxLayout()
        self.play_button = QPushButton('▶ 播放')
        self.play_button.setObjectName('primary')
        self.play_button.setMinimumWidth(102)
        self.play_button.clicked.connect(self.toggle_play)
        transport.addWidget(self.play_button)
        previous = QPushButton('上一帧')
        previous.clicked.connect(lambda:self.step(-1))
        following = QPushButton('下一帧')
        following.clicked.connect(lambda:self.step(1))
        transport.addWidget(previous)
        transport.addWidget(following)
        transport.addWidget(label('定位设备'))
        self.active_device = QComboBox()
        self.active_device.setMinimumWidth(175)
        self.active_device.currentIndexChanged.connect(self._active_changed)
        transport.addWidget(self.active_device,1)
        transport.addWidget(label('第'))
        self.frame_spin = QSpinBox()
        self.frame_spin.setRange(1,1)
        self.frame_spin.setMinimumWidth(95)
        transport.addWidget(self.frame_spin)
        transport.addWidget(label('帧'))
        self.goto_button = QPushButton('跳转并暂停')
        self.goto_button.clicked.connect(self.seek_selected_sample)
        transport.addWidget(self.goto_button)
        self.speed = QComboBox()
        for s in ('0.25','0.5','1','2','4'):
            self.speed.addItem(f'{s} ×',s)
        self.speed.setCurrentIndex(2)
        transport.addWidget(self.speed)
        transport.addWidget(self.elapsed_label)
        cv.addLayout(transport)
        offsets = QHBoxLayout()
        self.offset_label = label('人工偏移 (ms)')
        offsets.addWidget(self.offset_label)
        self.offset_spin = PreciseOffsetEdit()
        self.offset_spin.setMinimumWidth(140)
        self.offset_spin.setToolTip('人工偏移会加到所选设备的对齐时间：正数增加，负数减少；最多三位小数毫秒。')
        offsets.addWidget(self.offset_spin)
        self.offset_button = QPushButton('应用人工偏移')
        self.offset_button.clicked.connect(self.apply_offset)
        offsets.addWidget(self.offset_button)
        offsets.addStretch()
        self.absolute_edit = QLineEdit()
        self.absolute_edit.setPlaceholderText('Unix 微秒时间戳')
        self.absolute_edit.setMaximumWidth(205)
        self.absolute_edit.returnPressed.connect(self.seek_absolute)
        offsets.addWidget(self.absolute_edit)
        abs_button = QPushButton('按时间定位')
        abs_button.clicked.connect(self.seek_absolute)
        offsets.addWidget(abs_button)
        cv.addLayout(offsets)
        self.offset_help = label('对齐时间 = 原始时间 + 日志补偿 + 人工偏移；正数增加，负数减少。', 'subtle')
        self.offset_help.setWordWrap(True)
        self.offset_help.setParent(controls)
        self.offset_help.hide()
        self.offset_spin.setToolTip(self.offset_spin.toolTip() + '\n' + self.offset_help.text())
        export = QPushButton('导出当前位置')
        export.clicked.connect(self.export_position)
        offsets.addWidget(export)
        for button in timeline_zoom:
            offsets.addWidget(button)
        root.addWidget(controls)
        self.setCentralWidget(body)
        self.setStatusBar(QStatusBar())
        self.progress = QProgressBar()
        self.progress.setFixedWidth(190)
        self.progress.hide()
        self.statusBar().addPermanentWidget(self.progress)
        self.statusBar().showMessage('打开 MJPEG，可自动加载同目录 imu.csv / mag.csv。空格播放或暂停，← / → 按所选设备逐帧。')
        for key, callback in [('Space',self.toggle_play),('Left',lambda:self.step(-1)),('Right',lambda:self.step(1))]:
            action = QAction(self)
            action.setShortcut(QKeySequence(key))
            action.triggered.connect(callback)
            self.addAction(action)

    def open_video(self):
        directory=self.source.path.parent if self.source else (DEFAULT_VIDEO.parent if DEFAULT_VIDEO else downloads_directory())
        path,_ = QFileDialog.getOpenFileName(self,'打开 MJPEG',str(directory),'MJPEG (*.mjpeg *.mjpg);;所有文件 (*)')
        if path:
            self.load_recording(path)

    def load_recording(self, path, auto_sensors=True):
        path=Path(path).expanduser().resolve()
        paths = [(str(Path(path).parent/name),{}) for name in ('imu.csv','mag.csv')
                 if auto_sensors and (Path(path).parent/name).is_file()]
        self._start_loader(LoadWorker(path,paths), replacing=True)

    def import_csv(self):
        path,_ = QFileDialog.getOpenFileName(self,'导入传感器 CSV','','CSV (*.csv *.tsv);;所有文件 (*)')
        if not path:
            return
        try:
            from glove import is_glovestudio_csv
            columns,_=inspect_csv(path)
            if is_glovestudio_csv(columns):
                self._import_glove_path(path)
                return
            dialog = CSVDialog(path,self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._start_loader(LoadWorker(csv_specs=[(path,dialog.options())]))
        except Exception as exc:
            QMessageBox.warning(self,'无法读取 CSV',str(exc))

    def import_glove(self):
        if self.loader and self.loader.isRunning():
            return
        picker = QFileDialog(self, '导入 GloveStudio CSV 或同步录制清单')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.ExistingFile)
        picker.setNameFilter('GloveStudio CSV / 同步清单 (*.csv *.json);;所有文件 (*)')
        def selected(path):
            if Path(path).suffix.lower() == '.json':
                self.import_sync_package(path)
            else:
                self._import_glove_path(path)
        picker.fileSelected.connect(selected)
        self._sync_picker = picker
        picker.open()

    def import_sync_package(self, path=None, clock='device'):
        if self.loader and self.loader.isRunning():
            return
        if isinstance(path, bool):
            path = None
        if path is None:
            picker = QFileDialog(self, '导入 GloveStudio 同步录制清单')
            picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            picker.setFileMode(QFileDialog.FileMode.ExistingFile)
            picker.setNameFilter('GloveStudio 同步清单 (*.json)')
            picker.fileSelected.connect(lambda selected: self.import_sync_package(selected, clock=clock))
            self._sync_picker = picker
            picker.open()
            return
        worker = LoadWorker(package_manifest=path, package_clock=clock)
        worker.package_loaded.connect(self._sync_package_loaded)
        self._start_loader(worker)

    def _sync_package_loaded(self, package):
        self.shared_clock_paths = list(dict.fromkeys(
            self.shared_clock_paths+[package['manifest_path']]+package['clock_paths']))
        if self.evidence_dialog:
            self.evidence_dialog.set_shared_paths(self.shared_clock_paths)
        self.sync_package_imported.emit(package)
        self.statusBar().showMessage('已按电脑接收时间回放；不检验设备采样同步。' if package.get('playback_only')
                                    else '已导入同步数据包；点击离线校时检验复算原始证据。')

    def open_quick_sync(self, paths=None):
        self.pause()
        from quick_sync_ui import QuickSyncDialog
        if paths is None:
            paths = list(self.shared_clock_paths)
            if self.source:
                video = self.source.path
                paths.append(video)
                for suffix in ('.timing.jsonl', '.clock_evidence.jsonl'):
                    candidate = video.with_suffix(suffix)
                    if candidate.is_file():
                        paths.append(candidate)
                # The old SDK used a generic file name. Only offer it by
                # default when the directory contains a single video.
                videos = list(video.parent.glob('*.mjpeg'))+list(video.parent.glob('*.mjpg'))
                candidate = video.parent/'sync.json'
                if len(videos) == 1 and candidate.is_file():
                    paths.append(candidate)
            if self.clock_log:
                paths.append(self.clock_log.path)
            paths.extend(track.source for track in self.session.tracks
                         if track.metadata.get('glovestudio') and track.source)
        if self.quick_sync_dialog is None:
            self.quick_sync_dialog = QuickSyncDialog(self)
        dialog = self.quick_sync_dialog
        dialog.show()
        dialog.raise_()
        if dialog._busy():
            return dialog
        context = tuple(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in paths or []))
        if context != self._quick_sync_context:
            dialog.set_paths(context)
            self._quick_sync_context = context
        if not dialog._busy():
            dialog.start_analysis()
        return dialog

    def open_clock_evidence(self, paths=None):
        self.pause()
        from clock_evidence_ui import OfflineClockDialog
        if self.evidence_dialog is None:
            self.evidence_dialog = OfflineClockDialog(self, self.shared_clock_paths)
        self.evidence_dialog.set_shared_paths(self.shared_clock_paths)
        self.evidence_dialog.show()
        self.evidence_dialog.raise_()
        if paths:
            self.evidence_dialog.load_paths(paths)
        elif self.shared_clock_paths and self.evidence_dialog.report is None:
            self.evidence_dialog.start_analysis()
        return self.evidence_dialog

    def open_sync_validation(self):
        if not self.source or self.loader and self.loader.isRunning():return
        self.pause()
        from sync_validation_ui import SyncValidationDialog
        dialog=SyncValidationDialog(self.source,max(0,self.displayed_video),self)
        def seek_video(number):
            self.active_device.setCurrentIndex(0)
            self.frame_spin.setValue(number)
            self.seek_selected_sample()
        dialog.frame_requested.connect(seek_video)
        dialog.analysis_available.connect(self._receive_screen_analysis)
        dialog.exec()

    def open_clock_compensation(self):
        if not self.source or self.loader and self.loader.isRunning():
            return
        self.pause()
        from sync_compensation_ui import SyncCompensationDialog
        dialog = SyncCompensationDialog(
            self.source, self.session.tracks[0], self,
            existing_log=self.clock_log,
            existing_session_id=self.clock_run.session_id if self.clock_run else None,
            enabled=self.clock_compensation_enabled)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.configure_sync_compensation(dialog.selected_log, dialog.selected_session, dialog.enabled)
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, '无法应用日志补偿', str(exc))

    def configure_sync_compensation(self, log, run, enabled):
        """Atomically change the camera playback clock, preserving JPEG order.

        The original file/source timestamps and other sensor tracks are untouched.
        Estimated corrections are independent of the user-entered constant offset.
        """
        if not self.source or not self.session.tracks:
            raise ValueError('请先打开摄像头录制文件。')
        if enabled and (log is None or run is None):
            raise ValueError('请先选择 sync.json 中的一次校时运行。')
        track = self.session.tracks[0]
        if enabled and not self.source.has_unix_timestamps:
            raise ValueError('日志补偿需要视频原始 Unix 时间戳，不能用于未锚定的相对时间。')
        corrections = run.build_corrections(track.timestamps_us) if enabled else []
        self.pause()
        # set_corrections validates coverage, length and order before committing.
        track.set_corrections(corrections)
        self.clock_log, self.clock_run = log, run
        self.clock_compensation_enabled = bool(enabled)
        if enabled:
            track.metadata['log_compensation'] = {
                'path': str(log.path), 'session_id': run.session_id,
                'method': 'post_write_segment_hold', 'estimated': True,
                'formula': 'aligned = raw - clock_error_us + manual_offset_us',
                'scope': 'camera_only', 'rounding': 'integer_us_half_even'}
        else:
            track.metadata.pop('log_compensation', None)
        self._update_timeline_tracks()
        self._refresh_clock_status()
        index = self.displayed_video if self.displayed_video >= 0 else track.nearest(self.current_us).index
        self._exact_sample = (0, index)
        self._refresh_video_timing(index)
        self.set_current(track.sample(index).aligned_us, exact=True)
        self.statusBar().showMessage('已启用摄像头日志估计补偿；原始时间保留，其他设备不变。' if enabled else '已关闭摄像头日志补偿。')

    def _refresh_clock_status(self):
        if self.clock_compensation_enabled and self.clock_run:
            self.clock_status.setText(f'日志估计补偿：已启用 · 第 {self.clock_run.session_id} 次运行 · 仅摄像头')
            self.clock_status.setToolTip(str(self.clock_log.path) + '\n原始时间 - 日志 clock_error_us + 人工偏移；不是物理精度认证。')
        else:
            candidate = self.source.path.parent / 'sync.json' if self.source else None
            self.clock_status.setText('日志补偿：未启用' + (' · 已发现同目录 sync.json，点击“日志偏移补偿”查看' if candidate and candidate.is_file() else ''))
            self.clock_status.setToolTip('原始时间戳保留；加载日志后可启用估计补偿。')

    def _video_clock_decision(self, index):
        if self.clock_compensation_enabled and self.clock_run:
            return self.clock_run.evaluate(self.session.tracks[0].timestamps_us[index])
        return None

    def _receive_screen_analysis(self,result):
        # One overlay belongs to one analysis/configuration, including previews.
        self.screen_analysis_rows={row['frame_number']:row for row in result.rows}
        self.ocr_overlay.setToolTip(json.dumps(result.config,ensure_ascii=False,indent=2))
        self._refresh_screen_analysis()

    def _refresh_screen_analysis(self):
        row=self.screen_analysis_rows.get(self.displayed_video+1)
        self.ocr_overlay.setVisible(row is not None)
        if row is None:return
        lines=[]
        for side,name in [('left','左'),('right','右')]:
            screen=row.get(side+'_screen_timestamp_us')
            stamp=str(screen//1000)+' ms' if screen is not None and row.get(side+'_screen_timestamp_unit')=='ms' else str(screen)+' μs' if screen is not None else '未接受读数'
            def delta(key):
                value=row.get(side+'_'+key)
                return f'{value/1000:+.3f}' if value is not None else '—'
            lines.append(f'{name}屏幕 {stamp} · 曝光表观差 {delta("exposure_delta_us")} ms · 接收表观差 {delta("rx_delta_us")} ms · '+str(row.get(side+'_ocr_status')))
        if row.get('needs_review'):lines.append('此帧标记为待复核；不能据此直接判定时钟同步精度。')
        self.ocr_overlay.setText('\n'.join(lines))

    def _import_glove_path(self,path):
        try:
            dialog=GloveDialog(path,self.current_us,self)
            if dialog.exec()==QDialog.DialogCode.Accepted:
                self._start_loader(LoadWorker(glove_paths=[(path,dialog.options())]))
        except Exception as exc:
            QMessageBox.warning(self,'无法读取手套文件',str(exc))

    def _start_loader(self, worker, replacing=False):
        if self.loader is not None and self.loader.isRunning():
            return
        self.pause()
        self.loader = worker
        self.progress.show()
        self.progress.setValue(0)
        for b in (self.open_button,self.csv_button,self.glove_button,self.package_button):
            b.setEnabled(False)
        self.sync_button.setEnabled(False)
        self.clock_button.setEnabled(False)
        worker.progress.connect(lambda text,n:(self.progress.setValue(n),self.statusBar().showMessage(text)))
        worker.loaded.connect(lambda source,tracks,warnings:self._loaded(source,tracks,warnings,replacing))
        worker.failed.connect(self._load_failed)
        worker.start()

    def _finish_loading_ui(self):
        self.progress.hide()
        for b in (self.open_button,self.csv_button,self.glove_button,self.package_button):
            b.setEnabled(True)
        self.sync_button.setEnabled(self.source is not None)
        self.clock_button.setEnabled(self.source is not None)

    def _load_failed(self,error):
        self._finish_loading_ui()
        self.statusBar().showMessage(f'读取失败：{error}')
        if not self._closing:
            QMessageBox.warning(self,'读取失败',error)

    def _loaded(self,source,tracks,warnings,replacing):
        if self._closing:
            if source:source.close()
            return
        if replacing:
            self.clock_log = self.clock_run = None
            self.clock_compensation_enabled = False
            self.video_aligned_timestamp.hide()
            self.video_correction.hide()
            self.screen_analysis_rows.clear()
            self.ocr_overlay.hide()
            if self.decoder:
                self.decoder.stop()
            if self.source:
                self.source.close()
            self.source = source
            self.session = SyncSession()
            self.displayed_video = self.requested_video = -1
            self._exact_sample = None
            self.generation += 1
            self.canvas.clear()
            if source:
                source.set_timestamp_field(self.basis.currentData())
                video = Track('相机', source.timestamps_us[:], source=str(source.path),kind='video',
                              metadata={'clock_domain':'unix' if source.has_unix_timestamps else 'relative',
                                        'needs_anchor':not source.has_unix_timestamps,
                                        'estimated_frame_indices':[f.index for f in source.frames if f.timestamp_us is None]})
                self.session.tracks.append(video)
                self.decoder = Decoder(source)
                self.decoder.decoded.connect(self._decoded)
                self.decoder.start()
                self.file_label.setText(source.path.name+'  ·  '+f'{len(source.frames):,} 帧')
                self.file_label.setToolTip(str(source.path))
                self.video_warning.setText(
                    f'{len(source.frames)-source.missing_count:,} 帧有原始时间戳  ·  {source.missing_count} 帧缺失，以估算时间参与播放（橙色标记）'
                    if source.missing_count else f'{len(source.frames):,} 帧均有原始时间戳')
        for track in tracks:
            existing = {t.name for t in self.session.tracks}
            name, suffix = track.name, 2
            while track.name in existing:
                track.name = f'{name} ({suffix})'
                suffix += 1
            # Relative readings cannot be mixed into a Unix timeline without an explicit anchor.
            if track.timestamps_us and max(abs(t) for t in (track.timestamps_us[0],track.timestamps_us[-1])) < 100_000_000_000_000:
                track.metadata.setdefault('clock_domain','relative')
                track.metadata.setdefault('needs_anchor',True)
            self.session.tracks.append(track)
        self.active_device.blockSignals(True)
        self.active_device.clear()
        for track in self.session.tracks:
            self.active_device.addItem(track.name)
        self.active_device.blockSignals(False)
        self.devices.setRowCount(len(self.session.tracks))
        self._finish_loading_ui()
        self._refresh_clock_status()
        bounds = self._bounds()
        if replacing or not bounds or not bounds[0] <= self.current_us <= bounds[1]:
            self.current_us = bounds[0] if bounds else 0
        self._active_changed()
        self._update_timeline_tracks(reset_view=replacing)
        self.set_current(self.current_us,exact=True)
        summary = '  ·  '.join(f'{t.name} {len(t):,} 样本' for t in self.session.tracks)
        if warnings:
            summary += '  |  '+'；'.join(str(w) for w in warnings[:3])
        if any(t.metadata.get('needs_anchor') for t in self.session.tracks):
            summary += '  |  相对时间设备待设置锚点'
        self.statusBar().showMessage(summary)
        if sys.stdout is not None:
            try:
                print(APP_NAME+' 就绪：'+'，'.join(f'{t.name} {len(t):,}样本' for t in self.session.tracks),flush=True)
            except (UnicodeEncodeError,OSError):
                pass

    def _aligned_tracks(self):
        return [t for t in self.session.tracks if not t.metadata.get('needs_anchor')]

    def _bounds(self):
        aligned = self._aligned_tracks()
        return SyncSession(aligned or self.session.tracks).bounds_us

    def _active_track(self):
        i = self.active_device.currentIndex()
        return self.session.tracks[i] if 0 <= i < len(self.session.tracks) else None

    def _active_changed(self,*_):
        track = self._active_track()
        if track is None:
            return
        self.frame_spin.setMaximum(max(1,len(track)))
        self.offset_spin.set_us(track.offset_us)
        self.offset_label.setText(f'人工偏移 (ms) · {track.name}')
        row = self.active_device.currentIndex()
        self.timeline.set_active_track(row)
        self.devices.selectRow(row)
        self._refresh_details()

    def change_basis(self):
        if not self.source:
            return
        self.pause()
        previous=self.source.timestamp_field
        self.source.set_timestamp_field(self.basis.currentData())
        track = self.session.tracks[0]
        if self.source.nonmonotonic_count:
            self.source.set_timestamp_field(previous)
            self.basis.blockSignals(True)
            self.basis.setCurrentIndex(self.basis.findData(previous))
            self.basis.blockSignals(False)
            self.statusBar().showMessage('该时间字段出现倒退，已保留先前时间字段；请先检查采集时钟。')
            return
        try:
            corrections = self.clock_run.build_corrections(self.source.timestamps_us) if self.clock_compensation_enabled else []
            updated = Track(track.name, self.source.timestamps_us[:], source=track.source,
                            kind='video', offset_us=track.offset_us, metadata=dict(track.metadata),
                            sample_corrections_us=corrections)
        except ValueError as exc:
            self.source.set_timestamp_field(previous)
            self.basis.blockSignals(True)
            self.basis.setCurrentIndex(self.basis.findData(previous))
            self.basis.blockSignals(False)
            self.statusBar().showMessage('此时间字段不能安全应用当前日志补偿，已保留先前字段：' + str(exc))
            return
        track = updated
        self.session.tracks[0] = track
        track.metadata['clock_domain']='unix' if self.source.has_unix_timestamps else 'relative'
        track.metadata['needs_anchor']=not self.source.has_unix_timestamps
        track.metadata['estimated_frame_indices']=[f.index for f in self.source.frames if f.timestamp_us is None]
        self._update_timeline_tracks()
        if self.displayed_video >= 0:
            self._exact_sample = (0,self.displayed_video)
            self._refresh_video_timing(self.displayed_video)
            self.set_current(track.sample(self.displayed_video).aligned_us,exact=True)

    def _update_timeline_tracks(self, reset_view=False):
        self.timeline.set_tracks(self.session.tracks, reset_view=reset_view)
        self.timeline.set_active_track(self.active_device.currentIndex())
        self.timeline.set_current_time(self.current_us)

    def set_current(self,time_us,exact=False):
        bounds = self._bounds()
        if not bounds:
            return
        self.current_us = max(bounds[0],min(bounds[1],int(time_us)))
        if exact:
            self.generation += 1
            self.requested_video = -1
        self.master_timestamp.setText(f'{self.current_us} μs')
        self.master_timestamp.setToolTip(format_unix_us(self.current_us))
        self.elapsed_label.setText(f'{(self.current_us-bounds[0])/1e6:09.3f} s  /  {(bounds[1]-bounds[0])/1e6:.3f} s')
        self.timeline.set_current_time(self.current_us)
        if self.source:
            video = self.session.tracks[0]
            match = video.nearest(self.current_us)
            index = match.index
            if self._exact_sample and self._exact_sample[0] == 0:
                index = self._exact_sample[1]
            if index != self.requested_video:
                self.requested_video = index
                self.decoder.request(index,self.generation)
        self._refresh_devices()
        self._refresh_details()

    def _decoded(self,index,generation,image,error):
        if generation != self.generation or self._closing:
            return
        if error:
            self.video_warning.setText(f'第 {index+1} 帧解码失败：{error}')
            return
        self.displayed_video = index
        self.canvas.set_image(image)
        self._refresh_screen_analysis()
        self._refresh_video_timing(index)
        self._refresh_devices()
        if self._active_track() and self._active_track().kind == 'video':
            self._refresh_details()

    def _refresh_video_timing(self, index):
        record = self.source.frames[index]
        self.video_frame_label.setText(f'当前画面  ·  第 {index+1:,} / {len(self.source.frames):,} 帧')
        if record.timestamp_us is None:
            self.video_timestamp.setText('原始时间戳缺失')
            suffix = 'Unix μs' if self.source.has_unix_timestamps else '相对 μs'
            self.video_date.setText(f'仅用于播放的估算值：{record.estimated_timestamp_us} {suffix}')
            self.video_date.setStyleSheet(f"color:{THEME['warning']}")
        else:
            self.video_timestamp.setText(f'{record.timestamp_us} μs')
            self.video_date.setText(format_unix_us(record.timestamp_us) if self.source.has_unix_timestamps else '设备相对时间；尚未建立 Unix 时间锚点')
            self.video_date.setStyleSheet('')
        m = record.metadata
        self.video_meta.setText('左曝光  '+str(m.get('left_exposure_start_pts_us','缺失'))+' μs\n'
                              '右曝光  '+str(m.get('right_exposure_start_pts_us','缺失'))+' μs\n'
                              '左 / 右首行接收  '+str(m.get('left_start_line_rx_pts_us','缺失'))+' / '
                              +str(m.get('right_start_line_rx_pts_us','缺失'))+' μs')
        track = self.session.tracks[0]
        self.video_aligned_timestamp.show()
        self.video_correction.show()
        aligned = track.sample(index).aligned_us
        unix = not track.metadata.get('needs_anchor')
        qualifier = '补偿后对齐' if self.clock_compensation_enabled else '对齐时间'
        if record.timestamp_us is None:
            qualifier += '（原始缺失，使用估算）'
        aligned_ms = format(Decimal(aligned)/1000, '.3f')
        milliseconds_label = '拍屏对照' if unix else '相对时间'
        self.video_aligned_timestamp.setText(f'{qualifier}  {aligned} μs\n{milliseconds_label}  {aligned//1000} ms')
        self.video_aligned_timestamp.setToolTip(
            f'精确毫秒：{aligned_ms} ms\n整数毫秒之外余 {aligned%1000:03d} μs；'
            '拍屏数字还包含显示与曝光延迟。')
        correction = 0
        log_description = '未启用'
        if self.clock_compensation_enabled:
            decision = self._video_clock_decision(index)
            correction = decision.correction_us
            log_description = f'误差 {decision.error_us} μs，检查 #{decision.probe_index}'
        manual_ms = format(Decimal(track.offset_us)/1000, '+.3f')
        self.video_correction.setText(
            f'日志补偿 {correction:+d} μs（{log_description}） · 人工偏移 {track.offset_us:+d} μs（{manual_ms} ms）\n'
            '对齐 = 原始 + 日志补偿 + 人工偏移' + (' · ' + format_unix_us(aligned) if unix else ''))

    def _match(self,track_index):
        track = self.session.tracks[track_index]
        # Video values describe the decoded image actually on screen, even while
        # a different frame is being loaded in the background.
        if track.kind == 'video' and self.displayed_video >= 0:
            return track.sample(self.displayed_video,self.current_us)
        if self._exact_sample and self._exact_sample[0] == track_index:
            return track.sample(self._exact_sample[1],self.current_us)
        return track.nearest(self.current_us)

    def _refresh_devices(self):
        for i,track in enumerate(self.session.tracks):
            match = self._match(i)
            if not match:
                continue
            missing = track.kind=='video' and self.source.frames[match.index].timestamp_us is None
            unanchored = track.metadata.get('needs_anchor')
            status = '待设锚点' if unanchored else ('范围外' if not match.in_range else ('估算' if missing else '最近帧'))
            if self._exact_sample == (i,match.index) and not missing and not unanchored:
                status = '定位帧'
            if track.metadata.get('glovestudio') and track.metadata.get('timestamp_source') == 'host':
                status = '电脑接收' + (' · 范围外' if not match.in_range else '')
                if match.row.get('host_receive_reliable') == '0' or match.row.get('host_receive_clock_jumped') == '1':
                    status += ' · 接收存疑'
            if track.kind=='video' and self.requested_video!=self.displayed_video:
                status='解码中'
            elif track.kind == 'video' and self.clock_compensation_enabled and status in ('最近帧', '定位帧'):
                status += ' · 日志补偿'
            original = '缺失（估算）' if missing else str(self.source.frames[match.index].timestamp_us if track.kind=='video' else match.raw_us)
            values = [f'{track.name}  ·  {len(track):,}',f'{match.index+1:,}',original,
                      '—' if unanchored else f'{match.delta_us/1000:+.3f}',status]
            for c,value in enumerate(values):
                item = self.devices.item(i,c)
                if item is None:
                    item = QTableWidgetItem()
                    self.devices.setItem(i,c,item)
                item.setText(value)
                item.setForeground(QColor(THEME['warning'] if status in ('范围外','估算','待设锚点') or '接收存疑' in status else THEME['text']))
                tooltip = f'对齐时间：{match.aligned_us} μs\n设备原始编号：{match.sample_id}\n文件：{track.source}'
                if track.metadata.get('timestamp_source') == 'host':
                    tooltip += ('\n' + track.metadata.get('time_semantics', '')
                                + f"\n时间列：{track.metadata.get('timestamp_column')}；接收存疑 {track.metadata.get('host_receive_unreliable_rows', 0)} 行"
                                + f"；时钟跳变 {track.metadata.get('host_receive_clock_jumped_rows', 0)} 行")
                    if match.row.get('host_receive_utc_ns'):
                        tooltip += '\n原始 host_receive_utc_ns：' + match.row['host_receive_utc_ns']
                item.setToolTip(tooltip)

    def _refresh_details(self):
        track = self._active_track()
        if not track:
            return
        i = self.active_device.currentIndex()
        match = self._match(i)
        if not match:
            return
        self.detail_label.setText(f'{track.name}  /  样本 {match.index+1:,}  /  来源编号 {match.sample_id}')
        self.detail_timestamp.setText(f'原始 {match.raw_us} μs\n对齐 {match.aligned_us} μs   ·   Δ {match.delta_us/1000:+.3f} ms')
        if track.metadata.get('needs_anchor'):
            self.detail_timestamp.setText(f'设备相对时间 {match.raw_us} μs  ·  尚未建立 Unix 时间锚点')
        if track.metadata.get('time_semantics'):
            self.detail_timestamp.setText(self.detail_timestamp.text()+'\n'+track.metadata['time_semantics'])
        if track.metadata.get('timestamp_source') == 'host':
            self.detail_timestamp.setText(self.detail_timestamp.text()
                + f"\n时间列 {track.metadata.get('timestamp_column')} · 接收存疑 {track.metadata.get('host_receive_unreliable_rows', 0)} 行"
                + f" · 时钟跳变 {track.metadata.get('host_receive_clock_jumped_rows', 0)} 行")
            self.detail_timestamp.setToolTip('原始 host_receive_utc_ns：' + str(match.row.get('host_receive_utc_ns', '未记录'))
                + '\n读取跨度 host_receive_span_ns：' + str(match.row.get('host_receive_span_ns', '未记录'))
                + '\n关联间隙 host_receive_gap_ns：' + str(match.row.get('host_receive_gap_ns', '未记录')))
        else:
            self.detail_timestamp.setToolTip('')
        row = match.row
        if track.kind == 'video':
            record = self.source.frames[match.index]
            row = dict(record.metadata)
            row['jpeg_byte_offset'] = record.offset
            row['jpeg_size'] = record.size
            if self.clock_compensation_enabled:
                decision = self._video_clock_decision(match.index)
                row['log_clock_error_us'] = str(decision.error_us)
                row['log_correction_us'] = decision.correction_us
                row['log_probe_index'] = decision.probe_index
                row['log_session_id'] = self.clock_run.session_id
                self.detail_timestamp.setText(self.detail_timestamp.text() + f'\n日志估计补偿 {decision.correction_us:+d} μs · 检查 #{decision.probe_index}')
            if record.timestamp_us is None:
                self.detail_timestamp.setText(f'原始时间戳缺失\n估算播放时间 {match.raw_us} μs   ·   Δ {match.delta_us/1000:+.3f} ms')
        self.plot.set_position(track,self.current_us)
        self.grid.set_sample(track,row)
        self.detail_table.setRowCount(len(row))
        for r,(key,value) in enumerate(row.items()):
            for c,text in enumerate((str(key),str(value))):
                item = self.detail_table.item(r,c)
                if item is None:
                    self.detail_table.setItem(r,c,QTableWidgetItem(text))
                else:
                    item.setText(text)

    def _timeline_seek(self, time_us):
        self.pause()
        self._exact_sample = None
        self.set_current(int(time_us), exact=True)

    def _timeline_frame_seek(self, track_index, sample_index):
        if not 0 <= track_index < len(self.session.tracks):
            return
        track = self.session.tracks[track_index]
        if not 0 <= sample_index < len(track):
            return
        self.pause()
        self.active_device.setCurrentIndex(track_index)
        self.frame_spin.setValue(sample_index+1)
        self.seek_selected_sample()

    def toggle_play(self):
        if self.playing:
            self.pause()
        else:
            self.play()

    def play(self):
        bounds = self._bounds()
        if not bounds:
            return
        if self.current_us >= bounds[1]:
            self.set_current(bounds[0],exact=True)
        self._exact_sample = None
        self.playing = True
        self.play_button.setText('Ⅱ 暂停')
        self.last_tick_ns = time.monotonic_ns()
        self._speed_remainder = 0

    def pause(self):
        was_playing=self.playing
        self.playing = False
        self.play_button.setText('▶ 播放')
        if was_playing:
            self.set_current(self.current_us,exact=True)

    def _tick(self):
        if not self.playing:
            return
        now = time.monotonic_ns()
        dt_ns = now-self.last_tick_ns
        self.last_tick_ns = now
        speed = Decimal(self.speed.currentData())
        total = Decimal(dt_ns)*speed+self._speed_remainder
        elapsed = int(total//1000)
        self._speed_remainder = total-elapsed*1000
        active = SyncSession(self._aligned_tracks() or self.session.tracks)
        target = active.advance(self.current_us,elapsed)
        bounds = self._bounds()
        if bounds and target >= bounds[1]:
            self.pause()
            self.set_current(target,exact=True)
        else:
            # UI / video updates at about 30 Hz; the playback clock always uses actual elapsed time.
            self.current_us = target
            if now-self._last_ui_ns >= 30_000_000:
                self._last_ui_ns = now
                self.set_current(target)

    def seek_selected_sample(self):
        track = self._active_track()
        if not track:
            return
        if track.metadata.get('needs_anchor') and self._aligned_tracks():
            self.statusBar().showMessage('此设备尚未对齐：请在导入时指定 Unix 锚点，或填写人工偏移后应用。')
            return
        self.pause()
        self._exact_sample = (self.active_device.currentIndex(),self.frame_spin.value()-1)
        self.set_current(track.sample(self.frame_spin.value()-1).aligned_us,exact=True)

    def step(self,direction):
        track = self._active_track()
        if not track:
            return
        self.pause()
        match = self._match(self.active_device.currentIndex())
        base=self._exact_sample[1] if self._exact_sample and self._exact_sample[0]==self.active_device.currentIndex() else match.index
        index = max(0,min(len(track)-1,base+direction))
        self.frame_spin.setValue(index+1)
        self.seek_selected_sample()

    def seek_source_id(self):
        track=self._active_track()
        if not track:
            return
        identity=self.source_id_edit.text().strip()
        indexes=[i for i,value in enumerate(track.sample_ids) if value==identity]
        if not indexes:
            self.statusBar().showMessage(f'此设备没有来源编号 {identity!r}。')
            return
        self.frame_spin.setValue(indexes[0]+1)
        self.seek_selected_sample()
        if len(indexes)>1:
            self.statusBar().showMessage(f'来源编号 {identity} 有 {len(indexes)} 个样本；已定位第一个，可逐样本继续查看。')

    def apply_offset(self):
        track = self._active_track()
        if not track:
            return
        self.pause()
        try:
            value=self.offset_spin.value()*1000
            if value!=value.to_integral_value():
                raise ValueError('偏移最多保留三位小数毫秒，即 1 微秒')
            offset_us=int(value)
        except (ValueError,InvalidOperation):
            self.statusBar().showMessage('请输入有效的毫秒偏移，最多保留三位小数。')
            return
        selected_index = self.active_device.currentIndex()
        match = self._match(selected_index)
        index = match.index if match else 0
        self._set_track_offset(track,offset_us,manual_anchor=bool(offset_us))
        if track.kind == 'video' and self.displayed_video >= 0:
            self._refresh_video_timing(self.displayed_video)
        self._exact_sample = (selected_index, index)
        self._update_timeline_tracks()
        if track.metadata.get('needs_anchor') and self._aligned_tracks():
            self._exact_sample = None
            self.set_current(self.current_us, exact=True)
            self.statusBar().showMessage(f'已清除 {track.name} 人工锚点；设备恢复相对时间，统一时间轴保持当前位置。')
        else:
            self.set_current(track.sample(index).aligned_us, exact=True)
            self.statusBar().showMessage(f'已应用 {track.name} 人工偏移 {offset_us:+d} μs；保持当前设备帧。')

    def _set_track_offset(self,track,offset_us,manual_anchor=False):
        linked=[track]
        if track.metadata.get('glovestudio'):
            linked=[t for t in self.session.tracks if t.source==track.source and
                    t.metadata.get('glovestudio') and t.metadata.get('handedness')==track.metadata.get('handedness')]
        for target in linked:
            target.offset_us=offset_us
            if manual_anchor:
                target.metadata['needs_anchor']=False
                target.metadata['manual_anchor']=True
            elif not offset_us and target.metadata.get('clock_domain') == 'relative' and target.metadata.get('manual_anchor'):
                target.metadata['needs_anchor']=True
                target.metadata.pop('manual_anchor', None)

    def seek_absolute(self):
        try:
            stamp = int(self.absolute_edit.text().strip())
        except ValueError:
            self.statusBar().showMessage('请输入整数 Unix 微秒时间戳。')
            return
        bounds = self._bounds()
        if not bounds or not bounds[0] <= stamp <= bounds[1]:
            self.statusBar().showMessage('该时间戳在已加载设备的时间范围外。')
            return
        self.pause()
        self._exact_sample = None
        self.set_current(stamp,exact=True)

    def position_snapshot(self):
        devices=[]
        for i,track in enumerate(self.session.tracks):
            m=self._match(i)
            if not m:
                continue
            raw=m.raw_us
            estimated=False
            if track.kind=='video':
                raw=self.source.frames[m.index].timestamp_us
                estimated=raw is None
            device = dict(device=track.name,sample_number=m.index+1,source_id=m.sample_id,
                raw_timestamp_us=raw,aligned_timestamp_us=m.aligned_us,delta_us=m.delta_us,
                estimated=estimated,in_range=m.in_range,needs_anchor=bool(track.metadata.get('needs_anchor')),
                offset_us=track.offset_us,source=track.source)
            if track.metadata.get('glovestudio') and track.metadata.get('timestamp_source') == 'host':
                device.update(timestamp_source='host', timestamp_column=track.metadata['timestamp_column'],
                              clock_source=track.metadata['clock_source'], playback_only=True,
                              sampling_sync_verified=False, time_semantics=track.metadata['time_semantics'])
                for field in ('host_receive_utc_ns', 'host_receive_reliable', 'host_receive_clock_jumped',
                              'host_receive_span_ns', 'host_receive_gap_ns', 'device_timestamp_ns', 'device_time_quality'):
                    if field in m.row:
                        device[field] = m.row[field]
            if track.kind == 'video' and self.clock_compensation_enabled:
                decision = self._video_clock_decision(m.index)
                device['log_compensation'] = dict(
                    enabled=True, estimated=True, log_path=str(self.clock_log.path),
                    session_id=self.clock_run.session_id, probe_index=decision.probe_index,
                    clock_error_us=str(decision.error_us), applied_correction_us=decision.correction_us,
                    compensated_timestamp_us=m.raw_us + decision.correction_us,
                    based_on_estimated_frame_timestamp=estimated,
                    method='post_write_segment_hold', rounding='integer_us_half_even')
            devices.append(device)
        return dict(master_timestamp_us=self.current_us,video_timestamp_field=self.basis.currentData(),
                    video_decode_pending=bool(self.source and self.requested_video!=self.displayed_video),devices=devices)

    def export_position(self):
        path,_ = QFileDialog.getSaveFileName(self,'导出当前暂停位置','sync_position.json','JSON (*.json)')
        if path:
            try:
                Path(path).write_text(json.dumps(self.position_snapshot(),ensure_ascii=False,indent=2),encoding='utf-8')
                self.statusBar().showMessage('已导出当前位置：'+path)
            except OSError as exc:
                QMessageBox.warning(self,'导出失败',str(exc))

    def closeEvent(self,event):
        self._closing=True
        self.pause()
        if self.quick_sync_dialog:
            worker = self.quick_sync_dialog.worker
            if worker and worker.isRunning():
                worker.requestInterruption()
                worker.wait()
            self.quick_sync_dialog.close()
        if self.evidence_dialog:
            worker = self.evidence_dialog.worker
            if worker and worker.isRunning():
                worker.requestInterruption()
                worker.wait()
            self.evidence_dialog.close()
        if self.loader and self.loader.isRunning():
            self.loader.requestInterruption()
            self.loader.wait()
        if self.decoder:
            self.decoder.stop()
        if self.source:
            self.source.close()
        event.accept()


def main():
    parser=argparse.ArgumentParser(prog=APP_NAME,description=f'{APP_NAME} · MJPEG / GloveStudio / CSV 多设备时间轴监控')
    parser.add_argument('--version',action='version',version=f'{APP_NAME} {APP_VERSION}')
    parser.add_argument('--video',type=Path,default=DEFAULT_VIDEO,help='视频文件路径，也可设置 DAYANSYNCMONITOR_VIDEO')
    parser.add_argument('--no-auto-sensors',action='store_true')
    parser.add_argument('--screenshot',type=Path,help='加载完成后保存截图并退出，供界面验收')
    parser.add_argument('--smoke-test',type=Path,metavar='REPORT_JSON',help='执行合成数据运行验收并退出，写入JSON报告')
    parser.add_argument('--smoke-ocr',action='store_true',help='运行验收时同时检查打包的离线OCR模型')
    parser.add_argument('--smoke-native',action='store_true',help='运行验收时使用系统原生Qt图形插件')
    args=parser.parse_args()
    if args.smoke_ocr and not args.smoke_test:
        parser.error('--smoke-ocr 需要 --smoke-test')
    if args.smoke_native and not args.smoke_test:
        parser.error('--smoke-native 需要 --smoke-test')
    if args.smoke_test:
        from portable_smoke import run_smoke
        return 0 if run_smoke(args.smoke_test, require_ocr=args.smoke_ocr,native_platform=args.smoke_native)['success'] else 1
    if args.video:
        args.video=args.video.expanduser().resolve()
        if not args.video.is_file():
            parser.error(f'视频文件不存在：{args.video}')
    if args.screenshot and not args.video:
        parser.error('--screenshot 需要通过 --video 指定文件，或配置默认视频')
    app=QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName('Dayan')
    app.setDesktopFileName(APP_NAME)
    app.setFont(ui_font())
    apply_theme(app)
    from vendor_workspace import VendorWorkspace
    window=VendorWorkspace()
    window.show()
    if args.video:
        QTimer.singleShot(0,lambda:window.load_recording(args.video,not args.no_auto_sensors))
    if args.screenshot:
        started=time.monotonic()
        def screenshot_ready():
            if window.displayed_video>=0:
                args.screenshot.parent.mkdir(parents=True,exist_ok=True)
                window.grab().save(str(args.screenshot))
                window.close()
                app.quit()
            elif time.monotonic()-started>50:
                window.close()
                app.exit(1)
        capture=QTimer()
        capture.timeout.connect(screenshot_ready)
        capture.start(100)
    return app.exec()


if __name__=='__main__':
    raise SystemExit(main())
