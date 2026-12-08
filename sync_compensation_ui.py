"""Review and explicitly enable camera-only correction from an SDK loop log."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from theme import THEME

from clock_compensation import SyncLog
from timeline import format_unix_us


def _label(text=''):
    item = QLabel(text)
    item.setWordWrap(True)
    item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return item


def _number(value):
    return format(Decimal(str(value)), 'f').rstrip('0').rstrip('.') if '.' in str(value) else str(value)


def _percentile(values, percentile):
    """Linear empirical percentile; input errors are small Decimal values."""
    values = sorted(values)
    if not values:
        return None
    where = Decimal(len(values)-1) * percentile
    index = int(where)
    return values[index] + (values[min(index+1, len(values)-1)] - values[index]) * (where-index)


class ErrorScatter(QWidget):
    """Discrete probe errors, deliberately without a continuous accuracy band."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.probes = []
        self.window = None
        self.setMinimumHeight(150)
        self.setToolTip('每个点是一条写时后的读回估计；连接线和连续精度保证均未假定。')

    def set_data(self, probes, window):
        self.probes = list(probes)
        self.window = window
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(65, 14, -24, -35)
        painter.fillRect(self.rect(), QColor(THEME['plot_bg']))
        painter.setPen(QColor(THEME['plot_muted']))
        if not self.probes or self.window is None or area.width() <= 1:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '载入日志后显示窗内的写后偏差估计')
            return
        start, end = self.window
        magnitude = max(500.0, *(abs(float(p.error_us)) for p in self.probes)) * 1.16
        def point(probe):
            return QPointF(area.left() + (probe.write_us-start)/max(1, end-start)*area.width(),
                           area.center().y()-float(probe.error_us)/magnitude*area.height()/2)
        for value in [-500, 0, 500]:
            y = area.center().y()-value/magnitude*area.height()/2
            pen = QPen(QColor(THEME['plot_muted'] if value == 0 else THEME['plot_reference']), .8)
            if value:
                pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.drawText(QRectF(0, y-9, 58, 18), Qt.AlignmentFlag.AlignRight, str(value))
        painter.setPen(QColor(THEME['plot_muted']))
        painter.drawText(QRectF(area.left(), area.bottom()+8, area.width(), 22),
                         Qt.AlignmentFlag.AlignCenter,
                         f'横轴：距首帧 0–{(end-start)/1e6:.3f} s · 纵轴：写后偏差 µs（±500 µs 参考）')
        for probe in self.probes:
            point_at = point(probe)
            if probe.healthy:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor('#67dfc9'))
                painter.drawEllipse(point_at, 3.0, 3.0)
            else:
                painter.setPen(QPen(QColor(THEME['plot_warning']), 1.5))
                painter.drawLine(point_at+QPointF(-4, -4), point_at+QPointF(4, 4))
                painter.drawLine(point_at+QPointF(-4, 4), point_at+QPointF(4, -4))


