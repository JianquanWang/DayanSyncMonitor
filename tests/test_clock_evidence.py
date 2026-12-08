"""Synthetic protocol fixtures verify integer arithmetic and evidence boundaries."""
import copy
import csv
import json
import os
from pathlib import Path
import struct
import sys
import time
from binascii import crc_hqx

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from clock_evidence import (GLOVE_SCHEMA, CAMERA_SCHEMA, PACKAGE_SCHEMA, analyse_file,
    analyse_paths, camera_measurement, cross_camera_glove, export_report, file_hash,
    glove_measurement, load_package, relative_hands)

UTC = 1_800_000_000_000_000_123
MONO = 10_000_000_000


def stamp(utc, mono):
    return dict(unix_ns=utc, mono_ns=mono, span_ns=1000, io_gap_ns=2000,
                write_ns=500, reliable=True, jumped=False)


def exchange(side=2, offset=1000001, when=0, revision=1, operation=7, request_id=3):
    u, m = UTC+when, MONO+when
    anchor = dict(usb_rx_ns=20_000_000_000+when, usb_tx_ns=20_001_000_000+when,
        glove_local_ns=30_000_000_000+when, dongle_local_ns=20_000_500_000+when,
        glove_unix_ns=u+1_000_000+offset, uncertainty_ns=20_000, event_counter=request_id)
    reply = dict(operation=operation, side=side, result=0, request_id=request_id, session=10+side,
        echo_ns=u, rx_local_ns=30_000_000_000+when, tx_local_ns=30_001_000_000+when,
        rx_unix_ns=u+500_000+offset, tx_unix_ns=u+1_500_000+offset,
        calibrated_local_ns=0, legacy_lease_ms=0, revision=revision, quality=1,
        streaming=True, protocol=2, overflow=0, sample_drops=0, notify_drops=0,
        received=stamp(u+2_000_000, m+2_000_000), capabilities=3, rate_tenths_ppm=0,
        anchor=anchor if operation == 7 else None)
    return dict(schema=GLOVE_SCHEMA, type='exchange', connection_id='CONN', receiver_port='fixture',
        recorded_unix_ns=u+2_000_000, operation=operation, slot=0, request_id=request_id,
        phase='tracking', sent=stamp(u, m), reply=reply, sample={'offset_ns': offset})


