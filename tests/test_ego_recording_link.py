"""External control logs require explicit conditional identity and time scope."""
import hashlib
import json
from pathlib import Path
import struct

import pytest

from clock_evidence import CAMERA_SCHEMA, analyse_paths
from mjpeg import MjpegSource
from quick_sync_ego import ego_summary
from test_mjpeg import jpeg
from test_clock_evidence import UTC, MONO

BASE = UTC-123
CAPTURE = '65e8773d-8f56-11d0-a3b9-00a0c9223196'
CAMERA = 'e5323777-f976-4f5b-9b55-b94699c46e44'


def device_path(category, instance='7&same&0&0000'):
    return '\\\\?\\usb#vid_1d6b&pid_0004&mi_00#'+instance+'#{'+category+'}\\global'


def point(when_ms, phase, sequence, epoch, offset_us, *, delay_us=1000, request_id=1):
    when = when_ms*1_000_000
    elapsed = 1_000_000+delay_us*1000
    def anchor(delta):
        return dict(unix_ns=BASE+when+delta, mono_before_ns=MONO+when+delta-100,
                    mono_after_ns=MONO+when+delta+100, precise=True, wall_quantum_ns=100)
    row = dict(schema=CAMERA_SCHEMA, type='sync_sample', session_id='CONTROL',
               request_id=request_id, phase=phase, write_sequence=sequence, clock_epoch=epoch,
               host_anchor_before=anchor(0), host_anchor_after=anchor(elapsed),
               t1_ns=MONO+when, t4_ns=MONO+when+elapsed,
               t2_us=(BASE+when+delay_us*500)//1000+offset_us,
               t3_us=(BASE+when+delay_us*500+1_000_000)//1000+offset_us)
    header = struct.Struct('<2sBBHBBHHHHI')
    row['request_hex'] = (header.pack(b'XU',1,10,13,0,0,request_id,0,0,0,0)+bytes(40)).hex()
    payload=b''.join(struct.pack('<HHQ',k,8,row[n]) for k,n in
                     ((1,'t2_us'),(2,'t3_us'),(3,'clock_epoch')))
    row['response_hex']=(header.pack(b'XU',1,10,13,0,1,request_id,0,0,len(payload),0)+payload+bytes(40-len(payload))).hex()
    return row


def write(path, rows):
    path.write_text('\n'.join(json.dumps(r) for r in rows)+'\n', encoding='utf-8')
    return path


def fixture(tmp_path, *, missing=(1,), all_missing=False, control_host=None, recorder_host=None,
            different_instance=False, log_set_between_rounds=False):
    video=tmp_path/'capture.mjpeg'
    absent={0,1,2} if all_missing else set(missing)
    video.write_bytes(b''.join(jpeg(None if i in absent else BASE//1000+i*100_000) for i in range(3)))
    with MjpegSource(video) as source:
        frames=[dict(type='video_frame',frame_index=i+1,frame_byte_offset=f.offset,frame_bytes=f.size,
                     host_callback_anchor=dict(unix_ns=BASE+i*100_000_000),
                     records=[dict(f.metadata,kind='YCTC',version=3)] if f.metadata else [])
                for i,f in enumerate(source.frames)]
    chost=dict(node='test-PC',monotonic_source='QPC/perf_counter_ns',wall_clock_source='GetSystemTimePreciseAsFileTime')
    rhost=dict(computer_name='test-PC',qpc_frequency_hz=10_000_000,wall_precise_available=True,wall_quantum_ns=100)
    chost.update(control_host or {});rhost.update(recorder_host or {})
    recorder=[dict(type='session_start',schema=CAMERA_SCHEMA,schema_version=1,session_id='RECORDER',
                   host=rhost,video_output_path='capture.mjpeg',mf_symbolic_link=device_path(CAMERA,'other' if different_instance else '7&same&0&0000')),
              dict(type='evidence_unavailable',reason='no_exact_MF_to_KS_device_path_match',host_anchor=dict(unix_ns=BASE-100_000_000)),
              *frames,dict(type='capture_end',capture_exit_code=0,capture_completed=True),
              dict(type='session_end',completed=True,worker_exit_code=1,capture_completed=True)]
    control=[dict(type='session_start',schema=CAMERA_SCHEMA,schema_version=1,session_id='CONTROL',
                  host=chost,device=dict(backend='windows-ks'),sdk_source_sha256={}),
             dict(type='device_identity',session_id='CONTROL',device=dict(device_path='@device:pnp:'+device_path(CAPTURE),serial_number='SERIAL')),
             dict(type='service_configuration',session_id='CONTROL',interval_s=5),
             point(-10,'pre_set',0,1,50,request_id=1),point(10,'pre_set',1,1,60,request_id=2),
             dict(type='clock_set',session_id='CONTROL',write_sequence=1,device_clock_changed=True),
             point(20,'post_set',1,2,10,delay_us=2000,request_id=3),
             point(21,'post_set',1,2,900,delay_us=500,request_id=4)]
    if log_set_between_rounds:
        control.append(dict(type='clock_set',session_id='CONTROL',write_sequence=2,device_clock_changed=True))
    control += [point(90,'pre_set',2,3,70,request_id=5),
                dict(type='clock_set',session_id='CONTROL',write_sequence=2,device_clock_changed=True),
                point(110,'post_set',2,4,-20,delay_us=700,request_id=6),
                point(111,'post_set',2,4,-30,delay_us=1000,request_id=7),
                point(250,'pre_set',3,5,80,request_id=8)]
    cp=write(tmp_path/'DeyiEgo.clock_evidence.jsonl',control)
    rp=write(tmp_path/'capture.timing.jsonl',recorder)
    return video,cp,rp,control,recorder


def summarize(video,cp,rp):
    return ego_summary(analyse_paths([cp,rp]),[video])


def test_external_prefix_scopes_to_callbacks_and_separates_phases_and_selection(tmp_path):
    video,cp,rp,_,_=fixture(tmp_path)
    rows=summarize(video,cp,rp)
    best,post,pre,native=rows
    assert [r['offset_stats']['count'] for r in rows]==[2,4,2,0]
    # Select smallest RTT, not smallest absolute offset.
    assert [o['raw']['request_id'] for o in best['observations']]==[4,6]
    assert best['offset_stats']['mean_absolute_us']==460
    assert best['all_sample_stats']==post['offset_stats']
    assert best['point_estimator']=='conditional_interval_midpoint'
    assert all('linear_host_association_offset_ns' in o for o in best['observations'])
    assert best['conditional_recording_association']['matched']
    assert best['recording_associated'] and not best['source_complete']
    assert best['prefix_readable'] and best['prefix_brackets_recording']
    assert best['recording_windows'][0]['start_unix_ns']==BASE
    assert best['recording_windows'][0]['end_unix_ns']==BASE+200_000_000
    assert best['unexplained_epoch_change_count']==1
    assert all(r['status']=='clock_changes_observed' for r in (best,post,pre))
    assert not any(r['physical_accuracy_certified'] for r in rows)
    binding=best['video_bindings'][0]
    assert (binding['checked_frames'],binding['metadata_checked_frames'],binding['metadata_missing_frames'])==(3,2,1)
    assert binding['binding_quality']=='partial_metadata'
    assert native['comparison']=='得一录制器旁路验时'
    assert native['source_failure_count']==1 and native['scoped_failure_count']==0
    assert native['outside_scope_failure_count']==1
    assert '源范围外/未定时失败 1' in native['coverage_text']


def test_logged_set_between_rounds_explains_epoch_change_without_claiming_complete_prefix(tmp_path):
    video,cp,rp,_,_=fixture(tmp_path,log_set_between_rounds=True)
    best=summarize(video,cp,rp)[0]
    assert best['unexplained_epoch_changes']==[]
    assert best['status']=='partial_evidence'
    assert best['prefix_brackets_recording'] and not best['source_complete']


@pytest.mark.parametrize('kwargs', [dict(different_instance=True),
    dict(control_host={'host_id':'A'},recorder_host={'host_id':'B'}),
    dict(control_host={'boot_id':'A'},recorder_host={'boot_id':'B'}),
    dict(recorder_host={'computer_name':'different-PC'}),
    dict(control_host={'node':''})])
def test_wrong_or_missing_identity_does_not_borrow_recording_window(tmp_path,kwargs):
    video,cp,rp,_,_=fixture(tmp_path,**kwargs)
    best=summarize(video,cp,rp)[0]
    assert not best['conditional_recording_association']['matched']
    assert not best['recording_windows'] and not best['recording_associated']
    assert '未绑定录制帧' in best['scope']


def test_ambiguous_recording_candidates_are_not_combined(tmp_path):
    video,cp,rp,_,recorder=fixture(tmp_path)
    duplicate=write(tmp_path/'another.timing.jsonl',recorder)
    best=ego_summary(analyse_paths([cp,rp,duplicate]),[video])[0]
    assert not best['recording_associated']
    assert any('2 个' in r for r in best['conditional_recording_association']['diagnostics'])


def test_second_unparseable_identity_is_not_ignored(tmp_path):
    video,cp,rp,control,_=fixture(tmp_path)
    control.insert(2,dict(type='device_identity',session_id='CONTROL',device=dict(device_path='unparseable-new-device')))
    write(cp,control)
    assert not summarize(video,cp,rp)[0]['recording_associated']


@pytest.mark.parametrize('corruption',['only_log_missing','wrong_field','wrong_size'])
def test_one_sided_or_conflicting_frame_evidence_rejects_external_association(tmp_path,corruption):
    video,cp,rp,_,recorder=fixture(tmp_path)
    frame=next(r for r in recorder if r.get('type')=='video_frame')
    if corruption=='only_log_missing':frame['records']=[]
    elif corruption=='wrong_field':frame['records'][0]['left_exposure_start_pts_us']+=1
    else:frame['frame_bytes']+=1
    write(rp,recorder)
    assert not summarize(video,cp,rp)[0]['recording_associated']


def test_all_metadata_missing_is_structure_only_and_not_external_identity_evidence(tmp_path):
    video,cp,rp,_,_=fixture(tmp_path,all_missing=True)
    best,*_,native=summarize(video,cp,rp)
    assert not best['recording_associated']
    binding=native['video_bindings'][0]
    assert binding['binding_quality']=='structure_only'
    assert binding['metadata_missing_frames']==3
    assert not binding['usable_for_external_association']


def test_real_recording_matches_audited_offsets_and_keeps_source_unchanged():
    data=Path('/home/jay/Downloads/outputs (2)')
    cp=data/'DeyiEgo_20261204_155025.clock_evidence.jsonl'
    rp=data/'capture.timing.jsonl'
    if not cp.is_file() or not rp.is_file() or not (data/'capture.mjpeg').is_file():
        pytest.skip('local recording unavailable')
    before={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in (cp,rp)}
    best,post,pre,native=summarize(data/'capture.mjpeg',cp,rp)
    assert [r['offset_stats']['count'] for r in (best,post,pre)]==[51,255,153]
    assert best['offset_stats']['mean_absolute_us']==pytest.approx(400.03431372549016)
    assert post['offset_stats']['mean_absolute_us']==pytest.approx(493.5198039215686)
    assert pre['offset_stats']['mean_absolute_us']==pytest.approx(2711.0957516339868)
    assert best['offset_stats']['p95_absolute_us']==1870.45
    assert best['offset_stats']['maximum_absolute_us']==3241.75
    assert best['unexplained_epoch_change_count']==51
    assert best['status']=='clock_changes_observed'
    assert best['prefix_brackets_recording'] and not best['source_complete']
    binding=best['video_bindings'][0]
    assert (binding['checked_frames'],binding['metadata_checked_frames'],binding['metadata_missing_frames'])==(2537,2522,15)
    assert native['offset_stats']['count']==0 and native['source_failure_count']==1
    assert before=={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in (cp,rp)}
