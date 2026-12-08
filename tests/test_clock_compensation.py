import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clock_compensation import SyncLog
from timeline import SyncSession, Track


BASE = 1796203634507177


def record(index, time_us, error='-633.2', healthy=True):
    return dict(index=index, written_system_time_us=time_us, clock_error_us=error,
                read_rtt_us='356.0', mapper_healthy=healthy,
                compensation_us=860, inferred_downlink_us='1493.2')


def load_records(tmp_path, records, encoding='utf-8-sig', report=False):
    path = tmp_path / 'sync.json'
    text = json.dumps({'loop': {'records': records}}) if report else '\n'.join(json.dumps(r) for r in records)
    path.write_text(text, encoding=encoding)
    return SyncLog.load(path)


def test_signed_correction_preserves_decimal_error_and_raw_epoch(tmp_path):
    run = load_records(tmp_path, [record(1, BASE), record(2, BASE+2_000_000)]).sessions[0]
    decision = run.evaluate(BASE+123_456)
    assert decision.applied and decision.error_us == Decimal('-633.2')
    assert decision.correction_us == 633
    raw = [BASE+123_456]
    track = Track('video', raw[:], kind='video')
    track.set_corrections(run.build_corrections(raw))
    assert track.sample(0).raw_us == raw[0]
    assert track.sample(0).aligned_us == raw[0]+633
    # Existing acquisition compensation / inferred downlink must not be added.
    assert track.sample(0).aligned_us != raw[0]+860


def test_set_boundaries_hold_latest_estimate_without_interpolating(tmp_path):
    run = load_records(tmp_path, [record(1, BASE, '-100'), record(2, BASE+2_000_000, '200'),
                                  record(3, BASE+4_000_000, '-500')]).sessions[0]
    assert run.evaluate(BASE+1_999_999).correction_us == 100
    assert run.evaluate(BASE+2_000_000).correction_us == -200
    assert run.evaluate(BASE+3_999_999).correction_us == -200
    assert not run.evaluate(BASE-1).applied
    assert not run.evaluate(BASE+4_000_000).applied
    with pytest.raises(ValueError, match='1/2'):
        run.build_corrections([BASE, BASE+4_000_000])


def test_appended_sessions_and_utf16_full_report_are_supported(tmp_path):
    rows = [record(1, BASE), record(2, BASE+2_000_000),
            record(1, BASE+6_000_000, '-22'), record(2, BASE+8_000_000, '-33')]
    log = load_records(tmp_path, rows, encoding='utf-16', report=True)
    assert len(log.sessions) == 2
    assert [r.session_id for r in log.sessions] == [1, 2]
    assert log.sessions[0].bounds_us == (BASE, BASE+2_000_000)
    assert not log.sessions[0].evaluate(BASE+6_000_000).applied
    assert log.sessions[1].evaluate(BASE+6_000_000).correction_us == 22
    # A backwards SET target starts a separate run even if index did not reset.
    log = load_records(tmp_path, [record(1, BASE), record(2, BASE-1)])
    assert len(log.sessions) == 2


def test_missing_logs_and_unhealthy_segments_are_not_extrapolated(tmp_path):
    times = [0, 2, 4, 20, 22, 24]
    rows = [record(i+1, BASE+t*1_000_000, healthy=i != 3) for i, t in enumerate(times)]
    run = load_records(tmp_path, rows).sessions[0]
    assert run.cadence_us == 2_000_000
    assert not run.evaluate(BASE+5_000_000).applied
    assert '2.5' in run.evaluate(BASE+5_000_000).reason
    assert not run.evaluate(BASE+20_000_000).applied
    assert 'healthy' in run.evaluate(BASE+20_000_000).reason
    assert run.evaluate(BASE+22_000_000).applied
    coverage = run.coverage([BASE+1, BASE+5_000_000, BASE+20_000_000, BASE+24_000_000])
    assert (coverage['total'], coverage['covered'], coverage['uncovered']) == (4, 1, 3)


def test_skipped_probe_index_blocks_unknown_set_interval_even_with_normal_gap(tmp_path):
    run = load_records(tmp_path, [record(1, BASE), record(3, BASE+2_000_000),
                                  record(4, BASE+4_000_000)]).sessions[0]
    assert not run.evaluate(BASE+1_000_000).applied
    assert '序号不连续' in run.evaluate(BASE+1_000_000).reason
    assert run.evaluate(BASE+2_000_000).applied


