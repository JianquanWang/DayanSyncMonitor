"""Standalone packaged-runtime acceptance using synthetic data only.

No pytest, private recording, hardware, network, or installed Python is needed.
This checks application delivery; it never certifies physical timing accuracy.
"""
from __future__ import annotations

import argparse
import base64
from binascii import crc_hqx
import csv
import hashlib
import json
import os
from pathlib import Path
import platform
import struct
import sys
import tempfile
import time
import traceback


BASE_NS = 1_800_000_000_000_000_000
CONNECTION = 'SYNTHETIC-SMOKE-CONNECTION'
_SMOKE_APP = None


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _jsonl(path, rows):
    path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)+'\n', encoding='utf-8')


def _stamp(when):
    return dict(unix_ns=BASE_NS+when, mono_ns=10_000_000_000+when,
                span_ns=1000, io_gap_ns=2000, write_ns=500, reliable=True, jumped=False)


def _glove_exchange(side, when, request_id):
    from clock_evidence import GLOVE_SCHEMA
    offset = -100_000 if side == 1 else 200_000
    sent = _stamp(when)
    anchor = dict(usb_rx_ns=20_000_000_000+when, usb_tx_ns=20_001_000_000+when,
                  glove_local_ns=30_000_000_000+when, dongle_local_ns=20_000_500_000+when,
                  glove_unix_ns=BASE_NS+when+1_000_000+offset,
                  uncertainty_ns=20_000, event_counter=request_id)
    reply = dict(operation=7, side=side, result=0, request_id=request_id, session=10+side,
                 echo_ns=sent['unix_ns'], revision=1, quality=1, streaming=True,
                 protocol=2, capabilities=3, rate_tenths_ppm=0, overflow=0,
                 sample_drops=0, notify_drops=0, received=_stamp(when+2_000_000), anchor=anchor)
    row = dict(schema=GLOVE_SCHEMA, type='exchange', connection_id=CONNECTION,
               request_id=request_id, operation=7, slot=side-1, phase='tracking',
               sent=sent, reply=reply, sample={'offset_ns':offset})
    request = bytearray(64)
    request[:3] = b'\xa5\x5a\xc6'
    struct.pack_into('<H', request, 3, len(request)); request[5] = 7
    struct.pack_into('<IQQ', request, 8, request_id, reply['session'], sent['unix_ns'])
    request[-2:] = crc_hqx(request[:-2], 0).to_bytes(2, 'little')
    response = bytearray(96)
    response[:3] = b'\xa5\x5a\x04'
    struct.pack_into('<H', response, 3, len(response)); response[5:8] = bytes((7, side, 0))
    struct.pack_into('<IQQ', response, 8, request_id, reply['session'], sent['unix_ns'])
    struct.pack_into('<5QHH', response, 28, *[anchor[k] for k in
        ('usb_rx_ns', 'usb_tx_ns', 'glove_local_ns', 'dongle_local_ns', 'glove_unix_ns')], 20, request_id)
    struct.pack_into('<I', response, 72, 1)
    response[76:80] = bytes((1, 1, 2, 3))
    response[-2:] = crc_hqx(response[:-2], 0).to_bytes(2, 'little')
    common = dict(schema=GLOVE_SCHEMA, connection_id=CONNECTION, request_id=request_id)
    return [dict(common, type='request', request_hex=request.hex()),
            dict(common, type='reply', response_hex=response.hex()), row]


