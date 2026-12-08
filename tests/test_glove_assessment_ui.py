"""UI distinguishes recording-period evidence from earlier log observations."""
from __future__ import annotations

import os
from types import SimpleNamespace
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication, QFileDialog

import clock_evidence_ui
from clock_evidence_ui import OfflineClockDialog


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dialog(qapp):
    result = OfflineClockDialog()
    yield result
    result.close()
    qapp.processEvents()


def report(assessment=True):
    result = dict(segments=[dict(source='older-right.jsonl', device='right', phase='tracking',
        session=12, revision=1, epoch=0, valid=1, failed=0,
        offset={'mean_absolute_us':400.0, 'p95_absolute_us':400.0},
        uncertainty={'maximum_absolute_us':500.0}, rtt={'mean_us':1000.0},
        start_unix_ns=1_800_000_000_000_000_000, end_unix_ns=1_800_000_001_000_000_000)],
        observations=[{'valid':True}], notes=['软件模型，不是物理精度验收。'],
        relative_hands={'note':'缺少左右手同时段证据。', 'pairs':[], 'offset':{}},
        camera_glove={'note':'没有可组合的 Ego 证据。', 'comparisons':[],
                      'missing_or_different_host':0, 'outside_evidence_window':0},
        recordings=[], warnings=[])
    if assessment:
        result['recording_assessment'] = {
            'status':'insufficient_evidence',
            'summary':'录制期无法判断同步状态与误差。',
            'checks':[dict(comparison=comparison, state='无法判断', error_us=None,
                           coverage_text='有效设备时间 0/10239；录制期验时覆盖 0/10239',
                           reasons=['设备时间为 0，校时质量为 0。', '日志早于录制，缺少同时段证据。'])
                      for comparison in ('左手与电脑', '右手与电脑', '左手与右手')],
            'history_note':'下方约 0.4 ms 是右手更早日志的观测，不能用于本次录制判断。',
        }
    return result


def worker_for(dialog):
    return SimpleNamespace(path_revision=dialog._path_revision,
                           analysis_generation=dialog._analysis_generation,
                           isRunning=lambda:False, report=None)


def publish(dialog, value):
    worker = worker_for(dialog)
    dialog.worker = worker
    dialog._loaded(value, worker)
    dialog._finished(worker)
    return worker


def test_missing_recording_error_is_not_replaced_by_historical_offset(dialog):
    publish(dialog, report())
    assert '录制期无法判断' in dialog.assessment_summary.text()
    assert dialog.assessment_table.rowCount() == 3
    for row in range(3):
        assert dialog.assessment_table.item(row, 1).text() == '无法判断'
        assert dialog.assessment_table.item(row, 2).text() == '无法估计'
        assert '0/10239' in dialog.assessment_table.item(row, 3).text()
        assert '设备时间为 0' in dialog.assessment_table.item(row, 2).toolTip()
    assert dialog.table.item(0, 4).text() == '400.000'
    assert '可能早于录制' in dialog.history_heading.text()
    assert '不能用于本次录制' in dialog.assessment_history_note.text()
    assert '至' in dialog.table.item(0, 8).text()
    dialog.assessment_table.setCurrentCell(2, 0)
    assert '左手与右手' in dialog.assessment_reasons.text()
    assert dialog.export_button.isEnabled()


def test_old_report_remains_readable_without_current_recording_verdict(dialog):
    publish(dialog, report(assessment=False))
    assert dialog.table.rowCount() == 1
    assert dialog.assessment_table.rowCount() == 0
    assert '尚无录制期' in dialog.assessment_summary.text()
    assert '尚无录制期' in dialog.status.text()
    value = report()
    value['recording_assessment']['checks'][0]['error_us'] = 0.0
    publish(dialog, value)
    assert dialog.assessment_table.item(0, 2).text() == '0.000'
    assert dialog.assessment_table.item(1, 2).text() == '无法估计'


