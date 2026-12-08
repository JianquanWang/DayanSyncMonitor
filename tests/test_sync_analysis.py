from __future__ import annotations

import csv
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sync_analysis import (AnalysisConfig, analyze_source, compare_frame,
                           delta_statistics, export_analysis, source_identity, summarize_rows)


BASE=1_796_190_451_746_000
ROI=(.1,.4,.2,.2)
RIGHT_ROI=(.6,.4,.2,.2)


def reading(stamp=BASE,confidence=.99,**kwargs):
    return dict(timestamp_us=stamp,raw_text=str(stamp//1000),confidence=confidence,
                status='ok',timestamp_unit='ms',notes=[],**kwargs)


def metadata(stamp=BASE):
    return dict(left_exposure_start_pts_us=stamp+106163,
                right_exposure_start_pts_us=stamp+106186,
                left_start_line_rx_pts_us=stamp+116419,
                right_start_line_rx_pts_us=stamp+116419)


def test_screenshot_example_compares_exposure_and_receive_in_correct_direction():
    config=AnalysisConfig(roi_left=ROI,roi_right=RIGHT_ROI)
    row=compare_frame(118,metadata(),reading(),reading(BASE+1000),config=config,
                      image_width=3200,image_height=1200)
    assert row['left_exposure_delta_us']==106163
    assert row['left_rx_delta_us']==116419
    assert row['left_pipeline_delta_us']==10256
    assert row['right_exposure_delta_us']==105186
    assert row['left_minus_right_screen_us']==-1000
    assert row['pair_agrees'] is False and row['needs_review']
    assert row['review_reasons']==['left_right_screen_values_disagree']
    assert row['left_minus_right_exposure_us']==-23
    assert row['left_screen_quantization_us']==1000
    assert row['left_corrected_observed_delta_us'] is None
    summary=summarize_rows([row],config)
    stats=summary['eyes']['left']['statistics']
    assert stats['exposure_delta']['median']==106.163
    assert stats['rx_delta']['median']==116.419
    assert summary['primary_reference']=='exposure_start'


def test_unknown_calibration_never_becomes_zero_and_calibrated_value_stays_observed():
    unknown=AnalysisConfig(roi_left=ROI)
    row=compare_frame(1,metadata(),reading(),config=unknown)
    assert row['left_roi_exposure_estimate_us'] is None
    assert row['left_corrected_observed_delta_us'] is None
    known=AnalysisConfig(roi_left=ROI,exposure_duration_us=2000,
                         sensor_row_readout_us=20000,display_latency_us=15000)
    row=compare_frame(1,metadata(),reading(),config=known)
    assert row['left_roi_center_y_fraction']==.5
    assert row['left_roi_exposure_correction_us']==11000
    assert row['left_corrected_observed_delta_us']==102163
    bbox=((.1,.2),(.3,.2),(.3,.3),(.1,.3))
    row=compare_frame(1,metadata(),reading(bbox=bbox),config=known)
    assert row['left_row_position_source']=='ocr_bbox'
    assert row['left_roi_exposure_correction_us']==6000
    assert '纯时钟偏差' in summarize_rows([row],known)['interpretation']


def test_raw_missing_hardware_and_low_confidence_are_excluded_not_filled():
    config=AnalysisConfig(roi_left=ROI)
    missing=compare_frame(342,{},reading(),config=config)
    assert missing['left_screen_timestamp_us']==BASE
    assert missing['left_exposure_delta_us'] is None
    low=compare_frame(343,metadata(),reading(confidence=.2),config=config)
    assert low['left_ocr_status']=='low_confidence'
    assert low['left_screen_timestamp_us'] is None
    assert low['left_hardware_exposure_us']==BASE+106163
    assert low['left_pipeline_delta_us']==10256
    summary=summarize_rows([missing,low],config)
    assert summary['eyes']['left']['missing_hardware_frames']==1
    assert summary['eyes']['left']['valid_comparison_frames']==0
    assert summary['eyes']['left']['ocr_accepted_frames']==1
    assert summary['eyes']['left']['statistics']['exposure_delta']['count']==0


def test_drift_uses_relative_integer_epochs_and_p95_absolute_values():
    times=[BASE+1,BASE+1_000_001,BASE+2_000_001]
    stats=delta_statistics([0,100,200],times)
    assert stats['drift_ppm']==pytest.approx(100)
    assert stats['drift_ms_per_minute']==pytest.approx(6)
    stats=delta_statistics([-1000,0,3000])
    assert stats['signed_mean']==pytest.approx(2/3)
    assert stats['mae']==pytest.approx(4/3)
    assert stats['p95_abs']==pytest.approx(2.8)
    assert stats['min']==-1 and stats['max']==3
    assert delta_statistics([])['median'] is None


class FakeSource:
    path=Path('synthetic.mjpeg')
    def __init__(self,metas):
        self.frames=[SimpleNamespace(metadata=value) for value in metas]
    def read_jpeg(self,index):return index


class FakeImage:
    shape=(1200,3200,3)
    def __init__(self,index):self.index=index


class IndependentOCR:
    def __init__(self,stamps):self.stamps=stamps;self.calls=[]
    def recognize(self,image,roi=None):
        self.calls.append((image.index,roi))
        side='left' if roi[0]<.5 else 'right'
        return reading(self.stamps[image.index][side])


def test_analyze_every_frame_keeps_failure_rows_and_marks_visual_only_time_steps(tmp_path):
    config=AnalysisConfig(roi_left=ROI,roi_right=RIGHT_ROI)
    source=FakeSource([metadata(BASE+i*10000) if i!=1 else {} for i in range(3)])
    stamps=[dict(left=BASE,right=BASE+1000),dict(left=BASE+20000,right=BASE+21000),
            dict(left=BASE+10000,right=BASE+22000)]
    ocr=IndependentOCR(stamps);progress=[];emitted=[]
    result=analyze_source(source,config,ocr=ocr,decoder=FakeImage,
                          on_progress=lambda n,total:progress.append((n,total)),on_row=emitted.append)
    assert len(result.rows)==len(emitted)==3
    assert len(ocr.calls)==6
    assert progress==[(0,3),(1,3),(2,3),(3,3)]
    assert result.rows[1]['left_hardware_exposure_us'] is None
    assert result.rows[2]['left_screen_timestamp_us']==BASE+10000
    assert result.rows[2]['left_visual_time_flags']==['screen_timestamp_backwards']
    assert result.summary['eyes']['left']['screen_timestamp_backward_steps']==1
    csv_path,json_path=export_analysis(result,tmp_path/'报告 with spaces.json')
    with csv_path.open(encoding='utf-8-sig') as f:rows=list(csv.DictReader(f))
    assert rows[0]['left_screen_timestamp_us']==str(BASE)
    assert rows[1]['left_hardware_exposure_us']==''
    report=json.loads(json_path.read_text(encoding='utf-8'))
    assert report['row_count']==3 and report['summary']['processed_frame_count']==3
    assert report['config']['sensor_row_readout_us'] is None
    assert len(report['rows'])==3
    assert report['rows'][0]['left_screen_timestamp_us']==BASE
    assert type(report['rows'][0]['left_screen_timestamp_us']) is int
    assert report['rows'][0]['left_hardware_exposure_us']==BASE+106163
    assert report['rows'][1]['left_hardware_exposure_us'] is None
    assert report['rows'][2]['left_visual_time_flags']==['screen_timestamp_backwards']
    assert report['summary']['pair_disagreement_frames']==3
    assert report['summary']['needs_review_frames']==3
    assert 'left_screen_timestamp_backwards' in report['rows'][2]['review_reasons']
    assert 'left_adjacent_to_visual_time_discontinuity' in report['rows'][1]['review_reasons']


def test_cancelled_analysis_and_decode_error_are_visible_in_coverage():
    source=FakeSource([metadata(),metadata(),metadata()])
    emitted=[];config=AnalysisConfig(roi_left=ROI)
    ocr=IndependentOCR([dict(left=BASE)]*3)
    result=analyze_source(source,config,ocr=ocr,decoder=FakeImage,on_row=emitted.append,
                          cancelled=lambda:bool(emitted))
    assert result.cancelled and len(result.rows)==1
    assert result.summary['requested_frame_count']==3
    assert result.summary['processed_frame_count']==1
    def decoder(index):
        if index==1:raise ValueError('bad JPEG')
        return FakeImage(index)
    result=analyze_source(source,config,ocr=ocr,decoder=decoder)
    assert len(result.rows)==3
    assert result.rows[1]['decode_error']=='bad JPEG'
    assert result.rows[1]['left_ocr_status']=='decode_error'
    assert result.rows[1]['left_screen_timestamp_us'] is None


def test_stride_range_and_per_eye_roi_are_respected_without_hardware_ocr_feedback():
    config=AnalysisConfig(roi_right=RIGHT_ROI,start_frame=2,end_frame=6,stride=2,max_frames=2)
    source=FakeSource([metadata()]*6)
    ocr=IndependentOCR([dict(right=BASE+i*1000) for i in range(6)])
    result=analyze_source(source,config,ocr=ocr,decoder=FakeImage)
    assert [r['frame_number'] for r in result.rows]==[2,4]
    assert ocr.calls==[(1,RIGHT_ROI),(3,RIGHT_ROI)]
    assert all(r['left_ocr_status']=='roi_not_selected' for r in result.rows)
    assert result.summary['eyes']['left']['selected'] is False


def test_receive_only_metadata_still_has_valid_receive_statistics():
    config=AnalysisConfig(roi_left=ROI)
    row=compare_frame(1,dict(left_start_line_rx_pts_us=BASE+42),reading(),config=config)
    summary=summarize_rows([row],config)
    assert summary['eyes']['left']['statistics']['rx_delta']['median']==.042
    assert summary['eyes']['left']['statistics']['exposure_delta']['count']==0


def test_rolling_row_uses_sensor_pixel_row_and_indexing_cancel_is_not_failure(monkeypatch):
    import sync_analysis
    from mjpeg import IndexCancelled
    config=AnalysisConfig(roi_left=ROI,sensor_row_readout_us=20000,exposure_duration_us=2000)
    row=compare_frame(1,metadata(),reading(),config=config,image_height=1200)
    assert row['left_roi_center_row_pixels']==600
    assert row['left_roi_exposure_correction_us']==11008
    def cancelled_source(*args,**kwargs):raise IndexCancelled('cancelled')
    monkeypatch.setattr(sync_analysis,'MjpegSource',cancelled_source)
    result=sync_analysis.analyze_video('unused.mjpeg',config)
    assert result.cancelled and result.rows==[]
    assert result.summary['cancelled_during']=='indexing'


def test_portable_source_identity_distinguishes_same_named_recordings(tmp_path):
    import hashlib
    folder=tmp_path/'original';folder.mkdir()
    copy=tmp_path/'other';copy.mkdir()
    first,last=b'first jpeg content',b'last jpeg content'
    class Source:
        frames=[None,None]
        def __init__(self,path,head=first,tail=last):self.path=path;self.head=head;self.tail=tail
        def read_jpeg(self,index):return self.head if index==0 else self.tail
    path=folder/'capture.mjpeg';path.write_bytes(first+last)
    other=copy/'capture.mjpeg';other.write_bytes(first+last)
    identity=source_identity(Source(path))
    assert identity==source_identity(Source(other))
    assert identity['first_jpeg_sha256']==hashlib.sha256(first).hexdigest()
    assert identity['file_size_bytes']==len(first+last)
    other.write_bytes(b'other jpeg content'+last)
    assert identity!=source_identity(Source(other,head=b'other jpeg content'))


def test_unstable_ocr_requires_review_and_has_no_comparison_value():
    config=AnalysisConfig(roi_left=ROI,roi_right=RIGHT_ROI)
    candidates=[dict(timestamp_us=BASE,method='original'),dict(timestamp_us=BASE+1000,method='binary_line_check')]
    unstable=dict(timestamp_us=None,raw_text='mixed glyphs',confidence=.99,status='unstable',candidates=candidates)
    row=compare_frame(1,metadata(),unstable,reading(),config=config)
    assert row['left_exposure_delta_us'] is None
    assert row['pair_agrees'] is None
    assert row['needs_review'] and row['review_reasons']==['left_ocr_unstable']
    assert row['left_ocr_candidates']==candidates
    report=summarize_rows([row],config)
    assert report['pair_compared_frames']==0
    assert report['needs_review_frames']==1
    assert report['review_reason_counts']=={'left_ocr_unstable':1}


@pytest.mark.parametrize('error',[ImportError('missing dependency'),__import__('screen_ocr').OCRUnavailable('run setup --ocr')])
def test_missing_ocr_dependency_is_fatal_and_stops_after_first_recognition(error):
    class MissingEngine:
        calls=0
        def recognize(self,*args,**kwargs):
            self.calls+=1
            raise error
    engine=MissingEngine()
    with pytest.raises(type(error),match=str(error)):
        analyze_source(FakeSource([metadata()]*3),AnalysisConfig(roi_left=ROI),ocr=engine,decoder=FakeImage)
    assert engine.calls==1


@pytest.mark.parametrize('kwargs',[
    {},{'roi_left':(-.1,0,.2,.2)}, {'roi_left':ROI,'start_frame':0},
    {'roi_left':ROI,'stride':0},{'roi_left':ROI,'display_latency_us':-1},
    {'roi_left':ROI,'exposure_duration_us':1.5}, {'roi_left':ROI,'confidence_threshold':2}])
def test_invalid_configuration_is_rejected(kwargs):
    with pytest.raises(ValueError):AnalysisConfig(**kwargs)
