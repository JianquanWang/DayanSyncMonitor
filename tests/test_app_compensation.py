"""Camera clock correction must affect playback, displayed time and exports together."""
import json
from decimal import Decimal
import os
from pathlib import Path
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from app import MainWindow
from clock_compensation import SyncLog
from test_portable import BASE, _encoded_frame, _wait_for


def write_log(path, errors=None, points=None):
    errors = errors or ['-100.4', '-633.2', '79.0', '-90']
    points = points or [-10_000, 10_000, 30_000, 60_000]
    path.write_text('\n'.join(json.dumps(dict(index=i+1, written_system_time_us=BASE+t,
        clock_error_us=float(error), read_rtt_us=350.2, mapper_healthy=True,
        compensation_us=860)) for i, (t, error) in enumerate(zip(points, errors))), encoding='utf-8')
    return SyncLog.load(path)


@pytest.fixture
def player(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    folder = tmp_path / '采集 数据'
    folder.mkdir()
    video = folder / 'capture.mjpeg'
    video.write_bytes(b''.join(_encoded_frame(BASE+i*10_000, 'blue') for i in range(6)))
    (folder / 'imu.csv').write_text('pts_us,x,y,z\n' + ''.join(f'{BASE+i*1000},1,2,3\n' for i in range(101)))
    log = write_log(folder / 'sync.json')
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: warnings.append(args[-1]))
    window = MainWindow()
    window.load_recording(video)
    _wait_for(app, lambda: window.displayed_video == 0 and not window.loader.isRunning())
    window.timer.stop()
    yield app, window, log, warnings
    window.close()
    app.processEvents()


def test_apply_preserves_source_and_uses_piecewise_corrected_camera_clock(player):
    app, window, log, warnings = player
    raw = window.source.timestamps_us[:]
    sensor = window.session.tracks[1]
    sensor_raw = sensor.timestamps_us[:]
    window.configure_sync_compensation(log, log.sessions[0], True)
    _wait_for(app, lambda: window.displayed_video == 0)
    assert window.session.tracks[0].sample_corrections_us == [100, 633, 633, -79, -79, -79]
    assert window.current_us == BASE + 100
    assert window.source.timestamps_us == raw
    assert window.session.tracks[0].timestamps_us == raw
    assert sensor.timestamps_us == sensor_raw and not sensor.sample_corrections_us
    assert window.video_timestamp.text() == f'{BASE} μs'
    assert str(BASE+100) in window.video_aligned_timestamp.text()
    window.frame_spin.setValue(3)
    window.seek_selected_sample()
    _wait_for(app, lambda: window.displayed_video == 2)
    assert window.current_us == BASE + 20_000 + 633
    snapshot = window.position_snapshot()
    frame = snapshot['devices'][0]
    assert frame['raw_timestamp_us'] == BASE+20_000
    assert frame['aligned_timestamp_us'] == window.current_us
    assert frame['log_compensation']['clock_error_us'] == '-633.2'
    assert frame['log_compensation']['applied_correction_us'] == 633
    assert frame['log_compensation']['probe_index'] == 2
    assert 'log_compensation' not in snapshot['devices'][1]
    assert not warnings


def test_manual_offset_composes_with_log_correction_and_preserves_frame(player):
    app, window, log, _ = player
    window.configure_sync_compensation(log, log.sessions[0], True)
    window.offset_spin.set_us(5000)
    window.apply_offset()
    window.frame_spin.setValue(3)
    window.seek_selected_sample()
    _wait_for(app, lambda: window.displayed_video == 2)
    assert window.current_us == BASE+20_000+633+5000
    assert window.position_snapshot()['devices'][0]['offset_us'] == 5000
    assert str(BASE+20_000+633+5000) in window.video_aligned_timestamp.text()
    assert f'拍屏对照  {(BASE+20_000+633+5000)//1000} ms' in window.video_aligned_timestamp.text()
    assert format(Decimal(BASE+20_000+633+5000)/1000, '.3f')+' ms' in window.video_aligned_timestamp.toolTip()
    assert '日志补偿 +633 μs' in window.video_correction.text()
    assert '人工偏移 +5000 μs（+5.000 ms）' in window.video_correction.text()
    assert not hasattr(window, 'anchor_selected')


