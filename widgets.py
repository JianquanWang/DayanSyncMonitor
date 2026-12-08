"""Small, dependency-free Qt visualizations for synchronized recordings."""
from __future__ import annotations

import bisect
import math

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QMenu, QToolTip, QWidget

from theme import THEME


COLORS = ["#5bd7c2", "#82aaff", "#f6bc78", "#d49aff", "#f2849e", "#d6db74"]


class VideoCanvas(QWidget):
    """Native-resolution video viewport with persistent, cursor-centered zoom."""
    zoom_changed = pyqtSignal(float, bool)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(480, 240)
        self.setObjectName("videoCanvas")
        self._image = None
        self._scale = 1.0
        self._pan = QPointF()
        self._fit_mode = True
        self._drag_origin = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip('滚轮缩放 · 按住左键拖动画面 · 双击恢复适应窗口')

    @property
    def scale(self):
        """Screen pixels per original image pixel; 1.0 is native size."""
        return self._scale

    def clear(self):
        self._image = None
        self._fit_mode = True
        self._scale = 1.0
        self._pan = QPointF()
        self._drag_origin = None
        self.unsetCursor()
        self.zoom_changed.emit(self._scale, True)
        self.update()

    def set_image(self, image):
        changed_size = self._image is None or self._image.size() != image.size()
        self._image = image
        if changed_size:
            self.fit_to_window()
        else:
            # Playback and single-frame seeks keep the region being inspected.
            self.update()

    def _fit_scale(self):
        if self._image is None or self._image.isNull():
            return 1.0
        return min(max(1,self.width()-4)/self._image.width(),
                   max(1,self.height()-4)/self._image.height())

    def image_rect(self):
        if self._image is None:
            return QRectF()
        width,height = self._image.width()*self._scale,self._image.height()*self._scale
        return QRectF((self.width()-width)/2+self._pan.x(),
                      (self.height()-height)/2+self._pan.y(),width,height)

    def _constrain_pan(self):
        if self._image is None:
            return
        xmax = max(0,(self._image.width()*self._scale-self.width()+4)/2)
        ymax = max(0,(self._image.height()*self._scale-self.height()+4)/2)
        self._pan = QPointF(max(-xmax,min(xmax,self._pan.x())),
                            max(-ymax,min(ymax,self._pan.y())))

    def fit_to_window(self):
        self._fit_mode = True
        self._scale = self._fit_scale()
        self._pan = QPointF()
        self.setCursor(Qt.CursorShape.OpenHandCursor if self._image is not None else Qt.CursorShape.ArrowCursor)
        self.zoom_changed.emit(self._scale, True)
        self.update()

    def zoom_to(self, scale, anchor=None):
        if self._image is None:
            return
        anchor = QPointF(anchor) if anchor is not None else QPointF(self.width()/2,self.height()/2)
        old = self.image_rect()
        image_point = (anchor-old.topLeft())/self._scale
        self._scale = max(self._fit_scale()*0.25,min(max(16.0,self._fit_scale()),float(scale)))
        self._fit_mode = False
        width,height = self._image.width()*self._scale,self._image.height()*self._scale
        origin = anchor-image_point*self._scale
        self._pan = origin-QPointF((self.width()-width)/2,(self.height()-height)/2)
        self._constrain_pan()
        self.zoom_changed.emit(self._scale, False)
        self.update()

    def zoom_in(self):
        self.zoom_to(self._scale*1.25)

    def zoom_out(self):
        self.zoom_to(self._scale/1.25)

    def actual_size(self):
        self.zoom_to(1.0)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if not delta:
            delta = event.pixelDelta().y()*3
        if self._image is not None and delta:
            steps = max(-8.0,min(8.0,delta/120))
            self.zoom_to(self._scale*1.25**steps,event.position())
        event.accept()

    def mousePressEvent(self, event):
        if event.button()==Qt.MouseButton.LeftButton and self._image is not None:
            self._drag_origin = event.position()
            self._drag_pan = QPointF(self._pan)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None:
            self._pan = self._drag_pan+event.position()-self._drag_origin
            self._constrain_pan()
            self.update()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button()==Qt.MouseButton.LeftButton and self._drag_origin is not None:
            self._drag_origin = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button()==Qt.MouseButton.LeftButton:
            self._drag_origin = None
            self.fit_to_window()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(),QColor(THEME['plot_bg']))
        if self._image is not None:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.setClipRect(self.rect().adjusted(1,1,-1,-1))
            p.drawImage(self.image_rect(),self._image)
            p.setClipping(False)
        else:
            p.setPen(QColor(THEME['plot_muted']))
            p.drawText(self.rect(),Qt.AlignmentFlag.AlignCenter,'打开 MJPEG 采集文件')
        p.setPen(QColor(THEME['plot_border']))
        p.drawRect(self.rect().adjusted(0,0,-1,-1))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fit_mode:
            self.fit_to_window()
        else:
            self._constrain_pan()
            self.update()


