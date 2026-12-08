"""Portable acceptance that also runs on Windows without private recordings."""
from __future__ import annotations

import os
from pathlib import Path
import struct
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication, QMessageBox

from app import MainWindow
from mjpeg import MjpegSource
from timeline import format_unix_us


BASE = 1_796_190_447_853_256


@pytest.fixture(scope="module")
def portable_qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _encoded_frame(timestamp: int | None, color: str) -> bytes:
    image = QImage(320, 120, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    payload = QByteArray()
    buffer = QBuffer(payload)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "JPEG", 85)
    buffer.close()
    jpeg = bytes(payload)
    if timestamp is None:
        return jpeg
    header = bytearray(88)
    header[:4] = b"YCTC"
    struct.pack_into("<HH", header, 4, 3, len(header))
    for offset in (8, 16, 40, 48, 72):
        struct.pack_into("<Q", header, offset, timestamp)
    app15 = b"\xff\xef" + struct.pack(">H", len(header) + 2) + header
    return jpeg[:2] + app15 + jpeg[2:]


def _wait_for(app, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("portable GUI condition timed out")


def test_synthetic_gui_in_unicode_directory_exact_pause_and_missing_time(
    tmp_path, portable_qapp, monkeypatch
):
    folder = tmp_path / "采集 数据 with spaces"
    folder.mkdir()
    video = folder / "双目 capture.mjpeg"
    colors = ["red", "green", "blue", "yellow", "cyan", "magenta"]
    video.write_bytes(b"".join(
        _encoded_frame(None if i == 3 else BASE + i * 10_000, color)
        for i, color in enumerate(colors)
    ))
    (folder / "imu.csv").write_text(
        "pts_us,sample_type,x,y,z\n" + "".join(
            f"{BASE+i*5000},{kind},{i},2,3\n"
            for i in range(11) for kind in ("gyro", "acc")
        ), encoding="utf-8"
    )
    (folder / "mag.csv").write_text(
        "pts_us,x_raw,y_raw,z_raw\n" + "".join(
            f"{BASE+i*10000},1,2,3\n" for i in range(6)
        ), encoding="utf-8"
    )
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window = MainWindow()
    window.show()
    try:
        window.load_recording(video)
        _wait_for(portable_qapp, lambda: window.source is not None and window.displayed_video == 0)
        _wait_for(portable_qapp, lambda: not window.loader.isRunning())
        assert not errors
        assert [len(t) for t in window.session.tracks] == [6, 11, 11, 6]
        assert window.canvas._image.size() == QImage(320, 120, QImage.Format.Format_RGB32).size()

        # Direct frame positioning keeps an exact sensor sample on all hosts.
        window.timer.stop()
        window.active_device.setCurrentIndex(1)
        window.frame_spin.setValue(7)
        window.seek_selected_sample()
        target = BASE + 30_000
        assert window.current_us == target
        assert not window.playing
        assert window._match(1).index == 6
        assert window._match(1).delta_us == 0

        _wait_for(portable_qapp, lambda: window.displayed_video == 3)
        assert "缺失" in window.video_timestamp.text()
        snapshot = window.position_snapshot()
        assert snapshot["devices"][0]["raw_timestamp_us"] is None
        assert snapshot["devices"][0]["estimated"]

        # A new decoded frame retains the native pixel zoom and inspected region.
        window.canvas.zoom_to(4.0)
        scale, pan = window.canvas.scale, QPointF(window.canvas._pan)
        window.frame_spin.setValue(11)
        window.seek_selected_sample()
        _wait_for(portable_qapp, lambda: window.displayed_video == 5)
        assert window.canvas.scale == scale
        assert window.canvas._pan == pan
        assert str(BASE + 50_000) in window.video_timestamp.text()
        source = window.source
        decoder = window.decoder
    finally:
        window.close()
        portable_qapp.processEvents()
    assert source._map is None and source._file is None
    assert not decoder.isRunning()
    # Windows prevents this rename if the video mapping or file handle leaked.
    moved = video.with_name("已关闭 renamed.mjpeg")
    video.replace(moved)
    moved.unlink()


def test_unicode_cache_replaces_cleanly_and_source_can_be_deleted(tmp_path):
    folder = tmp_path / "路径 with spaces"
    folder.mkdir()
    video = folder / "capture.mjpeg"
    cache = folder / "缓存" / "帧索引.json"
    first = _encoded_frame(BASE, "red")
    video.write_bytes(first)
    with MjpegSource(video, cache_path=cache) as source:
        assert source.read_jpeg(0) == first
    assert cache.exists()
    video.write_bytes(first + _encoded_frame(BASE + 10_000, "blue"))
    with MjpegSource(video, cache_path=cache) as source:
        assert len(source.frames) == 2
        assert source.timestamps_us == [BASE, BASE + 10_000]
    assert not list(cache.parent.glob("*.tmp"))
    cache.unlink()
    video.unlink()


def test_display_timezone_does_not_depend_on_host_timezone(monkeypatch):
    original = os.environ.get("TZ")
    try:
        values = []
        for zone in ("UTC0", "EST5", "JST-9"):
            monkeypatch.setenv("TZ", zone)
            if hasattr(time, "tzset"):
                time.tzset()
            values.append(format_unix_us(BASE))
        assert values == ["2026-12-02 13:47:27.853256+08:00"] * 3
    finally:
        if original is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original)
        if hasattr(time, "tzset"):
            time.tzset()
