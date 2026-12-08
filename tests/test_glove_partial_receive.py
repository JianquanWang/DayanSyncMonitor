"""A bad receive stamp must neither erase good points nor extend their scope."""
import copy
import csv
import json
from pathlib import Path

import pytest

from clock_evidence import analyse_paths, file_hash
from quick_sync_glove import glove_summary
from test_recording_assessment import package, UTC


def alter_left(manifest, edit):
    data = json.loads(manifest.read_text())
    entry = next(e for e in data['glove_recordings'] if e['handedness'] == 1)
    path = manifest.parent/entry['file']
    with path.open(newline='') as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames
        rows = list(reader)
    edit(rows)
    with path.open('w',newline='') as stream:
        writer = csv.DictWriter(stream,fieldnames=fields)
        writer.writeheader();writer.writerows(rows)
    entry['sha256'] = file_hash(path)
    manifest.write_text(json.dumps(data))


def test_one_bad_middle_receive_stamp_preserves_independent_clock_observations(tmp_path):
    manifest,_,_ = package(tmp_path)
    alter_left(manifest,lambda rows:rows[1].update(host_receive_reliable='0'))
    report = analyse_paths([manifest]);before = copy.deepcopy(report)
    left,right,mutual = glove_summary(report)
    assert left['offset_stats']['count'] == right['offset_stats']['count'] == 3
    assert left['status'] == 'decoded_observations'  # fixture has decoded fields, no wire packets
    assert left['recordings'][0]['host_receive']['flags']['unreliable'] == 1
    assert left['reliable_row_scope'][0]['rows'] == 2
    assert '不可靠 1 行' in ' '.join(left['reasons'])
    assert report == before
    assert mutual['offset_stats']['count'] > 0


@pytest.mark.parametrize('index,shift',[(0,-600_000_000_000),(-1,600_000_000_000)])
def test_bad_boundary_cannot_enlarge_the_recording_association_window(tmp_path,index,shift):
    manifest,_,_ = package(tmp_path)
    def edit(rows):
        rows[index]['host_receive_reliable'] = '0'
        rows[index]['host_receive_utc_ns'] = str(int(rows[index]['host_receive_utc_ns'])+shift)
    alter_left(manifest,edit)
    report = analyse_paths([manifest])
    left,right,_ = glove_summary(report)
    assert left['offset_stats']['count'] == 2
    assert right['offset_stats']['count'] == 3
    window = left['reliable_row_scope'][0]
    if index == 0:
        assert window['start_unix_ns'] == UTC+102_000_000
    else:
        assert window['end_unix_ns'] == UTC+102_000_000


def test_all_unreliable_rows_do_not_supply_any_current_measurement_scope(tmp_path):
    manifest,_,_ = package(tmp_path)
    alter_left(manifest,lambda rows:[r.update(host_receive_reliable='0') for r in rows])
    left,right,mutual = glove_summary(analyse_paths([manifest]))
    assert left['status'] == mutual['status'] == 'unverifiable'
    assert left['offset_stats'] == {'count':0}
    assert right['offset_stats']['count'] == 3


def test_reliable_flag_does_not_override_wrong_connection_on_boundary_row(tmp_path):
    manifest,_,_ = package(tmp_path)
    alter_left(manifest,lambda rows:rows[0].update(clock_evidence_id='OTHER-CONNECTION'))
    left,right,_ = glove_summary(analyse_paths([manifest]))
    assert left['offset_stats']['count'] == 2
    assert right['offset_stats']['count'] == 3


def test_visible_host_clock_jump_remains_a_barrier(tmp_path):
    manifest,_,_ = package(tmp_path)
    alter_left(manifest,lambda rows:rows[1].update(host_receive_clock_jumped='1'))
    left,_,mutual = glove_summary(analyse_paths([manifest]))
    assert left['status'] == mutual['status'] == 'unverifiable'


def test_actual_outputs2_retains_current_points_without_repairing_bad_rows():
    data = Path('/home/jay/Downloads/outputs (2)')
    if not data.is_dir():
        pytest.skip('local outputs (2) capture unavailable')
    report = analyse_paths([next(data.glob('*.sync.json'))])
    left,right,mutual = glove_summary(report)
    assert [r['offset_stats']['count'] for r in (left,right,mutual)] == [182,182,307]
    assert left['offset_stats']['maximum_absolute_us'] == 3229.354
    assert right['offset_stats']['maximum_absolute_us'] == 2262.808
    assert mutual['offset_stats']['maximum_absolute_us'] == 804.169
    assert left['recordings'][0]['host_receive']['flags']['unreliable'] == 16
    assert right['recordings'][0]['host_receive']['flags']['unreliable'] == 11
    assert [r['pending_rows'] for r in (left,right)] == [137,110]
    assert all(r['status'] == 'partial_software_evidence' for r in (left,right,mutual))
    assert all(r['physical_accuracy_certified'] is False for r in (left,right,mutual))
