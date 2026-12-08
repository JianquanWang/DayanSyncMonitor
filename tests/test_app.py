"""Offscreen GUI acceptance against real data; skipped when recording is absent."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox
from platform_support import ui_font

import app as player_app

VIDEO = Path(os.environ['DAYANSYNCMONITOR_TEST_VIDEO']).expanduser() if os.environ.get('DAYANSYNCMONITOR_TEST_VIDEO') else player_app.DEFAULT_VIDEO
pytestmark = pytest.mark.skipif(VIDEO is None or not VIDEO.exists(), reason='local acceptance recording unavailable')


def wait_for(qapp, predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError('GUI condition timed out')


@pytest.fixture(scope='module')
def window():
    qapp = QApplication.instance() or QApplication([])
    qapp.setFont(ui_font())
    qapp.setStyleSheet(player_app.STYLE)
    errors = []
    original_warning = QMessageBox.warning
    QMessageBox.warning = lambda *args: errors.append(str(args[-1]))
    win = player_app.MainWindow()
    win.show()
    win.load_recording(VIDEO)
    wait_for(qapp, lambda: win.source is not None and len(win.session.tracks) == 4 and win.displayed_video >= 0)
    wait_for(qapp, lambda: not win.loader.isRunning())
    assert not errors, errors
    # Controlled timer ticks allow deterministic playback assertions.
    win.timer.stop()
    yield qapp, win, errors
    win.close()
    qapp.processEvents()
    QMessageBox.warning = original_warning


@pytest.fixture
def player(window):
    qapp, win, errors = window
    win.pause()
    win._exact_sample = None
    for track in win.session.tracks:
        track.offset_us = 0
    win.active_device.setCurrentIndex(0)
    win.frame_spin.setValue(1)
    win.seek_selected_sample()
    wait_for(qapp, lambda: win.displayed_video == 0)
    return qapp, win, errors


def test_real_recording_has_four_tracks_and_exact_unix_timestamp(player):
    qapp, win, errors = player
    assert len(win.source.frames) == 3600
    assert win.source.missing_count == 10
    assert [len(track) for track in win.session.tracks[:4]] == [3600, 60392, 60392, 11965]
    assert win.current_us == 1796190447853256
    assert win.video_timestamp.text() == '1796190447853256 μs'
    assert not errors


def test_seek_and_step_by_sensor_sample_keeps_exact_device_time(player):
    qapp, win, _ = player
    win.active_device.setCurrentIndex(1)
    win.frame_spin.setValue(1001)
    win.seek_selected_sample()
    sensor = win.session.tracks[1]
    assert win.current_us == sensor.timestamps_us[1000]
    target_video = win.session.tracks[0].nearest(win.current_us).index
    wait_for(qapp, lambda: win.displayed_video == target_video)
    snapshot = win.position_snapshot()
    assert snapshot['devices'][1]['sample_number'] == 1001
    assert snapshot['devices'][1]['delta_us'] == 0
    assert snapshot['devices'][0]['sample_number'] == target_video + 1
    assert str(win.source.frames[target_video].timestamp_us) in win.video_timestamp.text()
    win.step(1)
    assert win.current_us == sensor.timestamps_us[1001]
    assert win.frame_spin.value() == 1002
    assert not win.playing


def test_missing_timestamp_is_never_presented_as_original_unix_time(player):
    qapp, win, _ = player
    win.frame_spin.setValue(342)
    win.seek_selected_sample()
    wait_for(qapp, lambda: win.displayed_video == 341)
    assert '缺失' in win.video_timestamp.text()
    assert '估算' in win.video_date.text()
    assert '缺失' in win.devices.item(0, 2).text()
    assert win.devices.item(0, 4).text() == '估算'
    video = win.position_snapshot()['devices'][0]
    assert video['raw_timestamp_us'] is None
    assert video['estimated'] is True
    assert video['aligned_timestamp_us'] == win.current_us
    win.step(1)
    wait_for(qapp, lambda: win.displayed_video == 342)
    assert '缺失' in win.video_timestamp.text()


def test_playback_crosses_selected_frame_without_a_scheduled_pause(player):
    qapp, win, _ = player
    win.active_device.setCurrentIndex(1)
    win.frame_spin.setValue(995)
    win.seek_selected_sample()
    # Changing the destination editor alone must never arm a later pause.
    win.frame_spin.setValue(1001)
    target = win.session.tracks[1].timestamps_us[1000]
    win.play()
    win.last_tick_ns = time.monotonic_ns() - 100_000_000
    win._tick()
    assert win.playing
    assert win.current_us > target
    assert not hasattr(win, 'stop_target')
    assert not hasattr(win, 'arm_stop')
    win.pause()

def test_offset_changes_aligned_time_without_changing_raw_sensor_time(player):
    qapp, win, _ = player
    win.active_device.setCurrentIndex(1)
    win.offset_spin.setValue(12.345)
    win.apply_offset()
    sensor = win.session.tracks[1]
    assert sensor.offset_us == 12345
    win.frame_spin.setValue(1001)
    win.seek_selected_sample()
    assert win.current_us == sensor.timestamps_us[1000] + 12345
    sample = win.position_snapshot()['devices'][1]
    assert sample['raw_timestamp_us'] == sensor.timestamps_us[1000]
    assert sample['aligned_timestamp_us'] == win.current_us
    assert sample['offset_us'] == 12345
    assert sample['delta_us'] == 0


def test_import_100hz_csv_and_select_duplicate_timestamp_sample(player, tmp_path):
    qapp, win, errors = player
    stamp = win.source.timestamps_us[100]
    path = tmp_path / 'palm_100hz.csv'
    path.write_text('timestamp_us,palm_0,palm_1\n'
                    f'{stamp},1.2,2.3\n'
                    f'{stamp+10000},1.3,2.4\n'
                    f'{stamp+10000},9.9,8.8\n'
                    f'{stamp+20000},1.4,2.5\n')
    count = len(win.session.tracks)
    win._start_loader(player_app.LoadWorker(csv_specs=[(str(path), {})]))
    wait_for(qapp, lambda: len(win.session.tracks) == count + 1)
    wait_for(qapp, lambda: not win.loader.isRunning())
    win.active_device.setCurrentIndex(count)
    win.frame_spin.setValue(3)
    win.seek_selected_sample()
    assert win.current_us == stamp + 10000
    match = win._match(count)
    assert match.index == 2
    assert match.row['palm_0'] == '9.9'
    assert win.position_snapshot()['devices'][count]['sample_number'] == 3
    assert not errors


def test_manual_pause_refreshes_clock_and_matching_samples(player):
    qapp, win, _ = player
    win.play()
    win.last_tick_ns = time.monotonic_ns() - 17_000_000
    # Force this tick to advance the clock without reaching the ~30ms UI refresh.
    win._last_ui_ns = time.monotonic_ns()
    win._tick()
    win.pause()
    assert win.master_timestamp.text() == f'{win.current_us} μs'
    assert not win.playing


def test_glovestudio_import_frame_number_and_all_210_palm_cells(player, tmp_path):
    import csv
    import json
    from glove import BACK_CHANNELS, PALM_CHANNELS
    from PyQt6.QtWidgets import QTabWidget
    from widgets import numeric_columns

    qapp, win, errors = player
    stamp = win.source.timestamps_us[100]
    path = tmp_path / 'synthetic_glovestudio.csv'
    columns = ['timestamp_s', 'timestamp_unix_s', 'device_timestamp_ns',
               'device_time_quality', 'host_time_sync_json', 'handedness',
               'frame_number', 'simulation'] + BACK_CHANNELS + PALM_CHANNELS
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for index, frame_number in enumerate([200, 204, 206]):
            t = stamp + index * 10000
            row = dict(timestamp_s=f'123.{index*10000:06d}',
                       timestamp_unix_s=f'{t//1000000}.{t%1000000:06d}',
                       device_timestamp_ns=t*1000+7, device_time_quality=1,
                       host_time_sync_json=json.dumps({'valid': True}),
                       handedness=2, frame_number=frame_number, simulation=1)
            row.update({name: i + index*100 for i, name in enumerate(BACK_CHANNELS)})
            row.update({name: i + index*100 for i, name in enumerate(PALM_CHANNELS)})
            writer.writerow(row)
    count = len(win.session.tracks)
    win._start_loader(player_app.LoadWorker(glove_paths=[str(path)]))
    wait_for(qapp, lambda: len(win.session.tracks) == count + 2)
    wait_for(qapp, lambda: not win.loader.isRunning())
    back, palm = win.session.tracks[-2:]
    assert len(numeric_columns(back)) == 12
    assert len(numeric_columns(palm)) == 210
    win.active_device.setCurrentIndex(count + 1)
    win.source_id_edit.setText('204')
    win.seek_source_id()
    assert win.frame_spin.value() == 2
    assert win.current_us == stamp + 10000
    assert win._match(count + 1).sample_id == '204'
    assert '设备采集' in win.detail_timestamp.text()
    tabs = win.findChildren(QTabWidget)[0]
    tabs.setCurrentIndex(tabs.indexOf(win.grid))
    wait_for(qapp, lambda: len(win.grid._cells) == 210)
    last_rect, last_key, last_value = win.grid._cells[-1]
    assert last_key == 'palm_209'
    assert last_value == '309'
    assert last_rect.bottom() <= win.grid.height()
    assert last_rect.right() <= win.grid.width()
    tabs.setCurrentIndex(tabs.indexOf(win.plot))
    assert not errors


def test_glovestudio_monotonic_dialog_requires_explicit_integer_anchor(player, tmp_path):
    import csv
    from glove import BACK_CHANNELS, PALM_CHANNELS
    qapp, win, _ = player
    path = tmp_path / 'synthetic_old_glove.csv'
    columns = ['timestamp_s', 'handedness', 'frame_number'] + BACK_CHANNELS + PALM_CHANNELS
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerow(dict(timestamp_s='100.000000001', handedness=1,
                             frame_number=300, **{name: 0 for name in BACK_CHANNELS+PALM_CHANNELS}))
    dialog = player_app.GloveDialog(path, win.current_us, win)
    assert dialog.clock.currentData() == 'monotonic'
    assert dialog.anchor_time.isEnabled()
    dialog.anchor_time.setText('1796190447853257')
    dialog.anchor_frame.setValue(1)
    assert dialog.options() == dict(clock='monotonic', anchor_unix_us=1796190447853257,
                                   anchor_sample_index=0)
    dialog.close()


def test_pending_video_decode_keeps_image_timestamp_and_snapshot_consistent(player, monkeypatch):
    qapp, win, _ = player
    shown = win.displayed_video
    shown_timestamp = win.source.frames[shown].timestamp_us
    requested = 200
    requests = []
    # Hold the worker request so the pre-decode state is observable without races.
    with monkeypatch.context() as patch:
        patch.setattr(win.decoder, 'request', lambda index, generation: requests.append((index, generation)))
        win.frame_spin.setValue(requested + 1)
        win.seek_selected_sample()
        assert requests[-1][0] == requested
        assert win.current_us == win.source.timestamps_us[requested]
        assert win.displayed_video == shown
        assert win.video_timestamp.text() == f'{shown_timestamp} μs'
        assert win._match(0).index == shown
        snapshot = win.position_snapshot()
        assert snapshot['video_decode_pending'] is True
        assert snapshot['devices'][0]['sample_number'] == shown + 1
        assert snapshot['devices'][0]['raw_timestamp_us'] == shown_timestamp
        assert win.devices.item(0, 1).text() == f'{shown+1:,}'
    win.decoder.request(requested, win.generation)
    wait_for(qapp, lambda: win.displayed_video == requested)
    assert win.video_timestamp.text() == f'{win.source.frames[requested].timestamp_us} μs'
    assert win.position_snapshot()['video_decode_pending'] is False


def test_glovestudio_back_and_palm_offset_are_linked_only_within_same_hand(player):
    from timeline import Track
    qapp, win, _ = player
    stamp = win.source.timestamps_us[100]
    tracks = []
    for name, hand, source in [('back', '2', 'session_a'), ('palm', '2', 'session_a'),
                               ('other_hand', '1', 'session_a'), ('other_file', '2', 'session_b')]:
        tracks.append(Track(name, [stamp, stamp + 10000], source=source,
                            metadata={'glovestudio': True, 'handedness': hand, 'needs_anchor': True}))
    original_count = len(win.session.tracks)
    win.session.tracks.extend(tracks)
    try:
        win._set_track_offset(tracks[0], 12345, manual_anchor=True)
        assert [track.offset_us for track in tracks] == [12345, 12345, 0, 0]
        assert tracks[0].metadata['needs_anchor'] is False
        assert tracks[1].metadata['needs_anchor'] is False
        assert tracks[2].metadata['needs_anchor'] is True
        assert tracks[3].metadata['needs_anchor'] is True
        # Editing the palm clock must update the back clock in the other direction.
        win._set_track_offset(tracks[1], -700)
        assert [track.offset_us for track in tracks] == [-700, -700, 0, 0]
    finally:
        del win.session.tracks[original_count:]


def test_load_worker_rejects_nonmonotonic_video_without_reordering(player, monkeypatch):
    qapp, win, _ = player
    created = []

    class NonmonotonicSource:
        def __init__(self, path, **options):
            self.nonmonotonic_count = 1
            self.timestamps_us = [1796190447860000, 1796190447850000]
            self.closed = False
            created.append(self)

        def close(self):
            self.closed = True

    monkeypatch.setattr(player_app, 'MjpegSource', NonmonotonicSource)
    worker = player_app.LoadWorker(video_path='/not-read/nonmonotonic.mjpeg')
    failures, loaded = [], []
    worker.failed.connect(failures.append)
    worker.loaded.connect(lambda *args: loaded.append(args))
    worker.run()
    assert len(failures) == 1 and '倒退' in failures[0]
    assert not loaded
    assert created[0].closed
    assert created[0].timestamps_us == [1796190447860000, 1796190447850000]


def test_full_epoch_offset_keeps_integer_microseconds_and_rejects_extra_decimals(player):
    from decimal import Decimal
    qapp, win, _ = player
    win.active_device.setCurrentIndex(1)
    track = win.session.tracks[1]
    epoch_offset_us = 1796190447853257
    try:
        win.offset_spin.set_us(epoch_offset_us)
        assert win.offset_spin.text() == '1796190447853.257'
        assert win.offset_spin.value() * 1000 == Decimal(epoch_offset_us)
        win.apply_offset()
        assert track.offset_us == epoch_offset_us
        assert isinstance(track.offset_us, int)
        # Re-selecting the device must also preserve the full epoch-sized offset.
        win._active_changed()
        assert win.offset_spin.value() * 1000 == Decimal(epoch_offset_us)
        win.apply_offset()
        assert track.offset_us == epoch_offset_us
        win.offset_spin.setText('1796190447853.2571')
        win.apply_offset()
        assert track.offset_us == epoch_offset_us
        assert '最多保留三位小数' in win.statusBar().currentMessage()
    finally:
        win._set_track_offset(track, 0)
        win.offset_spin.set_us(0)
        win._exact_sample = None
        win.set_current(win.source.timestamps_us[0], exact=True)
