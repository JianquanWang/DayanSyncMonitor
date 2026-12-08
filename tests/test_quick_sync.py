"""One-click reports preserve evidence scope and never overwrite input files."""
from pathlib import Path
import json

import pytest

from quick_sync import analyse, discover, export, markdown
from test_recording_assessment import package


def test_folder_identifies_gloves_skips_playback_and_previous_reports(tmp_path):
    manifest, evidence, _ = package(tmp_path)
    (tmp_path/'imu.csv').write_text('pts_us,x,y,z\n123,1,2,3\n')
    (tmp_path/'result.json').write_text('{"schema":"dayan.quick_sync_report.v1"}')
    selected, videos, _ = discover([tmp_path, manifest, evidence])
    assert set(selected) == {manifest, evidence, *tmp_path.glob('*.csv')} - {tmp_path/'imu.csv'}
    assert not videos
    result = analyse([tmp_path])
    rows = {r['comparison']:r for r in result['summary_rows']}
    assert rows['得一 Ego 与电脑']['offset_stats'] == {}
    assert rows['左手与电脑']['offset_stats']['count'] == 3
    assert not result['physical_accuracy_certified']


def test_export_readable_summary_and_exact_ns_without_replacing_existing_files(tmp_path):
    data = tmp_path/'input'
    data.mkdir()
    package(data)
    result = analyse([data])
    before = {p:p.read_bytes() for p in data.iterdir()}
    files = export(result, tmp_path/'报告 with spaces.md')
    assert len(files) == 4 and all(p.is_file() for p in files)
    loaded = json.loads(files[1].read_text())
    assert loaded['observations'][0]['at_unix_ns'] == result['observations'][0]['at_unix_ns']
    assert 'P95绝对偏差' in files[0].read_text()
    assert '无法估计' in files[0].read_text()
    snapshots = {p:p.read_bytes() for p in files}
    with pytest.raises(FileExistsError):
        export(result, files[0])
    assert snapshots == {p:p.read_bytes() for p in files}
    assert before == {p:p.read_bytes() for p in data.iterdir()}


def test_cancel_and_missing_inputs_are_explicit(tmp_path):
    with pytest.raises(InterruptedError):
        discover([tmp_path], cancelled=lambda:True)
    with pytest.raises(FileNotFoundError):
        discover([tmp_path/'missing'])
    with pytest.raises(ValueError, match='没有支持'):
        discover([tmp_path])


def test_old_sdk_is_discovered_but_not_upgraded_to_raw_evidence(tmp_path):
    path = tmp_path/'sync.json'
    path.write_text(json.dumps({'loop':{'records':[
        dict(index=1, written_system_time_us=1_800_000_000_000_000, clock_error_us=123.4,
             mapper_healthy=True, read_rtt_us=200),
        dict(index=2, written_system_time_us=1_800_000_005_000_000, clock_error_us=120.0,
             mapper_healthy=True, read_rtt_us=200)]}}))
    result = analyse([tmp_path])
    camera = result['summary_rows'][0]
    assert camera['offset_stats']['count'] == 2
    assert camera['status'] == 'estimates_only'
    assert not camera['uncertainty'].get('count')
    assert '物理' in markdown(result)


def test_real_test1_cannot_turn_historical_clock_points_into_current_accuracy():
    folder = Path('/home/jay/Downloads/GLOVE SYNC TEST 1')
    if not folder.exists():
        pytest.skip('local TEST 1 recording unavailable')
    result = analyse([folder])
    assert all(not row['offset_stats'].get('count') for row in result['summary_rows'])
    assert all(row['status'] == 'unverifiable' for row in result['summary_rows'])
