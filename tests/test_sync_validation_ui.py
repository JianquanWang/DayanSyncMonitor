"""Screen-clock UI acceptance, independent of OCR models and private videos."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import sys
import time

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt6.QtCore import QBuffer,QByteArray,QIODevice,QPoint,QPointF,Qt,QEvent
from PyQt6.QtGui import QColor,QImage,QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication,QDialog,QMessageBox

from app import MainWindow
from mjpeg import MjpegSource
from sync_analysis import AnalysisConfig,analyze_source,export_analysis
import sync_validation_ui as ui


BASE=1_796_190_451_746_000


def wait_for(app,predicate,timeout=10):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        app.processEvents()
        if predicate():return
        time.sleep(.002)
    raise AssertionError('screen-clock UI condition timed out')


@pytest.fixture(scope='module')
def qapp():
    app=QApplication.instance() or QApplication([])
    yield app


def jpeg(color,stamp):
    image=QImage(320,120,QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    data=QByteArray();buffer=QBuffer(data)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer,'JPEG',90)
    buffer.close();encoded=bytes(data)
    if stamp is None:return encoded
    payload=bytearray(88);payload[:4]=b'YCTC'
    struct.pack_into('<HH',payload,4,3,len(payload))
    for offset in (8,16):struct.pack_into('<Q',payload,offset,stamp+10_000)
    for offset in (40,48,72):struct.pack_into('<Q',payload,offset,stamp)
    return encoded[:2]+b'\xff\xef'+struct.pack('>H',len(payload)+2)+payload+encoded[2:]


@pytest.fixture
def source(tmp_path,qapp):
    path=tmp_path/'相机 capture.mjpeg'
    path.write_bytes(jpeg('red',BASE+100_000)+jpeg('green',None)+jpeg('blue',BASE+120_000))
    with MjpegSource(path) as source:
        yield source


class PixelOCR:
    """Reads color only to audit which source frame the worker received."""
    def __init__(self):self.seen=[]
    def recognize(self,image,roi=None):
        self.seen.append(image.pixelColor(0,0).name())
        return dict(timestamp_us=BASE,raw_text=str(BASE//1000),confidence=.99,
                    timestamp_unit='ms',status='ok',notes=[])


@pytest.fixture
def fake_ocr_worker(monkeypatch):
    original=ui.AnalysisWorker
    created=[]
    def factory(path,config):
        ocr=PixelOCR();worker=original(path,config,ocr=ocr)
        created.append((worker,ocr))
        return worker
    monkeypatch.setattr(ui,'AnalysisWorker',factory)
    return created


@pytest.fixture
def warnings(monkeypatch):
    items=[]
    monkeypatch.setattr(QMessageBox,'warning',lambda *args:items.append(str(args[-1])))
    return items


def test_roi_drag_and_text_editor_reference_original_image_coordinates(source,qapp,warnings):
    dialog=ui.SyncValidationDialog(source)
    dialog.show();qapp.processEvents()
    try:
        canvas=dialog.selector;rect=canvas.image_rect()
        start=QPoint(round(rect.left()+rect.width()*.1),round(rect.top()+rect.height()*.2))
        end=QPoint(round(rect.left()+rect.width()*.35),round(rect.top()+rect.height()*.55))
        QTest.mousePress(canvas,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,start)
        move=QMouseEvent(QEvent.Type.MouseMove,QPointF(end),Qt.MouseButton.NoButton,
                         Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(canvas,move)
        QTest.mouseRelease(canvas,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,end)
        assert canvas.rois['left']==pytest.approx((.1,.2,.25,.35),abs=.003)
        assert dialog.get_config().roi_left==pytest.approx(canvas.rois['left'],abs=1e-6)
        dialog.roi_edits['right'].setText('')
        dialog._roi_edited('right')
        assert dialog.get_config().roi_right is None
        dialog.roi_edits['left'].setText('.95,.1,.2,.2')
        with pytest.raises(ValueError,match='ROI'):dialog.get_config()
        assert not warnings
    finally:dialog.close();qapp.processEvents()


def test_preview_refreshes_the_image_to_the_frame_actually_analyzed(source,qapp,fake_ocr_worker,warnings):
    dialog=ui.SyncValidationDialog(source,current_index=2)
    dialog.show();qapp.processEvents()
    try:
        assert dialog.selector.image.pixelColor(0,0).blue()>200
        # Editing the number alone must not leave a blue frame while reporting
        # OCR/metadata from the red frame that is about to be analyzed.
        dialog.preview_frame.setValue(1)
        dialog.start_analysis(True)
        wait_for(qapp,lambda:dialog.worker is not None and not dialog.worker.isRunning() and dialog.preview_button.isEnabled())
        assert dialog.selector.image.pixelColor(0,0).red()>200
        assert dialog.selector.image.pixelColor(0,0).blue()<10
        worker,ocr=fake_ocr_worker[-1]
        assert worker.config.start_frame==worker.config.end_frame==1
        assert ocr.seen==['#fe0000','#fe0000'] or all(QColor(c).red()>200 and QColor(c).blue()<10 for c in ocr.seen)
        assert '100.000' in dialog.preview_label.text()
        assert dialog.result is None and dialog.table.rowCount()==0
        assert not warnings
    finally:dialog.close();qapp.processEvents()


def test_full_results_keep_missing_hardware_and_preview_does_not_replace_them(source,qapp,fake_ocr_worker,warnings):
    dialog=ui.SyncValidationDialog(source)
    dialog.show();qapp.processEvents()
    try:
        dialog.start_analysis(False)
        wait_for(qapp,lambda:dialog.result is not None and not dialog.worker.isRunning())
        assert [row['frame_number'] for row in dialog.rows]==[1,2,3]
        assert dialog.table.rowCount()==3
        assert dialog.rows[1]['left_screen_timestamp_us']==BASE
        assert dialog.rows[1]['left_exposure_delta_us'] is None
        assert dialog.table.item(1,3).text()=='—'
        assert '硬件时间缺失 1' in dialog.summary_label.text()
        saved=dialog.result
        dialog.preview_frame.setValue(2)
        dialog.start_analysis(True)
        wait_for(qapp,lambda:not dialog.worker.isRunning() and dialog.preview_button.isEnabled())
        assert dialog.result is saved and dialog.table.rowCount()==3
        assert '硬件' in dialog.preview_label.text() and '缺失' in dialog.preview_label.text()
        assert not warnings
    finally:dialog.close();qapp.processEvents()


def test_report_identity_rejects_a_same_named_different_video_without_mixing_results(source,qapp,tmp_path,warnings):
    config=AnalysisConfig(roi_left=ui.DEFAULT_LEFT,roi_right=ui.DEFAULT_RIGHT)
    result=analyze_source(source,config,ocr=PixelOCR())
    _,report=export_analysis(result,tmp_path/'核对结果')
    dialog=ui.SyncValidationDialog(source)
    try:
        dialog.load_results(report)
        assert len(dialog.rows)==3 and dialog.table.rowCount()==3
        assert not warnings
        old_result=dialog.result;old_rows=dialog.rows
        payload=json.loads(report.read_text(encoding='utf-8'))
        payload['summary']['source_identity']['first_jpeg_sha256']='0'*64
        # The file name, byte size and frame count remain identical. The source
        # content identity must still reject accidentally importing this report.
        bad=tmp_path/'同名错误录制.json'
        bad.write_text(json.dumps(payload),encoding='utf-8')
        dialog.load_results(bad)
        assert warnings
        assert dialog.result is old_result and dialog.rows is old_rows
        assert dialog.table.rowCount()==3
    finally:dialog.close();qapp.processEvents()


def test_main_app_entry_pauses_and_seeks_the_original_video_frame(source,qapp,monkeypatch,warnings):
    window=MainWindow();window.show();window.load_recording(source.path,auto_sensors=False)
    wait_for(qapp,lambda:window.displayed_video==0 and not window.loader.isRunning())
    observed=[]
    def run_dialog(self):
        observed.append(self.preview_frame.value())
        self.frame_requested.emit(3)
        self.close()
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(ui.SyncValidationDialog,'exec',run_dialog)
    try:
        assert window.sync_button.isEnabled()
        window.play()
        window.open_sync_validation()
        wait_for(qapp,lambda:window.displayed_video==2)
        assert observed==[1]
        assert not window.playing and window.frame_spin.value()==3
        assert window.source.frames[2].timestamp_us==window.current_us
        assert not warnings
    finally:window.close();qapp.processEvents()


def test_malformed_report_is_a_user_error_and_preserves_loaded_results(source,qapp,tmp_path,warnings):
    result=analyze_source(source,AnalysisConfig(roi_left=ui.DEFAULT_LEFT),ocr=PixelOCR())
    _,report=export_analysis(result,tmp_path/'good')
    dialog=ui.SyncValidationDialog(source)
    try:
        dialog.load_results(report)
        original=dialog.result;rows=dialog.rows
        payload=json.loads(report.read_text(encoding='utf-8'))
        payload['rows']=[None]
        bad=tmp_path/'malformed.json'
        bad.write_text(json.dumps(payload),encoding='utf-8')
        dialog.load_results(bad)
        assert warnings
        assert dialog.result is original and dialog.rows is rows
        assert dialog.table.rowCount()==3
    finally:dialog.close();qapp.processEvents()
