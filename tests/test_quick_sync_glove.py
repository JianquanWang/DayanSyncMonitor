"""Useful partial evidence must stay separate from whole-recording assurance."""
import copy
from pathlib import Path

import pytest

from quick_sync_glove import glove_summary


UTC = 1_800_000_000_000_000_123


def recording(hand, *, pending=0):
    return dict(path=f'{hand}.csv', handedness=hand, connection_id='C', rows=10,
                positive_device_timestamp_rows=10, device_quality_usable_rows=10,
                host_sync_valid_rows=10-pending, valid_device_time_rows=10-pending,
                mapping_keys=[[hand+10, 1]],
                rows_inside_clock_observation_window=10-pending,
                host_sync_state_counts={'tracking':10-pending, 'pending':pending},
                backwards_in_original_order=0, simulation_rows=0,
                host_receive=dict(start_unix_ns=UTC, end_unix_ns=UTC+400_000_000,
                                  flags={'reliable':10}, backwards=0))


def observation(hand, line, when, offset):
    return dict(source='clock', source_kind='glove', line=line,
                connection_id='C', device='left' if hand == 1 else 'right',
                session=hand+10, revision=1, segment=1, phase='tracking',
                valid=True, recording_eligible=True, interval_available=True,
                at_unix_ns=UTC+when, offset_ns=offset,
                lower_ns=offset-500_000, upper_ns=offset+500_000, half_width_ns=500_000,
                method='ble_anchor', dongle_local_ns=1_000_000_000+when,
                glove_unix_ns=UTC+when+offset, anchor_uncertainty_ns=125_000,
                raw_wire_checked=['request', 'reply'], raw_wire_missing=[])


def report(*, pending=0):
    return dict(sources=[dict(path='clock', complete=True)],
                recordings=[recording(1, pending=pending), recording(2, pending=pending)],
                observations=[observation(1, 1, 50_000_000, -100_000),
                              observation(2, 2, 150_000_000, 200_000),
                              observation(1, 3, 250_000_000, 100_000),
                              observation(2, 4, 350_000_000, -200_000)])


def test_pending_keeps_current_statistics_without_claiming_frame_validity():
    result = report(pending=1)
    before = copy.deepcopy(result)
    left, right, mutual = glove_summary(result)
    assert left['status'] == right['status'] == 'partial_software_evidence'
    assert left['offset_stats']['count'] == 2
    assert left['offset_stats']['mean_absolute_us'] == 100
    assert right['offset_stats']['maximum_absolute_us'] == 200
    assert left['pending_rows'] == 1
    assert left['recordings'][0]['host_sync_valid_rows'] == 9
    assert len(mutual['pairs']) == 3
    assert all(not r['physical_accuracy_certified'] for r in (left, right, mutual))
    assert result == before
    assert '不能仅凭 pending 认定设备失步' in ' '.join(left['reasons'])


def test_old_log_or_zero_device_time_does_not_supply_recording_error():
    result = report()
    for row in result['recordings']:
        row['host_receive']['start_unix_ns'] += 600_000_000_000
        row['host_receive']['end_unix_ns'] += 600_000_000_000
    for row in glove_summary(result):
        assert row['status'] == 'unverifiable'
        assert row['offset_stats'] == {'count':0}
    result = report()
    for row in result['recordings']:
        row['positive_device_timestamp_rows'] = row['device_quality_usable_rows'] = 0
    assert all(r['offset_stats']['count'] == 0 for r in glove_summary(result))


@pytest.mark.parametrize('edit', [
    lambda r: r['observations'][0].update(connection_id='OTHER'),
    lambda r: r['observations'][0].update(revision=99),
    lambda r: r['observations'][0].update(recording_eligible=False),
    lambda r: r['sources'][0].update(complete=False),
])
def test_points_require_matching_connection_revision_and_complete_source(edit):
    result = report()
    edit(result)
    left, right, _ = glove_summary(result)
    assert left['offset_stats']['count'] <= 1
    if result['sources'][0]['complete']:
        assert right['offset_stats']['count'] == 2
    else:
        assert right['offset_stats']['count'] == 0


