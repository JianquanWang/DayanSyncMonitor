"""Synthetic visual checks: cross-platform control palette, contrast and layout."""
from __future__ import annotations

import os
import math
from pathlib import Path
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QPushButton

from platform_support import ui_font
from theme import THEME, apply_theme
from timeline import Track
from widgets import ChannelGrid, SensorPlot, VideoCanvas


@pytest.fixture
def themed_app():
    app = QApplication.instance() or QApplication([])
    previous_palette, previous_sheet, previous_font = app.palette(), app.styleSheet(), app.font()
    previous_style = app.style().objectName()
    app.setFont(ui_font())
    apply_theme(app)
    yield app
    app.setStyle(previous_style or 'Fusion')
    app.setPalette(previous_palette)
    app.setStyleSheet(previous_sheet)
    app.setFont(previous_font)


def contrast(a, b):
    def luminance(hex_color):
        color = QColor(hex_color)
        rgb = [color.redF(), color.greenF(), color.blueF()]
        rgb = [v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4 for v in rgb]
        return sum(v*w for v,w in zip(rgb, (.2126,.7152,.0722)))
    low, high = sorted((luminance(a), luminance(b)))
    return (high+.05)/(low+.05)


def test_native_palette_and_semantic_text_contrast(themed_app):
    for role, token in [(QPalette.ColorRole.Window, 'window'),
                        (QPalette.ColorRole.Base, 'surface'),
                        (QPalette.ColorRole.Text, 'text'),
                        (QPalette.ColorRole.Highlight, 'accent'),
                        (QPalette.ColorRole.HighlightedText, 'on_accent')]:
        assert themed_app.palette().color(role) == QColor(THEME[token])
    for foreground, background in [('text','window'), ('muted','surface'),
                                  ('warning','surface'), ('success','surface'),
                                  ('on_accent','accent'), ('plot_muted','plot_bg')]:
        assert contrast(THEME[foreground], THEME[background]) >= 4.5


@pytest.mark.parametrize('widget_class,bg', [(VideoCanvas,'plot_bg'), (SensorPlot,'plot_bg'), (ChannelGrid,'surface')])
def test_custom_painter_backgrounds_match_theme(themed_app, widget_class, bg):
    widget = widget_class()
    widget.resize(720, 250)
    widget.show()
    try:
        themed_app.processEvents()
        # Interior corner avoids border/axes/text, testing the painted output.
        assert widget.grab().toImage().pixelColor(8, 8) == QColor(THEME[bg])
    finally:
        widget.close()


def test_channel_labels_and_dense_heatmap_keep_meaning(themed_app):
    widget = ChannelGrid()
    widget.resize(850, 360)
    track = Track('合成触觉', [0], [{'CH0':1.0,'CH1':2.0}], value_columns=['CH0','CH1'])
    widget.set_sample(track, track.rows[0])
    widget.show()
    try:
        themed_app.processEvents()
        assert widget.grab().toImage().pixelColor(10,10) == QColor(THEME['alternate'])
        assert len(widget._cells) == 2
        # Dense values keep the existing intensity-to-color map, independent of UI theme.
        keys = [f'CH{i}' for i in range(210)]
        track = Track('合成210通道', [0], [dict(zip(keys, range(210)))], value_columns=keys,
                      metadata={'grid_shape': [14,15]})
        widget.set_sample(track, track.rows[0])
        themed_app.processEvents()
        assert widget.grab().toImage().pixelColor(10,34) == QColor(25,54,76)
        assert len(widget._cells) == 210
    finally:
        widget.close()


def palm_fixture():
    keys = [f'palm_{i}' for i in range(210)]
    rows = [dict(zip(keys, (1000 + i % 21 for i in range(210)))) for _ in range(3)]
    rows[1]['palm_0'] = 1001
    rows[2]['palm_209'] = 1000000  # A single outlier must not flatten the normal range.
    return Track('掌心', [0, 1, 2], rows, kind='glove_palm',
                 value_columns=keys, metadata={'grid_shape': [15, 14]})


