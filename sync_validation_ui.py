"""Interactive, offline photographed-clock comparison inside DayanSyncMonitor."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)


from theme import THEME


DEFAULT_LEFT = (.12, .36, .24, .19)
DEFAULT_RIGHT = (.58, .36, .24, .19)
EXPLANATION = (
    '以每侧曝光开始时间为主，首行接收时间并列诊断。差值 = 硬件时间 − 画面数字。'
    '拍屏结果包含显示刷新、数字保持和曝光行时序，未经光学延迟标定不能解释为纯时钟误差。'
    '当前 13 位数字的分辨率是 1 ms；使用微秒运算不代表微秒测量精度。'
)


def _label(text, color=None):
    w=QLabel(text)
    w.setWordWrap(True)
    w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if color:w.setStyleSheet('color:'+color)
    return w


class ROISelector(QWidget):
    changed=pyqtSignal(str,object)

    def __init__(self):
        super().__init__()
        self.image=None
        self.rois={'left':DEFAULT_LEFT,'right':DEFAULT_RIGHT}
        self.side='left'
        self.origin=None
        self.setMinimumSize(640,240)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setToolTip('按住左键框选完整时间数字，左右区域分别识别；坐标对应原始画面')

    def image_rect(self):
        if self.image is None:return QRectF()
        scale=min(self.width()/self.image.width(),self.height()/self.image.height())
        size=QPointF(self.image.width()*scale,self.image.height()*scale)
        return QRectF((self.width()-size.x())/2,(self.height()-size.y())/2,size.x(),size.y())

    def set_image(self,image):
        self.image=image
        self.update()

    def _normalized(self,pos):
        r=self.image_rect()
        return QPointF(max(0,min(1,(pos.x()-r.left())/max(1,r.width()))),
                       max(0,min(1,(pos.y()-r.top())/max(1,r.height()))))

    def mousePressEvent(self,event):
        if event.button()==Qt.MouseButton.LeftButton and self.image_rect().contains(event.position()):
            self.origin=self._normalized(event.position())
            event.accept()

    def mouseMoveEvent(self,event):
        if self.origin is not None:
            point=self._normalized(event.position())
            rect=QRectF(self.origin,point).normalized()
            if rect.width()>.002 and rect.height()>.002:
                self.rois[self.side]=(rect.x(),rect.y(),rect.width(),rect.height())
                self.changed.emit(self.side,self.rois[self.side])
                self.update()

    def mouseReleaseEvent(self,event):
        if event.button()==Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            self.origin=None

    def paintEvent(self,event):
        p=QPainter(self)
        p.fillRect(self.rect(),QColor(THEME['plot_bg']))
        if self.image is None:return
        target=self.image_rect()
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.drawImage(target,self.image)
        for side,roi in self.rois.items():
            if roi is None:continue
            x,y,w,h=roi
            rect=QRectF(target.left()+x*target.width(),target.top()+y*target.height(),w*target.width(),h*target.height())
            color=QColor('#5bd7c2' if side=='left' else '#f6bc78')
            p.setPen(QPen(color,2))
            p.drawRect(rect)
            p.drawText(QPointF(rect.left()+3,max(target.top()+16,rect.top()-4)),('左眼' if side=='left' else '右眼')+' OCR')


class AnalysisWorker(QThread):
    progress=pyqtSignal(int,int)
    row_ready=pyqtSignal(object)
    completed=pyqtSignal(object)
    failed=pyqtSignal(str)

    def __init__(self,path,config,ocr=None):
        super().__init__()
        self.path,self.config,self.ocr=path,config,ocr

    def run(self):
        try:
            from sync_analysis import analyze_video
            result=analyze_video(self.path,self.config,ocr=self.ocr,
                on_progress=self.progress.emit,on_row=self.row_ready.emit,
                cancelled=self.isInterruptionRequested)
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


class TimeDifferencePlot(QWidget):
    """Display observed offsets over recorded time, retaining gaps and outliers."""
    def __init__(self):
        super().__init__()
        self.rows=[]
        self.setMinimumHeight(210)

    def set_rows(self,rows):
        self.rows=rows
        self.update()

    def paintEvent(self,event):
        p=QPainter(self);p.fillRect(self.rect(),QColor(THEME['plot_bg']))
        area=QRectF(72,48,max(10,self.width()-90),max(10,self.height()-89))
        series=[]
        for side,name,color in [('left','左','#5bd7c2'),('right','右','#82aaff')]:
            for field,title,dash in [('exposure_delta_us','曝光',False),('rx_delta_us','接收',True)]:
                points=[]
                for row in self.rows:
                    t=row.get(side+'_hardware_exposure_us')
                    value=row.get(side+'_'+field)
                    if t is not None and value is not None:points.append((t,value,row['frame_number'],row.get('needs_review',False)))
                series.append((name+title,color,dash,points))
        all_points=[point for _,_,_,values in series for point in values]
        if not all_points:
            p.setPen(QColor(THEME['plot_muted']));p.drawText(self.rect(),Qt.AlignmentFlag.AlignCenter,'完成分析后显示表观时间差曲线；缺失或未接受的读数留空')
            return
        origin=min(point[0] for point in all_points);end=max(point[0] for point in all_points)
        low=min(point[1] for point in all_points)/1000;high=max(point[1] for point in all_points)/1000
        padding=max((high-low)*.07,.2);low-=padding;high+=padding
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for i in range(5):
            y=area.top()+area.height()*i/4
            p.setPen(QColor(THEME['plot_grid']));p.drawLine(QPointF(area.left(),y),QPointF(area.right(),y))
            p.setPen(QColor(THEME['plot_muted']));p.drawText(4,int(y+5),f'{high-(high-low)*i/4:.2f}')
        p.setPen(QColor(THEME['plot_muted']));p.drawText(5,23,'差值 ms')
        p.drawText(int(area.left()),self.height()-12,'0 s')
        p.drawText(int(area.right()-95),self.height()-12,f'{(end-origin)/1e6:.3f} s')
        p.drawText(int(area.center().x()-100),self.height()-12,'相对原始曝光时间')
        review_points=[]
        for k,(title,color,dash,values) in enumerate(series):
            p.setPen(QPen(QColor(color),1.5,Qt.PenStyle.DashLine if dash else Qt.PenStyle.SolidLine))
            p.drawLine(QPointF(90+k*165,20),QPointF(116+k*165,20));p.drawText(122+k*165,25,title)
            path=QPainterPath();previous=None
            for t,v,frame,review in values:
                point=QPointF(area.left()+(t-origin)/max(1,end-origin)*area.width(),
                              area.bottom()-(v/1000-low)/(high-low)*area.height())
                if previous is None or frame-previous>1:path.moveTo(point)
                else:path.lineTo(point)
                if review:review_points.append(point)
                previous=frame
            p.drawPath(path)
        p.setPen(QPen(QColor('#f4ba77'),2))
        for point in review_points:p.drawPoint(point)
        p.drawText(max(5,self.width()-230),25,'橙点：待复核记录')


class SyncValidationDialog(QDialog):
    frame_requested=pyqtSignal(int)
    analysis_available=pyqtSignal(object)

    def __init__(self,source,current_index=0,parent=None):
        super().__init__(parent)
        self.source=source
        self.worker=None
        self.result=None
        self.rows=[]
        self._preview=False
        self._shown_summary=None
        self.setWindowTitle('DayanSyncMonitor · 拍屏时间域核对')
        self.resize(1500,1040)
        root=QVBoxLayout(self)
        root.setSpacing(8)
        title=_label('拍屏时间域核对：逐帧 OCR × 原始硬件时间',THEME['accent'])
        title.setStyleSheet(f"font-size:19px;font-weight:600;color:{THEME['accent']}")
        root.addWidget(title)
        root.addWidget(_label(EXPLANATION,THEME['warning']))
        self.selector=ROISelector()
        root.addWidget(self.selector,2)

        frame_row=QHBoxLayout()
        frame_row.addWidget(_label('预览帧'))
        self.preview_frame=QSpinBox()
        self.preview_frame.setRange(1,len(source.frames))
        self.preview_frame.setValue(max(1,min(len(source.frames),current_index+1)))
        self.preview_frame.valueChanged.connect(lambda:self.show_frame())
        frame_row.addWidget(self.preview_frame)
        show=QPushButton('显示此帧')
        show.clicked.connect(self.show_frame)
        frame_row.addWidget(show)
        frame_row.addWidget(_label('拖动框选'))
        self.eye=QComboBox()
        self.eye.addItem('左相机数字区域','left')
        self.eye.addItem('右相机数字区域','right')
        self.eye.currentIndexChanged.connect(lambda:self._set_eye())
        frame_row.addWidget(self.eye)
        reset=QPushButton('示例区域')
        reset.setToolTip('适用于当前笔记本拍屏录制；请在预览中确认数字完整位于框内')
        reset.clicked.connect(self.reset_rois)
        frame_row.addWidget(reset)
        frame_row.addStretch()
        load=QPushButton('载入核对结果')
        load.clicked.connect(self.load_results)
        frame_row.addWidget(load)
        root.addLayout(frame_row)

        roi_row=QHBoxLayout()
        self.roi_edits={}
        for side,text in [('left','左眼 ROI'),('right','右眼 ROI')]:
            roi_row.addWidget(_label(text))
            edit=QLineEdit()
            edit.setToolTip('归一化 x,y,width,height；留空表示不识别该相机')
            self.roi_edits[side]=edit
            edit.editingFinished.connect(lambda s=side:self._roi_edited(s))
            roi_row.addWidget(edit,1)
        roi_row.addWidget(_label('坐标 0..1'))
        root.addLayout(roi_row)
        self.selector.changed.connect(self._roi_changed)
        self.reset_rois()

        config_row=QHBoxLayout()
        config_row.addWidget(_label('分析范围'))
        self.start=QSpinBox();self.end=QSpinBox();self.stride=QSpinBox()
        for control in (self.start,self.end,self.stride):control.setRange(1,len(source.frames))
        self.end.setValue(len(source.frames))
        for text,control in [('开始帧',self.start),('结束帧',self.end),('步长',self.stride)]:
            config_row.addWidget(_label(text));config_row.addWidget(control)
        config_row.addWidget(_label('置信门限'))
        self.confidence=QDoubleSpinBox()
        self.confidence.setRange(0,1);self.confidence.setDecimals(2);self.confidence.setSingleStep(.01);self.confidence.setValue(.85)
        config_row.addWidget(self.confidence)
        config_row.addStretch()
        self.preview_button=QPushButton('识别预览帧')
        self.preview_button.clicked.connect(lambda:self.start_analysis(True))
        config_row.addWidget(self.preview_button)
        self.analyze_button=QPushButton('逐帧分析')
        self.analyze_button.setObjectName('primary')
        self.analyze_button.clicked.connect(lambda:self.start_analysis(False))
        config_row.addWidget(self.analyze_button)
        self.cancel_button=QPushButton('停止')
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_analysis)
        config_row.addWidget(self.cancel_button)
        root.addLayout(config_row)

        self.calibration=QGroupBox('可选标定参数 · 未知请留空，不自动猜测')
        calibration_layout=QHBoxLayout(self.calibration)
        self.parameters={}
        for key,text in [('exposure_duration_us','曝光时长 μs'),('sensor_row_readout_us','整帧逐行读出 μs'),
                         ('display_latency_us','已标定显示延迟 μs'),('screen_update_period_us','实测数字更新周期 μs')]:
            calibration_layout.addWidget(_label(text))
            edit=QLineEdit();edit.setPlaceholderText('未知');edit.setMaximumWidth(135)
            self.parameters[key]=edit;calibration_layout.addWidget(edit)
        root.addWidget(self.calibration)

        self.preview_label=_label('先将左右框放在完整时间数字处，再“识别预览帧”。OCR 只读画面，不使用硬件时间修补数字。',THEME['muted'])
        root.addWidget(self.preview_label)
        self.progress=QProgressBar();self.progress.setValue(0)
        root.addWidget(self.progress)
        scope_row=QHBoxLayout()
        scope_row.addWidget(_label('统计范围'))
        self.stat_scope=QComboBox()
        self.stat_scope.addItem('全部自动接受读数（含待复核）','statistics')
        self.stat_scope.addItem('未标记复核子集（不代表真值）','unflagged_subset_statistics')
        self.stat_scope.currentIndexChanged.connect(lambda:self._show_summary(self._shown_summary) if self._shown_summary else None)
        scope_row.addWidget(self.stat_scope)
        scope_row.addStretch()
        root.addLayout(scope_row)
        tabs=QTabWidget()
        self.metrics=QTableWidget(0,10)
        self.metrics.setHorizontalHeaderLabels(['指标（ms）','有效帧','中位数','均值','MAE','P95 |Δ|','标准差','最小','最大','表观漂移 ppm'])
        self.metrics.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.metrics.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tabs.addTab(self.metrics,'统计概览')
        self.table=QTableWidget(0,10)
        self.table.setHorizontalHeaderLabels(['帧号','左屏幕 Unix','左置信度','左曝光 Δms','左接收 Δms',
                                             '右屏幕 Unix','右置信度','右曝光 Δms','右接收 Δms','识别状态'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(9,QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(self.review_row)
        tabs.addTab(self.table,'逐帧明细（双击查看画面）')
        self.trend=TimeDifferencePlot()
        tabs.addTab(self.trend,'表观差值曲线')
        tabs.setMinimumHeight(230)
        root.addWidget(tabs,2)
        self.summary_label=_label('尚未分析；原始硬件时间缺失的帧保留记录，但不以估算值参加误差统计。',THEME['muted'])
        root.addWidget(self.summary_label)
        bottom=QHBoxLayout()
        self.save_button=QPushButton('导出逐帧 CSV + JSON 报告')
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.export_results)
        bottom.addWidget(self.save_button)
        save_config=QPushButton('保存 ROI / 参数配置')
        save_config.clicked.connect(self.save_config)
        bottom.addWidget(save_config)
        load_config=QPushButton('载入配置')
        load_config.clicked.connect(self.load_config)
        bottom.addWidget(load_config)
        bottom.addStretch()
        close=QPushButton('关闭');close.clicked.connect(self.close)
        bottom.addWidget(close)
        root.addLayout(bottom)
        self.show_frame(emit=False)

    def _set_eye(self):
        self.selector.side=self.eye.currentData()

    def _roi_changed(self,side,roi):
        self.roi_edits[side].setText(','.join(f'{v:.6f}' for v in roi))

    def reset_rois(self):
        for side,roi in [('left',DEFAULT_LEFT),('right',DEFAULT_RIGHT)]:
            self.selector.rois[side]=roi
            if side in self.roi_edits:self._roi_changed(side,roi)
        self.selector.update()

    def _read_roi(self,side):
        text=self.roi_edits[side].text().strip()
        if not text:return None
        try:
            values=tuple(float(x.strip()) for x in text.split(','))
            from sync_analysis import _validate_roi
            _validate_roi(values)
            return values
        except (ValueError,TypeError):
            raise ValueError(('左' if side=='left' else '右')+'眼 ROI 需要 0..1 的 x,y,width,height')

    def _roi_edited(self,side):
        try:
            self.selector.rois[side]=self._read_roi(side)
            self.selector.update()
        except ValueError as exc:self.preview_label.setText(str(exc))

    def show_frame(self,*_,emit=True):
        index=self.preview_frame.value()-1
        image=QImage.fromData(self.source.read_jpeg(index))
        if image.isNull():
            self.preview_label.setText(f'第 {index+1} 帧无法解码')
            return
        self.selector.set_image(image)
        if emit:self.frame_requested.emit(index+1)

    def get_config(self,preview=False):
        from sync_analysis import AnalysisConfig
        params={}
        for key,edit in self.parameters.items():
            text=edit.text().strip()
            params[key]=int(text) if text else None
        first=self.preview_frame.value() if preview else self.start.value()
        last=first if preview else self.end.value()
        return AnalysisConfig(roi_left=self._read_roi('left'),roi_right=self._read_roi('right'),
            start_frame=first,end_frame=last,stride=1 if preview else self.stride.value(),
            confidence_threshold=self.confidence.value(),**params)

    def start_analysis(self,preview=False):
        if self.worker and self.worker.isRunning():return
        try:config=self.get_config(preview)
        except (ValueError,TypeError) as exc:
            QMessageBox.warning(self,'分析配置有误',str(exc));return
        self._preview=preview
        if preview:self.show_frame()
        if not preview:
            self.rows=[];self.table.setRowCount(0);self.metrics.setRowCount(0)
            self._shown_summary=None
            self.trend.set_rows([])
            self.result=None;self.save_button.setEnabled(False)
            self.summary_label.setText('分析进行中；完成后显示本次结果。')
        self.worker=AnalysisWorker(str(self.source.path),config)
        self.worker.progress.connect(self._progress)
        self.worker.row_ready.connect(self._row_ready)
        self.worker.completed.connect(self._completed)
        self.worker.failed.connect(self._failed)
        self.analyze_button.setEnabled(False);self.preview_button.setEnabled(False);self.cancel_button.setEnabled(True)
        self._enable_config(False)
        self.preview_label.setText('正在初始化离线识别并读取原始帧；可以随时停止。')
        self.progress.setRange(0,100);self.progress.setValue(0)
        self.worker.start()

    def _progress(self,done,total):
        self.progress.setValue(done*100//max(1,total))
        self.progress.setFormat(f'{done:,} / {total:,} 帧  ·  %p%')

    def _row_ready(self,row):
        if self._preview:return
        self.rows.append(row)
        self._append_table(row)

    @staticmethod
    def _number(value,decimals=3):
        return '—' if value is None else f'{value:.{decimals}f}'

    def _append_table(self,row):
        def raw(side):
            stamp=row.get(side+'_screen_timestamp_us')
            unit=row.get(side+'_screen_timestamp_unit')
            return str(stamp//1000)+' ms' if stamp is not None and unit=='ms' else str(stamp)+' μs' if stamp is not None else '—'
        values=[str(row['frame_number'])]
        for side in ('left','right'):
            values += [raw(side),self._number(row.get(side+'_ocr_confidence'),2),
                self._number(row.get(side+'_exposure_delta_us')/1000 if row.get(side+'_exposure_delta_us') is not None else None),
                self._number(row.get(side+'_rx_delta_us')/1000 if row.get(side+'_rx_delta_us') is not None else None)]
        statuses=[str(row.get('left_ocr_status')),str(row.get('right_ocr_status'))]
        if not row.get('metadata_present'):statuses.append('硬件时间缺失')
        if row.get('needs_review'):statuses.append('待复核')
        values.append(' / '.join(statuses))
        index=self.table.rowCount();self.table.insertRow(index)
        for col,value in enumerate(values):
            item=QTableWidgetItem(value)
            if col==9:item.setToolTip(json.dumps(row,ensure_ascii=False,indent=2))
            self.table.setItem(index,col,item)

    def _idle(self):
        self.analyze_button.setEnabled(True);self.preview_button.setEnabled(True);self.cancel_button.setEnabled(False)
        self._enable_config(True)

    def _enable_config(self,enabled):
        for control in [*self.roi_edits.values(),self.eye,self.start,self.end,self.stride,self.confidence,self.calibration,self.selector]:
            control.setEnabled(enabled)

    def _completed(self,result):
        self._idle()
        if self._preview:
            if not result.rows:
                self.preview_label.setText('预览已停止，未处理帧。');return
            row=result.rows[0]
            messages=[]
            for side,name in [('left','左眼'),('right','右眼')]:
                value=row.get(side+'_exposure_delta_us')
                stamp=row.get(side+'_screen_timestamp_us')
                shown=str(stamp//1000)+' ms' if stamp is not None and row.get(side+'_screen_timestamp_unit')=='ms' else str(stamp)+' μs' if stamp is not None else '未接受读数'
                suffix='；硬件曝光时间缺失，不作误差比较' if row.get(side+'_hardware_exposure_us') is None else ''
                messages.append(f"{name}：{shown}，{row.get(side+'_ocr_status')}，置信度 {self._number(row.get(side+'_ocr_confidence'),3)}，曝光表观差 {self._number(value/1000 if value is not None else None)} ms"+suffix)
            self.preview_label.setText(f"第 {row['frame_number']} 帧\n"+'\n'.join(messages))
            self.preview_label.setToolTip(json.dumps(row,ensure_ascii=False,indent=2))
            self.analysis_available.emit(result)
            return
        self.result=result
        self.rows=result.rows
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(0)
        for row in self.rows:self._append_table(row)
        self.table.setUpdatesEnabled(True)
        self.trend.set_rows(self.rows)
        self._show_summary(result.summary)
        self.save_button.setEnabled(bool(self.rows))
        self.analysis_available.emit(result)
        self.preview_label.setText('已停止，已处理的帧仍可导出。' if result.cancelled else '分析完成；双击逐帧明细可检查原始画面及识别结果。')

    def _show_summary(self,summary):
        self._shown_summary=summary
        self.metrics.setRowCount(0)
        texts=[]
        for side,name in [('left','左'),('right','右')]:
            eye=summary.get('eyes',{}).get(side,{})
            if not eye.get('selected'):continue
            texts.append(f"{name}眼：OCR有效 {eye.get('ocr_accepted_frames',0):,}，可比较 {eye.get('valid_comparison_frames',0):,}，硬件时间缺失 {eye.get('missing_hardware_frames',0):,}")
            for key,title in [('exposure_delta','曝光 − 屏幕'),('rx_delta','接收 − 屏幕'),('pipeline_delta','接收 − 曝光'),('corrected_observed_delta','校正后表观差')]:
                stats=eye.get(self.stat_scope.currentData(),{}).get(key,{})
                if key=='corrected_observed_delta' and not stats.get('count'):continue
                row=self.metrics.rowCount();self.metrics.insertRow(row)
                values=[name+title,str(stats.get('count',0))]+[self._number(stats.get(k)) for k in ('median','signed_mean','mae','p95_abs','std','min','max','drift_ppm')]
                for col,value in enumerate(values):self.metrics.setItem(row,col,QTableWidgetItem(value))
        texts.append(f"待复核 {summary.get('needs_review_frames',0):,} 帧，左右读数不一致 {summary.get('pair_disagreement_frames',0):,} 帧")
        self.summary_label.setText('  ·  '.join(texts)+'\n统计基于识别接受的子集；待复核标记保留，不自动修正。未完成显示链路独立标定，尚不能确定纯时钟同步误差。')

    def _failed(self,message):
        self._idle()
        self.preview_label.setText('分析未完成：'+message)
        QMessageBox.warning(self,'拍屏核对未完成',message)

    def cancel_analysis(self):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption()
            self.cancel_button.setEnabled(False)
            self.preview_label.setText('正在停止，当前帧处理结束后保留已完成结果。')

    def review_row(self,row,_):
        if 0<=row<len(self.rows):
            self.preview_frame.setValue(self.rows[row]['frame_number'])
            self.show_frame()
            item=self.rows[row]
            self.preview_label.setText('原始 OCR：左 '+str(item.get('left_ocr_text'))+' / 右 '+str(item.get('right_ocr_text'))+
                                      '；状态：'+str(item.get('left_ocr_status'))+' / '+str(item.get('right_ocr_status')))

    def export_results(self):
        if self.result is None:return
        path,_=QFileDialog.getSaveFileName(self,'导出逐帧核对结果',str(self.source.path.stem)+'_screen_sync.csv','CSV (*.csv)')
        if not path:return
        try:
            from sync_analysis import export_analysis
            csv_path,json_path=export_analysis(self.result,Path(path).with_suffix(''))
            self.preview_label.setText(f'已导出 {csv_path} 和 {json_path}')
        except (OSError,ValueError) as exc:QMessageBox.warning(self,'导出失败',str(exc))

    def save_config(self):
        try:config=asdict(self.get_config())
        except (ValueError,TypeError) as exc:
            QMessageBox.warning(self,'配置无效',str(exc));return
        path,_=QFileDialog.getSaveFileName(self,'保存分析配置','screen_sync_config.json','JSON (*.json)')
        if path:
            try:Path(path).write_text(json.dumps(config,ensure_ascii=False,indent=2),encoding='utf-8')
            except OSError as exc:QMessageBox.warning(self,'保存失败',str(exc))

    def load_config(self):
        if self.worker and self.worker.isRunning():return
        path,_=QFileDialog.getOpenFileName(self,'载入分析配置','','JSON (*.json)')
        if not path:return
        try:
            from sync_analysis import AnalysisConfig
            config=AnalysisConfig(**json.loads(Path(path).read_text(encoding='utf-8')))
            self._apply_config(asdict(config))
        except (OSError,ValueError,TypeError) as exc:QMessageBox.warning(self,'配置无效',str(exc))

    def _apply_config(self,config):
        for side in ('left','right'):
            roi=config.get('roi_'+side)
            if roi is not None and not isinstance(roi[0],(int,float)):
                xs=[p[0] for p in roi];ys=[p[1] for p in roi]
                roi=(min(xs),min(ys),max(xs)-min(xs),max(ys)-min(ys))
                self.preview_label.setText('四点透视配置可在命令行使用；当前界面以包围矩形显示，请重新确认 ROI。')
            self.selector.rois[side]=roi
            self.roi_edits[side].setText(','.join(str(v) for v in roi) if roi is not None else '')
        self.selector.update()
        self.start.setValue(config.get('start_frame',1));self.end.setValue(config.get('end_frame') or len(self.source.frames))
        self.stride.setValue(config.get('stride',1));self.confidence.setValue(config.get('confidence_threshold',.85))
        for key,edit in self.parameters.items():
            value=config.get(key);edit.setText(str(value) if value is not None else '')

    def load_results(self,path=None):
        if self.worker and self.worker.isRunning():
            self.preview_label.setText('请先停止或等待当前分析结束，再载入其他结果。')
            return
        if isinstance(path,bool):path=None
        if not path:
            path,_=QFileDialog.getOpenFileName(self,'载入已完成分析','','JSON (*.json)')
        if not path:return
        try:
            payload=json.loads(Path(path).read_text(encoding='utf-8'))
            from sync_analysis import AnalysisResult
            if not isinstance(payload,dict):raise ValueError('报告根节点必须是 JSON 对象')
            if not isinstance(payload.get('summary'),dict) or not isinstance(payload.get('config'),dict):
                raise ValueError('报告需要有效的 summary 和 config 对象')
            rows=payload.get('rows')
            if not isinstance(rows,list) or not all(isinstance(r,dict) for r in rows) or not payload.get('summary'):
                raise ValueError('请选择包含逐帧 rows 与 summary 的核对报告 JSON')
            if any(type(r.get('frame_number')) is not int or not 1<=r['frame_number']<=len(self.source.frames) for r in rows):
                raise ValueError('报告帧号与当前视频不兼容')
            from sync_analysis import source_identity
            identity=payload['summary'].get('source_identity')
            if not identity or identity!=source_identity(self.source):
                raise ValueError('报告的视频指纹与当前视频不一致，或旧报告缺少指纹；请使用当前视频重新分析。')
            from sync_analysis import AnalysisConfig
            AnalysisConfig(**payload['config'])
            required={'frame_number','left_ocr_status','right_ocr_status','left_ocr_text','right_ocr_text',
                      'left_screen_timestamp_us','right_screen_timestamp_us'}
            if any(not required.issubset(r) for r in rows):raise ValueError('逐帧记录缺少必要字段')
            self.result=AnalysisResult(rows=rows,summary=payload['summary'],config=payload.get('config',{}),cancelled=bool(payload.get('cancelled')))
            self.rows=rows;self.table.setRowCount(0)
            self.trend.set_rows(rows)
            self.table.setUpdatesEnabled(False)
            for row in rows:self._append_table(row)
            self.table.setUpdatesEnabled(True)
            self._show_summary(self.result.summary);self.save_button.setEnabled(bool(rows))
            if self.result.config:self._apply_config(self.result.config)
            self.preview_label.setText(f'已载入 {len(rows):,} 帧核对记录，可双击检查。')
            self.progress.setValue(100)
            self.progress.setFormat(f'已载入 {len(rows):,} 帧记录')
            self.analysis_available.emit(self.result)
        except (OSError,ValueError,TypeError,KeyError) as exc:QMessageBox.warning(self,'载入失败',str(exc))

    def closeEvent(self,event):
        if self.worker and self.worker.isRunning():
            self.worker.requestInterruption()
            self.worker.wait()
        super().closeEvent(event)
