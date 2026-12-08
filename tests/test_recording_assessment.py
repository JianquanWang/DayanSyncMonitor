"""Recording verdicts must use its own valid samples and contemporary evidence."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clock_evidence import analyse_paths, file_hash
from test_clock_evidence import (UTC, PACKAGE_SCHEMA, csv_fixture, exchange, write_log)


def recording_row(hand, when, quality='1', valid=True, revision=1, connection='CONN'):
    return dict(device_timestamp_ns=UTC+when if quality == '1' else 0,
                device_time_quality=quality, handedness=str(hand),
                host_time_sync_json=json.dumps(dict(state='tracking' if valid else 'invalid', valid=valid,
                    session=10+hand, revision=revision, criterion='pass', offset_ns=442139)),
                host_receive_utc_ns=UTC+when, host_receive_reliable='1',
                host_receive_clock_jumped='0', clock_evidence_id=connection, simulation='0')


def package(tmp_path, *, shift=0, quality='1', valid=True, include_manifest=True, sides=(1, 2)):
    rows = []
    for number, when in enumerate((0, 100_000_000, 200_000_000)):
        rows.extend(exchange(side=side, offset=100_000, when=when, request_id=number*2+side) for side in sides)
    evidence = write_log(tmp_path, rows, name='clock.jsonl')
    recordings = []
    for hand in sides:
        csv_path = tmp_path/f'record-{"L" if hand == 1 else "R"}.csv'
        csv_fixture(csv_path, [recording_row(hand, when+shift, quality=quality, valid=valid)
                               for when in (2_000_000, 102_000_000, 202_000_000)])
        recordings.append(dict(handedness=hand, file=csv_path.name,
                               clock_evidence_id='CONN', sha256=file_hash(csv_path)))
    manifest = tmp_path/'record.sync.json'
    if include_manifest:
        manifest.write_text(json.dumps(dict(schema=PACKAGE_SCHEMA, recording_id='synthetic-recording',
            glove_recordings=recordings,
            clock_evidence=[dict(file=evidence.name, connection_id='CONN', complete=True,
                                 sha256=file_hash(evidence))])), encoding='utf-8')
    return manifest, evidence, recordings


def check(report, comparison):
    return next(row for row in report['recording_assessment']['checks'] if row['comparison'] == comparison)


def test_contemporary_complete_dual_hand_recording_only_claims_software_evidence(tmp_path):
    manifest, _, _ = package(tmp_path)
    report = analyse_paths([manifest])
    assert report['recording_assessment']['status'] == 'software_evidence'
    assert all(row['status'] == 'software_evidence' for row in report['recording_assessment']['checks'])
    assert all(row['rows_inside_clock_observation_window'] == row['rows'] for row in report['recordings'])
    assert all(row['error_us'] == 100 for row in report['recording_assessment']['checks'][:2])
    assert report['physical_accuracy_certified'] is False
    assert report['recording_assessment']['physical_accuracy_certified'] is False


def test_old_log_and_current_zero_quality_rows_cannot_reuse_stale_pass(tmp_path):
    manifest, _, _ = package(tmp_path, shift=600_000_000_000, quality='0', valid=False)
    report = analyse_paths([manifest])
    assert report['recording_assessment']['status'] == 'insufficient_recording_evidence'
    assert report['relative_hands']['pairs']  # Historical pair data can exist separately.
    for hand in ('左手与电脑', '右手与电脑', '左手与右手'):
        row = check(report, hand)
        assert row['status'] == 'unverifiable' and row['error_us'] is None
    for recording in report['recordings']:
        assert recording['valid_device_time_rows'] == 0
        assert recording['rows_inside_clock_observation_window'] == 0
        assert recording['clock_observations']['during_recording'] == 0
        assert recording['clock_observations']['age_at_start_s'] == 599.8
    assert '599.800' in report['recording_assessment']['history_note']


def test_older_observations_do_not_cover_later_valid_looking_snapshots(tmp_path):
    manifest, _, _ = package(tmp_path, shift=600_000_000_000)
    report = analyse_paths([manifest])
    for name in ('左手与电脑', '右手与电脑'):
        row = check(report, name)
        assert row['recording_rows'] == 3
        assert row['status'] == 'unverifiable' and row['error_us'] is None
        assert row['current_observations'] == 0


def test_folder_csv_and_manifest_resolve_once_without_modifying_inputs(tmp_path):
    manifest, _, recordings = package(tmp_path)
    before = {path.name: file_hash(path) for path in tmp_path.iterdir()}
    report = analyse_paths([tmp_path, manifest, tmp_path/recordings[0]['file'], tmp_path/recordings[1]['file']])
    assert len(report['sources']) == 1 and len(report['manifests']) == 1
    assert len(report['recordings']) == 2 and len(report['observations']) == 6
    assert {path.name: file_hash(path) for path in tmp_path.iterdir()} == before
    direct = analyse_paths([tmp_path/recordings[1]['file']])
    assert len(direct['recordings']) == 2 and len(direct['sources']) == 1


def test_evidence_snapshot_footer_time_is_not_a_new_measurement(tmp_path):
    manifest, evidence, _ = package(tmp_path, shift=600_000_000_000)
    rows = [json.loads(line) for line in evidence.read_text().splitlines()]
    rows[-1] = dict(schema=rows[0]['schema'], type='snapshot_boundary', complete=True,
                    recorded_unix_ns=UTC+600_300_000_000, dropped_records=0)
    evidence.write_text('\n'.join(json.dumps(row) for row in rows))
    data = json.loads(manifest.read_text())
    data['clock_evidence'][0]['sha256'] = file_hash(evidence)
    manifest.write_text(json.dumps(data))
    report = analyse_paths([manifest])
    assert report['sources'][0]['complete']
    assert all(r['clock_observations']['during_recording'] == 0 for r in report['recordings'])
    assert check(report, '右手与电脑')['status'] == 'unverifiable'


def test_incomplete_log_cannot_lend_coverage_to_unrelated_complete_points(tmp_path):
    # An incomplete source brackets the whole recording; complete evidence has
    # only a single instant, so it cannot establish coverage of the other rows.
    bad = write_log(tmp_path, [exchange(side=2, when=0, request_id=1),
                              exchange(side=2, when=200_000_000, request_id=2)], name='bad.jsonl')
    rows = [json.loads(line) for line in bad.read_text().splitlines()]
    rows[-1]['complete'] = False
    bad.write_text('\n'.join(json.dumps(row) for row in rows))
    good = write_log(tmp_path, [exchange(side=2, when=98_000_000, request_id=3),
                               exchange(side=2, when=98_000_000, request_id=4)], name='good.jsonl')
    csv_path = tmp_path/'record-R.csv'
    csv_fixture(csv_path, [recording_row(2, when) for when in (10_000_000, 100_000_000, 190_000_000)])
    report = analyse_paths([csv_path, bad, good])
    assert check(report, '右手与电脑')['status'] == 'unverifiable'


def test_manifest_connection_contradiction_is_not_certified_as_recording_evidence(tmp_path):
    manifest, _, _ = package(tmp_path)
    data = json.loads(manifest.read_text())
    data['clock_evidence'][0]['connection_id'] = 'WRONG-CONNECTION'
    manifest.write_text(json.dumps(data))
    report = analyse_paths([manifest])
    assert any('connection_id' in warning for warning in report['warnings'])
    assert report['recording_assessment']['status'] != 'software_evidence'


def test_current_other_revision_cannot_cancel_recorded_mapping_offset(tmp_path):
    manifest, _, _ = package(tmp_path, sides=(2,))
    stray = write_log(tmp_path, [exchange(side=2, when=50_000_000, revision=99, offset=-150_000, request_id=50),
                                exchange(side=2, when=150_000_000, revision=99, offset=-150_000, request_id=51)], name='other-revision.jsonl')
    report = analyse_paths([manifest, stray])
    result = check(report, '右手与电脑')
    # Recorded rows use revision1 (+100us). Stray revision99 observations should
    # neither dilute that mean to zero nor falsely improve the reported error.
    assert result['error_us'] in (None, 100)


def test_folder_does_not_hide_unmanifested_glove_csv(tmp_path):
    _, _, _ = package(tmp_path)
    extra = tmp_path/'unbundled-R.csv'
    csv_fixture(extra, [recording_row(2, 2_000_000)])
    report = analyse_paths([tmp_path])
    assert str(extra) in {row['path'] for row in report['recordings']}


def test_folder_skips_other_sensor_csv_without_losing_glove_recordings(tmp_path):
    package(tmp_path)
    (tmp_path/'imu.csv').write_text('pts_us,x,y,z\n123,1,2,3\n')
    report = analyse_paths([tmp_path])
    assert len(report['recordings']) == 2
    assert any('imu.csv' in warning for warning in report['warnings'])


def test_backwards_host_receive_order_cannot_claim_continuous_recording_coverage(tmp_path):
    manifest, _, recordings = package(tmp_path)
    right = tmp_path/next(row['file'] for row in recordings if row['handedness'] == 2)
    # Preserve strictly increasing device acquisition times while corrupting
    # only the host UTC ordering. The stored reliable/jump flags alone cannot
    # override a discontinuity visible in the original CSV order.
    rows = [recording_row(2, when) for when in (2_000_000, 102_000_000, 202_000_000)]
    rows[1]['host_receive_utc_ns'], rows[2]['host_receive_utc_ns'] = (
        rows[2]['host_receive_utc_ns'], rows[1]['host_receive_utc_ns'])
    csv_fixture(right, rows)
    data = json.loads(manifest.read_text())
    for item in data['glove_recordings']:
        if item['handedness'] == 2:
            item['sha256'] = file_hash(right)
    manifest.write_text(json.dumps(data))
    report = analyse_paths([manifest])
    captured = next(row for row in report['recordings'] if row['handedness'] == 2)
    assert captured['backwards_in_original_order'] == 0
    assert captured['host_receive']['backwards'] == 1
    assert check(report, '右手与电脑')['status'] == 'unverifiable'
    assert check(report, '左手与右手')['status'] == 'unverifiable'