@pytest.mark.parametrize('field,value', [('clock_error_us', 'NaN'), ('clock_error_us', 'Infinity'),
                                       ('read_rtt_us', 0), ('read_rtt_us', '-1'),
                                       ('written_system_time_us', '1796203634507177.1'),
                                       ('mapper_healthy', 'true')])
def test_bad_samples_fail_with_location(tmp_path, field, value):
    first, second = record(1, BASE), record(2, BASE+2_000_000)
    second[field] = value
    with pytest.raises(ValueError, match='第 2 行'):
        load_records(tmp_path, [first, second])


def test_malformed_json_and_inconsistent_payload_are_rejected(tmp_path):
    path = tmp_path / 'sync.json'
    path.write_text(json.dumps(record(1, BASE))+'\n{bad json\n')
    with pytest.raises(ValueError, match='第 2 行'):
        SyncLog.load(path)
    row = record(1, BASE)
    row['payload_hex'] = bytes(16).hex()
    with pytest.raises(ValueError, match='payload_hex'):
        load_records(tmp_path, [row])


def test_track_correction_and_manual_offset_compose_for_nearest_and_seek():
    track = Track('camera', [BASE, BASE+1000, BASE+2000], sample_ids=['first', 'second', 'third'])
    track.set_corrections([500, 600, 700])
    track.offset_us = 200
    assert track.bounds_us == (BASE+700, BASE+2900)
    assert track.nearest(BASE+1800).sample_id == 'second'
    assert track.nearest(BASE+1800).raw_us == BASE+1000
    assert track.aligned_timestamps_us == [BASE+700, BASE+1800, BASE+2900]
    # The cached axis is reused during playback; manual offset changes invalidate it.
    axis = track.aligned_timestamps_us
    assert track.aligned_timestamps_us is axis
    track.offset_us = 300
    assert track.aligned_timestamps_us == [t+100 for t in axis]
    assert track.aligned_timestamps_us is not axis
    session = SyncSession([track])
    selected = session.seek_sample(0, 1)
    assert selected == BASE+1900
    assert session.advance(BASE+800, 1200) == BASE+2000
    track.set_corrections(None)
    assert track.timestamps_us == [BASE, BASE+1000, BASE+2000]
    assert track.sample(1).aligned_us == BASE+1300


def test_correction_reversal_is_rejected_without_reordering_frames():
    track = Track('camera', [BASE, BASE+1000], sample_ids=['a', 'b'])
    track.set_corrections([50, 50])
    with pytest.raises(ValueError, match='倒退'):
        track.set_corrections([5000, 0])
    assert track.sample_corrections_us == [50, 50]
    assert track.sample_ids == ['a', 'b']
    with pytest.raises(ValueError, match='数量'):
        track.set_corrections([100])
    assert track.sample(0).aligned_us == BASE+50


def test_timestamp_basis_switch_is_atomic_and_clears_old_field_correction():
    track = Track('camera', [BASE, BASE+1000])
    track.set_corrections([20, 30])
    with pytest.raises(ValueError, match='倒退'):
        track.set_timestamps([BASE+1000, BASE])
    assert track.timestamps_us == [BASE, BASE+1000]
    assert track.sample_corrections_us == [20, 30]
    track.set_timestamps([BASE+10_000, BASE+11_000])
    assert not track.sample_corrections_us
    assert track.sample(0).aligned_us == BASE+10_000
    track.set_timestamps([BASE+20_000, BASE+21_000], [100, 200])
    assert track.nearest(BASE+21_200).index == 1


def test_summary_keeps_all_window_probes_including_unhealthy(tmp_path):
    run = load_records(tmp_path, [record(1, BASE, '-100'), record(2, BASE+1000, '-600', healthy=False),
                                  record(3, BASE+2000, '10')]).sessions[0]
    s = run.summary(BASE, BASE+1000)
    assert s['count'] == 2 and s['unhealthy_count'] == 1
    assert s['mae_us'] == 350
    assert s['p95_abs_us'] == 575
    assert s['within_500_count'] == 1