def wire_rows(row):
    req = bytearray(64)
    req[:3] = b'\xa5\x5a\xc6'
    req[3:5] = (64).to_bytes(2, 'little')
    req[5] = row['operation']
    struct.pack_into('<IQQ', req, 8, row['request_id'], row['reply']['session'], row['sent']['unix_ns'])
    req[-2:] = crc_hqx(req[:-2], 0).to_bytes(2, 'little')
    rep, values = bytearray(96), row['reply']
    rep[:3] = b'\xa5\x5a\x04'
    rep[3:5] = (96).to_bytes(2, 'little')
    rep[5:8] = bytes([values['operation'], values['side'], values['result']])
    struct.pack_into('<IQQ', rep, 8, values['request_id'], values['session'], values['echo_ns'])
    if row['operation'] == 7:
        a = values['anchor']
        struct.pack_into('<5QHH', rep, 28, *[a[k] for k in ('usb_rx_ns','usb_tx_ns','glove_local_ns','dongle_local_ns','glove_unix_ns')], a['uncertainty_ns']//1000, a['event_counter'])
    else:
        struct.pack_into('<5QI', rep, 28, *[values[k] for k in ('rx_local_ns','tx_local_ns','rx_unix_ns','tx_unix_ns','calibrated_local_ns')], 0)
    struct.pack_into('<I', rep, 72, values['revision'])
    rep[76:80] = bytes([values['quality'], 1, 2, values['capabilities']])
    struct.pack_into('<h', rep, 92, values['rate_tenths_ppm'])
    rep[-2:] = crc_hqx(rep[:-2], 0).to_bytes(2, 'little')
    base = dict(schema=GLOVE_SCHEMA, connection_id='CONN', request_id=row['request_id'])
    return [dict(base, type='request', request_hex=req.hex()), dict(base, type='reply', response_hex=rep.hex())]


def camera(when=0, offset_us=100, epoch=3):
    # Unix epoch remains integer; device fields intentionally quantize to us.
    base = UTC-123+when
    def anchor(t):
        return dict(unix_ns=base+t, mono_before_ns=MONO+when+t-100,
                    mono_after_ns=MONO+when+t+100, precise=True, wall_quantum_ns=100)
    return dict(schema=CAMERA_SCHEMA, schema_version=1, type='sync_sample', session_id='EGO',
        phase='readonly', write_sequence=1, clock_epoch=epoch, request_id=3,
        t1_ns=MONO+when, t2_us=(base+500_000)//1000+offset_us,
        t3_us=(base+1_500_000)//1000+offset_us, t4_ns=MONO+when+2_000_000,
        host_anchor_before=anchor(0), host_anchor_after=anchor(2_000_000))


def write_log(tmp_path, rows, name='glove.jsonl', schema=GLOVE_SCHEMA):
    path = tmp_path/name
    prefix = dict(schema=schema, type='session_start', connection_id='CONN', session_id='EGO',
        host=dict(node='fixture-host', system='Linux', boot_id='boot', host_id='HOST'))
    suffix = dict(schema=schema, type='session_end', complete=True)
    path.write_text('\n'.join(json.dumps(r) for r in [prefix, *rows, suffix]), encoding='utf-8')
    return path


def test_integer_epoch_and_both_c6_models():
    for op in (1, 7):
        row = exchange(operation=op)
        result = glove_measurement(row)
        assert result['offset_ns'] == 1_000_001
        assert result['rtt_ns'] == 1_000_000
        assert result['half_width_ns'] == (526000 if op == 7 else 506000)
        assert result['producer_sample_matches']
    # The source slot is unrelated to the reported hand identity.
    pathrow = exchange(side=1)
    assert pathrow['slot'] == 0


@pytest.mark.parametrize('edit', [
    lambda r: r['sent'].update(reliable=False),
    lambda r: r['reply']['received'].update(jumped=True),
    lambda r: r['reply'].update(echo_ns=1),
    lambda r: r['reply'].update(quality=0),
    lambda r: r['reply'].update(side=0),
    lambda r: r['reply']['anchor'].update(uncertainty_ns=500001),
    lambda r: r['sent'].update(unix_ns=float(UTC)),
    lambda r: r['reply']['received'].update(mono_ns=MONO-1),
])
def test_bad_c6_samples_are_not_used(edit):
    row = exchange()
    edit(row)
    with pytest.raises(ValueError):
        glove_measurement(row)


def test_raw_wire_crc_and_decoded_consistency(tmp_path):
    row = exchange()
    wire = wire_rows(row)
    path = write_log(tmp_path, [*wire, row])
    result = analyse_file(path)
    sample = result['observations'][0]
    assert sample['valid'] and sample['raw_wire_checked'] == ['request', 'reply']
    corrupted = copy.deepcopy(wire)
    corrupted[1]['response_hex'] = corrupted[1]['response_hex'][:-2]+'ff'
    assert not analyse_file(write_log(tmp_path, [*corrupted, row]))['observations'][0]['valid']
    changed = copy.deepcopy(row)
    changed['reply']['anchor']['glove_unix_ns'] += 1
    assert not analyse_file(write_log(tmp_path, [*wire, changed]))['observations'][0]['valid']


def test_failure_retained_and_revision_is_not_rejoined(tmp_path):
    rows = [exchange(revision=1, when=0), exchange(revision=2, when=10_000_000, request_id=4),
            exchange(revision=1, when=20_000_000, request_id=5)]
    rows.insert(1, dict(schema=GLOVE_SCHEMA, type='exchange_error', operation=7, slot=0,
                        request_id=8, error='timeout', connection_id='CONN', phase='tracking'))
    report = analyse_paths([write_log(tmp_path, rows)])
    assert len(report['observations']) == 4
    assert sum(x['valid'] for x in report['observations']) == 3
    assert len({r['segment'] for r in report['segments'] if r['revision'] == 1}) == 2
    assert report['physical_accuracy_certified'] is False
    assert report['observations'][1]['device'] == 'unknown'


def test_relative_hands_uses_dongle_anchor_not_pc_or_slot(tmp_path):
    left = exchange(side=1, offset=100, when=0, request_id=3)
    right = exchange(side=2, offset=600, when=100_000_000, request_id=4)
    rows = analyse_file(write_log(tmp_path, [left, right]))['observations']
    result = relative_hands(rows)
    assert len(result['pairs']) == 1
    assert result['pairs'][0]['left_minus_right_ns'] == -500
    assert result['pairs'][0]['event_gap_ns'] == 100_000_000
    invalid = dict(rows[0], valid=False)
    assert not relative_hands([rows[0], invalid, rows[1]])['pairs']


def test_camera_recompute_and_host_jump_guard():
    result = camera_measurement(camera(offset_us=100))
    assert result['offset_ns'] == 100_000
    assert result['rtt_ns'] == 1_000_000
    assert result['lower_ns'] < result['offset_ns'] < result['upper_ns']
    row = camera()
    row['host_anchor_after']['unix_ns'] += 1_000_000
    with pytest.raises(ValueError, match='不连续'):
        camera_measurement(row)


def test_camera_glove_no_cross_epoch_interpolation_or_unknown_host(tmp_path):
    g = analyse_file(write_log(tmp_path, [exchange(when=100_000_000)]))['observations']
    c = analyse_file(write_log(tmp_path, [camera(0), camera(200_000_000)], name='ego.jsonl', schema=CAMERA_SCHEMA))['observations']
    assert len(cross_camera_glove(g+c)['comparisons']) == 1
    c[1]['epoch'] = 4
    assert not cross_camera_glove(g+c)['comparisons']
    c[1]['epoch'] = 3
    c[0]['host'] = c[1]['host'] = {}
    c[0]['host_id'] = c[1]['host_id'] = None
    assert cross_camera_glove(g+c)['missing_or_different_host'] == 1


def csv_fixture(path, rows):
    keys = ['device_timestamp_ns','device_time_quality','handedness','host_time_sync_json',
            'host_receive_utc_ns','host_receive_reliable','host_receive_clock_jumped','clock_evidence_id',
            'simulation', *[f'sensor_{i}' for i in range(12)], *[f'palm_{i}' for i in range(210)]]
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=keys)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, 0) for k in keys})


