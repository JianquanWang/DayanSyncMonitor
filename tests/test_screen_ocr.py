from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from screen_ocr import OCRUnavailable, ScreenTimestampOCR, parse_timestamp_text


BASE=1_796_190_451_746_000


def test_millisecond_microsecond_and_nanosecond_integer_conversion():
    assert parse_timestamp_text('1796190451746').timestamp_us==BASE
    assert parse_timestamp_text('1796190451746001').timestamp_us==BASE+1
    assert parse_timestamp_text('1796190451746001500').timestamp_us==BASE+2
    assert parse_timestamp_text('1796190451746002500').timestamp_us==BASE+2
    assert parse_timestamp_text('1796190451746').unit=='ms'


def test_parser_never_fills_missing_digits_or_repairs_letters_from_clock():
    for value in ['179619O451746','179619045174','17961904517466','017961904517460001234','1796190451.746','1796 190451746']:
        assert parse_timestamp_text(value).timestamp_us is None
    assert parse_timestamp_text('unix=(1796190451746)').timestamp_us==BASE
    assert parse_timestamp_text('9999999999999').timestamp_us is None


def test_distinct_readings_are_ambiguous_and_repeats_are_not():
    result=parse_timestamp_text('1796190451746 1796190451747')
    assert result.status=='ambiguous' and result.timestamp_us is None
    assert parse_timestamp_text('1796190451746\n1796190451746').timestamp_us==BASE


def fake_backend(items):
    return lambda image:(items,[0.01,0.01,0.01])


def image():
    np=pytest.importorskip('numpy')
    pytest.importorskip('cv2')
    return np.zeros((200,400,3),dtype=np.uint8)


def test_mock_ocr_normalized_roi_and_mapped_box():
    engine=ScreenTimestampOCR(backend=fake_backend([
        [[[0,0],[200,0],[200,100],[0,100]],'1796190451746',.98]
    ]))
    result=engine.recognize(image(),roi=(.25,.25,.5,.5))
    assert result.timestamp_us==BASE and result.status=='ok'
    assert result.timestamp_unit=='ms' and result.confidence==.98
    assert result.bbox==[[.25,.25],[.75,.25],[.75,.75],[.25,.75]]
    assert result.notes


def test_mock_low_confidence_and_multiple_candidates_never_output_time():
    box=[[0,0],[200,0],[200,100],[0,100]]
    engine=ScreenTimestampOCR(backend=fake_backend([[box,'1796190451746',.84]]))
    result=engine.recognize(image())
    assert result.timestamp_us is None and result.status=='low_confidence'
    engine=ScreenTimestampOCR(backend=fake_backend([[box,'1796190451746',.99],[box,'1796190451747',.4]]))
    result=engine.recognize(image())
    assert result.timestamp_us is None and result.status=='ambiguous'


def test_quad_roi_and_invalid_geometry():
    box=[[0,0],[200,0],[200,100],[0,100]]
    engine=ScreenTimestampOCR(backend=fake_backend([[box,'1796190451746',.99]]))
    result=engine.recognize(image(),roi=[(.2,.2),(.8,.25),(.75,.8),(.25,.75)])
    assert result.timestamp_us==BASE
    with pytest.raises(ValueError,match='ROI'):
        engine.recognize(image(),roi=(.9,.1,.2,.5))
    with pytest.raises(ValueError,match='凸'):
        engine.recognize(image(),roi=[(.1,.1),(.9,.9),(.9,.1),(.1,.9)])


def test_qimage_conversion_and_engine_failure_are_explicit():
    pytest.importorskip('numpy');pytest.importorskip('cv2')
    from PyQt6.QtGui import QImage
    image=QImage(200,100,QImage.Format.Format_RGB888)
    image.fill(0)
    def fail(_):raise RuntimeError('failed')
    result=ScreenTimestampOCR(backend=fail).recognize(image)
    assert result.status=='engine_error' and result.timestamp_us is None
    assert result.notes==['failed']


def test_disagreeing_pixel_variants_rejected_without_selecting_expected_clock():
    class DualBackend:
        text_rec=True
        def __call__(self,image,**kwargs):
            if kwargs.get('use_det') is False:
                return [['1796190451747',.99]],[.01]
            return [[[[20,30],[250,30],[250,100],[20,100]],'1796190451746',.99]],[.01]
    result=ScreenTimestampOCR(backend=DualBackend()).recognize(image())
    assert result.status=='unstable' and result.timestamp_us is None
    assert {x['timestamp_us'] for x in result.candidates}=={BASE,BASE+1000}
