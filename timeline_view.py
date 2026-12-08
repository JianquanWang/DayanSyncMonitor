"""A zoomable per-device frame timeline using integer Unix microseconds."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QMenu, QScrollBar, QSizePolicy, QToolTip, QWidget

from theme import THEME
from timeline import format_unix_us


@dataclass(frozen=True)
class FramePoint:
    """One visible marker, possibly representing several frames in one pixel."""
    x: int
    sample_index: int
    count: int = 1


class TimelineView(QWidget):
    """Tracks retain source indices, including frames with identical timestamps.

    The epoch and window bounds stay as Python integers. Only relative distances
    are converted to pixels. Dense tracks are binned by screen pixel using binary
    search, so repaint cost is bounded by viewport width rather than recording size.
    """

    seekRequested = pyqtSignal(object)
    frameRequested = pyqtSignal(int, int)
    _TOP = 28
    _BOTTOM = 23
    _ROW = 32
    _RIGHT = 14
    _MAX_SPAN_US = 315_537_897_599_999_999

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(112)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip('按住轨道上下拖动排序 · 左右拖动平移 · 滚轮以鼠标位置缩放 · 点击帧定位 · Shift 拖动放大选区 · 双击显示全部')
        self._tracks = []
        self._row_order = []
        self._has_anchored = False
        self._relative_axis = False
        self._estimated_indices = []
        self._start = 0
        self._end = 1_000_000
        self._have_view = False
        self._current = None
        self._active = -1
        self._press = None
        self._drag_view = None
        self._dragging = False
        self._selecting = False
        self._selection_end = None
        self._gesture = None
        self._drag_track = None
        self._drag_position = None
        self._order_before_drag = None
        self._reorder_scroll = QTimer(self)
        self._reorder_scroll.setInterval(90)
        self._reorder_scroll.timeout.connect(self._auto_scroll_reorder)
        self._scroll = QScrollBar(Qt.Orientation.Vertical, self)
        self._scroll.valueChanged.connect(lambda _value: self.update())
        self._scroll.hide()

    def sizeHint(self):
        return QSize(760, min(250, self._TOP + self._BOTTOM + max(2, len(self._tracks)) * self._ROW))

    @property
    def visible_range(self):
        return self._start, self._end

    @property
    def display_order(self):
        """Source track indices in visual top-to-bottom order."""
        return tuple(self._row_order)

    def set_visible_range(self, start, end):
        start, end = int(start), int(end)
        if end < start:
            start, end = end, start
        if end - start > self._MAX_SPAN_US:
            middle = (start + end) // 2
            start, end = middle - self._MAX_SPAN_US // 2, middle + self._MAX_SPAN_US // 2
        self._start, self._end = start, max(start + 1, end)
        self._have_view = True
        self.update()

    def set_tracks(self, tracks, reset_view=False):
        previous = self._tracks
        previous_order = self._row_order
        incoming = list(tracks)
        by_identity = {id(track): i for i, track in enumerate(incoming)}
        by_key = {}
        for i, track in enumerate(incoming):
            by_key.setdefault(self._track_key(track), []).append(i)

        def replacement(old_index):
            track = previous[old_index]
            if id(track) in by_identity:
                return by_identity[id(track)]
            # Timestamp-basis changes can replace a Track object. Only a unique
            # source/name/kind match is safe; never compare entire data arrays.
            matches = by_key.get(self._track_key(track), [])
            return matches[0] if len(matches) == 1 else None

        order = []
        for old_index in previous_order:
            index = replacement(old_index)
            if index is not None and index not in order:
                order.append(index)
        order.extend(i for i in range(len(incoming)) if i not in order)
        active = replacement(self._active) if 0 <= self._active < len(previous) else None
        self._reset_drag()
        self._tracks = incoming
        self._row_order = order
        self._has_anchored = any(len(track) and not track.metadata.get('needs_anchor') for track in self._tracks)
        self._relative_axis = bool(self._tracks) and not self._has_anchored
        self._estimated_indices = [sorted({int(i) for i in track.metadata.get('estimated_indices', track.metadata.get('estimated_frame_indices', [])) if 0 <= int(i) < len(track)}) for track in self._tracks]
        self._active = active if active is not None else -1
        self._update_scroll()
        if reset_view or not self._have_view:
            self.fit_all()
        self.updateGeometry()
        self.update()

    @staticmethod
    def _track_key(track):
        return (str(track.source), str(track.kind), str(track.name))

    def set_current_time(self, us):
        self._current = None if us is None else int(us)
        self.update()

    def set_active_track(self, index):
        self._active = int(index) if 0 <= int(index) < len(self._tracks) else -1
        if self._active >= 0:
            first = self._scroll.value()
            capacity = self._scroll.pageStep()
            row = self._row_order.index(self._active)
            if row < first:
                self._scroll.setValue(row)
            elif row >= first + capacity:
                self._scroll.setValue(row - capacity + 1)
        self.update()

    def fit_all(self):
        bounds = [track.bounds_us for index, track in enumerate(self._tracks)
                  if self._axis_enabled(index) and track.bounds_us is not None]
        if not bounds:
            self._have_view = False
            self._start, self._end = 0, 1_000_000
            self.update()
            return
        start = min(value[0] for value in bounds)
        end = max(value[1] for value in bounds)
        padding = max(1, (end - start) // 40) if end > start else 500_000
        self.set_visible_range(start - padding, end + padding)

    def _axis_enabled(self, index):
        return not (self._has_anchored and self._tracks[index].metadata.get('needs_anchor'))

    def _label_width(self):
        return min(190, max(100, self.width() // 5))

    def plot_rect(self):
        right = self._RIGHT + (self._scroll.sizeHint().width() if self._scroll.isVisible() else 0)
        return QRectF(self._label_width(), self._TOP,
                      max(1, self.width() - self._label_width() - right),
                      max(1, self.height() - self._TOP - self._BOTTOM))

    def row_rect(self, index):
        """Rectangle for a source track index, independent of visual ordering."""
        plot = self.plot_rect()
        row = self._row_order.index(int(index))
        return QRectF(0, self._TOP + (row - self._scroll.value()) * self._ROW,
                      plot.right(), self._ROW)

    def time_to_x(self, us):
        plot = self.plot_rect()
        # Subtract the epoch before any float operation.
        delta, span = int(us) - self._start, self._end - self._start
        # Off-screen source bounds can be arbitrarily far from a panned window.
        delta = max(-span * 1_000_000, min(span * 1_000_000, delta))
        return plot.left() + delta * plot.width() / span

    def x_to_time(self, x):
        plot = self.plot_rect()
        relative = round((float(x) - plot.left()) * 1024)
        width = max(1, round(plot.width() * 1024))
        return self._start + (relative * (self._end - self._start) + width // 2) // width

    def zoom_at(self, numerator, denominator=1, anchor_x=None):
        """Scale the visible duration by an integer ratio around a screen point."""
        if numerator <= 0 or denominator <= 0:
            raise ValueError('缩放比例必须为正')
        plot = self.plot_rect()
        anchor_x = plot.center().x() if anchor_x is None else max(plot.left(), min(plot.right(), anchor_x))
        anchor = self.x_to_time(anchor_x)
        span = max(1, (self._end - self._start) * int(numerator) // int(denominator))
        relative = round((anchor_x - plot.left()) * 1024)
        width = max(1, round(plot.width() * 1024))
        start = anchor - (relative * span + width // 2) // width
        self.set_visible_range(start, start + span)

    def zoom_in(self):
        self.zoom_at(4, 5)

    def zoom_out(self):
        self.zoom_at(5, 4)

    def track_color(self, index):
        colors = ('#167D9A', '#8A4CA8', '#3D7B4A', '#C66A12', '#A64159', '#5276B2')
        return QColor(colors[index]) if index < len(colors) else QColor.fromHsv((index * 137) % 360, 165, 165)

    def visible_points(self, track_index):
        """Return no more than twice the plot width worth of frame markers."""
        if not self._axis_enabled(track_index):
            return []
        axis = self._tracks[track_index].aligned_timestamps_us
        if not axis:
            return []
        lo, hi = bisect_left(axis, self._start), bisect_right(axis, self._end)
        width = max(1, int(self.plot_rect().width()))
        left = int(self.plot_rect().left())
        span = self._end - self._start
        if hi - lo <= 2 * width:
            return [FramePoint(left + (axis[i] - self._start) * width // span, i) for i in range(lo, hi)]
        points = []
        cursor = lo
        for pixel in range(width + 1):
            upper = self._start + ((pixel + 1) * span + width - 1) // width
            end = bisect_left(axis, upper, cursor, hi) if pixel < width else hi
            if end > cursor:
                points.append(FramePoint(left + pixel, cursor, end - cursor))
                cursor = end
        return points

    def _update_scroll(self):
        capacity = max(1, (self.height() - self._TOP - self._BOTTOM) // self._ROW)
        self._scroll.setRange(0, max(0, len(self._tracks) - capacity))
        self._scroll.setPageStep(capacity)
        self._scroll.setVisible(len(self._tracks) > capacity)
        width = self._scroll.sizeHint().width()
        self._scroll.setGeometry(self.width() - width, self._TOP, width,
                                 max(1, self.height() - self._TOP - self._BOTTOM))

    def resizeEvent(self, event):
        self._update_scroll()
        super().resizeEvent(event)

    @staticmethod
    def _tick_step(span, count=5):
        target = max(1, span // count)
        power = 10 ** (len(str(target)) - 1)
        return next((factor * power for factor in (1, 2, 5, 10) if factor * power >= target), 10 * power)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(THEME['surface']))
        painter.setPen(QColor(THEME['border']))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        plot = self.plot_rect()
        span = self._end - self._start
        step = self._tick_step(span)
        tick = (self._start // step + 1) * step
        painter.setFont(self.font())
        while tick <= self._end:
            x = round(self.time_to_x(tick))
            painter.setPen(QColor(THEME['border']))
            painter.drawLine(x, self._TOP - 3, x, int(plot.bottom()))
            if self._relative_axis:
                whole, fraction = divmod(abs(tick), 1_000_000)
                label = ('−' if tick < 0 else '') + f'{whole}.{fraction:06d}'.rstrip('0').rstrip('.') + ' s'
            else:
                stamp = format_unix_us(tick)
                label = (f'{tick} µs' if stamp.endswith('μs') else
                         (stamp[:10] if span >= 86_400_000_000 else
                          (stamp[11:19] if span >= 10_000_000 else stamp[11:26].rstrip('0').rstrip('.'))))
            painter.setPen(QColor(THEME['muted']))
            painter.drawText(QRectF(x - 56, 2, 112, 20), Qt.AlignmentFlag.AlignCenter, label)
            tick += step
        painter.save()
        painter.setClipRect(QRectF(1, self._TOP, self.width() - 2, plot.height()))
        first = self._scroll.value()
        last = min(len(self._tracks), first + int(plot.height()) // self._ROW + 1)
        for visual_row in range(first, last):
            index = self._row_order[visual_row]
            track = self._tracks[index]
            row = self.row_rect(index)
            color = self.track_color(index)
            if index == self._active:
                painter.fillRect(row, QColor(THEME['hover']))
            elif visual_row % 2:
                painter.fillRect(row, QColor(THEME['alternate']))
            painter.setPen(QPen(QColor(THEME['muted']), 1))
            for dy in (12, 16, 20):
                painter.drawLine(QPointF(7, row.top() + dy), QPointF(14, row.top() + dy))
            painter.fillRect(QRectF(21, row.top() + 9, 4, 14), color)
            painter.setPen(QColor(THEME['text']))
            display_name = str(track.name) + (' · 未对齐' if not self._axis_enabled(index) else '')
            name = painter.fontMetrics().elidedText(display_name, Qt.TextElideMode.ElideRight,
                                                   max(1, self._label_width() - 39))
            painter.drawText(QRectF(31, row.top(), self._label_width() - 36, self._ROW),
                             Qt.AlignmentFlag.AlignVCenter, name)
            center = row.center().y()
            painter.setPen(QPen(QColor(THEME['track']), 4))
            painter.drawLine(QPointF(plot.left(), center), QPointF(plot.right(), center))
            painter.save()
            painter.setClipRect(QRectF(plot.left(), row.top(), plot.width() + 1, row.height()))
            bounds = track.bounds_us if self._axis_enabled(index) else None
            if bounds and bounds[1] >= self._start and bounds[0] <= self._end:
                extent_color = QColor(color)
                extent_color.setAlpha(75)
                painter.setPen(QPen(extent_color, 3))
                painter.drawLine(QPointF(max(plot.left(), self.time_to_x(bounds[0])), center),
                                 QPointF(min(plot.right(), self.time_to_x(bounds[1])), center))
                estimated = self._estimated_indices[index]
                for marker in self.visible_points(index):
                    at = bisect_left(estimated, marker.sample_index)
                    approximate = at < len(estimated) and estimated[at] < marker.sample_index + marker.count
                    painter.setPen(QPen(QColor(THEME['warning']) if approximate else color.darker(115), 1))
                    painter.setBrush(QColor(THEME['surface']) if approximate else color)
                    painter.drawEllipse(QPointF(marker.x, center), 3.0, 3.0)
                painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.restore()
            if self._gesture == 'reorder' and index == self._drag_track:
                painter.setPen(QPen(QColor(THEME['accent']), 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(row.adjusted(2, 1, -2, -1), 3, 3)
        if not self._tracks:
            painter.setPen(QColor(THEME['muted']))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, '加载设备数据后显示各设备帧时间轴')
        if self._current is not None and self._start <= self._current <= self._end:
            x = self.time_to_x(self._current)
            painter.setPen(QPen(QColor(THEME['accent']), 2))
            painter.drawLine(QPointF(x, self._TOP), QPointF(x, plot.bottom()))
        if self._selecting and self._press is not None and self._selection_end is not None:
            selection = QRectF(self._press, self._selection_end).normalized()
            selection.setTop(self._TOP)
            selection.setBottom(plot.bottom())
            color = QColor(THEME['accent']); color.setAlpha(45)
            painter.fillRect(selection.intersected(plot), color)
        painter.restore()
        painter.setPen(QColor(THEME['muted']))
        text = f'当前 {self._current} µs' if self._current is not None else ('相对时间 / µs' if self._relative_axis else 'Unix 时间戳 / µs')
        text += '    ·    上下拖动排序 · 左右拖动平移 · 滚轮缩放 · Shift 拖框放大'
        painter.drawText(QRectF(8, self.height() - self._BOTTOM, self.width() - 16, self._BOTTOM),
                         Qt.AlignmentFlag.AlignVCenter, text)

    def _track_at(self, y):
        plot = self.plot_rect()
        if not self._TOP <= y < plot.bottom():
            return None
        row = int((y - self._TOP) // self._ROW) + self._scroll.value()
        return self._row_order[row] if row < len(self._row_order) else None

    def frame_candidates(self, track_index, x, tolerance=5):
        """Resolve the nearest frame pixel; coincident timestamps remain distinct."""
        if not self._axis_enabled(track_index):
            return range(0)
        axis = self._tracks[track_index].aligned_timestamps_us
        if not axis:
            return range(0)
        target = self.x_to_time(x)
        at = bisect_left(axis, target)
        candidates = [i for i in (at - 1, at) if 0 <= i < len(axis)]
        nearest = min(candidates, key=lambda i: (abs(self.time_to_x(axis[i]) - x), axis[i]))
        if abs(self.time_to_x(axis[nearest]) - x) > tolerance:
            return range(0)
        stamp = axis[nearest]
        return range(bisect_left(axis, stamp), bisect_right(axis, stamp))

    def _frame_menu(self, track_index, indices, global_position):
        track = self._tracks[track_index]
        menu = QMenu(self)
        menu.setTitle('选择同一时刻的设备帧')

        def populate(target, start, end):
            if end - start > 30:
                chunk = max(30, (end - start + 29) // 30)
                for first in range(start, end, chunk):
                    stop = min(end, first + chunk)
                    child = target.addMenu(f'第 {first + 1}–{stop} 帧')
                    child.aboutToShow.connect(lambda child=child, first=first, stop=stop: fill_once(child, first, stop))
            else:
                for index in range(start, end):
                    action = target.addAction(f'第 {index + 1} 帧 · {track.sample_ids[index]}')
                    action.triggered.connect(lambda _checked=False, index=index: self.frameRequested.emit(track_index, index))

        def fill_once(target, start, end):
            if target.isEmpty():
                populate(target, start, end)

        populate(menu, indices.start, indices.stop)
        menu.exec(global_position)
        menu.deleteLater()

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self.zoom_at(4 if delta > 0 else 5, 5 if delta > 0 else 4, event.position().x())
        event.accept()

    def mousePressEvent(self, event):
        plot = self.plot_rect()
        index = self._track_at(event.position().y())
        in_label = index is not None and 0 <= event.position().x() < plot.left()
        if event.button() == Qt.MouseButton.LeftButton and (plot.contains(event.position()) or in_label):
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._press = QPointF(event.position())
            self._selection_end = QPointF(event.position())
            self._drag_view = self.visible_range
            self._dragging = False
            self._selecting = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) and not in_label
            self._gesture = 'label' if in_label else ('select' if self._selecting else None)
            self._drag_track = index
            self._drag_position = QPointF(event.position())
            self._order_before_drag = self._row_order[:]
            self.setCursor(Qt.CursorShape.CrossCursor if self._selecting else Qt.CursorShape.ClosedHandCursor)
            QToolTip.hideText()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press is not None:
            self._drag_position = QPointF(event.position())
            self._selection_end = QPointF(event.position())
            dx = event.position().x() - self._press.x()
            dy = event.position().y() - self._press.y()
            if self._gesture in (None, 'label') and max(abs(dx), abs(dy)) >= 5:
                if self._drag_track is not None and (self._gesture == 'label' or abs(dy) > abs(dx)):
                    self._gesture = 'reorder'
                    self._reorder_scroll.start()
                else:
                    self._gesture = 'pan'
            if self._gesture == 'reorder':
                self._dragging = True
                self._move_dragged_track(event.position().y())
            elif self._gesture in ('pan', 'select'):
                self._dragging = self._dragging or abs(dx) >= 4
            if self._dragging and self._gesture == 'pan':
                span = self._drag_view[1] - self._drag_view[0]
                shift = round(dx * 1024) * span // max(1, round(self.plot_rect().width() * 1024))
                self.set_visible_range(self._drag_view[0] - shift, self._drag_view[1] - shift)
            self.update()
            event.accept()
            return
        track_index = self._track_at(event.position().y())
        in_label = track_index is not None and 0 <= event.position().x() < self.plot_rect().left()
        if in_label:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            QToolTip.showText(event.globalPosition().toPoint(),
                              f'{self._tracks[track_index].name}\n按住上下拖动可调整轨道顺序', self)
        else:
            self.unsetCursor()
        if track_index is not None and self.plot_rect().contains(event.position()):
            candidates = self.frame_candidates(track_index, event.position().x())
            if candidates:
                track = self._tracks[track_index]
                index = candidates.start
                text = f'{track.name} · 第 {index + 1} 帧 · {track.sample_ids[index]}\n{track.aligned_timestamps_us[index]} µs'
                if len(candidates) > 1:
                    text += f'\n此时间戳有 {len(candidates)} 帧，点击选择具体帧'
                QToolTip.showText(event.globalPosition().toPoint(), text, self)
            else:
                QToolTip.hideText()
        super().mouseMoveEvent(event)

    def _move_dragged_track(self, y):
        if self._drag_track is None or not self._row_order:
            return
        destination = int((y - self._TOP) // self._ROW) + self._scroll.value()
        destination = max(0, min(len(self._row_order) - 1, destination))
        current = self._row_order.index(self._drag_track)
        if destination != current:
            self._row_order.insert(destination, self._row_order.pop(current))
            self.update()

    def _auto_scroll_reorder(self):
        if self._gesture != 'reorder' or self._drag_position is None:
            return
        plot = self.plot_rect()
        y = self._drag_position.y()
        if y < plot.top() + 12:
            self._scroll.setValue(self._scroll.value() - 1)
        elif y > plot.bottom() - 12:
            self._scroll.setValue(self._scroll.value() + 1)
        self._move_dragged_track(y)

    def _reset_drag(self):
        self._reorder_scroll.stop()
        self._press = self._selection_end = self._drag_view = None
        self._dragging = self._selecting = False
        self._gesture = self._drag_track = self._drag_position = self._order_before_drag = None
        self.unsetCursor()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._press is None:
            super().mouseReleaseEvent(event)
            return
        if self._gesture == 'reorder':
            self._move_dragged_track(event.position().y())
        elif self._selecting and self._dragging:
            self.set_visible_range(self.x_to_time(self._press.x()), self.x_to_time(event.position().x()))
        elif not self._dragging and self._gesture != 'label':
            index = self._track_at(event.position().y())
            candidates = self.frame_candidates(index, event.position().x()) if index is not None else range(0)
            if len(candidates) == 1:
                self.frameRequested.emit(index, candidates.start)
            elif candidates:
                self._frame_menu(index, candidates, event.globalPosition().toPoint())
            else:
                self.seekRequested.emit(int(self.x_to_time(event.position().x())))
        self._reset_drag()
        self.update()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._reset_drag()
            self.fit_all()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._press is not None:
            if self._gesture == 'reorder':
                self._row_order = self._order_before_drag[:]
            self._reset_drag()
            self.update()
            event.accept()
        else:
            super().keyPressEvent(event)

    def hideEvent(self, event):
        self._reset_drag()
        super().hideEvent(event)