def numeric_columns(track, limit=512):
    if not track.rows:
        return []
    if track.value_columns:
        return track.value_columns[:limit]
    excluded = {"frame_index", "uvc_sequence", "record_index", "sample_index",
                "user_data_seq", "video_frame_time_ref"}
    out = []
    for key, value in track.rows[0].items():
        low = key.lower()
        if key in excluded or "timestamp" in low or "pts" in low or "generation" in low or "trigger" in low:
            continue
        if low in {"time", "time_us", "time_ms", "time_ns"}:
            continue
        try:
            if math.isfinite(float(value)):
                out.append(key)
        except (ValueError, TypeError):
            pass
    preferred = [x for x in ("x", "y", "z", "x_raw", "y_raw", "z_raw") if x in out]
    return (preferred + [x for x in out if x not in preferred])[:limit]


class SensorPlot(QWidget):
    """Plot against actual relative sample times, without interpolation of readings."""
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(170)
        self.track = None
        self.time_us = 0
        self.window_us = 2_000_000

    def set_position(self, track, time_us):
        self.track, self.time_us = track, time_us
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(THEME['plot_bg']))
        bounds = QRectF(54, 34, max(10, self.width()-72), max(10, self.height()-64))
        p.setPen(QColor(THEME['plot_grid']))
        for i in range(5):
            y = bounds.top() + i*bounds.height()/4
            p.drawLine(QPointF(bounds.left(), y), QPointF(bounds.right(), y))
        track = self.track
        if track is None or not track.rows:
            p.setPen(QColor(THEME['plot_muted']))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "选择一个传感器查看采样曲线")
            return
        cols = numeric_columns(track, 3)
        if not cols:
            p.setPen(QColor(THEME['plot_muted']))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "此设备没有可绘制的数值通道")
            return
        axis = track.aligned_timestamps_us
        lo, hi = self.time_us-self.window_us//2, self.time_us+self.window_us//2
        start = bisect.bisect_left(axis, lo)
        end = bisect.bisect_right(axis, hi)
        stride = max(1, (end-start)//600)
        series = []
        for col in cols:
            values = []
            for i in range(start, end, stride):
                try:
                    value = float(track.rows[i][col])
                    if math.isfinite(value):
                        values.append((axis[i], value))
                except (TypeError, ValueError, KeyError):
                    pass
            series.append(values)
        all_y = [v for values in series for _, v in values]
        ymin, ymax = (min(all_y), max(all_y)) if all_y else (-1, 1)
        pad = max((ymax-ymin)*0.08, 1e-6)
        ymin, ymax = ymin-pad, ymax+pad
        p.setPen(QColor(THEME['plot_muted']))
        p.drawText(2, int(bounds.top()+6), f"{ymax:.3g}")
        p.drawText(2, int(bounds.bottom()), f"{ymin:.3g}")
        p.drawText(int(bounds.left()), self.height()-8, "−1 s")
        p.drawText(int(bounds.center().x()-8), self.height()-8, "0")
        p.drawText(int(bounds.right()-24), self.height()-8, "+1 s")
        for k, (col, values) in enumerate(zip(cols, series)):
            color = QColor(COLORS[k])
            p.setPen(color)
            p.drawText(54+k*120, 21, col)
            p.setPen(QPen(color, 1.6))
            path = QPainterPath()
            previous_time = None
            # Break lines across missing stretches instead of implying measured data.
            typical_gap = (axis[-1]-axis[0])//max(1,len(axis)-1)
            for t, value in values:
                point = QPointF(bounds.left()+(t-lo)/self.window_us*bounds.width(),
                                bounds.bottom()-(value-ymin)/(ymax-ymin)*bounds.height())
                if previous_time is None or t-previous_time > max(typical_gap*5, 50_000):
                    path.moveTo(point)
                else:
                    path.lineTo(point)
                previous_time = t
            p.drawPath(path)
        p.setPen(QPen(QColor(THEME['plot_text']), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(bounds.center().x(), bounds.top()), QPointF(bounds.center().x(), bounds.bottom()))


class ChannelGrid(QWidget):
    """Current numerical channels; useful for tactile arrays without assuming geometry."""
    def __init__(self):
        super().__init__()
        self.track = None
        self.row = {}
        self.setMinimumHeight(150)
        self.setMouseTracking(True)
        self._cells = []
        self._palm_scale_track = None
        self._palm_scale = (0.5, 1.0)
        self.palm_sensitivity = 2.0

    def set_sample(self, track, row):
        self.track, self.row = track, row or {}
        if track is not None and track.kind == 'glove_palm':
            if self._palm_scale_track is not track:
                self._fit_palm_scale(track)
            self.setToolTip('掌心热图使用固定录制色阶，默认增强 2×；右键切换颜色灵敏度。数字与悬停值保持原始数据。')
        else:
            if track is None:
                self._palm_scale_track = None
            self.setToolTip('悬停查看通道原始值')
        self.update()

    @staticmethod
    def _finite_number(value):
        try:
            value = float(value)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _fit_palm_scale(self, track):
        """Fit once per selected recording, never normalize each displayed frame.

        A bounded, evenly spaced sample keeps long recordings responsive. Robust
        percentiles prevent a few bad cells from hiding the ordinary variations;
        this is a display transfer function, not a sensor calibration.
        """
        cols = numeric_columns(track, 512)
        rows = track.rows
        count = min(128, len(rows))
        indices = {round(i * (len(rows) - 1) / max(1, count - 1)) for i in range(count)}
        values = []
        for index in sorted(indices):
            for key in cols:
                value = self._finite_number(rows[index].get(key))
                if value is not None:
                    values.append(value)
        if not values:
            values = [value for key in cols
                      if (value := self._finite_number(self.row.get(key))) is not None]
        values.sort()
        if values:
            center = values[(len(values) - 1) // 2]
            low, high = (values[round((len(values) - 1) * q)] for q in (.01, .99))
            # GloveStudio palm values are raw sensor counts. Avoid division by
            # zero and extreme noise amplification for a constant recording.
            span = max(1.0, high - low)
            self._palm_scale = (center, span)
        else:
            self._palm_scale = (0.5, 1.0)
        self._palm_scale_track = track

    @property
    def palm_color_range(self):
        center, span = self._palm_scale
        half_span = span / (2 * self.palm_sensitivity)
        return center - half_span, center + half_span

    def set_palm_sensitivity(self, sensitivity):
        sensitivity = self._finite_number(sensitivity)
        if sensitivity is None or not 0.25 <= sensitivity <= 8:
            raise ValueError('掌心颜色灵敏度必须在 0.25× 至 8× 之间')
        self.palm_sensitivity = sensitivity
        self.update()

    def palm_color(self, value):
        """Fixed colors for raw values; values outside the shown scale saturate."""
        value = self._finite_number(value)
        if value is None:
            return QColor(THEME['alternate'])
        low, high = self.palm_color_range
        fraction = max(0.0, min(1.0, (value - low) / (high - low)))
        stops = [(23, 54, 93), (20, 100, 180), (24, 191, 190),
                 (245, 220, 82), (240, 90, 71)]
        position = fraction * (len(stops) - 1)
        index = min(len(stops) - 2, int(position))
        weight = position - index
        return QColor(*(round(a + (b - a) * weight)
                        for a, b in zip(stops[index], stops[index + 1])))

    def contextMenuEvent(self, event):
        if self.track is None or self.track.kind != 'glove_palm':
            super().contextMenuEvent(event)
            return
        menu = QMenu(self)
        menu.addSection('掌心颜色灵敏度（原始数据不变）')
        for gain in (1.0, 2.0, 4.0):
            action = menu.addAction(f'{gain:g}×' + (' · 默认' if gain == 2 else ''))
            action.setCheckable(True)
            action.setChecked(self.palm_sensitivity == gain)
            action.triggered.connect(lambda _checked=False, value=gain: self.set_palm_sensitivity(value))
        menu.exec(event.globalPos())
        menu.deleteLater()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(THEME['surface']))
        cols = numeric_columns(self.track, 512) if self.track else []
        self._cells = []
        if not cols:
            p.setPen(QColor(THEME['muted']))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "CSV 数值通道可在这里查看")
            return
        shape = self.track.metadata.get('grid_shape')
        if shape and len(shape)==2 and shape[0]*shape[1]==len(cols):
            nrows,ncols = shape
        else:
            ncols = min(8, max(3, math.ceil(math.sqrt(len(cols)*1.8))))
            nrows = math.ceil(len(cols)/ncols)
        dense = len(cols)>32
        palm = self.track.kind == 'glove_palm'
        top = 32 if dense else 8
        cell_w = (self.width()-16)/ncols
        cell_h = min(80, (self.height()-top-8)/nrows)
        finite_values=[]
        for key in cols:
            try:
                value=float(self.row.get(key,''))
                if math.isfinite(value):finite_values.append(value)
            except (TypeError,ValueError):pass
        low,high=(min(finite_values),max(finite_values)) if finite_values else (0,1)
        if dense:
            p.setPen(QColor(THEME['muted']))
            if palm:
                color_low, color_high = self.palm_color_range
                header = f'{nrows} × {ncols} · 颜色增强 {self.palm_sensitivity:g}× · 固定色阶 {color_low:.5g} ~ {color_high:.5g} · 右键调灵敏度'
            else:
                header = f'{nrows} × {ncols}  ·  当前帧范围 {low:.5g} ~ {high:.5g}  ·  原始值，悬停查看通道'
            p.drawText(8,20,self.fontMetrics().elidedText(header, Qt.TextElideMode.ElideRight, max(0,self.width()-16)))
            font=self.font()
            font.setPointSize(8)
            p.setFont(font)
        for i, key in enumerate(cols):
            r = QRectF(8+(i%ncols)*cell_w, top+(i//ncols)*cell_h, cell_w-3, cell_h-3)
            p.setPen(Qt.PenStyle.NoPen)
            color=QColor(THEME['alternate'])
            if dense and palm:
                color = self.palm_color(self.row.get(key))
            elif dense:
                try:
                    v=float(self.row.get(key,''))
                    if math.isfinite(v):
                        f=max(0,min(1,(v-low)/max(1e-12,high-low)))
                        color=QColor(int(25+50*f),int(54+165*f),int(76+110*f))
                except (TypeError,ValueError):pass
            p.setBrush(color)
            p.drawRoundedRect(r, 5, 5)
            self._cells.append((r,key,str(self.row.get(key,'—'))))
            if dense:
                p.setPen(QColor('#06151f') if color.lightness()>120 else QColor('#e5f2f9'))
                try:text=f"{float(self.row.get(key,'')):.3g}"
                except (TypeError,ValueError):text='—'
                if cell_h>=17:p.drawText(r,Qt.AlignmentFlag.AlignCenter,text)
                continue
            p.setPen(QColor(THEME['muted']))
            p.drawText(r.adjusted(7, 4, -4, -r.height()/2), Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter, str(key))
            p.setPen(QColor(THEME['accent']))
            value = str(self.row.get(key, "—"))
            p.drawText(r.adjusted(7, r.height()/2-4, -4, -2), Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter, value[:18])

    def mouseMoveEvent(self,event):
        for rect,key,value in self._cells:
            if rect.contains(event.position()):
                QToolTip.showText(event.globalPosition().toPoint(),f'{key} = {value}',self)
                return
        QToolTip.hideText()


class TimelineSlider(QWidget):
    """Decorative missing-metadata markers below the standard, keyboard-accessible slider."""
    def __init__(self):
        super().__init__()
        self.setFixedHeight(10)
        self.positions = []

    def paintEvent(self, event):
        p = QPainter(self)
        p.setPen(QPen(QColor(THEME['warning']), 3))
        for pos in self.positions:
            x = 8+pos*max(1,self.width()-16)
            p.drawLine(QPointF(x, 0), QPointF(x, 8))