class SyncCompensationDialog(QDialog):
    """The caller changes its track only after Accepted and ``enabled`` is true.

    ``selected_log`` and ``selected_session`` are the reviewed in-memory model.
    An unchecked apply_check always permits Accepted, including when the original
    source log has disappeared, so an existing correction can always be disabled.
    """
    def __init__(self, source, track, parent=None, existing_log=None,
                 existing_session_id=None, enabled=False):
        super().__init__(parent)
        self.source = source
        self.track = track
        self.log = None
        self.selected_log = None
        self.selected_session = None
        self.enabled = False
        self.corrections = None
        self.coverage = None
        self.window_probes = []
        self._valid = False
        self.setWindowTitle('sync.json · 摄像头时间补偿')
        self.resize(1000, 750)
        layout = QVBoxLayout(self)
        layout.addWidget(_label('日志估计补偿 · 仅作用于当前摄像头'))
        file_row = QHBoxLayout()
        self.file_edit = QLineEdit()
        self.file_edit.setReadOnly(True)
        self.file_edit.setPlaceholderText('选择采集时生成的 sync.json / JSONL')
        file_row.addWidget(self.file_edit, 1)
        self.browse_button = QPushButton('载入 sync.json')
        self.browse_button.clicked.connect(self.browse)
        file_row.addWidget(self.browse_button)
        self.reload_button = QPushButton('重新读取')
        self.reload_button.clicked.connect(self.reload)
        self.reload_button.setEnabled(False)
        file_row.addWidget(self.reload_button)
        layout.addLayout(file_row)
        self.error_label = _label()
        self.error_label.setStyleSheet(f"color:{THEME['warning']}")
        self.error_label.hide()
        layout.addWidget(self.error_label)
        run_row = QHBoxLayout()
        run_row.addWidget(_label('运行段'))
        self.session_combo = QComboBox()
        self.session_combo.currentIndexChanged.connect(self._refresh)
        run_row.addWidget(self.session_combo, 1)
        layout.addLayout(run_row)
        self.range_label = _label('尚未载入校时日志。')
        layout.addWidget(self.range_label)
        self.coverage_label = _label()
        layout.addWidget(self.coverage_label)
        self.summary_label = _label()
        layout.addWidget(self.summary_label)
        self.plot = ErrorScatter()
        layout.addWidget(self.plot)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(['检查序号', '写时 Unix µs', '设备 - 主机 µs',
                                             '播放附加 µs', '读取 RTT µs', '状态'])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(135)
        layout.addWidget(self.table, 1)
        note = _label('补偿后 = 原始时间 - clock_error_us + 人工偏移。每次 SET 至下一次 SET 使用本段写后估计；'
                      '不跨段插值、不向日志范围外推。仅调整播放与对齐，不修改原文件。')
        note.setToolTip('compensation_us 是采集时已经写入设备的补偿，不会再加一次。'
                        '日志通常没有设备 SN；请使用与当前录制配套的日志。'
                        'USB 链路与主机映射误差仍未知，补偿后不代表已认证的物理曝光精度。')
        layout.addWidget(note)
        self.apply_check = QCheckBox('启用日志估计补偿（摄像头）')
        self.apply_check.toggled.connect(self._update_accept)
        layout.addWidget(self.apply_check)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText('应用')
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        if existing_log is not None:
            self._set_log(existing_log, existing_session_id)
        else:
            candidate = Path(source.path).parent / 'sync.json'
            if candidate.is_file():
                self.load_log(candidate, show_error=False)
        self.apply_check.setChecked(bool(enabled) and self._valid)
        self._update_accept()

    def current_session(self):
        index = self.session_combo.currentIndex()
        return self.log.sessions[index] if self.log is not None and 0 <= index < len(self.log.sessions) else None

    def browse(self):
        directory = Path(self.source.path).parent
        path, _ = QFileDialog.getOpenFileName(self, '载入采集时的 sync.json', str(directory),
                                            '同步日志 (*.json *.jsonl);;所有文件 (*)')
        if path:
            self.load_log(path)

    def reload(self):
        if self.file_edit.text():
            self.load_log(self.file_edit.text())

    def load_log(self, path, show_error=True):
        try:
            log = SyncLog.load(path)
        except (ValueError, OSError, UnicodeError) as exc:
            message = f'日志未载入：{exc}'
            if self.log is not None:
                message += '；保留上次载入内容。'
            self.error_label.setText(message)
            self.error_label.show()
            if show_error:
                QMessageBox.warning(self, '无法载入同步日志', message)
            return False
        self._set_log(log)
        return True

    def _set_log(self, log, session_id=None):
        self.log = log
        self.error_label.hide()
        self.file_edit.setText(str(log.path))
        self.reload_button.setEnabled(True)
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        for session in log.sessions:
            self.session_combo.addItem(session.label, session.session_id)
        preferred = next((i for i, s in enumerate(log.sessions) if s.session_id == session_id), None)
        if preferred is None and log.sessions:
            # Select one whole run; never merge probes from appended runs.
            preferred = max(range(len(log.sessions)),
                            key=lambda i: (log.sessions[i].coverage(self.track.timestamps_us)['covered'], i))
        self.session_combo.setCurrentIndex(preferred if preferred is not None else -1)
        self.session_combo.blockSignals(False)
        self._refresh()

    def _refresh(self, *_):
        self._valid = False
        self.corrections = None
        self.coverage = None
        self.window_probes = []
        session = self.current_session()
        stamps = self.track.timestamps_us
        if session is None or not stamps:
            self.range_label.setText('尚未载入可用的校时日志。')
            self.coverage_label.clear()
            self.summary_label.clear()
            self.plot.set_data([], None)
            self.table.setRowCount(0)
            self.apply_check.setChecked(False)
            self.apply_check.setEnabled(False)
            self._update_accept()
            return
        start, end = min(stamps), max(stamps)
        run_start, run_end = session.bounds_us
        self.range_label.setText(f'视频：{format_unix_us(start)} — {format_unix_us(end)}\n'
                                 f'日志段：{format_unix_us(run_start)} — {format_unix_us(run_end)}（末端不外推）')
        self.coverage = session.coverage(stamps)
        reason = ''
        try:
            if not self.source.has_unix_timestamps:
                raise ValueError('当前视频未提供 Unix 时间戳')
            corrections = session.build_corrections(stamps)
            corrected = [stamp + correction for stamp, correction in zip(stamps, corrections)]
            if any(a > b for a, b in zip(corrected, corrected[1:])):
                raise ValueError('补偿后时间倒退，不能安全建立视频时间轴')
            self.corrections = corrections
            self._valid = True
        except ValueError as exc:
            reason = str(exc)
        n = self.coverage['total']
        covered = self.coverage['covered']
        self.coverage_label.setText(f'播放帧覆盖：{covered:,} / {n:,}（{covered/max(1,n)*100:.1f}%）'
                                    + (' · 可启用' if self._valid else f' · 暂不可启用：{reason}'))
        self.coverage_label.setStyleSheet(f"color:{THEME['success'] if self._valid else THEME['warning']}")
        self.window_probes = [p for p in session.probes if start <= p.write_us <= end]
        errors = [abs(p.error_us) for p in self.window_probes]
        if errors:
            mean = sum(errors)/len(errors)
            p95 = _percentile(errors, Decimal('.95'))
            unhealthy = sum(not p.healthy for p in self.window_probes)
            text = (f'窗内 {len(errors)} 次写后检查 · 平均绝对偏差 {mean:.1f} µs · '
                    f'P95 {p95:.1f} µs · 最大 {max(errors):.1f} µs')
            if unhealthy:
                text += f' · 含 {unhealthy} 条不健康记录（不能用于补偿）'
            self.summary_label.setText(text + '\n统计是日志估计值，补偿后仍不代表物理同步精度保证。')
        else:
            self.summary_label.setText('视频窗内没有写后检查；覆盖判断仍按前后日志段计算。补偿不是精度保证。')
        self.plot.set_data(self.window_probes, (start, end))
        writes = [p.write_us for p in session.probes]
        first = max(0, bisect_left(writes, start)-1)
        last = min(len(writes), bisect_right(writes, end)+1)
        relevant = session.probes[first:last]
        self.table.setRowCount(len(relevant))
        for row, probe in enumerate(relevant):
            in_window = start <= probe.write_us <= end
            correction = int((-probe.error_us).to_integral_value(rounding=ROUND_HALF_EVEN))
            state = ('窗内' if in_window else '前后括窗') if probe.healthy else '不健康 · 不补偿'
            values = [str(probe.index), str(probe.write_us), _number(probe.error_us),
                      f'{correction:+d}', _number(probe.read_rtt_us), state]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(f'原日志行 {probe.line}\n{format_unix_us(probe.write_us)}\n'
                                '附加补偿已舍入为整数微秒；日志原始小数误差保留。')
                if not probe.healthy:
                    item.setForeground(QColor(THEME['warning']))
                self.table.setItem(row, column, item)
        self.apply_check.setEnabled(self._valid)
        if not self._valid:
            self.apply_check.setChecked(False)
        self._update_accept()

    def _update_accept(self, *_):
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not self.apply_check.isChecked() or self._valid)

    def accept(self):
        if self.apply_check.isChecked() and not self._valid:
            return
        self.selected_log = self.log
        self.selected_session = self.current_session()
        self.enabled = self.apply_check.isChecked() and self._valid
        super().accept()