def _glove_package(folder, *, shift_ns=0, zero=False, evidence=True):
    from clock_evidence import GLOVE_SCHEMA, PACKAGE_SCHEMA
    folder.mkdir()
    log = folder/'原始 clock.jsonl'
    rows = [dict(schema=GLOVE_SCHEMA, type='session_start', connection_id=CONNECTION,
                 host=dict(host_id='SYNTHETIC-HOST', node='synthetic-PC', system='Synthetic'))]
    for i, when in enumerate((0, 100_000_000, 200_000_000)):
        rows.extend(_glove_exchange(1, when, 2*i+1))
        rows.extend(_glove_exchange(2, when+2_000_000, 2*i+2))
    rows.append(dict(schema=GLOVE_SCHEMA, type='session_end', complete=True))
    if evidence:
        _jsonl(log, rows)
    fields = ['frame_number', 'device_timestamp_ns', 'device_time_quality', 'handedness',
              'host_time_sync_json', 'host_receive_utc_ns', 'host_receive_reliable',
              'host_receive_clock_jumped', 'clock_evidence_id', 'simulation',
              *[f'sensor_{i}' for i in range(12)], *[f'palm_{i}' for i in range(210)]]
    recordings = []
    for side, name in ((1, '左手'), (2, '右手')):
        path = folder/(name+'.csv')
        with path.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields); writer.writeheader()
            for i, when in enumerate((2_000_000, 102_000_000, 206_000_000)):
                record = dict.fromkeys(fields, 0)
                record.update(frame_number=i+1, device_timestamp_ns=0 if zero else BASE_NS+when+shift_ns,
                    device_time_quality=0 if zero else 1, handedness=side,
                    host_time_sync_json=json.dumps(dict(valid=not zero, state='invalid' if zero else 'tracking',
                                                       session=10+side, revision=1)),
                    host_receive_utc_ns=BASE_NS+when+shift_ns, host_receive_reliable=1,
                    host_receive_clock_jumped=0, clock_evidence_id=CONNECTION, simulation=0)
                writer.writerow(record)
        recordings.append(dict(handedness=side, file=path.name, clock_evidence_id=CONNECTION, sha256=_hash(path)))
    manifest = folder/'合成录制.sync.json'
    _json(manifest, dict(schema=PACKAGE_SCHEMA, recording_id='SYNTHETIC-ONLY',
        glove_recordings=recordings, clock_evidence=[dict(file=log.name, connection_id=CONNECTION,
        complete=True, sha256=_hash(log))] if evidence else []))
    return manifest


def _camera_log(folder, *, valid=True):
    from clock_evidence import CAMERA_SCHEMA
    folder.mkdir()
    frequency, start, end = 10_000_000, 10_000_000, 10_020_000
    def anchor(tick, side):
        a, b = (tick-2, tick-1) if side < 0 else (tick+1, tick+2)
        return dict(qpc_before_ticks=a, qpc_after_ticks=b, precise=True,
                    unix_ns=BASE_NS+(a+b-2*start)*50)
    row = dict(type='sync_sample', phase='recording_observer', request_id=7, valid=valid,
        t1_qpc_ticks=start, t4_qpc_ticks=end, qpc_frequency_hz=frequency,
        t2_us=(BASE_NS+600_000)//1000, t3_us=(BASE_NS+1_600_000)//1000,
        clock_epoch=4, host_anchor_before=anchor(start,-1), host_anchor_after=anchor(end,1))
    header = struct.Struct('<2sBBHBBHHHHI')
    row['raw_request_hex'] = (header.pack(b'XU',1,10,13,0,0,7,0,0,0,0)+bytes(40)).hex()
    payload = b''.join(struct.pack('<HHQ', key,8,row[name]) for key,name in
                       ((1,'t2_us'),(2,'t3_us'),(3,'clock_epoch')))
    row['raw_response_hex'] = (header.pack(b'XU',1,10,13,0,1,7,0,0,len(payload),0)+payload+bytes(40-len(payload))).hex()
    path = folder/'相机 timing.jsonl'
    _jsonl(path, [dict(schema=CAMERA_SCHEMA, schema_version=1, type='session_start', session_id='SYNTHETIC-EGO',
                      host=dict(host_id='SYNTHETIC-HOST', computer_name='synthetic-PC',
                                qpc_frequency_hz=frequency, wall_precise_available=True, wall_quantum_ns=100)),
                  row, dict(type='session_end', completed=True)])
    return path


