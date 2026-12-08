"""Actual SDK field shapes, conservative scopes, and independent clock math."""
import copy
import json
from pathlib import Path
import struct

import pytest

from clock_evidence import CAMERA_SCHEMA, analyse_file, camera_measurement, analyse_paths
from quick_sync_ego import ego_summary

UTC = 1_800_000_000_000_000_000


def native_sample(*, ticks=10_000_000, frequency=10_000_000, error_ns=100_000):
    # Exact 2 ms exchange, including 1 ms device processing, asymmetric API brackets.
    # All Unix values are kept as integers even for a non-1 GHz QPC source.
    ns = ticks*1_000_000_000//frequency
    elapsed_ticks = frequency//500
    end = ticks+elapsed_ticks
    def anchor(tick, side):
        a, b = (tick-2, tick-1) if side < 0 else (tick+1, tick+2)
        return dict(qpc_before_ticks=a, qpc_after_ticks=b,
                    unix_ns=UTC+((a+b-2*ticks)*1_000_000_000)//(2*frequency), precise=True)
    row = dict(type='sync_sample', phase='recording_observer', request_id=7, valid=True,
               t1_qpc_ticks=ticks, t4_qpc_ticks=end, qpc_frequency_hz=frequency,
               t2_us=(UTC+500_000+error_ns)//1000,
               t3_us=(UTC+1_500_000+error_ns)//1000, clock_epoch=4,
               host_anchor_before=anchor(ticks, -1), host_anchor_after=anchor(end, 1))
    header = struct.Struct('<2sBBHBBHHHHI')
    row['raw_request_hex'] = (header.pack(b'XU',1,10,13,0,0,7,0,0,0,0)+bytes(40)).hex()
    payload = b''.join(struct.pack('<HHQ', key,8,row[name]) for key,name in
                       [(1,'t2_us'),(2,'t3_us'),(3,'clock_epoch')])
    row['raw_response_hex'] = (header.pack(b'XU',1,10,13,0,1,7,0,0,len(payload),0)+payload+bytes(40-len(payload))).hex()
    return row


def host():
    return dict(computer_name='recording-PC', qpc_frequency_hz=10_000_000,
                wall_precise_available=True, wall_quantum_ns=100)


def write_native(tmp_path, samples, *, extra=None, end=None):
    records = [dict(type='session_start', schema=CAMERA_SCHEMA, schema_version=1,
                    session_id='NATIVE', host=host(), video_output_path=r'C:\outputs\capture.mjpeg'),
               *samples, *(extra or []),
               dict(type='capture_end', capture_exit_code=0, capture_completed=True),
               end or dict(type='session_end', completed=True, capture_result_recorded=True,
                           capture_completed=True, worker_exit_code=0)]
    path = tmp_path/'capture.timing.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in records), encoding='utf8')
    return path


def test_native_qpc_and_python_ns_agree_without_epoch_float_conversion():
    native = native_sample()
    result = camera_measurement(native, host())
    python = copy.deepcopy(native)
    for dest, src in [('t1_ns','t1_qpc_ticks'), ('t4_ns','t4_qpc_ticks')]:
        python[dest] = python.pop(src)*100
    for name in ('host_anchor_before','host_anchor_after'):
        for dest, src in [('mono_before_ns','qpc_before_ticks'),('mono_after_ns','qpc_after_ticks')]:
            python[name][dest] = python[name].pop(src)*100
    normalized = camera_measurement(python, host())
    assert result['offset_ns'] == normalized['offset_ns'] == 100_000
    assert result['lower_ns'] == normalized['lower_ns']
    assert result['upper_ns'] == normalized['upper_ns']
    assert result['raw_wire_checked'] == ['request', 'response']


def test_qpc_fractional_ns_is_conservatively_rounded():
    sample = native_sample(frequency=3_000_000, ticks=3_000_001)
    result = camera_measurement(sample, dict(host(), qpc_frequency_hz=3_000_000))
    assert result['qpc_conversion'] == 'exact_fraction'
    assert result['lower_ns'] < 100_000 < result['upper_ns']
    assert all(type(result[k]) is int for k in ('offset_ns','lower_ns','upper_ns','rtt_ns'))


def test_native_qpc_rejects_impossible_overlapping_anchor_order():
    sample = native_sample()
    sample['host_anchor_before']['qpc_after_ticks'] = sample['t4_qpc_ticks']+1000
    sample['host_anchor_after']['qpc_after_ticks'] += 10000
    with pytest.raises(ValueError, match='顺序不符'):
        camera_measurement(sample, host())


@pytest.mark.parametrize('edit', [lambda r:r.update(valid=False),
    lambda r:r.update(qpc_frequency_hz=0),
    lambda r:r['host_anchor_after'].update(qpc_frequency_hz=99),
    lambda r:r.update(t2_us=r['t2_us']+1)])
def test_native_invalid_flags_frequency_and_wire_mismatch_rejected(edit):
    sample = native_sample()
    edit(sample)
    with pytest.raises(ValueError):
        camera_measurement(sample, host())


@pytest.mark.parametrize('precise,quantum', [(False,100),(True,None),(None,None)])
def test_unbounded_host_wall_api_preserves_only_point(precise, quantum):
    sample = native_sample()
    for name in ('host_anchor_before','host_anchor_after'):
        sample[name]['precise'] = precise
    result = camera_measurement(sample, dict(host(), wall_quantum_ns=quantum))
    assert result['offset_ns'] == 100_000
    assert result['interval_available'] is False
    assert 'lower_ns' not in result and 'half_width_ns' not in result


def test_actual_native_header_inheritance_and_completed_failure(tmp_path):
    path = write_native(tmp_path, [native_sample()])
    source = analyse_file(path)
    assert source['complete']
    observation = source['observations'][0]
    assert observation['valid'] and observation['session'] == 'NATIVE'
    assert observation['host']['computer_name'] == 'recording-PC'
    assert observation['raw_wire_checked'] == ['request','response']
    path = write_native(tmp_path, [native_sample()], end=dict(type='session_end', completed=False))
    assert analyse_file(path)['complete'] is False


@pytest.mark.parametrize('end', [dict(type='session_end'), dict(type='session_end', completed='false'),
                               dict(type='session_end', complete=0), dict(type='session_end', complete=True, completed=False)])
def test_completion_requires_explicit_boolean_success(tmp_path, end):
    source = analyse_file(write_native(tmp_path, [native_sample()], end=end))
    assert not source['complete']
    assert ego_summary(dict(sources=[source]), [])[0]['status'] == 'partial_evidence'


def test_native_unavailable_and_bad_sample_not_hidden(tmp_path):
    bad = native_sample()
    bad.update(valid=False, discarded_reason='replayed response')
    path = write_native(tmp_path, [native_sample(),bad],
                        extra=[dict(type='evidence_unavailable', reason='no control path')])
    source = analyse_file(path)
    assert source['complete'] is False
    assert len(source['observations']) == 3
    assert sum(r['valid'] for r in source['observations']) == 1
    row = ego_summary(dict(sources=[source]), [])[0]
    assert row['status'] == 'partial_evidence'
    assert len(row['observations']) == 3


def test_missing_capture_result_and_session_end_are_incomplete(tmp_path):
    path = write_native(tmp_path, [native_sample()])
    records = path.read_text().splitlines()
    path.write_text('\n'.join(records[:-2]+[records[-1]]))
    assert not analyse_file(path)['complete']
    path.write_text('\n'.join(records[:-1]))
    assert not analyse_file(path)['complete']


def test_scopes_to_own_recording_callbacks_and_keeps_no_frame_epoch_claim(tmp_path):
    outside = native_sample()
    inside = copy.deepcopy(outside)
    for name in ('host_anchor_before','host_anchor_after'):
        inside[name]['unix_ns'] += 1_000_000
    inside['t2_us'] += 1000
    inside['t3_us'] += 1000
    inside.pop('raw_request_hex')
    inside.pop('raw_response_hex')
    frames = [dict(type='video_frame', host_callback_anchor=dict(unix_ns=UTC+2_500_000), frame_clock_epoch=None),
              dict(type='video_frame', host_callback_anchor=dict(unix_ns=UTC+3_500_000), frame_clock_epoch=None)]
    source = analyse_file(write_native(tmp_path, [outside, inside], extra=frames))
    row = ego_summary(dict(sources=[source]), [])[0]
    assert row['offset_stats']['count'] == 1
    assert row['outside_scope_observations'] == 1
    assert row['frame_epoch_verified'] is False
    assert row['scope'].startswith('本日志录制')


def test_legacy_sync_is_model_point_only_and_no_camera_is_empty(tmp_path):
    path = tmp_path/'sync.json'
    path.write_text(json.dumps(dict(index=1, written_system_time_us=UTC//1000,
                                   clock_error_us=12, read_rtt_us=50, mapper_healthy=True)))
    report = analyse_paths([path])
    row = ego_summary(report, [])[0]
    assert row['legacy_model_only'] and row['status'] == 'estimates_only'
    assert row['uncertainty']['count'] == 0
    assert row['offset_stats']['mean_us'] == 12
    assert ego_summary(dict(sources=[]), []) == []


def test_cancelled_summary_does_not_return_success(tmp_path):
    source = analyse_file(write_native(tmp_path, [native_sample()]))
    with pytest.raises(InterruptedError):
        ego_summary(dict(sources=[source]), [], cancelled=lambda:True)


def test_mjpeg_binding_checks_all_offsets_sizes_and_metadata(tmp_path):
    from test_mjpeg import jpeg
    from mjpeg import MjpegSource
    video = tmp_path/'同名但需核对.mjpeg'
    video.write_bytes(jpeg(UTC//1000)+jpeg(UTC//1000+33_333))
    with MjpegSource(video) as source:
        frames = [dict(type='video_frame', frame_index=i+1, frame_byte_offset=f.offset,
                       frame_bytes=f.size, host_callback_anchor=dict(unix_ns=UTC+(1+i*2)*1_000_000),
                       records=[dict(f.metadata, kind='YCTC', version=3)]) for i,f in enumerate(source.frames)]
    evidence = analyse_file(write_native(tmp_path, [native_sample()], extra=frames))
    row = ego_summary(dict(sources=[evidence]), [video])[0]
    assert row['video_bindings'][0]['checked_frames'] == 2
    assert row['video_bindings'][0]['frame_epoch_verified'] is False
    assert row['video_contexts'][0]['raw_timestamp_count'] == 2
    frames[-1]['frame_byte_offset'] += 1
    evidence = analyse_file(write_native(tmp_path, [native_sample()], extra=frames))
    row = ego_summary(dict(sources=[evidence]), [video])[0]
    assert row['video_bindings'] == []
    assert any('未通过完整逐帧内容关联' in r for r in row['reasons'])
