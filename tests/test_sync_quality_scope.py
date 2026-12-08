"""Keep flagged evidence available while exposing a clearly named subset."""
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sync_analysis import AnalysisConfig,compare_frame,summarize_rows,finalize_visual_review


def test_flagged_outlier_is_retained_in_all_readings_and_not_a_clock_verdict():
    base=1796190451746000
    config=AnalysisConfig(roi_left=(.1,.2,.2,.1))
    ocr=dict(status='ok',timestamp_us=base,confidence=.99,timestamp_unit='ms',raw_text=str(base//1000))
    rows=[compare_frame(i+1,{'left_exposure_start_pts_us':base+delta},ocr,config=config)
          for i,delta in enumerate([100000,5000000])]
    rows[1]['needs_review']=True
    rows[1]['review_reasons']=['left_screen_timestamp_backwards']
    summary=summarize_rows(rows,config)
    all_readings=summary['eyes']['left']['statistics']['exposure_delta']
    subset=summary['eyes']['left']['unflagged_subset_statistics']['exposure_delta']
    assert all_readings['count']==2 and all_readings['signed_mean']==2550
    assert subset['count']==1 and subset['median']==100
    assert summary['clock_offset_estimate_us'] is None
    assert summary['clock_sync_verdict']=='not_independently_verifiable_from_screen_capture'


def test_backwards_pair_marks_previous_possible_bad_reading_without_fixing_digits():
    base=1796190451746000
    config=AnalysisConfig(roi_left=(.1,.2,.2,.1))
    screens=[base,base+500000,base+60000]
    rows=[compare_frame(i+1,{'left_exposure_start_pts_us':base+100000+i*33000},
        dict(status='ok',timestamp_us=stamp,confidence=.99,raw_text=str(stamp),timestamp_unit='us'),config=config)
        for i,stamp in enumerate(screens)]
    finalize_visual_review(rows,config)
    assert [r['left_screen_timestamp_us'] for r in rows]==screens
    assert not rows[0]['needs_review']
    assert rows[1]['needs_review'] and rows[2]['needs_review']
