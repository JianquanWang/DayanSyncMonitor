"""Real Python control-log endings differ from native recorder completion."""
import hashlib
import json
from pathlib import Path

import pytest

from clock_evidence import CAMERA_SCHEMA, analyse_file
from test_clock_evidence import camera


def control_header():
    return dict(schema=CAMERA_SCHEMA, schema_version=1, type='session_start', session_id='CONTROL',
                host=dict(node='test-PC', monotonic_source='QPC/perf_counter_ns',
                          wall_clock_source='GetSystemTimePreciseAsFileTime'),
                device=dict(backend='windows-ks', unit_id=10), sdk_source_sha256={})


def control_sample():
    row = camera()
    row.update(session_id='CONTROL', phase='post_set')
    return row


def write_log(tmp_path, rows, trailing=''):
    path = tmp_path/'control.clock_evidence.jsonl'
    path.write_text('\n'.join(json.dumps(row) for row in rows)+'\n'+trailing, encoding='utf-8')
    return path


@pytest.mark.parametrize('reason', ['stopped', 'complete'])
def test_python_control_writer_normal_end_is_complete(tmp_path, reason):
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample(),
        dict(schema=CAMERA_SCHEMA, type='session_end', session_id='CONTROL', reason=reason)]))
    assert result['complete']
    assert result['camera_sessions'][0]['completion_contract'] == 'python_reason'
    assert result['observations'][0]['valid']
    assert result['observations'][0]['producer'] == 'python_control'
    assert result['session_end_missing'] == []


@pytest.mark.parametrize('reason', ['error', 'exception', 'unknown', None])
def test_python_error_or_unknown_end_cannot_be_promoted(tmp_path, reason):
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample(),
        dict(type='session_end', session_id='CONTROL', reason=reason)]))
    assert not result['complete']


@pytest.mark.parametrize('edit', [lambda h:h.update(video_output_path='capture.mjpeg'),
    lambda h:h.update(host={'node':'test-PC'}, device={}, sdk_source_sha256=None)])
def test_native_or_unrecognized_header_requires_boolean_success(tmp_path, edit):
    head = control_header()
    edit(head)
    result = analyse_file(write_log(tmp_path, [head, control_sample(),
        dict(type='session_end', reason='stopped')]))
    assert not result['complete']


@pytest.mark.parametrize('flags', [dict(complete=False), dict(completed='true'),
                                  dict(complete=True, completed=False)])
def test_python_reason_does_not_override_declared_failure_or_invalid_types(tmp_path, flags):
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample(),
        dict(type='session_end', reason='stopped', **flags)]))
    assert not result['complete']


def test_service_error_is_preserved_and_splits_observation_segment(tmp_path):
    second = control_sample()
    second['request_id'] += 1
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample(),
        dict(type='service_error', session_id='CONTROL', error='device disconnected'), second,
        dict(type='session_end', reason='stopped')]))
    assert not result['complete']
    assert len(result['observations']) == 3
    assert [r['valid'] for r in result['observations']] == [True, False, True]
    assert result['observations'][0]['segment'] != result['observations'][-1]['segment']
    assert any('service_error' in message for message in result['warnings'])


def test_readable_running_prefix_is_not_a_completed_session(tmp_path):
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample()]))
    assert not result['complete']
    assert result['prefix_readable']
    assert result['session_end_missing'] == ['CONTROL']
    assert result['valid_prefix_end_line'] == 2
    assert result['parse_error_lines'] == result['trailing_parse_errors'] == []
    assert result['observations'][0]['valid']


def test_truncated_tail_is_visible_and_not_readable_complete_prefix(tmp_path):
    result = analyse_file(write_log(tmp_path, [control_header(), control_sample()], trailing='{"type":'))
    assert not result['complete']
    assert not result['prefix_readable']
    assert result['valid_prefix_end_line'] == 2
    assert result['trailing_parse_errors'] == result['parse_error_lines'] == [3]
    assert result['observations'][0]['valid']


def test_identity_and_header_are_retained_without_claiming_identity_match(tmp_path):
    identity = dict(type='device_identity', session_id='CONTROL', device=dict(
        backend='windows-ks', serial_number='test-serial', device_path='test-device-path'))
    path = write_log(tmp_path, [control_header(), identity, control_sample(),
        dict(type='session_end', reason='stopped')])
    result = analyse_file(path)
    assert result['session_headers'][0]['host']['node'] == 'test-PC'
    assert result['device_identity_records'][0]['device'] == identity['device']
    assert 'identity_match' not in result
    assert result['camera_sessions'][0]['device_identities'][0]['device'] == identity['device']


def test_real_glovestudio_control_prefix_retains_all_probe_records_read_only():
    path = Path('/home/jay/Downloads/outputs (2)/DeyiEgo_20261204_155025.clock_evidence.jsonl')
    if not path.is_file():
        pytest.skip('local control recording unavailable')
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = analyse_file(path)
    measurements = [r for r in result['observations'] if r['raw'].get('type') == 'sync_sample']
    assert len(measurements) == 6165
    assert all(r['producer'] == 'python_control' for r in measurements)
    assert all(r['valid'] for r in measurements)
    assert result['prefix_readable'] and not result['complete']
    assert result['session_end_missing'] == ['f888b7dd-bf4f-4cf9-8443-e20476c3767e']
    assert result['device_identity_records'][0]['device']['serial_number'] == '334699992611140100'
    assert before == hashlib.sha256(path.read_bytes()).hexdigest()
