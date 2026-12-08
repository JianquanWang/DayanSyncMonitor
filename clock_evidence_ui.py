"""Non-blocking UI for offline, file-only clock evidence inspection."""
from pathlib import Path

from PyQt6.QtCore import QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QHBoxLayout,
    QGroupBox, QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout)

from clock_evidence import analyse_paths, export_report, VERDICT
from timeline import format_unix_us


class EvidenceWorker(QThread):
    progress = pyqtSignal(str)
    loaded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, paths=None, *, report=None, output=None, parent=None):
        super().__init__(parent)
        self.paths, self.report, self.output = paths, report, output

    def run(self):
        try:
            if self.output:
                result = export_report(self.report, self.output)
            else:
                result = analyse_paths(self.paths, self.progress.emit, self.isInterruptionRequested)
            self.loaded.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


class OfflineClockDialog(QDialog):
    """Each vendor page retains its Ego paths; glove evidence may be shared."""
    def __init__(self, parent=None, shared_paths=None):
        super().__init__(parent)
        self.setWindowTitle('离线校时检验 · 原始证据')
        self.resize(1120, 840)
        self.setModal(False)
        self.local_paths = []
        self.shared_paths = list(shared_paths or [])
        self.report = None
        self.worker = None
        self._picker = None
        self._closing_after_worker = False
        self.last_error = None
        self._path_revision = 0
        self._analysis_generation = 0
        self._assessment_checks = []
        layout = QVBoxLayout(self)
        description = QLabel('读取录制文件夹、手套 CSV、同步清单、C6 原始日志或当前厂商 Ego 校时日志。\n'
                             '数据只读；不打开硬件。不会用主机接收时间代替无效设备采样时间。')
        description.setWordWrap(True)
        layout.addWidget(description)
        buttons = QHBoxLayout()
        self.open_button = QPushButton('选择录制 / 证据文件…')
        self.open_button.clicked.connect(self.choose_files)
        self.folder_button = QPushButton('选择录制文件夹…')
        self.folder_button.clicked.connect(self.choose_folder)
        self.reload_button = QPushButton('重新检验')
        self.reload_button.clicked.connect(self.start_analysis)
        self.export_button = QPushButton('导出 JSON + CSV…')
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self.choose_export)
        self.cancel_button = QPushButton('取消读取')
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        for button in (self.open_button, self.folder_button, self.reload_button, self.export_button, self.cancel_button):
            buttons.addWidget(button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.files_label = QLabel()
        self.files_label.setWordWrap(True)
        layout.addWidget(self.files_label)
        self.status = QLabel('请选择文件。'+VERDICT)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.assessment_panel = QGroupBox('录制期间同步判断')
        assessment_layout = QVBoxLayout(self.assessment_panel)
        self.assessment_summary = QLabel('尚未检验录制期证据')
        self.assessment_summary.setWordWrap(True)
        self.assessment_summary.setStyleSheet('font-size:16px;font-weight:600;')
        assessment_layout.addWidget(self.assessment_summary)
        self.assessment_table = QTableWidget(0, 4)
        self.assessment_table.setHorizontalHeaderLabels(['比较对象', '录制期结论', '可估计误差 μs', '录制期证据'])
        self.assessment_table.setAlternatingRowColors(True)
        self.assessment_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.assessment_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.assessment_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.assessment_table.verticalHeader().hide()
        self.assessment_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.assessment_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.assessment_table.setMaximumHeight(155)
        self.assessment_table.setMinimumHeight(105)
        self.assessment_table.currentCellChanged.connect(self._assessment_selection_changed)
        assessment_layout.addWidget(self.assessment_table)
        self.assessment_reasons = QLabel('录制期结论需要与本次采集相符的有效设备时间及验时证据。')
        self.assessment_reasons.setWordWrap(True)
        self.assessment_reasons.setMaximumHeight(48)
        assessment_layout.addWidget(self.assessment_reasons)
        self.assessment_history_note = QLabel()
        self.assessment_history_note.setWordWrap(True)
        self.assessment_history_note.hide()
        assessment_layout.addWidget(self.assessment_history_note)
        layout.addWidget(self.assessment_panel)
        self.history_heading = QLabel('校时日志观测（可能早于录制）')
        self.history_heading.setStyleSheet('font-weight:600;')
        layout.addWidget(self.history_heading)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(['证据源 / 设备', '阶段', '会话 / 修订 / epoch', '有效 / 失败',
                                             '平均绝对偏差 μs', 'P95 绝对偏差 μs', '最大模型半宽 μs', 'RTT均值 μs', '日志观测时间窗'])
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 3)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 2)
        close = QPushButton('关闭')
        close.clicked.connect(self.close)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        self._refresh_paths()

    def set_shared_paths(self, paths):
        updated = list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
        if updated != self.shared_paths:
            self.shared_paths = updated
            self._invalidate_report()
        self._refresh_paths()

    def _invalidate_report(self):
        self._path_revision += 1
        self._analysis_generation += 1
        self.report = None
        self._clear_assessment()
        self.export_button.setEnabled(False)
        self.table.setRowCount(0)
        self.details.clear()
        self.status.setText('输入证据已变化；原报告已失效，请重新检验。')
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption()

    def _refresh_paths(self):
        self.files_label.setText('共享手套证据：'+('、'.join(Path(p).name for p in self.shared_paths) or '未选择')+
                                '\n本页录制 / 独立证据：'+('、'.join(Path(p).name for p in self.local_paths) or '未选择'))
        self.files_label.setToolTip('\n'.join(str(p) for p in self.shared_paths+self.local_paths))

    def choose_files(self):
        if self.worker and self.worker.isRunning():
            return
        picker = QFileDialog(self, '选择当前页离线校时证据')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.ExistingFiles)
        picker.setNameFilter('手套 CSV / 同步清单 / 校时证据 (*.csv *.json *.jsonl);;所有文件 (*)')
        picker.filesSelected.connect(lambda paths: self.load_paths(paths))
        self._picker = picker
        picker.open()

    def choose_folder(self):
        if self.worker and self.worker.isRunning():
            return
        picker = QFileDialog(self, '选择录制数据文件夹')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.Directory)
        picker.setOption(QFileDialog.Option.ShowDirsOnly, True)
        picker.fileSelected.connect(lambda path: self.load_paths([path]))
        self._picker = picker
        picker.open()

    def load_paths(self, paths, replace=True):
        if replace:
            self.local_paths = []
        self.local_paths = list(dict.fromkeys(self.local_paths+[str(Path(p).resolve()) for p in paths]))
        self._invalidate_report()
        self._refresh_paths()
        self.start_analysis()

    def _set_busy(self, busy):
        for button in (self.open_button, self.folder_button, self.reload_button):
            button.setEnabled(not busy)
        self.export_button.setEnabled(not busy and self.report is not None)
        self.cancel_button.setEnabled(busy)

    def start_analysis(self):
        if self.worker and self.worker.isRunning():
            return
        paths = list(dict.fromkeys(self.shared_paths+self.local_paths))
        if not paths:
            self.status.setText('请选择离线证据文件或导入同步数据包。')
            return
        self._invalidate_report()
        self.last_error = None
        self.status.setText('正在读取录制期与历史日志证据…')
        self._set_busy(True)
        worker = EvidenceWorker(paths, parent=self)
        self.worker = worker
        worker.path_revision = self._path_revision
        worker.analysis_generation = self._analysis_generation
        worker.progress.connect(lambda message, worker=worker: self._progress(message, worker))
        worker.loaded.connect(lambda report, worker=worker: self._loaded(report, worker))
        worker.failed.connect(lambda error, worker=worker: self._failed(error, worker))
        worker.finished.connect(lambda worker=worker: self._finished(worker))
        worker.start()

    @staticmethod
    def _format(value):
        return '—' if value is None else f'{value:.3f}'

    def _worker_current(self, worker):
        return (worker is self.worker and
                getattr(worker, 'path_revision', None) == self._path_revision and
                getattr(worker, 'analysis_generation', None) == self._analysis_generation)

    def _progress(self, message, worker):
        if self._worker_current(worker):
            self.status.setText(message)

    def _clear_assessment(self):
        self._assessment_checks = []
        self.assessment_table.setRowCount(0)
        self.assessment_summary.setText('录制期结论尚未生成；请检验当前输入。')
        self.assessment_reasons.setText('没有可用于当前输入的录制期同步结论。')
        self.assessment_reasons.setToolTip('')
        self.assessment_history_note.clear()
        self.assessment_history_note.hide()

    def _show_assessment(self, assessment):
        self._clear_assessment()
        if not assessment:
            self.assessment_summary.setText('此报告仅含校时日志观测，尚无录制期同步判断。')
            self.assessment_reasons.setText('历史日志中的有效偏差，不能直接代表本次录制期间的误差。')
            return
        self.assessment_summary.setText(str(assessment.get('summary') or assessment.get('status') or '录制期无法判断'))
        self.assessment_summary.setToolTip(str(assessment.get('status', '')))
        self._assessment_checks = list(assessment.get('checks') or [])
        self.assessment_table.setRowCount(len(self._assessment_checks))
        for index, check in enumerate(self._assessment_checks):
            error = check.get('error_us')
            values = [check.get('comparison', ''), check.get('state', '无法判断'),
                      '无法估计' if error is None else self._format(error), check.get('coverage_text', '')]
            reason = '\n'.join(str(value) for value in check.get('reasons', []))
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(reason or '未提供额外原因。')
                self.assessment_table.setItem(index, column, item)
        self.assessment_table.resizeRowsToContents()
        if self._assessment_checks:
            self.assessment_table.setCurrentCell(0, 0)
            self._assessment_selection_changed(0)
        note = str(assessment.get('history_note') or '')
        if note:
            self.assessment_history_note.setText(note)
            self.assessment_history_note.setToolTip(note)
            self.assessment_history_note.show()

    def _assessment_selection_changed(self, row, *_args):
        if 0 <= row < len(self._assessment_checks):
            check = self._assessment_checks[row]
            reason = '；'.join(str(value) for value in check.get('reasons', []))
            text = str(check.get('comparison', '')) + '：' + (reason or '未提供额外原因。')
            self.assessment_reasons.setText(text)
            self.assessment_reasons.setToolTip(text)

    @staticmethod
    def _window(row):
        start, end = row.get('start_unix_ns'), row.get('end_unix_ns')
        if start is None or end is None:
            return '无有效观测时间窗'
        return format_unix_us(int(start) // 1000) + '\n至 ' + format_unix_us(int(end) // 1000)

    def _loaded(self, report, worker=None):
        worker = self.worker if worker is None else worker
        if not self._worker_current(worker):
            return
        self.report = report
        self._show_assessment(report.get('recording_assessment'))
        self.table.setRowCount(len(report['segments']))
        for number, row in enumerate(report['segments']):
            values = [Path(row['source']).name+' / '+row['device'], row['phase'],
                f'{row["session"]} / {row["revision"]} / {row["epoch"]}', f'{row["valid"]} / {row["failed"]}',
                self._format(row['offset'].get('mean_absolute_us')),
                self._format(row['offset'].get('p95_absolute_us')),
                self._format(row['uncertainty'].get('maximum_absolute_us')),
                self._format(row['rtt'].get('mean_us')), self._window(row)]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip('校时日志观测，可能早于录制；不能直接代表录制期误差。\n'+self._window(row)+'\n原始记录、区间和失败原因请查看导出的 JSON；不代表独立物理误差。')
                self.table.setItem(number, column, item)
        self.table.resizeColumnsToContents()
        self.table.resizeRowsToContents()
        valid = sum(row['valid'] for row in report['observations'])
        failed = len(report['observations'])-valid
        prefix = '录制期结论见上方。' if report.get('recording_assessment') else '尚无录制期判断。'
        self.status.setText(prefix+f'历史校时日志：{valid} 条有效，{failed} 条失败。'+VERDICT)
        texts = ['【判定边界】', *report['notes'], '', '【左右手历史相对时钟观测】', report['relative_hands']['note'],
                 f'相邻锚点对 {len(report["relative_hands"]["pairs"])}；平均绝对差 '+
                 self._format(report['relative_hands']['offset'].get('mean_absolute_us'))+' μs',
                 '', '【历史手套与当前页 Ego 组合观测】', report['camera_glove']['note'],
                 f'可组合观测 {len(report["camera_glove"]["comparisons"])}；主机身份不明/不同 '+
                 str(report['camera_glove']['missing_or_different_host'])+'；无同时段覆盖 '+
                 str(report['camera_glove']['outside_evidence_window'])]
        for row in report['recordings']:
            texts += ['', f'【{Path(row["path"]).name}】设备时钟有效 {row["valid_device_time_rows"]}/{row["rows"]}；'
                      f'无效 {row["invalid_device_time_rows"]}；倒退 {row["backwards_in_original_order"]}；'
                      f'观测窗口内 {row["rows_inside_clock_observation_window"]}/{row["rows"]}', row['note']]
        texts += ['', '【警告】', *(report['warnings'] or ['无新增文件结构警告；仍不等于物理精度验收。'])]
        self.details.setPlainText('\n'.join(texts))

    def _failed(self, error, worker=None):
        if worker is not None and not self._worker_current(worker):
            return
        self.last_error = error
        self.status.setText('读取 / 导出失败：'+error)

    def _finished(self, worker=None):
        if worker is not None and worker is not self.worker:
            return
        if self.worker:
            self.worker.report = None
        self._set_busy(False)
        if self._closing_after_worker:
            QTimer.singleShot(0, self.close)

    def cancel(self):
        if self.worker and self.worker.isRunning():
            self._invalidate_report()
            self.status.setText('正在完成当前文件的只读处理后取消…')

    def choose_export(self):
        if self.report is None or self.worker and self.worker.isRunning():
            return
        picker = QFileDialog(self, '导出离线校时报告')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        picker.setNameFilter('JSON 报告前缀 (*.json)')
        picker.selectFile('offline_clock_report.json')
        revision, generation = self._path_revision, self._analysis_generation
        picker.fileSelected.connect(lambda path: self._export_selected(path, revision, generation))
        self._picker = picker
        picker.open()

    def _export_selected(self, path, revision, generation):
        if revision != self._path_revision or generation != self._analysis_generation:
            self.status.setText('输入证据已变化；请重新检验后导出当前报告。')
            return
        self._export(path)

    def _export(self, path):
        if self.report is None or self.worker and self.worker.isRunning():
            self.status.setText('报告已失效或正在读取；请完成当前检验后再导出。')
            return
        self._set_busy(True)
        worker = EvidenceWorker(report=self.report, output=path, parent=self)
        self.worker = worker
        worker.path_revision = self._path_revision
        worker.analysis_generation = self._analysis_generation
        worker.loaded.connect(lambda files, worker=worker: self._exported(files, worker))
        worker.failed.connect(lambda error, worker=worker: self._failed(error, worker))
        worker.finished.connect(lambda worker=worker: self._finished(worker))
        worker.start()

    def _exported(self, files, worker):
        if self._worker_current(worker):
            self.status.setText('已导出：'+'；'.join(str(p) for p in files))

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self._closing_after_worker = True
            self.worker.requestInterruption()
            event.ignore()
            return
        event.accept()
