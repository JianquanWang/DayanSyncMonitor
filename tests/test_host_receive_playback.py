"""Host reception playback stays explicit and never certifies sampling sync."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from app import GloveDialog, LoadWorker, MainWindow
from test_glove import write_export
from vendor_workspace import VendorWorkspace


BASE_NS = 1796349417000000000


def package(tmp_path, hands=2):
    recordings = []
    for hand in range(1,hands+1):
        path = tmp_path/f'hand-{hand}.csv'
        rows = [dict(handedness=hand, device_timestamp_ns=0, device_time_quality=0,
                     host_time_sync_json=json.dumps(dict(state='invalid',valid=False,criterion='pass')),
                     host_receive_utc_ns=BASE_NS + hand*1000 + index*10_000_000 + 500,
                     host_receive_reliable='0' if hand == 1 and index < 2 else '1',
                     host_receive_clock_jumped='0', host_receive_clock_id='perf_counter_ns',
                     host_receive_span_ns=1200, host_receive_gap_ns=1600)
                for index in range(3)]
        write_export(path,rows,extra=('host_receive_utc_ns','host_receive_reliable',
            'host_receive_clock_jumped','host_receive_clock_id','host_receive_span_ns','host_receive_gap_ns'))
        recordings.append(dict(handedness=hand,file=path.name,frames=3,
                               sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
    manifest = tmp_path/'record.sync.json'
    manifest.write_text(json.dumps(dict(schema='glovestudio.sync_recording.v1',
        recording_id='synthetic-receive',complete=True,glove_recordings=recordings,clock_evidence=[])))
    return manifest


def wait_loaded(app, window):
    deadline = time.monotonic()+5
    while time.monotonic() < deadline:
        app.processEvents()
        if window.loader is not None and not window.loader.isRunning():
            app.processEvents()
            return
        time.sleep(.002)
    raise AssertionError('Playback import did not finish')


def test_default_package_clock_still_rejects_zero_device_timestamps(tmp_path):
    QApplication.instance() or QApplication([])
    worker = LoadWorker(package_manifest=package(tmp_path))
    loaded, failed = [], []
    worker.loaded.connect(lambda *args:loaded.append(args))
    worker.failed.connect(failed.append)
    worker.run()
    assert not loaded
    assert len(failed) == 1 and '没有 quality=1' in failed[0]


@pytest.mark.parametrize('hands',[1,2])
def test_explicit_host_package_replays_invalid_device_rows_with_visible_source(tmp_path,monkeypatch,hands):
    app = QApplication.instance() or QApplication([])
    warnings = []
    monkeypatch.setattr(QMessageBox,'warning',lambda *args:warnings.append(str(args[-1])))
    manifest = package(tmp_path,hands)
    before = manifest.read_bytes()
    window = MainWindow()
    packages = []
    window.sync_package_imported.connect(packages.append)
    try:
        window.import_sync_package(str(manifest),clock='host')
        wait_loaded(app,window)
        assert not warnings
        assert len(window.session.tracks) == hands*2
        assert all(len(track) == 3 for track in window.session.tracks)
        assert packages[0]['playback_only'] and packages[0]['playback_clock'] == 'host'
        assert all(track.metadata['timestamp_column'] == 'host_receive_utc_ns' for track in window.session.tracks)
        assert all('电脑接收' in window.devices.item(row,4).text() for row in range(hands*2))
        assert all('已同步' not in window.devices.item(row,4).text() for row in range(hands*2))
        assert '接收存疑 2 行' in window.detail_timestamp.text()
        assert 'host_receive_utc_ns' in window.detail_timestamp.text()
        assert '不检验' in window.detail_timestamp.text()
        assert 'host_receive_utc_ns' in window.devices.item(0,4).toolTip()
        snapshot = window.position_snapshot()['devices'][0]
        assert snapshot['playback_only'] and snapshot['sampling_sync_verified'] is False
        assert snapshot['device_timestamp_ns'] == '0'
        assert snapshot['host_receive_utc_ns'] == str(BASE_NS+1500)
        assert manifest.read_bytes() == before
    finally:
        window.close()
        app.processEvents()


def test_menu_choices_are_separate_in_main_and_shared_workspace(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    workspace = VendorWorkspace()
    try:
        for button in (window.package_button,workspace.package_import):
            actions = button.menu().actions()
            assert [action.data() for action in actions] == ['device','host']
            assert actions[1].text() == '按电脑接收时间回放（不检验采样同步）'
        # Selecting the host action keeps that choice across asynchronous file selection.
        window.package_button.menu().actions()[1].trigger()
        picker = window._sync_picker
        assert picker is not None
        picker.fileSelected.emit(str(package(tmp_path)))
        picker.close()
        wait_loaded(app,window)
        assert window.loader.package_clock == 'host'
        assert len(window.session.tracks) == 4
    finally:
        window.close()
        workspace.close()
        app.processEvents()


def test_glove_dialog_recognizes_receive_only_host_column(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path/'receive.csv'
    write_export(path,[dict(device_time_quality=0,device_timestamp_ns=0,host_receive_utc_ns=BASE_NS)],
                 drop=('timestamp_unix_s',),extra=('host_receive_utc_ns',))
    dialog = GloveDialog(path,0,None)
    assert dialog.clock.currentData() == 'auto'
    assert 'host_receive_utc_ns' in dialog.clock.itemText(dialog.clock.findData('host'))
    dialog.close()
    app.processEvents()