def test_palm_colors_are_stable_sensitive_and_preserve_raw_cells(themed_app):
    widget = ChannelGrid()
    widget.resize(850, 420)
    track = palm_fixture()
    raw_rows = [dict(row) for row in track.rows]
    widget.set_sample(track, track.rows[0])
    widget.show()
    try:
        themed_app.processEvents()
        assert widget.palm_sensitivity == 2
        color = widget.palm_color(1009)
        color_range = widget.palm_color_range
        assert color_range == (1005, 1015)
        widget.set_sample(track, track.rows[2])
        assert widget.palm_color(1009) == color
        assert widget.palm_color_range == color_range
        # A one-count change receives more color contrast at the default gain.
        def distance(first, second):
            return sum(abs(a-b) for a,b in zip(first.getRgb()[:3], second.getRgb()[:3]))
        enhanced = distance(widget.palm_color(1009), widget.palm_color(1010))
        widget.set_palm_sensitivity(1)
        assert distance(widget.palm_color(1009), widget.palm_color(1010)) < enhanced
        widget.set_palm_sensitivity(4)
        assert widget.palm_color_range == (1007.5, 1012.5)
        themed_app.processEvents()
        widget.grab()
        assert len(widget._cells) == 210
        assert [cell[1] for cell in widget._cells] == track.value_columns
        assert widget._cells[-1][2] == '1000000'
        assert track.rows == raw_rows
        assert '右键' in widget.toolTip()
    finally:
        widget.close()


def test_palm_scale_is_fitted_once_and_handles_constant_missing_and_nonfinite(themed_app):
    widget = ChannelGrid()
    track = palm_fixture()
    widget.set_sample(track, track.rows[0])
    scale = widget.palm_color_range
    # Same track updates must not rescan the recording, even on every video frame.
    class NoScan(list):
        def __getitem__(self, index):
            raise AssertionError('unexpected recording rescan')
    track.rows = NoScan(track.rows)
    widget.set_sample(track, {'palm_0': 1009})
    assert widget.palm_color_range == scale
    for missing in ('', None, 'bad', 'nan', 'inf', '-inf'):
        assert widget.palm_color(missing) == QColor(THEME['alternate'])
    assert widget.palm_color(-1e90) == widget.palm_color(-1e99)
    assert widget.palm_color(1e90) == widget.palm_color(1e99)
    for invalid in (0, -1, float('nan'), float('inf'), 9):
        with pytest.raises(ValueError):
            widget.set_palm_sensitivity(invalid)
    constant = Track('constant', [0], [{'palm_0': 1024}], kind='glove_palm', value_columns=['palm_0'])
    widget.set_sample(constant, constant.rows[0])
    assert widget.palm_color_range == (1023.75, 1024.25)
    assert widget.palm_color(1024).isValid()
    empty = Track('empty', [0], [{'palm_0': 'nan'}], kind='glove_palm', value_columns=['palm_0'])
    widget.set_sample(empty, empty.rows[0])
    assert all(math.isfinite(v) for v in widget.palm_color_range)
    widget.close()


def test_palm_menu_selects_gain_and_marks_current_choice(themed_app, monkeypatch):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu
    widget = ChannelGrid()
    track = palm_fixture()
    widget.set_sample(track, track.rows[0])
    def choose(menu, _pos):
        actions = [action for action in menu.actions() if action.isCheckable()]
        assert [action.isChecked() for action in actions] == [False, True, False]
        actions[-1].trigger()
    monkeypatch.setattr(QMenu, 'exec', choose)
    widget.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10)))
    assert widget.palm_sensitivity == 4
    widget.close()


@pytest.mark.parametrize('workspace',[False,True])
def test_main_window_button_labels_fit(themed_app,workspace):
    from app import MainWindow
    from vendor_workspace import VendorWorkspace
    window = VendorWorkspace() if workspace else MainWindow()
    if workspace:window.add_vendor('其他厂商 · CSV','csv')
    window.show()
    try:
        themed_app.processEvents()
        for button in window.findChildren(QPushButton):
            if button.isVisible() and button.text():
                needed = button.fontMetrics().horizontalAdvance(button.text().replace('&',''))
                assert button.width() >= needed + 16, (button.text(), button.width(), needed)
                assert button.height() >= button.fontMetrics().height() + 8
    finally:
        window.close()
        themed_app.processEvents()
