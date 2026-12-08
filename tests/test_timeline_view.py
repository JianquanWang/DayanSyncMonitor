"""Synthetic timeline interaction; no camera or physical timing claim."""
from __future__ import annotations

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu

from timeline import Track
from timeline_view import TimelineView

EPOCH = 1_796_190_451_862_419


@pytest.fixture
def view():
    application = QApplication.instance() or QApplication([])
    widget = TimelineView()
    widget.resize(900, 190)
    widget.show()
    application.processEvents()
    yield widget
    widget.close()
    application.processEvents()


def point(widget, track_index, us):
    return QPoint(round(widget.time_to_x(us)), round(widget.row_rect(track_index).center().y()))


def test_wheel_zoom_keeps_cursor_epoch_anchor_and_fit_restores_extent(view):
    view.set_tracks([Track('camera', [EPOCH, EPOCH + 2_000_000])])
    fitted = view.visible_range
    anchor = QPointF(view.plot_rect().left() + view.plot_rect().width() * .37, view.row_rect(0).center().y())
    before = view.x_to_time(anchor.x())
    wheel = QWheelEvent(anchor, anchor, QPoint(), QPoint(0, 120),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(view, wheel)
    assert view.visible_range[1] - view.visible_range[0] < fitted[1] - fitted[0]
    assert abs(view.x_to_time(anchor.x()) - before) <= 1
    view.fit_all()
    assert view.visible_range == fitted


def test_empty_click_preserves_64bit_unix_us_signal(view):
    view.set_tracks([Track('camera', [EPOCH, EPOCH + 1000])])
    view.set_visible_range(EPOCH, EPOCH + 1000)
    requested = []
    view.seekRequested.connect(requested.append)
    position = point(view, 0, EPOCH + 500)
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=position)
    assert requested == [view.x_to_time(position.x())]
    assert type(requested[0]) is int
    assert requested[0] > 2 ** 31
    assert abs(requested[0] - (EPOCH + 500)) <= 1


def test_exact_row_frame_selection_uses_log_and_manual_correction(view):
    first = Track('camera', [EPOCH, EPOCH + 1000], offset_us=45, sample_corrections_us=[20, 30])
    second = Track('glove', [EPOCH + 100, EPOCH + 1500], offset_us=-10)
    view.set_tracks([first, second])
    view.set_visible_range(EPOCH, EPOCH + 2000)
    assert first.aligned_timestamps_us == [EPOCH + 65, EPOCH + 1075]
    assert view.frame_candidates(0, view.time_to_x(EPOCH + 65)) == range(0, 1)
    requested = []
    view.frameRequested.connect(lambda track, sample: requested.append((track, sample)))
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point(view, 0, EPOCH + 65))
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point(view, 1, EPOCH + 1490))
    assert requested == [(0, 0), (1, 1)]
    assert view.track_color(0) != view.track_color(1)


def test_duplicate_timestamps_allow_selecting_specific_source_frame(view, monkeypatch):
    view.set_tracks([Track('camera', [EPOCH, EPOCH, EPOCH + 1000], sample_ids=['a', 'b', 'c'])])
    view.set_visible_range(EPOCH - 100, EPOCH + 1100)
    requested = []
    view.frameRequested.connect(lambda track, sample: requested.append((track, sample)))
    assert view.frame_candidates(0, view.time_to_x(EPOCH)) == range(0, 2)

    def select_second(menu, _position):
        actions = menu.actions()
        assert 'b' in actions[1].text()
        actions[1].trigger()

    monkeypatch.setattr(QMenu, 'exec', select_second)
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point(view, 0, EPOCH))
    assert requested == [(0, 1)]