def test_each_input_change_invalidates_recording_assessment(dialog, tmp_path, monkeypatch):
    publish(dialog, report())
    dialog.set_shared_paths([tmp_path/'new-clock.jsonl'])
    assert dialog.report is None and not dialog.export_button.isEnabled()
    assert dialog.assessment_table.rowCount() == dialog.table.rowCount() == 0
    assert '尚未生成' in dialog.assessment_summary.text()
    publish(dialog, report())
    monkeypatch.setattr(dialog, 'start_analysis', lambda:None)
    dialog.load_paths([tmp_path/'recording.csv'])
    assert dialog.local_paths == [str((tmp_path/'recording.csv').resolve())]
    assert dialog.report is None and dialog.assessment_table.rowCount() == 0
    assert not dialog.assessment_history_note.isVisible()


def test_old_worker_with_same_path_revision_cannot_replace_new_result(dialog):
    old = worker_for(dialog)
    current = worker_for(dialog)
    dialog.worker = current
    dialog._set_busy(True)
    assert old.path_revision == current.path_revision
    assert old.analysis_generation == current.analysis_generation
    dialog._loaded(report(), old)
    dialog._progress('old progress', old)
    dialog._failed('old error', old)
    dialog._finished(old)
    assert dialog.report is None
    assert dialog.assessment_table.rowCount() == 0
    assert dialog.last_error is None
    assert not dialog.open_button.isEnabled()
    fresh = report()
    fresh['recording_assessment']['summary'] = '新输入的录制期结论'
    dialog._loaded(fresh, current)
    dialog._finished(current)
    dialog._loaded(report(), old)
    assert dialog.assessment_summary.text() == '新输入的录制期结论'


def test_reload_and_cancel_clear_current_assessment_before_background_finishes(dialog, monkeypatch, tmp_path):
    class FakeWorker(QObject):
        progress = pyqtSignal(str)
        loaded = pyqtSignal(object)
        failed = pyqtSignal(str)
        finished = pyqtSignal()
        def __init__(self, paths=None, parent=None, **kwargs):
            super().__init__(parent)
            self.running = False
            self.interrupted = False
        def start(self):
            self.running = True
        def isRunning(self):
            return self.running
        def requestInterruption(self):
            self.interrupted = True

    publish(dialog, report())
    dialog.local_paths = [str(tmp_path/'same.csv')]
    monkeypatch.setattr(clock_evidence_ui, 'EvidenceWorker', FakeWorker)
    dialog.start_analysis()
    pending = dialog.worker
    assert dialog.report is None and dialog.assessment_table.rowCount() == 0
    assert not dialog.export_button.isEnabled()
    dialog.cancel()
    assert pending.interrupted
    pending.loaded.emit(report())
    assert dialog.report is None
    assert '尚未生成' in dialog.assessment_summary.text()
    pending.running = False
    pending.finished.emit()


def test_file_picker_accepts_csv_and_directory_picker_loads_folder(dialog, tmp_path, monkeypatch, qapp):
    selected = []
    monkeypatch.setattr(dialog, 'load_paths', lambda paths:selected.append(paths))
    dialog.choose_files()
    picker = dialog._picker
    assert '*.csv' in picker.nameFilters()[0]
    picker.reject()
    dialog.choose_folder()
    picker = dialog._picker
    assert picker.fileMode() == QFileDialog.FileMode.Directory
    assert picker.testOption(QFileDialog.Option.ShowDirsOnly)
    picker.fileSelected.emit(str(tmp_path))
    assert selected == [[str(tmp_path)]]
    picker.reject()
    qapp.processEvents()


def test_export_picker_cannot_export_report_after_inputs_change(dialog, tmp_path, monkeypatch):
    publish(dialog, report())
    revision, generation = dialog._path_revision, dialog._analysis_generation
    calls = []
    monkeypatch.setattr(dialog, '_export', lambda path:calls.append(path))
    dialog.set_shared_paths([tmp_path/'new.jsonl'])
    dialog._export_selected(str(tmp_path/'old.json'), revision, generation)
    assert calls == []
    assert '输入证据已变化' in dialog.status.text()
