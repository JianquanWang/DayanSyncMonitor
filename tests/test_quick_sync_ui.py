"""GUI workflow tests include real background analysis and invalidation."""
import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtWidgets import QApplication

from quick_sync_ui import QuickSyncDialog
from test_recording_assessment import package


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def wait(qapp, predicate):
    deadline = time.monotonic()+10
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.003)
    raise AssertionError('background analysis timed out')


def test_folder_selection_runs_background_analysis_and_remove_invalidates(qapp, tmp_path):
    package(tmp_path)
    dialog = QuickSyncDialog()
    dialog.show()
    try:
        dialog.add_paths([tmp_path])
        wait(qapp, lambda:dialog.report is not None and dialog.export_button.isEnabled())
        assert dialog.last_error is None
        assert dialog.report is not None
        assert dialog.table.rowCount() == 4
        assert dialog.table.item(0, 3).text() == '无法估计'
        assert dialog.table.item(1, 3).text() == '0.100'
        assert dialog.export_button.isEnabled()
        dialog.table.setCurrentCell(1, 0)
        assert '条件区间半宽' in dialog.details.toPlainText()
        dialog.path_list.setCurrentRow(0)
        dialog.remove_selected()
        assert dialog.report is None and not dialog.export_button.isEnabled()
        assert dialog.table.rowCount() == 0
    finally:
        dialog.close()


def test_source_player_entry_accepts_glove_tracks_without_video(qapp, tmp_path):
    from app import MainWindow
    from timeline import Track
    package(tmp_path)
    window = MainWindow()
    window.session.tracks.append(Track('left', [1], source=str(tmp_path/'record-L.csv'),
                                       kind='glove_back', metadata={'glovestudio':True}))
    try:
        dialog = window.open_quick_sync()
        wait(qapp, lambda:dialog.report is not None and dialog.export_button.isEnabled())
        assert dialog.last_error is None
        assert dialog.report['summary_rows'][1]['offset_stats']['count'] == 3
        assert '一键验时' in window.quick_sync_button.text()
    finally:
        window.close()
        qapp.processEvents()


def test_stale_export_picker_cannot_export_changed_inputs(qapp, tmp_path):
    package(tmp_path)
    dialog = QuickSyncDialog(paths=[tmp_path])
    try:
        dialog.start_analysis()
        wait(qapp, lambda:dialog.report is not None and dialog.export_button.isEnabled())
        generation = dialog._generation
        dialog._invalidate()
        dialog._export(tmp_path/'stale', generation)
        assert '已变化' in dialog.status.text()
        assert not (tmp_path/'stale.md').exists()
    finally:
        dialog.close()