@pytest.mark.parametrize('barrier', ['invalid', 'other_revision'])
def test_original_order_barrier_cannot_be_hidden_by_scope_filtering(barrier):
    result = report()
    result['observations'] = result['observations'][:2]
    middle = observation(1, 99, 100_000_000, 1)
    if barrier == 'invalid':
        middle.update(valid=False)
    else:
        middle.update(revision=99)
    result['observations'].insert(1, middle)
    mutual = glove_summary(result)[2]
    assert not mutual['pairs']
    assert mutual['status'] == 'unverifiable'


def test_pc_each_own_window_preserves_boundary_outlier():
    result = report()
    result['recordings'][0]['host_receive']['start_unix_ns'] = UTC+100_000_000
    result['observations'].insert(0, observation(2, 100, 0, -2_288_497))
    left, right, mutual = glove_summary(result)
    assert right['offset_stats']['count'] == 3
    assert right['offset_stats']['maximum_absolute_us'] == 2288.497
    assert left['offset_stats']['count'] == 1
    assert all(p['left_line'] != 1 and p['right_line'] != 100 for p in mutual['pairs'])


def test_missing_raw_packets_are_not_promoted_to_complete_evidence():
    result = report()
    result['observations'][0].update(raw_wire_checked=[], raw_wire_missing=['request', 'reply'])
    left, _, mutual = glove_summary(result)
    assert left['offset_stats']['count'] == 2
    assert left['status'] == mutual['status'] == 'decoded_observations'


@pytest.mark.parametrize('bad', ['backwards_in_original_order', 'simulation_rows'])
def test_anomalous_recordings_cannot_provide_current_sample_clock_association(bad):
    result = report()
    result['recordings'][0][bad] = 1
    assert glove_summary(result)[0]['status'] == 'unverifiable'


def test_camera_only_report_adds_no_empty_glove_rows():
    assert glove_summary({'recordings':[], 'observations':[{'source_kind':'camera'}]}) == []


@pytest.mark.parametrize('corrupt', [False, True])
def test_successful_adjustment_count_requires_raw_crc_and_revision_confirmation(corrupt):
    from binascii import crc_hqx
    from test_clock_evidence import GLOVE_SCHEMA, exchange, wire_rows
    result = report(pending=1)
    for recording_row in result['recordings']:
        recording_row['connection_id'] = 'CONN'
    acknowledgement = exchange(side=2, when=100_000_000, operation=8, revision=2)
    wire = wire_rows(acknowledgement)
    request = bytearray.fromhex(wire[0]['request_hex'])
    request[52:56] = (1).to_bytes(4, 'little')
    request[-2:] = crc_hqx(request[:-2], 0).to_bytes(2, 'little')
    if corrupt:
        request[30] ^= 1
    wire[0]['request_hex'] = request.hex()
    result['sources'][0].update(schema=GLOVE_SCHEMA, raw_records=[*wire, acknowledgement])
    row = glove_summary(result)[1]
    assert len(row['adjustment_acks']) == (0 if corrupt else 1)
    assert row['pending_rows'] == 1
    assert row['recordings'][0]['host_sync_valid_rows'] == 9


def test_real_test2_matches_independently_audited_capture_statistics():
    data = Path('/home/jay/Downloads/GLOVE SYNC TEST 2')
    if not data.is_dir():
        pytest.skip('local TEST 2 recording unavailable')
    from clock_evidence import analyse_paths
    report = analyse_paths([data])
    left, right, mutual = glove_summary(report)
    assert [r['offset_stats']['count'] for r in (left, right, mutual)] == [48, 48, 77]
    assert left['offset_stats']['mean_absolute_us'] == pytest.approx(205.40854166666665)
    assert right['offset_stats']['mean_absolute_us'] == pytest.approx(281.4840208333333)
    assert mutual['offset_stats']['maximum_absolute_us'] == 416.415
    assert right['offset_stats']['maximum_absolute_us'] == 2288.497
    assert left['uncertainty']['half_width_min_us'] == 836.240
    assert right['uncertainty']['half_width_max_us'] == 3347.725
    assert [r['pending_rows'] for r in (left, right)] == [36, 56]
    assert [len(r['adjustment_acks']) for r in (left, right)] == [3, 5]
    assert all(r['status'] == 'partial_software_evidence' for r in (left, right, mutual))