def test_render_marker_work_is_bounded_by_screen_width(view):
    class CountingList(list):
        reads = 0
        def __getitem__(self, index):
            self.reads += 1
            return super().__getitem__(index)

    track = Track('100 Hz', list(range(200_000)))
    track.timestamps_us = CountingList(track.timestamps_us)
    view.set_tracks([track])
    view.set_visible_range(0, 200_000)
    track.aligned_timestamps_us  # Initialize the axis validation cache first.
    track.timestamps_us.reads = 0
    markers = view.visible_points(0)
    width = int(view.plot_rect().width())
    assert len(markers) <= width + 1
    assert track.timestamps_us.reads < width * 40
    assert sum(marker.count for marker in markers) == len(track)
    view.set_visible_range(50_000, 50_100)
    markers = view.visible_points(0)
    assert all(50_000 <= track.timestamps_us[marker.sample_index] <= 50_100 for marker in markers)


def test_unanchored_relative_row_does_not_stretch_unix_axis(view):
    relative = Track('not anchored', [0, 10_000_000], metadata={'needs_anchor': True})
    camera = Track('camera', [EPOCH, EPOCH + 1_000_000])
    view.set_tracks([relative, camera])
    assert view.visible_range[0] > EPOCH - 100_000
    assert view.visible_points(0) == []
    assert not view.frame_candidates(0, view.plot_rect().center().x())
    assert view.visible_points(1)
    view.set_tracks([relative], reset_view=True)
    assert view.visible_range[0] < 0 < view.visible_range[1]
    assert view.visible_points(0)
    assert view._relative_axis


def test_selecting_device_keeps_its_row_visible_without_changing_time_window(view):
    view.set_tracks([Track(f'sensor {i}', [EPOCH, EPOCH + 1000]) for i in range(10)])
    window = view.visible_range
    view.set_active_track(9)
    assert view._scroll.value() <= 9 < view._scroll.value() + view._scroll.pageStep()
    assert view.visible_range == window
    view.set_active_track(0)
    assert view._scroll.value() == 0


def test_pan_shift_region_zoom_and_view_preservation(view):
    track = Track('camera', [EPOCH, EPOCH + 1_000_000])
    view.set_tracks([track])
    view.set_visible_range(EPOCH, EPOCH + 1_000_000)
    original = view.visible_range
    center = point(view, 0, EPOCH + 500_000)
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=center)
    QTest.mouseMove(view, center + QPoint(50, 0))
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=center + QPoint(50, 0))
    assert view.visible_range[0] < original[0]
    panned = view.visible_range
    view.set_tracks([track])
    assert view.visible_range == panned
    left = QPoint(round(view.plot_rect().left() + 100), center.y())
    right = QPoint(round(view.plot_rect().right() - 100), center.y())
    QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pos=left)
    QTest.mouseMove(view, right)
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pos=right)
    assert view.visible_range[1] - view.visible_range[0] < panned[1] - panned[0]


def test_extreme_zoom_out_has_bounded_span_and_out_of_datetime_axis_paints(view):
    view.set_tracks([Track('camera', [EPOCH, EPOCH + 10])])
    for _ in range(100):
        view.zoom_out()
    assert view.visible_range[1] - view.visible_range[0] <= view._MAX_SPAN_US
    view.set_visible_range(10 ** 25, 10 ** 25 + 1_000_000)
    assert not view.grab().isNull()
    assert view.visible_points(0) == []


def drag_row(view, source, destination, *, in_plot=False):
    x = round(view.plot_rect().center().x()) if in_plot else 50
    start = QPoint(x, round(view.row_rect(source).center().y()))
    end = QPoint(x, round(view.row_rect(destination).center().y()))
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view, end)
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=end)