def test_disable_keeps_displayed_frame_and_manual_offset(player):
    app, window, log, _ = player
    window.configure_sync_compensation(log, log.sessions[0], True)
    window.session.tracks[0].offset_us = 5000
    window.frame_spin.setValue(3)
    window.seek_selected_sample()
    _wait_for(app, lambda: window.displayed_video == 2)
    window.configure_sync_compensation(log, log.sessions[0], False)
    assert window.current_us == BASE+20_000+5000
    assert window._exact_sample == (0, 2)
    assert not window.session.tracks[0].sample_corrections_us
    assert not window.video_aligned_timestamp.isHidden()
    assert str(BASE+20_000+5000) in window.video_aligned_timestamp.text()
    assert '日志补偿 +0 μs（未启用）' in window.video_correction.text()
    assert 'log_compensation' not in window.position_snapshot()['devices'][0]


def test_basis_change_and_normal_frame_seek_keep_corrected_exact_frame(player):
    app, window, log, _ = player
    window.configure_sync_compensation(log, log.sessions[0], True)
    window.frame_spin.setValue(4)
    window.seek_selected_sample()
    _wait_for(app, lambda: window.displayed_video == 3)
    window.basis.setCurrentIndex(2)
    assert window.source.timestamp_field == 'left_start_line_rx_pts_us'
    assert window.session.tracks[0].sample(0).aligned_us == BASE+100
    assert not window.playing
    assert window.current_us == BASE+30_000-79
    assert window._exact_sample == (0, 3)
    assert window.position_snapshot()['devices'][0]['delta_us'] == 0

def test_incomplete_or_reversed_compensation_preserves_previous_state(player, tmp_path):
    app, window, log, _ = player
    window.configure_sync_compensation(log, log.sessions[0], True)
    previous = window.session.tracks[0].aligned_timestamps_us[:]
    incomplete = write_log(tmp_path / 'short.json', points=[20_000, 30_000, 40_000, 60_000])
    with pytest.raises(ValueError, match='覆盖'):
        window.configure_sync_compensation(incomplete, incomplete.sessions[0], True)
    reverse = write_log(tmp_path / 'reverse.json', errors=['0', '50000', '0', '0'])
    with pytest.raises(ValueError, match='倒退'):
        window.configure_sync_compensation(reverse, reverse.sessions[0], True)
    assert window.clock_log is log
    assert window.clock_compensation_enabled
    assert window.session.tracks[0].aligned_timestamps_us == previous


def test_loading_another_recording_clears_log_and_corrections(player, tmp_path):
    app, window, log, _ = player
    window.configure_sync_compensation(log, log.sessions[0], True)
    other = tmp_path / 'other.mjpeg'
    other.write_bytes(_encoded_frame(BASE+1_000_000, 'red'))
    window.load_recording(other, auto_sensors=False)
    _wait_for(app, lambda: window.source.path == other and window.displayed_video == 0 and not window.loader.isRunning())
    assert not window.clock_compensation_enabled
    assert window.clock_log is None and window.clock_run is None
    assert not window.session.tracks[0].sample_corrections_us
    assert window.current_us == BASE+1_000_000


def test_timeline_missing_frame_markers_follow_selected_timestamp_field(player):
    app, window, _, _ = player
    window.source.frames[0].metadata['pwm_rise_pts_us'] = 0
    window.basis.setCurrentIndex(window.basis.findData('pwm_rise_pts_us'))
    assert window.source.frames[0].timestamp_us is None
    assert window.session.tracks[0].metadata['estimated_frame_indices'] == [0]
    assert window.timeline._estimated_indices[0] == [0]
    window.basis.setCurrentIndex(window.basis.findData('left_exposure_start_pts_us'))
    assert window.session.tracks[0].metadata['estimated_frame_indices'] == []
    assert window.timeline._estimated_indices[0] == []


