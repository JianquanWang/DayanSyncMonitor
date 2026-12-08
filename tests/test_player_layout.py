"""Synthetic geometry regression for the playback workspace."""
from __future__ import annotations

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

from mjpeg import MjpegSource
from platform_support import ui_font
from theme import apply_theme
from timeline import Track
from vendor_workspace import VendorWorkspace
from test_portable import BASE, _encoded_frame, _wait_for


def test_loaded_workspace_fits_1000_without_video_controls_overlapping(tmp_path):
    qapp = QApplication.instance() or QApplication([])
    qapp.setFont(ui_font())
    apply_theme(qapp)
    video = tmp_path / 'synthetic.mjpeg'
    video.write_bytes(b''.join(_encoded_frame(None if i == 3 else BASE + i * 10_000, 'red')
                               for i in range(6)))
    source = MjpegSource(video)
    tracks = [Track(name, [BASE + i * 5000 for i in range(11)])
              for name in ('imu · gyro', 'imu · acc', 'mag')]
    window = VendorWorkspace()
    window.resize(1580, 1000)
    page = window.current_page
    window.show()
    page._loaded(source, tracks, [], True)
    _wait_for(qapp, lambda: page.displayed_video == 0)
    qapp.processEvents()
    try:
        assert window.height() <= 1000
        assert window.minimumSizeHint().height() <= 1000
        assert page.canvas.height() >= 240
        assert page.canvas.geometry().bottom() < page.video_frame_label.geometry().top()
        assert page.canvas.geometry().bottom() < page.zoom_label.geometry().top()
        assert page.video_frame_label.geometry().bottom() < page.video_aligned_timestamp.geometry().top()
        assert page.video_aligned_timestamp.isVisible()
        assert str(BASE) + ' μs' in page.video_aligned_timestamp.text()
        assert str(BASE // 1000) + ' ms' in page.video_aligned_timestamp.text()
        assert page.video_warning.isVisible() and '缺失' in page.video_warning.text()
        assert page.timeline.row_rect(3).bottom() <= page.timeline.plot_rect().bottom()
        assert not page.raw_video_details.isVisible()
        assert page.video_timestamp.text() == f'{BASE} μs'
        page.raw_details_button.setChecked(True)
        qapp.processEvents()
        assert page.raw_video_details.isVisible()
        page.raw_details_button.setChecked(False)
        qapp.processEvents()
        assert not page.raw_video_details.isVisible()
    finally:
        window.close()
        qapp.processEvents()