def package_fixture(tmp_path, invalid=False):
    rows = [exchange(when=0, request_id=1), exchange(when=200_000_000, request_id=2)]
    evidence = write_log(tmp_path, rows)
    csv_path = tmp_path/'record-R.csv'
    r = dict(device_timestamp_ns=UTC+100_000_000, device_time_quality='1', handedness='2',
        host_time_sync_json=json.dumps(dict(valid=True,session=12,revision=1)), host_receive_utc_ns=UTC+100_000_000,
        host_receive_reliable='1', host_receive_clock_jumped='0', clock_evidence_id='CONN')
    csv_fixture(csv_path, [r, dict(r, device_timestamp_ns=UTC, device_time_quality='0' if invalid else '1')])
    manifest = tmp_path/'record-sync.json'
    manifest.write_text(json.dumps(dict(schema=PACKAGE_SCHEMA, recording_id='fixture',
        glove_recordings=[dict(handedness=2,file=csv_path.name,clock_evidence_id='CONN')],
        clock_evidence=[dict(file=evidence.name,connection_id='CONN',complete=True,sha256=file_hash(evidence))])))
    return manifest


def test_package_coverage_exact_connection_invalid_and_backwards(tmp_path):
    manifest = package_fixture(tmp_path, invalid=True)
    report = analyse_paths([manifest])
    row = report['recordings'][0]
    assert row['rows'] == 2 and row['valid_device_time_rows'] == 1
    assert row['invalid_device_time_rows'] == 1 and row['backwards_in_original_order'] == 1
    assert row['rows_inside_clock_observation_window'] == 1
    assert report['warnings']
    package = load_package(manifest)
    assert package['manifest_path'] == str(manifest)
    assert package['clock_paths'] == [str(tmp_path/'glove.jsonl')]
    assert not report['physical_accuracy_certified']
    before = file_hash(manifest)
    js, cs = export_report(report, tmp_path/'report')
    assert json.loads(js.read_text())['sources'][0]['raw_records']
    assert len(list(csv.DictReader(cs.open(encoding='utf-8-sig')))) == 2
    assert file_hash(manifest) == before
    with pytest.raises(FileExistsError):
        export_report(report,tmp_path/'report')