@pytest.mark.parametrize('offset_us', [123456, -123456])
def test_manual_only_alignment_is_always_visible_and_keeps_current_image(player, offset_us):
    app, window, log, _ = player
    window.frame_spin.setValue(3)
    window.seek_selected_sample()
    _wait_for(app, lambda: window.displayed_video == 2)
    original = window.source.frames[2].timestamp_us
    window.offset_spin.set_us(offset_us)
    window.apply_offset()
    _wait_for(app, lambda: window.displayed_video == 2)
    assert window.displayed_video == 2
    assert window.current_us == original+offset_us
    assert window.video_timestamp.text() == f'{original} μs'
    assert str(original+offset_us) + ' μs' in window.video_aligned_timestamp.text()
    assert f'拍屏对照  {(original+offset_us)//1000} ms' in window.video_aligned_timestamp.text()
    assert format(Decimal(original+offset_us)/1000, '.3f')+' ms' in window.video_aligned_timestamp.toolTip()
    assert not window.video_aligned_timestamp.isHidden()
    assert not window.video_correction.isHidden()
    assert f'人工偏移 {offset_us:+d} μs' in window.video_correction.text()
    assert window.position_snapshot()['devices'][0]['aligned_timestamp_us'] == original+offset_us
    assert '人工偏移 (ms)' in window.offset_label.text()
    assert window.session.tracks[0].name in window.offset_label.text()


def test_removed_anchor_and_scheduled_pause_controls_are_absent(player):
    from PyQt6.QtWidgets import QPushButton
    _, window, _, _ = player
    captions = [button.text() for button in window.findChildren(QPushButton)]
    assert '以此设备帧对齐当前时间' not in captions
    assert '到此帧暂停' not in captions
    assert '清除暂停点' not in captions
    assert '跳转并暂停' in captions
    assert not hasattr(window, 'anchor_selected')
    assert not hasattr(window, 'stop_target')
    assert not hasattr(window, 'arm_stop')
    assert not hasattr(window, 'clear_stop')


def test_timeline_cursor_preserves_zoom_and_frame_click_keeps_exact_sample(player):
    app, window, _, _ = player
    window.timeline.set_visible_range(BASE+5_000, BASE+35_000)
    visible = window.timeline.visible_range
    window.set_current(BASE+20_000, exact=True)
    _wait_for(app, lambda: window.displayed_video == 2)
    assert window.timeline.visible_range == visible
    window._timeline_frame_seek(1, 17)
    assert window.active_device.currentIndex() == 1
    assert window._exact_sample == (1, 17)
    assert window.current_us == BASE+17_000
    assert not window.playing
    assert window.timeline.visible_range == visible


def test_reset_manual_relative_anchor_preserves_unix_playhead(player):
    from timeline import Track
    app, window, _, _ = player
    relative = Track('相对设备', [0, 20_000], metadata={'clock_domain': 'relative', 'needs_anchor': True})
    window._loaded(None, [relative], [], replacing=False)
    window.active_device.setCurrentIndex(len(window.session.tracks)-1)
    window.offset_spin.set_us(BASE)
    window.apply_offset()
    assert relative.metadata['needs_anchor'] is False
    assert relative.metadata['manual_anchor'] is True
    anchored_time = window.current_us
    assert anchored_time >= BASE
    window.offset_spin.set_us(0)
    window.apply_offset()
    assert relative.offset_us == 0
    assert relative.metadata['needs_anchor'] is True
    assert 'manual_anchor' not in relative.metadata
    assert window.current_us == anchored_time
    assert window._exact_sample is None


def test_reset_manual_offset_preserves_explicit_import_anchor(player):
    from timeline import Track
    _, window, _, _ = player
    anchored = Track('导入时指定Unix锚点', [BASE, BASE+10_000],
                     metadata={'clock_domain': 'unix', 'needs_anchor': False, 'anchor_unix_us': BASE})
    window._loaded(None, [anchored], [], replacing=False)
    window.active_device.setCurrentIndex(len(window.session.tracks)-1)
    window.offset_spin.set_us(5000)
    window.apply_offset()
    window.offset_spin.set_us(0)
    window.apply_offset()
    assert anchored.metadata['needs_anchor'] is False
    assert anchored.metadata['anchor_unix_us'] == BASE
