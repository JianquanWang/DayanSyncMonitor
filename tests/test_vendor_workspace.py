"""Synthetic-only checks for shared gloves and isolated Ego vendor state."""
import os
from pathlib import Path
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtWidgets import QApplication, QPushButton
from vendor_workspace import VendorWorkspace
from timeline import Track


@pytest.fixture
def workspace():
    app = QApplication.instance() or QApplication([])
    win = VendorWorkspace()
    yield app, win
    win.close()
    app.processEvents()


def glove():
    return Track('Dayan 左手 · 手背12路', [1796190447853256, 1796190447863256],
                 source='synthetic-L.csv', kind='glove_back',
                 metadata={'glovestudio': True, 'handedness': 1})


def test_configured_vendor_page_has_no_user_vendor_creation_button(workspace):
    _, win = workspace
    assert win.vendor_tabs.count() == 1
    assert win.current_page.file_format == 'yctc_mjpeg'
    assert not any('添加' in button.text() and '厂商' in button.text()
                   for button in win.findChildren(QPushButton))


def test_shared_hand_offset_pauses_and_exports_linked_tracks_consistently(workspace):
    _, win = workspace
    first = win.current_page
    second = win.add_vendor('测试厂商')
    raw = [1796190447853256, 1796190447863256]
    back = Track('左手手背', raw[:], source='shared.csv', kind='glove_back',
                 metadata={'glovestudio': True, 'handedness': 1})
    palm = Track('左手掌心', raw[:], source='shared.csv', kind='glove_palm',
                 metadata={'glovestudio': True, 'handedness': 1})
    right = Track('右手手背', raw[:], source='shared.csv', kind='glove_back',
                  metadata={'glovestudio': True, 'handedness': 2})
    win.update_shared([back, palm, right])
    for page in win.pages:
        page.timer.stop()
    first.active_device.setCurrentIndex(0)
    first.play()
    assert first.playing
    first.offset_spin.set_us(1234)
    first.apply_offset()
    assert not first.playing
    assert [track.offset_us for track in win.shared_gloves] == [1234, 1234, 0]

    for page in (first, second):
        snapshot = page.position_snapshot()
        for device, expected in zip(snapshot['devices'], (1234, 1234, 0)):
            assert device['offset_us'] == expected
            assert device['aligned_timestamp_us'] == device['raw_timestamp_us'] + expected
        assert [track.timestamps_us for track in page.session.tracks] == [raw, raw, raw]

    # Editing the shared palm from the other vendor must update only that hand,
    # including exports from the original page.
    second.active_device.setCurrentIndex(1)
    second.offset_spin.set_us(-7654)
    second.apply_offset()
    for page in (first, second):
        assert [device['offset_us'] for device in page.position_snapshot()['devices']] == [-7654, -7654, 0]
        assert [track.timestamps_us for track in page.session.tracks] == [raw, raw, raw]
    win.vendor_tabs.setCurrentWidget(first)
    assert first.offset_spin.value() * 1000 == -7654


def test_shared_hand_import_once_across_independent_ego_pages(workspace):
    _, win = workspace
    deyi = win.current_page
    other = win.add_vendor('其他厂商')
    hand = glove()
    ego_a = Track('得一 IMU', [1796190447853256], source='a.csv')
    ego_b = Track('其他 IMU', [1796190447853256], source='b.csv')
    deyi._loaded(None, [ego_a, hand], [], False)
    other._loaded(None, [ego_b], [], False)
    assert len(win.shared_gloves) == 1
    assert any(t is hand for t in deyi.session.tracks)
    assert any(t is hand for t in other.session.tracks)
    assert ego_a not in other.session.tracks
    assert ego_b not in deyi.session.tracks
    ego_a.offset_us = 100
    ego_b.offset_us = -200
    assert ego_a.offset_us == 100 and ego_b.offset_us == -200
    deyi._set_track_offset(hand, 42)
    assert next(t for t in other.session.tracks if t is hand).offset_us == 42
    replacement = glove()
    other._loaded(None, [replacement], [], False)
    assert len(win.shared_gloves) == 1
    for page in win.pages:
        assert sum(t.metadata.get('glovestudio', False) for t in page.session.tracks) == 1
        assert any(t is replacement for t in page.session.tracks)
    assert deyi.position_snapshot()['ego_vendor'] == '得一 · Ego'
    assert other.position_snapshot()['ego_vendor'] == '其他厂商'


def test_video_replacement_keeps_shared_gloves_and_other_page_recording(workspace, tmp_path):
    from test_portable import _encoded_frame, _wait_for, BASE
    app, win = workspace
    first = win.current_page
    second = win.add_vendor('兼容格式厂商', 'yctc_mjpeg')
    hand = glove()
    win.update_shared([hand])
    a = tmp_path/'a.mjpeg'
    b = tmp_path/'b.mjpeg'
    a.write_bytes(_encoded_frame(BASE, 'red'))
    b.write_bytes(_encoded_frame(BASE+1000, 'blue'))
    first.load_recording(a)
    _wait_for(app, lambda: first.source is not None and first.displayed_video == 0)
    first_source = first.source
    first.clock_compensation_enabled = False
    second.load_recording(b)
    _wait_for(app, lambda: second.source is not None and second.displayed_video == 0)
    assert first.source is first_source
    assert first.source.path == a
    assert second.source.path == b
    assert all(any(t is hand for t in page.session.tracks) for page in win.pages)
    win.vendor_tabs.setCurrentWidget(first)
    first.play()
    win.vendor_tabs.setCurrentWidget(second)
    assert not first.playing
    assert not first.timer.isActive()
    assert second.timer.isActive()
    win.clear_shared()
    assert first.source is first_source
    assert not any(t.metadata.get('glovestudio') for page in win.pages for t in page.session.tracks)
    win.close()
    assert first_source._file is None


def test_unknown_vendor_does_not_guess_video_format(workspace, tmp_path):
    _, win = workspace
    page = win.add_vendor('待接入设备')
    with pytest.raises(ValueError, match='没有视频适配器'):
        page.load_recording(tmp_path/'unknown.mjpeg')
    assert page.open_button.isHidden()
    assert '尚未接入' in page.video_warning.text()
    with pytest.raises(ValueError):
        win.add_vendor(' ', 'csv')
    with pytest.raises(ValueError):
        win.add_vendor('未知格式', 'mp4_guess')
