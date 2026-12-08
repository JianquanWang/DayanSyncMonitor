"""Portable application identity, user paths, and desktop font selection."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from PyQt6.QtCore import QStandardPaths
from PyQt6.QtGui import QFont, QFontDatabase


APP_NAME = 'DayanSyncMonitor'
APP_VERSION = '0.4.2'


def application_directory() -> Path:
    portable = getattr(sys, '_dayan_portable_root', None)
    if portable is not None:
        return Path(portable).resolve()
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def downloads_directory() -> Path:
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return Path(location) if location else Path.home() / 'Downloads'


def find_default_video() -> Path | None:
    """An explicit environment path wins; otherwise discover existing local data."""
    configured = os.environ.get('DAYANSYNCMONITOR_VIDEO', '').strip()
    if configured:
        return Path(configured).expanduser().resolve()
    root = application_directory()
    for path in (root/'data'/'capture.mjpeg', root/'capture.mjpeg',
                 downloads_directory()/'deyi_ego_outputs'/'capture.mjpeg'):
        if path.is_file():
            return path
    return None


def ui_font(point_size: int = 10) -> QFont:
    """Use an installed Chinese UI font on either Windows or Ubuntu."""
    windows = ('Microsoft YaHei UI', 'Microsoft YaHei', 'DengXian', 'SimSun')
    linux = ('Noto Sans CJK SC', 'Noto Sans SC', 'WenQuanYi Micro Hei', 'Source Han Sans SC')
    candidates = windows+linux if sys.platform == 'win32' else linux+windows
    available = set(QFontDatabase.families())
    family = next((name for name in candidates if name in available), None)
    if family is None:
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont)
        font.setPointSize(point_size)
        return font
    return QFont(family, point_size)