def test_manifest_path_escape_and_hash_mismatch(tmp_path):
    manifest = package_fixture(tmp_path)
    raw = json.loads(manifest.read_text())
    raw['clock_evidence'][0]['sha256'] = 'bad'
    manifest.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='哈希'):
        load_package(manifest)
    raw['clock_evidence'][0]['file'] = '../outside.jsonl'
    manifest.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match='清单目录'):
        load_package(manifest)


def test_legacy_log_remains_point_estimate_not_raw_camera(tmp_path):
    path = tmp_path/'sync.json'
    path.write_text(json.dumps(dict(index=1,written_system_time_us=UTC//1000,
        clock_error_us='-633.2',read_rtt_us='356.0',mapper_healthy=True)))
    result = analyse_paths([path])
    row = result['observations'][0]
    assert row['source_kind'] == 'legacy_sdk' and not row['interval_available']
    assert not result['camera_glove']['comparisons']


def wait_for(app, predicate):
    deadline = time.monotonic()+10
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError('GUI worker timeout')


def test_dialog_load_is_background_and_shared_change_invalidates(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from clock_evidence_ui import OfflineClockDialog
    app = QApplication.instance() or QApplication([])
    path = write_log(tmp_path,[exchange()])
    dialog = OfflineClockDialog()
    dialog.show()
    dialog.load_paths([path])
    assert dialog.worker is not None
    wait_for(app, lambda: not dialog.worker.isRunning())
    app.processEvents()
    assert dialog.report and dialog.export_button.isEnabled()
    assert dialog.table.rowCount() == 1
    dialog.set_shared_paths([str(tmp_path/'other.jsonl')])
    assert dialog.report is None and not dialog.export_button.isEnabled()
    assert dialog.table.rowCount() == 0
    dialog.close()
    app.processEvents()


def test_parent_window_close_waits_for_evidence_worker(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import clock_evidence_ui
    from app import MainWindow
    app = QApplication.instance() or QApplication([])
    original = clock_evidence_ui.analyse_paths
    def slow(*args, **kwargs):
        time.sleep(.08)
        return original(*args, **kwargs)
    monkeypatch.setattr(clock_evidence_ui, 'analyse_paths', slow)
    path = write_log(tmp_path,[exchange()])
    window = MainWindow()
    dialog = window.open_clock_evidence([path])
    worker = dialog.worker
    window.close()
    assert not worker.isRunning()
    app.processEvents()


def test_package_import_async_and_device_only(tmp_path):
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from app import MainWindow
    app = QApplication.instance() or QApplication([])
    manifest = package_fixture(tmp_path)
    window = MainWindow()
    packages = []
    window.sync_package_imported.connect(packages.append)
    window.import_sync_package(str(manifest))
    wait_for(app, lambda: window.loader and not window.loader.isRunning())
    app.processEvents()
    assert packages and window.shared_clock_paths
    assert len(window.session.tracks) == 2
    assert all(track.metadata['timestamp_source'] == 'device' for track in window.session.tracks)
    assert all(track.metadata['sorted'] for track in window.session.tracks)
    window.close()
    app.processEvents()


def test_nested_reply_request_id_is_used_for_wire_crc(tmp_path):
    row = exchange()
    raw = wire_rows(row)
    raw[1]['reply'] = {'request_id': row['request_id']}
    del raw[1]['request_id']
    raw[1]['response_hex'] = raw[1]['response_hex'][:-2]+'ff'
    result = analyse_file(write_log(tmp_path, [*raw, row]))
    assert not result['observations'][0]['valid']
    assert 'CRC' in result['observations'][0]['reason']


def test_snapshot_prefix_and_bad_footer_are_distinct(tmp_path):
    path = write_log(tmp_path, [exchange()])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1] = dict(schema=GLOVE_SCHEMA,type='snapshot_boundary',complete=True,dropped_records=0,error=None)
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    result = analyse_file(path)
    assert result['complete'] and result['completeness_kind'] == 'prefix_snapshot'
    rows[-1] = dict(schema=GLOVE_SCHEMA,type='session_end',complete=False,error='disk failed',dropped_records=4)
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    assert not analyse_file(path)['complete']
    rows[-1] = dict(schema=GLOVE_SCHEMA,type='session_end',complete=True)
    rows.append(exchange(when=200_000_000,request_id=8))
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    result = analyse_file(path)
    assert not result['observations'][-1]['valid']
    assert not result['complete']


def test_host_identity_nested_and_camera_enclosure_are_checked():
    from clock_evidence import host_compatible
    assert not host_compatible({'host':dict(node='same',host_id='A')}, {'host':dict(node='same',host_id='B')})
    assert not host_compatible({'host':dict(node='same',boot_id='A')}, {'host':dict(node='same',boot_id='B')})
    row = camera()
    row['t1_ns'] += 100_000_000_000
    row['t4_ns'] += 100_000_000_000
    with pytest.raises(ValueError, match='包围'):
        camera_measurement(row)


def test_request_session_target_and_zero_session_rejected(tmp_path):
    row = exchange()
    row['reply']['session'] = 0
    with pytest.raises(ValueError, match='会话'):
        glove_measurement(row)
    row = exchange()
    packets = wire_rows(row)
    data = bytearray.fromhex(packets[0]['request_hex'])
    struct.pack_into('<Q', data, 12, 99)
    data[-2:] = crc_hqx(data[:-2],0).to_bytes(2,'little')
    packets[0]['request_hex'] = data.hex()
    result = analyse_file(write_log(tmp_path, [*packets,row]))
    assert not result['observations'][0]['valid']


def test_changed_paths_while_loading_cannot_publish_stale_result(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import clock_evidence_ui
    app = QApplication.instance() or QApplication([])
    original = clock_evidence_ui.analyse_paths
    def slow(*args, **kwargs):
        time.sleep(.08)
        kwargs.pop('cancelled', None)
        # positional cancelled callback is intentionally ignored to simulate
        # an in-flight native parse which cannot yet observe cancellation.
        return original(args[0])
    monkeypatch.setattr(clock_evidence_ui,'analyse_paths',slow)
    dialog = clock_evidence_ui.OfflineClockDialog()
    path = write_log(tmp_path,[exchange()])
    dialog.load_paths([path])
    dialog.set_shared_paths([str(tmp_path/'other.jsonl')])
    wait_for(app,lambda:not dialog.worker.isRunning())
    app.processEvents()
    assert dialog.report is None and dialog.table.rowCount() == 0
    assert not dialog.export_button.isEnabled()
    dialog.close()
    app.processEvents()


def camera_with_wire(row):
    header = struct.Struct('<2sBBHBBHHHHI')
    row['request_hex'] = (header.pack(b'XU',1,10,13,0,0,row['request_id'],0,0,0,0)+bytes(40)).hex()
    payload = b''.join(struct.pack('<HHQ', field,8,row[key]) for field,key in [(1,'t2_us'),(2,'t3_us'),(3,'clock_epoch')])
    row['response_hex'] = (header.pack(b'XU',1,10,13,0,1,row['request_id'],0,0,len(payload),0)+payload+bytes(40-len(payload))).hex()
    return row


def test_camera_raw_xu_fields_and_padding_verified():
    row = camera_with_wire(camera())
    assert camera_measurement(row)['raw_wire_checked'] == ['request','response']
    row['t2_us'] += 1
    with pytest.raises(ValueError,match='原始t2_us'):
        camera_measurement(row)
    row = camera_with_wire(camera())
    row['response_hex'] = row['response_hex'][:-2]+'01'
    with pytest.raises(ValueError,match='padding'):
        camera_measurement(row)


def test_c6_footer_without_explicit_complete_is_not_complete(tmp_path):
    path = write_log(tmp_path,[exchange()])
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    del rows[-1]['complete']
    path.write_text('\n'.join(json.dumps(row) for row in rows))
    result = analyse_file(path)
    assert not result['complete']
    assert any('不完整' in warning for warning in result['warnings'])
