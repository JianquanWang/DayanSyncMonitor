"""Vendor-specific Ego workspaces with one shared, unmodified Dayan glove store.

Only the registered file format selects a parser. A vendor name never implies
that its timestamps or video format are compatible with another vendor.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QHBoxLayout, QLabel, QMainWindow, QPushButton, QTabWidget,
    QVBoxLayout, QWidget)

from app import MainWindow as PlaybackWindow, configure_package_menu
from platform_support import APP_NAME


class VendorPage(PlaybackWindow):
    def __init__(self, workspace, vendor, file_format):
        self.workspace = workspace
        self.vendor = vendor
        self.file_format = file_format
        super().__init__()
        self.setWindowFlags(Qt.WindowType.Widget)
        self.glove_button.hide()
        # Shared imports live above the tabs. Camera actions stay on their page.
        if hasattr(self, 'package_button'):
            self.package_button.hide()
        for child in self.centralWidget().findChildren(QLabel):
            if child.objectName() == 'title':
                child.hide()
        self.csv_button.setText('导入本厂商传感器 CSV')
        self.open_button.setText('打开本厂商 MJPEG')
        if file_format == 'csv':
            self.open_button.hide()
            self.basis.hide()
            self.canvas.setToolTip('本页支持显式指定时间列的传感器 CSV；视频需接入该厂商的格式适配器。')
            self.file_label.setText(vendor + ' · 通用时间戳 CSV')
            self.video_warning.setText('此厂商视频格式尚未接入；不会按得一格式猜测解析。')
        self.setProperty('vendor_id', vendor)
        if hasattr(self, 'sync_package_imported'):
            self.sync_package_imported.connect(workspace.share_package)

    def load_recording(self, path, auto_sensors=True):
        if self.file_format != 'yctc_mjpeg':
            raise ValueError('此厂商页没有视频适配器；请先导入时间戳 CSV。')
        return super().load_recording(path, auto_sensors)

    def _loaded(self, source, tracks, warnings, replacing):
        gloves = [t for t in tracks if t.metadata.get('glovestudio')]
        ego = [t for t in tracks if not t.metadata.get('glovestudio')]
        for track in ego:
            track.metadata['ego_vendor'] = self.vendor
            track.metadata['ego_format'] = self.file_format
        if gloves:
            self.workspace.update_shared(gloves, origin=self)
            # Replace only the shared portion. Existing Ego data stays local.
            self._exact_sample = None
            self.session.tracks[:] = [t for t in self.session.tracks
                                      if not t.metadata.get('glovestudio')]
        attach = self.workspace.shared_gloves if replacing or gloves else []
        super()._loaded(source, ego + list(attach), warnings, replacing)
        if self.source and self.session.tracks:
            self.session.tracks[0].metadata.update(ego_vendor=self.vendor,
                                                 ego_format=self.file_format)

    def replace_shared(self, tracks):
        self._exact_sample = None
        self.session.tracks[:] = [t for t in self.session.tracks
                                  if not t.metadata.get('glovestudio')]
        super()._loaded(None, list(tracks), [], False)
        if not self.session.tracks:
            self.current_us = 0
            self.master_timestamp.setText('— μs')
            self.detail_label.setText('选择设备查看样本')
            self.detail_timestamp.setText('—')
            self.detail_table.setRowCount(0)
            self.plot.set_position(None, 0)
            self.grid.set_sample(None, {})

    def position_snapshot(self):
        result = super().position_snapshot()
        result.update(ego_vendor=self.vendor, ego_format=self.file_format,
                      glove_scope='shared_across_vendor_pages')
        return result


class VendorWorkspace(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME + ' · 按厂商检验 Ego / 共享 Dayan 手套')
        self.resize(1580, 1080)
        self.shared_gloves = []
        self.shared_clock_paths = []
        self.shared_packages = []
        self.pages = []
        self._selected_page = None
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(12, 8, 12, 8)
        root.setSpacing(6)
        heading = QHBoxLayout()
        title = QLabel(APP_NAME)
        title.setObjectName('title')
        heading.addWidget(title)
        self.glove_summary = QLabel('DAYAN 手套 · 所有厂商页共享 · 尚未导入')
        self.glove_summary.setObjectName('eyebrow')
        self.glove_summary.setWordWrap(True)
        heading.addWidget(self.glove_summary, 1)
        self.glove_import = QPushButton('导入共享手套 CSV')
        self.glove_import.clicked.connect(lambda: self.current_page.import_glove())
        heading.addWidget(self.glove_import)
        self.package_import = QPushButton('导入共享采集包')
        configure_package_menu(self.package_import, lambda **options: self.current_page.import_sync_package(**options))
        heading.addWidget(self.package_import)
        clear = QPushButton('清除共享手套')
        clear.clicked.connect(self.clear_shared)
        heading.addWidget(clear)
        root.addLayout(heading)
        self.vendor_tabs = QTabWidget()
        self.vendor_tabs.setDocumentMode(True)
        self.vendor_tabs.currentChanged.connect(self._page_changed)
        root.addWidget(self.vendor_tabs, 1)
        self.setCentralWidget(body)
        self.add_vendor('得一 · Ego', 'yctc_mjpeg')

    @property
    def current_page(self):
        return self.vendor_tabs.currentWidget()

    @property
    def source(self):
        return self.current_page.source

    @property
    def displayed_video(self):
        return self.current_page.displayed_video

    def load_recording(self, path, auto_sensors=True):
        return self.current_page.load_recording(path, auto_sensors)

    def add_vendor(self, name, file_format='csv'):
        name = name.strip()
        if not name:
            raise ValueError('请填写厂商名称。')
        if file_format not in ('csv', 'yctc_mjpeg'):
            raise ValueError('尚未接入此数据格式。')
        page = VendorPage(self, name, file_format)
        self.pages.append(page)
        page.shared_clock_paths = list(self.shared_clock_paths)
        if self.shared_gloves:
            page.replace_shared(self.shared_gloves)
        self.vendor_tabs.addTab(page, name)
        self.vendor_tabs.setCurrentWidget(page)
        return page

    def _page_changed(self, _index):
        previous = self._selected_page
        if previous is not None:
            previous.pause()
            previous.timer.stop()
        page = self.current_page
        self._selected_page = page
        if page is not None:
            page.timer.start()
            page._active_changed()
            page._update_timeline_tracks()
            page.set_current(page.current_us, exact=True)

    def update_shared(self, tracks, origin=None):
        # Reimporting the same file/hand replaces its tracks, never duplicates it.
        keys = {(t.source, t.metadata.get('handedness'), t.kind) for t in tracks}
        self.shared_gloves = [t for t in self.shared_gloves
            if (t.source, t.metadata.get('handedness'), t.kind) not in keys] + list(tracks)
        for track in self.shared_gloves:
            track.metadata['scope'] = 'shared_dayan_glove'
        for page in self.pages:
            if page is not origin:
                page.replace_shared(self.shared_gloves)
        files = sorted({t.source for t in self.shared_gloves})
        mode = ' · 电脑接收回放，不检验采样同步' if any(t.metadata.get('timestamp_source') == 'host' for t in self.shared_gloves) else ''
        self.glove_summary.setText(f'DAYAN 手套 · 所有厂商页共享 · {len(files)} 个文件 / {len(self.shared_gloves)} 条轨道' + mode)
        self.glove_summary.setToolTip('\n'.join(files))

    def share_package(self, package):
        # Reader returns explicit file paths; no guessing neighboring recordings.
        if isinstance(package, dict):
            paths = ([package['manifest_path']] if package.get('manifest_path') else []) + package.get('clock_paths', [])
        else:
            paths = getattr(package, 'clock_paths', [])
        self.shared_packages.append(package)
        for path in paths:
            if path not in self.shared_clock_paths:
                self.shared_clock_paths.append(path)
        for page in self.pages:
            page.shared_clock_paths = list(self.shared_clock_paths)
            dialog = getattr(page, 'evidence_dialog', None)
            if dialog is not None:
                dialog.set_shared_paths(self.shared_clock_paths)

    def clear_shared(self):
        self.shared_gloves.clear()
        self.shared_clock_paths.clear()
        self.shared_packages.clear()
        for page in self.pages:
            page.shared_clock_paths = []
            dialog = getattr(page, 'evidence_dialog', None)
            if dialog is not None:
                dialog.set_shared_paths([])
            page.replace_shared([])
        self.glove_summary.setText('DAYAN 手套 · 所有厂商页共享 · 尚未导入')
        self.glove_summary.setToolTip('')

    def closeEvent(self, event):
        for page in self.pages:
            page.close()
        event.accept()