@pytest.mark.parametrize('in_plot', [False, True])
def test_vertical_drag_reorders_rows_without_changing_source_selection_or_time(view, in_plot):
    tracks = [Track(name, [EPOCH, EPOCH + 1000]) for name in ('camera', 'left', 'right')]
    view.set_tracks(tracks)
    view.set_visible_range(EPOCH, EPOCH + 2000)
    view.set_active_track(0)
    requested, seeks = [], []
    view.frameRequested.connect(lambda source, sample: requested.append((source, sample)))
    view.seekRequested.connect(seeks.append)
    window = view.visible_range
    colors = [view.track_color(i).name() for i in range(3)]
    drag_row(view, 0, 2, in_plot=in_plot)
    assert view.display_order == (1, 2, 0)
    assert view.visible_range == window
    assert requested == seeks == []
    assert view._active == 0
    assert view.row_rect(1).top() < view.row_rect(2).top() < view.row_rect(0).top()
    assert [view.track_color(i).name() for i in range(3)] == colors
    assert view._track_at(view.row_rect(0).center().y()) == 0
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=point(view, 0, EPOCH + 1000))
    assert requested == [(0, 1)]
    assert seeks == []
    drag_row(view, 0, 1, in_plot=in_plot)
    assert view.display_order == (0, 1, 2)


def test_reordered_rows_survive_refresh_replacement_addition_and_removal(view):
    camera, left, right = [Track(name, [EPOCH, EPOCH + 1000], source=f'{name}.csv')
                           for name in ('camera', 'left', 'right')]
    view.set_tracks([camera, left, right])
    drag_row(view, 0, 2)
    view.set_active_track(0)
    view.set_tracks([camera, left, right])
    assert view.display_order == (1, 2, 0)
    # A basis switch replaces the video object while retaining its identity.
    updated = Track(camera.name, [EPOCH + 30, EPOCH + 1030], source=camera.source)
    added = Track('new', [EPOCH])
    view.set_tracks([updated, left, right, added])
    assert view.display_order == (1, 2, 0, 3)
    assert view._active == 0
    view.set_tracks([right, updated, added])
    assert view.display_order == (0, 1, 2)
    assert view._active == 1
    assert [view._tracks[i].name for i in view.display_order] == ['right', 'camera', 'new']


def test_reorder_preserves_distinct_tracks_with_same_name(view):
    tracks = [Track('glove', [EPOCH]) for _ in range(3)]
    view.set_tracks(tracks)
    drag_row(view, 0, 2)
    # Identity matching must not use dataclass equality or merge same-name rows.
    view.set_tracks([tracks[2], tracks[0], tracks[1]])
    assert view.display_order == (2, 0, 1)
    assert len(set(view.display_order)) == 3


def test_label_click_does_not_seek_and_escape_cancels_reorder(view):
    view.set_tracks([Track(str(i), [EPOCH]) for i in range(3)])
    seeks = []
    view.seekRequested.connect(seeks.append)
    start = QPoint(50, round(view.row_rect(0).center().y()))
    QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=start)
    assert seeks == []
    end = QPoint(50, round(view.row_rect(2).center().y()))
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view, end)
    assert view.display_order == (1, 2, 0)
    QTest.keyClick(view, Qt.Key.Key_Escape)
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=end)
    assert view.display_order == (0, 1, 2)
    assert not view._reorder_scroll.isActive()


def test_reorder_scrolls_at_edge_and_selection_uses_visual_row(view):
    tracks = [Track(f'sensor {i}', [EPOCH, EPOCH + 1000]) for i in range(10)]
    view.set_tracks(tracks)
    window = view.visible_range
    start = QPoint(50, round(view.row_rect(0).center().y()))
    edge = QPoint(50, round(view.plot_rect().bottom()) - 1)
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(view, edge)
    # Invoke ticks explicitly to avoid timing-dependent test sleeps.
    for _ in range(20):
        view._auto_scroll_reorder()
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=edge)
    assert view.display_order[-1] == 0
    assert view._scroll.value() == view._scroll.maximum()
    view.set_active_track(0)
    visual_row = view.display_order.index(0)
    assert view._scroll.value() <= visual_row < view._scroll.value() + view._scroll.pageStep()
    view.set_active_track(1)
    assert view._scroll.value() == 0
    assert view.visible_range == window