def _video(folder):
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtGui import QColor, QImage
    folder.mkdir()
    video = folder/'双目 capture.mjpeg'
    frames = []
    for i, color in enumerate(('red', 'green', 'blue', 'yellow', 'cyan', 'magenta')):
        image = QImage(320,120,QImage.Format.Format_RGB32); image.fill(QColor(color))
        payload = QByteArray(); buffer = QBuffer(payload)
        _require(buffer.open(QIODevice.OpenModeFlag.WriteOnly), 'Cannot open Qt image buffer')
        _require(image.save(buffer, 'JPEG', 85), 'Qt JPEG encoder plugin unavailable'); buffer.close()
        data = bytes(payload)
        if i != 3:
            metadata = bytearray(88); metadata[:4] = b'YCTC'
            struct.pack_into('<HH',metadata,4,3,len(metadata))
            for offset in (8,16,40,48,72):struct.pack_into('<Q',metadata,offset,BASE_NS//1000+i*10_000)
            data = data[:2]+b'\xff\xef'+struct.pack('>H',len(metadata)+2)+metadata+data[2:]
        frames.append(data)
    video.write_bytes(b''.join(frames))
    (folder/'imu.csv').write_text('pts_us,sample_type,x,y,z\n'+''.join(
        f'{BASE_NS//1000+i*5000},{kind},1,2,3\n' for i in range(11) for kind in ('gyro','acc')), encoding='utf8')
    (folder/'mag.csv').write_text('pts_us,x_raw,y_raw,z_raw\n'+''.join(
        f'{BASE_NS//1000+i*10000},1,2,3\n' for i in range(6)), encoding='utf8')
    return video


def _wait(app, predicate, *, timeout=15):
    deadline = time.monotonic()+timeout
    while time.monotonic()<deadline:
        app.processEvents()
        if predicate():return
        time.sleep(.004)
    raise TimeoutError('GUI worker did not complete within timeout')


def _display_smoke(app, window):
    """Exercise the delivered Qt controls, without changing recording data."""
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from timeline import Track
    from widgets import ChannelGrid

    page = window.current_page
    _require(window.vendor_tabs.tabText(0) == '得一 · Ego', 'Vendor name mismatch')
    timeline = page.timeline
    before, current = timeline.visible_range, page.current_us
    start = QPoint(12, round(timeline.row_rect(0).center().y()))
    end = QPoint(12, round(timeline.row_rect(2).center().y()))
    QTest.mousePress(timeline, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(timeline, end)
    QTest.mouseRelease(timeline, Qt.MouseButton.LeftButton, pos=end)
    _require(timeline.display_order == (1, 2, 0, 3), 'Timeline drag did not reorder rows')
    _require(timeline.visible_range == before and page.current_us == current,
             'Row sorting changed the time position')
    timeline.set_tracks(page.session.tracks)
    _require(timeline.display_order == (1, 2, 0, 3), 'Track refresh lost visual order')
    frames = []
    def selected(track, sample):
        frames.append((track, sample))
    timeline.frameRequested.connect(selected)
    try:
        stamp = page.session.tracks[0].aligned_timestamps_us[0]
        QTest.mouseClick(timeline, Qt.MouseButton.LeftButton,
                         pos=QPoint(round(timeline.time_to_x(stamp)),
                                    round(timeline.row_rect(0).center().y())))
        _require(frames == [(0, 0)], 'Reordered row selected the wrong source frame')
        _wait(app, lambda: page.displayed_video == 0)
    finally:
        timeline.frameRequested.disconnect(selected)

    keys = [f'palm_{i}' for i in range(210)]
    rows = [dict(zip(keys, (1000 + i % 21 for i in range(210)))) for _ in range(3)]
    rows[1]['palm_0'] = 1001
    rows[2]['palm_209'] = 1_000_000
    original = [dict(row) for row in rows]
    track = Track('synthetic palm', [0, 1, 2], rows, kind='glove_palm',
                  value_columns=keys, metadata={'grid_shape': [15, 14]})
    grid = ChannelGrid()
    grid.resize(700, 400)
    try:
        grid.set_sample(track, rows[0]); grid.show(); app.processEvents()
        _require(grid.palm_sensitivity == 2.0 and len(grid._cells) == 210,
                 'Palm default sensitivity or geometry mismatch')
        fixed_color, fixed_range = grid.palm_color(1008), grid.palm_color_range
        grid.set_sample(track, rows[2]); app.processEvents()
        _require(grid.palm_color(1008) == fixed_color and grid.palm_color_range == fixed_range,
                 'Palm scale changed with the displayed frame')
        center = sum(fixed_range) / 2
        def contrast():
            a, b = grid.palm_color(center), grid.palm_color(center + 1)
            return sum(abs(x-y) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3]))
        enhanced = contrast()
        grid.set_palm_sensitivity(1)
        _require(enhanced > contrast(), 'Palm enhancement did not increase color sensitivity')
        grid.set_palm_sensitivity(4)
        _require(rows == original, 'Heatmap changed original channel values')
    finally:
        grid.close(); app.processEvents()


