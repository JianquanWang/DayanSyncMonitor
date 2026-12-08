"""Review, opt-in and safe disabling of offline log correction."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from clock_compensation import SyncLog
from sync_compensation_ui import SyncCompensationDialog
from timeline import Track

BASE = 1_796_203_634_000_000


@pytest.fixture(scope='module')
def qapp():
    yield QApplication.instance() or QApplication([])


def probe(index, write, error, healthy=True):
    return dict(index=index, written_system_time_us=write, clock_error_us=error,
                read_rtt_us=350.1, mapper_healthy=healthy, compensation_us=860)


def write_log(path, records):
    path.write_text('\n'.join(json.dumps(r) for r in records), encoding='utf-8')
    return path


def source_and_track(tmp_path, stamps):
    source = SimpleNamespace(path=tmp_path/'capture.mjpeg', has_unix_timestamps=True)
    return source, Track('相机', stamps, kind='video')


def test_discovery_selects_whole_covering_run_without_automatically_enabling(tmp_path, qapp):
    path = write_log(tmp_path/'sync.json', [
        probe(1, BASE-10_000_000, -900), probe(2, BASE-8_000_000, -800),
        probe(1, BASE, -633.2), probe(2, BASE+2_000_000, 79), probe(3, BASE+4_000_000, -20),
    ])
    source, track = source_and_track(tmp_path, [BASE+100, BASE+1_000_000, BASE+2_000_100])
    dialog = SyncCompensationDialog(source, track)
    try:
        assert dialog.current_session().session_id == 2
        assert dialog.coverage['covered'] == 3
        assert dialog.apply_check.isEnabled() and not dialog.apply_check.isChecked()
        assert not dialog.enabled
        # No timestamp or offset mutation happens while reviewing the dialog.
        assert track.timestamps_us == [BASE+100, BASE+1_000_000, BASE+2_000_100]
        assert track.offset_us == 0
        assert dialog.corrections == [633, 633, -79]
        assert dialog.table.item(0, 3).text() == '+633'
        dialog.apply_check.setChecked(True)
        dialog.accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.enabled and dialog.selected_session.session_id == 2
        assert dialog.selected_log.path == path.resolve()
    finally:
        dialog.close()


def test_stats_use_only_probes_inside_video_window_and_keep_outliers(tmp_path, qapp):
    write_log(tmp_path/'sync.json', [
        probe(1, BASE, -900), probe(2, BASE+1_000_000, -633.2),
        probe(3, BASE+2_000_000, 79), probe(4, BASE+3_000_000, -20),
        probe(5, BASE+4_000_000, -1000),
    ])
    source, track = source_and_track(tmp_path, [BASE+500_000, BASE+3_500_000])
    dialog = SyncCompensationDialog(source, track)
    try:
        assert [p.index for p in dialog.window_probes] == [2, 3, 4]
        assert '窗内 3 次' in dialog.summary_label.text()
        assert '244.1' in dialog.summary_label.text()
        assert '633.2' in dialog.summary_label.text()
        assert dialog.table.rowCount() == 5  # bracketing probes are labelled separately
        assert dialog.coverage['covered'] == 2
    finally:
        dialog.close()


@pytest.mark.parametrize('records,stamps,reason', [
    ([probe(1, BASE, 0), probe(2, BASE+2_000_000, 0)], [BASE-1, BASE+100], '早于'),
    ([probe(1, BASE, 0), probe(2, BASE+2_000_000, 0)], [BASE+2_000_000], '不外推'),
    ([probe(1, BASE, 0), probe(2, BASE+1_000_000, -20, healthy=False), probe(3, BASE+2_000_000, 0)],
     [BASE+500_000, BASE+1_500_000], 'mapper_healthy=false'),
])
def test_uncovered_or_unhealthy_segment_cannot_enable(records, stamps, reason, tmp_path, qapp):
    write_log(tmp_path/'sync.json', records)
    source, track = source_and_track(tmp_path, stamps)
    dialog = SyncCompensationDialog(source, track)
    try:
        assert not dialog.apply_check.isEnabled()
        assert not dialog.apply_check.isChecked()
        assert reason in dialog.coverage_label.text()
        dialog.apply_check.setChecked(True)  # programmatic misuse must not bypass accept guard
        assert not dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).isEnabled()
        dialog.accept()
        assert dialog.result() != QDialog.DialogCode.Accepted
        dialog.apply_check.setChecked(False)
        dialog.accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert not dialog.enabled
    finally:
        dialog.close()


def test_reversal_refuses_correction_without_sorting_source_frames(tmp_path, qapp):
    write_log(tmp_path/'sync.json', [probe(1, BASE, -100), probe(2, BASE+1000, 100), probe(3, BASE+2000, 0)])
    source, track = source_and_track(tmp_path, [BASE+999, BASE+1000])
    dialog = SyncCompensationDialog(source, track)
    try:
        assert dialog.coverage['covered'] == 2
        assert not dialog.apply_check.isEnabled()
        assert '倒退' in dialog.coverage_label.text()
        assert track.timestamps_us == [BASE+999, BASE+1000]
    finally:
        dialog.close()


def test_loaded_log_can_be_disabled_after_file_disappears(tmp_path, qapp):
    path = write_log(tmp_path/'sync.json', [probe(1, BASE, -5), probe(2, BASE+2_000_000, -10)])
    log = SyncLog.load(path)
    path.unlink()
    source, track = source_and_track(tmp_path, [BASE+100])
    dialog = SyncCompensationDialog(source, track, existing_log=log, existing_session_id=1, enabled=True)
    try:
        assert dialog.apply_check.isChecked()
        dialog.apply_check.setChecked(False)
        dialog.accept()
        assert not dialog.enabled
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()


def test_failed_reload_preserves_the_loaded_log_and_reports_error(tmp_path, qapp):
    path = write_log(tmp_path/'sync.json', [probe(1, BASE, -5), probe(2, BASE+2_000_000, -10)])
    source, track = source_and_track(tmp_path, [BASE+100])
    dialog = SyncCompensationDialog(source, track)
    try:
        original = dialog.log
        path.write_text('{bad json', encoding='utf-8')
        assert dialog.load_log(path, show_error=False) is False
        assert dialog.log is original
        assert '保留上次' in dialog.error_label.text()
    finally:
        dialog.close()
