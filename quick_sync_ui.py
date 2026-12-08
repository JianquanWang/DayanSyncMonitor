"""Background one-click clock analysis, independent of playback and hardware."""
from pathlib import Path

from PyQt6.QtCore import QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (QAbstractItemView, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QListWidget, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout)

from quick_sync import analyse, export, row_details, number_ms, uncertainty_text
from theme import THEME


class QuickSyncWorker(QThread):
    progress = pyqtSignal(str)
    loaded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, paths=None, *, report=None, output=None, parent=None):
        super().__init__(parent)
        self.paths, self.report, self.output = paths, report, output

    def run(self):
        try:
            result = export(self.report, self.output) if self.output else analyse(
                self.paths, self.progress.emit, self.isInterruptionRequested)
            self.loaded.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


class QuickSyncDialog(QDialog):
    def __init__(self, parent=None, paths=None):
        super().__init__(parent)
        self.setWindowTitle('一键验时 · 得一 Ego / 手套')
        self.resize(1340, 850)
        self.paths, self.report, self.worker = [], None, None
        self._generation, self._picker = 0, None
        self.last_error = None
        self._close_when_finished = False
        layout = QVBoxLayout(self)
        intro = QLabel('添加得一和 / 或手套的录制文件夹，点击“一键验时”。已加载的数据可直接检验。\n'
                       '结果显示软件偏差、条件不确定范围与证据覆盖；原始数据只读。')
        intro.setWordWrap(True)
        layout.addWidget(intro)
        controls = QHBoxLayout()
        self.folder_button = QPushButton('添加录制文件夹…')
        self.folder_button.clicked.connect(self.choose_folder)
        self.files_button = QPushButton('添加证据文件…')
        self.files_button.clicked.connect(self.choose_files)
        self.remove_button = QPushButton('移除所选')
        self.remove_button.clicked.connect(self.remove_selected)
        self.run_button = QPushButton('一键验时')
        self.run_button.setDefault(True)
        self.run_button.clicked.connect(self.start_analysis)
        self.cancel_button = QPushButton('取消')
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        self.export_button = QPushButton('导出报告…')
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self.choose_export)
        for button in (self.folder_button, self.files_button, self.remove_button, self.run_button,
                       self.cancel_button, self.export_button):
            controls.addWidget(button)
        controls.addStretch()
        layout.addLayout(controls)
        self.path_list = QListWidget()
        self.path_list.setMaximumHeight(95)
        self.path_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.path_list)
        self.status = QLabel('等待选择录制数据。')
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(['比较对象', '证据结论', '观测数', '平均绝对偏差 ms',
                                              'P95绝对偏差 ms', '最大绝对偏差 ms', '条件不确定度 ms', '证据覆盖'])
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(1, 215)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 150)
        self.table.horizontalHeaderItem(6).setToolTip('设备与电脑列为条件区间半宽的最小–最大值；左右手列为锚点上报不确定度合计，未含事件间漂移。')
        self.table.currentCellChanged.connect(self.show_details)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)
        boundary = QLabel('平均值 / P95 / 最大值均为软件偏差点估计；不能直接当作逐帧物理采样 / 曝光精度。\n'
                          '人工偏移和播放器日志补偿不参与本检验。缺少同期证据时显示“无法估计”。')
        boundary.setWordWrap(True)
        layout.addWidget(boundary)
        self.add_paths(paths or [], analyse_now=False)

    def _busy(self):
        return bool(self.worker and self.worker.isRunning())

    def _set_busy(self, value):
        for button in (self.folder_button, self.files_button, self.remove_button, self.run_button):
            button.setEnabled(not value)
        self.cancel_button.setEnabled(value and not (self.worker and self.worker.output))
        self.export_button.setEnabled(not value and self.report is not None)

    def _invalidate(self):
        self._generation += 1
        self.report = None
        self.table.setRowCount(0)
        self.details.clear()
        self.export_button.setEnabled(False)
        if self._busy():
            self.worker.requestInterruption()

    def add_paths(self, paths, *, analyse_now=True):
        resolved = [str(Path(p).expanduser().resolve()) for p in paths]
        updated = list(dict.fromkeys(self.paths+resolved))
        if updated != self.paths:
            self._invalidate()
            self.paths = updated
            self.path_list.clear()
            self.path_list.addItems(self.paths)
            self.status.setText('输入已更新；等待验时。')
        if analyse_now and self.paths and not self._busy():
            self.start_analysis()

    def set_paths(self, paths):
        self._invalidate()
        self.paths = []
        self.path_list.clear()
        self.add_paths(paths, analyse_now=False)

    def remove_selected(self):
        if self._busy():
            return
        selected = {i.text() for i in self.path_list.selectedItems()}
        if not selected:
            return
        self.paths = [p for p in self.paths if p not in selected]
        self._invalidate()
        self.path_list.clear()
        self.path_list.addItems(self.paths)
        self.status.setText('输入已更新；请重新验时。')

    def choose_folder(self):
        if self._busy():
            return
        picker = QFileDialog(self, '添加得一 / 手套录制文件夹（子目录分别添加）')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.Directory)
        picker.setOption(QFileDialog.Option.ShowDirsOnly, True)
        picker.fileSelected.connect(lambda path: self.add_paths([path]))
        self._picker = picker
        picker.open()

    def choose_files(self):
        if self._busy():
            return
        picker = QFileDialog(self, '添加得一 / 手套验时文件')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setFileMode(QFileDialog.FileMode.ExistingFiles)
        picker.setNameFilter('验时 / 录制 (*.json *.jsonl *.csv *.mjpeg *.mjpg);;所有文件 (*)')
        picker.filesSelected.connect(lambda paths: self.add_paths(paths))
        self._picker = picker
        picker.open()

    def start_analysis(self):
        if self._busy():
            return
        if not self.paths:
            self.choose_folder()
            return
        self._invalidate()
        self.last_error = None
        self.status.setText('正在识别录制文件并复算原始验时证据…')
        self._start(QuickSyncWorker(self.paths[:], parent=self), self._loaded)

    def _start(self, worker, callback):
        self.worker = worker
        generation = self._generation
        current = lambda: worker is self.worker and generation == self._generation
        worker.progress.connect(lambda message: self.status.setText(message) if current() else None)
        worker.loaded.connect(lambda result: callback(result) if current() else None)
        worker.failed.connect(lambda error: self._failed(error) if current() else None)
        worker.finished.connect(lambda: self._finished(worker))
        self._set_busy(True)
        worker.start()

    def _finished(self, worker):
        if worker is self.worker:
            worker.report = None
            self._set_busy(False)
            if self._close_when_finished:
                QTimer.singleShot(0, self.close)

    def _loaded(self, report):
        self.report = report
        rows = report['summary_rows']
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            stats = row.get('offset_stats') or {}
            values = [row['comparison'], row['state'], str(stats.get('count', 0))] + [
                number_ms(stats.get(k)) for k in ('mean_absolute_us', 'p95_absolute_us', 'maximum_absolute_us')
            ] + [uncertainty_text(row), row.get('coverage_text', '')]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(row.get('scope', '')+'\n'+'\n'.join(row.get('reasons', [])))
                if column == 1:
                    warning = row.get('status') == 'clock_changes_observed' or not stats.get('count', 0)
                    item.setForeground(QColor(THEME['warning'] if warning else THEME['text']))
                self.table.setItem(index, column, item)
        self.table.resizeRowsToContents()
        for index in range(len(rows)):
            self.table.setRowHeight(index, min(72, max(55, self.table.rowHeight(index))))
        if rows:
            self.table.setCurrentCell(0, 0)
            self.show_details(0)
        count = sum(bool((r.get('offset_stats') or {}).get('count')) for r in rows)
        epoch_changes = any(r.get('status') == 'clock_changes_observed' for r in rows)
        note = ' 检出了未由本日志写时解释的时基变化；不能据此判为全程稳定同步。' if epoch_changes else ' 选择一行查看统计范围、条件区间和缺失证据。'
        self.status.setText(f'验时完成：{count} 项有可量化的软件观测。'+note)

    def show_details(self, index, *_args):
        if not self.report or not 0 <= index < len(self.report['summary_rows']):
            return
        row = self.report['summary_rows'][index]
        self.details.setMarkdown(row_details(row))

    def _failed(self, error):
        self.last_error = error
        self.status.setText('验时 / 导出失败：'+error)

    def cancel(self):
        if self._busy():
            if self.worker.output:
                self.status.setText('正在完成报告导出…')
                return
            self._invalidate()
            self.status.setText('已请求取消；正在结束当前只读处理…')

    def choose_export(self):
        if self.report is None or self._busy():
            return
        picker = QFileDialog(self, '导出 Markdown / JSON / 汇总 CSV / 观测 CSV')
        picker.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        picker.setNameFilter('报告名称 (*.md)')
        picker.selectFile('DayanSyncMonitor_验时报告.md')
        generation = self._generation
        picker.fileSelected.connect(lambda path: self._export(path, generation))
        self._picker = picker
        picker.open()

    def _export(self, path, generation):
        if self.report is None or self._busy() or generation != self._generation:
            self.status.setText('输入或报告已变化；请重新验时后导出。')
            return
        self.status.setText('正在导出报告…')
        self._start(QuickSyncWorker(report=self.report, output=path, parent=self),
                    lambda files: self.status.setText('已导出：'+'；'.join(str(p) for p in files)))

    def closeEvent(self, event):
        if self._busy():
            self._close_when_finished = True
            self._generation += 1
            self.worker.requestInterruption()
            event.ignore()
            return
        self._close_when_finished = False
        event.accept()