def run_smoke(output: Path, *, require_ocr=False, native_platform=False) -> dict:
    """Return and persist acceptance results. Existing output is never replaced."""
    global _SMOKE_APP
    output = Path(output).expanduser().resolve()
    if output.exists():raise FileExistsError(f'Smoke report already exists: {output}')
    result = dict(schema='dayan.portable_smoke.v1', success=False, synthetic_only=True,
        physical_accuracy_certified=False, hardware_tested=False,
        runtime=dict(platform=sys.platform, system=platform.platform(), python=platform.python_version(),
                     executable=sys.executable, frozen=bool(getattr(sys,'frozen',False))), checks=[], errors=[])
    def passed(name, **details):result['checks'].append(dict(name=name, passed=True, **details))
    try:
        # A packaged-runtime smoke test must also run on display-less CI.
        # Callers can request the native platform explicitly via the environment.
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR
        from PyQt6.QtWidgets import QApplication
        from platform_support import ui_font
        from theme import apply_theme
        from vendor_workspace import VendorWorkspace
        from quick_sync import analyse, export
        qt_arguments = ['DayanSyncMonitor', '-platform', 'windows' if sys.platform == 'win32' else 'xcb'] if native_platform else []
        _SMOKE_APP = QApplication.instance() or QApplication(qt_arguments)
        app = _SMOKE_APP; app.setFont(ui_font()); apply_theme(app)
        result['runtime'].update(pyqt=PYQT_VERSION_STR, qt=QT_VERSION_STR,
                                 qt_platform=app.platformName())
        with tempfile.TemporaryDirectory(prefix='DayanSyncMonitor-smoke-') as temp:
            root = Path(temp)/'中文 路径 with spaces'; root.mkdir()
            video = _video(root/'视频')
            window = VendorWorkspace(); page = window.current_page; window.show()
            try:
                page.load_recording(video)
                _wait(app,lambda:page.source is not None and page.displayed_video==0)
                _wait(app,lambda:not page.loader.isRunning())
                _require(len(page.source.frames)==6 and page.source.missing_count==1, 'Synthetic MJPEG index mismatch')
                _require([len(track) for track in page.session.tracks]==[6,11,11,6], 'Sensor auto-import mismatch')
                _require(page.video_timestamp.text()==f'{BASE_NS//1000} μs', 'Exact first Unix timestamp mismatch')
                page.pause(); page.timer.stop(); page.active_device.setCurrentIndex(0)
                page.frame_spin.setValue(4); page.seek_selected_sample()
                _wait(app,lambda:page.displayed_video==3)
                _require('缺失' in page.video_timestamp.text(), 'Missing raw frame timestamp was silently filled')
                page.canvas.zoom_to(4.0); scale=page.canvas.scale
                page.frame_spin.setValue(6); page.seek_selected_sample()
                _wait(app,lambda:page.displayed_video==5)
                _require(page.canvas.scale==scale, 'Frame stepping reset image zoom')
                _require(page.video_timestamp.text()==f'{BASE_NS//1000+50_000} μs', 'Paused frame timestamp mismatch')
                _require(not page.playing, 'Seek did not pause playback')
                source,decoder=page.source,page.decoder
                passed('mjpeg_decode_pause_zoom_and_sensor_tracks', frames=6, missing_timestamps=1,
                       track_samples=[6,11,11,6], unicode_paths=True)
                _display_smoke(app, window)
                passed('timeline_reorder_source_identity_and_palm_sensitivity',
                       row_order=[1,2,0,3], palm_channels=210, default_gain=2,
                       fixed_color_scale=True, raw_values_preserved=True)
                positive = _glove_package(root/'手套有效')
                camera = _camera_log(root/'相机有效')
                before={p:_hash(p) for folder in (positive.parent,camera.parent) for p in folder.iterdir() if p.is_file()}
                # Exercise the same background UI used by the visible button.
                dialog=page.open_quick_sync([positive,camera])
                _wait(app,lambda:dialog.report is not None and dialog.export_button.isEnabled())
                _require(dialog.last_error is None,'One-click worker failed: '+str(dialog.last_error))
                report=dialog.report
                rows={r['comparison']:r for r in report['summary_rows']}
                _require(rows['左手与电脑']['offset_stats']['count']==3,'Left capture observations missing')
                _require(rows['右手与电脑']['offset_stats']['count']==3,'Right capture observations missing')
                _require(rows['左手与右手']['offset_stats']['count']==5,'Relative BLE anchor pairing mismatch')
                _require(rows['得一 Ego 与电脑']['offset_stats']['mean_us']==100.0,'Native QPC offset mismatch')
                _require(rows['得一 Ego 与电脑']['uncertainty']['count']==1,'Native camera interval missing')
                passed('one_click_glove_and_native_qpc', left_points=3,right_points=3,relative_pairs=5,camera_offset_us=100)
                files=export(report,root/'导出 报告'/'验时报告')
                _require(len(files)==4 and all(p.is_file() for p in files),'Report export incomplete')
                saved={p:_hash(p) for p in files}
                try:export(report,root/'导出 报告'/'验时报告')
                except FileExistsError:pass
                else:raise AssertionError('Report export overwrote an existing report')
                _require(saved=={p:_hash(p) for p in files},'Existing reports changed')
                _require(before=={p:_hash(p) for p in before},'Original evidence was modified')
                passed('report_export_and_input_immutability', reports=4, overwrite_rejected=True)
                for name,kwargs in (('zero_device_time',dict(zero=True)),
                                    ('stale_clock_log',dict(shift_ns=600_000_000_000)),
                                    ('missing_clock_log',dict(evidence=False))):
                    negative=analyse([_glove_package(root/name,**kwargs)])
                    checks=[r for r in negative['summary_rows'] if r['comparison'] in ('左手与电脑','右手与电脑','左手与右手')]
                    _require(len(checks)==3 and all(not r['offset_stats'].get('count') for r in checks),
                             name+' was incorrectly treated as current synchronization evidence')
                    passed(name, unknown_error_preserved=True)
                invalid_camera=analyse([_camera_log(root/'相机无效',valid=False)])
                ego=next(r for r in invalid_camera['summary_rows'] if r['comparison']=='得一 Ego 与电脑')
                _require(not ego['offset_stats'].get('count') and ego['status']=='unverifiable',
                         'Invalid camera observation was accepted')
                passed('invalid_camera_probe_rejected')
            finally:
                window.close();app.processEvents()
            _require(source._map is None and source._file is None and not decoder.isRunning(),
                     'Video file mapping or decoder remained open')
            renamed=video.with_name('关闭后 renamed.mjpeg');video.replace(renamed);renamed.unlink()
            passed('windows_file_handle_release', renamed_and_deleted=True)
            if require_ocr:
                from PyQt6.QtGui import QImage
                from screen_ocr import ScreenTimestampOCR
                # Fixed synthetic PNG avoids relying on fonts installed in CI / Wine.
                image=QImage.fromData(base64.b64decode(
                    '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'), 'PNG')
                _require(not image.isNull(), 'Bundled OCR fixture could not be decoded')
                reading=ScreenTimestampOCR(confidence_threshold=.5,verify_reading=False).recognize(image)
                _require(reading.status=='ok' and reading.timestamp_us==BASE_NS//1000,
                         f'Packaged offline OCR failed: {reading.status}, {reading.raw_text!r}')
                passed('offline_ocr_inference', timestamp_us=reading.timestamp_us)
            else:
                result['ocr'] = 'not_requested'
        result['success']=True
    except Exception as exc:
        result['errors'].append(dict(type=type(exc).__name__, message=str(exc), traceback=traceback.format_exc()))
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x',encoding='utf-8') as stream:json.dump(result,stream,ensure_ascii=False,indent=2)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description='DayanSyncMonitor synthetic packaged-runtime smoke test')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--require-ocr',action='store_true')
    parser.add_argument('--native-platform',action='store_true')
    args=parser.parse_args(argv)
    result=run_smoke(args.output,require_ocr=args.require_ocr,native_platform=args.native_platform)
    if sys.stdout is not None:print(json.dumps(result,ensure_ascii=False))
    return 0 if result['success'] else 1


if __name__=='__main__':
    raise SystemExit(main())
