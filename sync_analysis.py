"""Compare independently read screen clocks with raw camera frame metadata.

All stored timestamps/deltas are integer Unix microseconds. Summary statistics
are milliseconds. A photographed clock includes display delay and sample/hold
age; these measurements are *observed offsets*, not a clock calibration.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict, dataclass, field
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
import json
import math
from pathlib import Path
import statistics
from typing import Any, Callable

from mjpeg import IndexCancelled, MjpegSource
from screen_ocr import OCRUnavailable


SIDES = ('left', 'right')
INTERPRETATION = (
    '主要参照为首行曝光开始；首行接收只作流水线时延诊断。差值定义为硬件时间减屏幕显示值。'
    '拍屏差值包含屏幕生成/呈现延迟、显示值保持时间、显示扫描、曝光积分和滚动快门行位置，'
    '不能直接等同摄像头与电脑的纯时钟偏差，不能据此证明微秒级硬件同步。'
)


def _validate_roi(roi):
    if roi is None:
        return
    if len(roi) == 4 and all(isinstance(v, (int, float)) for v in roi):
        x, y, width, height = roi
        if not (all(math.isfinite(float(v)) for v in roi) and x >= 0 and y >= 0
                and width > 0 and height > 0 and x+width <= 1.00000001 and y+height <= 1.00000001):
            raise ValueError('ROI 必须为归一化 (x,y,width,height)，范围位于 0..1 内')
    elif len(roi) == 4 and all(len(point) == 2 for point in roi):
        if not all(math.isfinite(float(v)) and 0 <= v <= 1 for p in roi for v in p):
            raise ValueError('四点 ROI 坐标必须位于 0..1 内')
    else:
        raise ValueError('ROI 必须为矩形 (x,y,width,height) 或四个归一化角点')


@dataclass
class AnalysisConfig:
    roi_left: Any = None
    roi_right: Any = None
    start_frame: int = 1
    end_frame: int | None = None
    stride: int = 1
    max_frames: int | None = None
    confidence_threshold: float = 0.85
    # Total top-to-bottom sensor readout, NOT the duration of a single line.
    sensor_row_readout_us: int | None = None
    exposure_duration_us: int | None = None
    display_latency_us: int | None = None
    screen_update_period_us: int | None = None

    def __post_init__(self):
        _validate_roi(self.roi_left)
        _validate_roi(self.roi_right)
        if self.roi_left is None and self.roi_right is None:
            raise ValueError('至少选择左相机或右相机的一处屏幕时间戳 ROI')
        if self.start_frame < 1 or self.stride < 1:
            raise ValueError('起始帧和步长必须为正整数')
        if self.end_frame is not None and self.end_frame < self.start_frame:
            raise ValueError('结束帧不能早于起始帧')
        if self.max_frames is not None and self.max_frames < 1:
            raise ValueError('最大帧数必须为正整数')
        if not math.isfinite(self.confidence_threshold) or not 0 <= self.confidence_threshold <= 1:
            raise ValueError('OCR 置信门限必须位于 0..1')
        for name in ('sensor_row_readout_us', 'exposure_duration_us', 'display_latency_us', 'screen_update_period_us'):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f'{name} 必须为非负整数微秒，未知时使用 None')


@dataclass
class AnalysisResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False


def _get(result, name, default=None):
    return result.get(name, default) if isinstance(result, dict) else getattr(result, name, default)


def _positive_raw(metadata, name):
    value = metadata.get(name)
    return int(value) if isinstance(value, int) and value > 0 else None


def _text_center_y(roi, result):
    bbox = _get(result, 'bbox') if result is not None else None
    if bbox is not None and len(bbox) == 4:
        try:
            if all(len(point) == 2 for point in bbox):
                y = sum(float(point[1]) for point in bbox)/4
                if math.isfinite(y) and 0 <= y <= 1:
                    return y, 'ocr_bbox'
        except (TypeError, ValueError):
            pass
    if roi is None:
        return None, None
    if isinstance(roi[0], (int, float)):
        return float(roi[1]+roi[3]/2), 'roi_center'
    return sum(float(point[1]) for point in roi)/4, 'roi_center'


def _rounded_us(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


def compare_frame(frame_number: int, metadata: dict[str, int], left_result=None,
                  right_result=None, *, config: AnalysisConfig,
                  image_width: int = 0, image_height: int = 0,
                  decode_error: str | None = None) -> dict[str, Any]:
    """Build one audit row without borrowing camera time to repair OCR output."""
    row = {'frame_number': int(frame_number), 'metadata_present': bool(metadata),
           'image_width': image_width, 'image_height': image_height,
           'decode_error': decode_error or '', 'pwm_rise_pts_us': _positive_raw(metadata, 'pwm_rise_pts_us')}
    for side, result in zip(SIDES, (left_result, right_result)):
        roi = getattr(config, 'roi_'+side)
        status = 'decode_error' if decode_error else ('roi_not_selected' if roi is None else str(_get(result, 'status', 'ocr_failed')))
        raw_screen = _get(result, 'timestamp_us')
        confidence = _get(result, 'confidence')
        # A caller-injected recognizer must meet the same acceptance gate.
        if raw_screen is not None and (type(raw_screen) is not int or not 946_684_800_000_000 <= raw_screen < 4_102_444_800_000_000):
            status, raw_screen = 'invalid_timestamp', None
        if confidence is not None:
            try:
                confidence = float(confidence)
            except (TypeError, ValueError):
                confidence = None
        if raw_screen is not None and (confidence is None or not math.isfinite(confidence) or confidence < config.confidence_threshold):
            status, raw_screen = 'low_confidence', None
        accepted = not decode_error and roi is not None and status in ('ok', 'accepted', 'success') and raw_screen is not None
        screen = raw_screen if accepted else None
        exposure = _positive_raw(metadata, side+'_exposure_start_pts_us')
        receive = _positive_raw(metadata, side+'_start_line_rx_pts_us')
        center_y, center_source = _text_center_y(roi, result)
        exposure_delta = exposure-screen if exposure is not None and screen is not None else None
        receive_delta = receive-screen if receive is not None and screen is not None else None
        pipeline_delta = receive-exposure if receive is not None and exposure is not None else None
        center_row = min(image_height-1,max(0,center_y*image_height)) if image_height>1 and center_y is not None else None
        row_fraction = center_row/(image_height-1) if center_row is not None else center_y
        correction = roi_exposure = corrected_observed = None
        if (exposure is not None and center_y is not None
                and config.sensor_row_readout_us is not None and config.exposure_duration_us is not None):
            # A normalized full-frame y identifies the same sensor row in each
            # half of a side-by-side image. Correction is an ROI-center estimate.
            correction = _rounded_us(Decimal(str(row_fraction))*config.sensor_row_readout_us
                                     + Decimal(config.exposure_duration_us)/2)
            roi_exposure = exposure+correction
            if screen is not None and config.display_latency_us is not None:
                corrected_observed = roi_exposure-screen-config.display_latency_us
        prefix = side+'_'
        row.update({
            prefix+'ocr_text': str(_get(result, 'raw_text', '') or ''),
            prefix+'ocr_status': status,
            prefix+'ocr_confidence': confidence if confidence is not None and math.isfinite(confidence) else None,
            prefix+'ocr_bbox': _get(result,'bbox'),
            prefix+'ocr_accepted': accepted,
            prefix+'screen_timestamp_us': screen,
            prefix+'screen_timestamp_unit': _get(result, 'timestamp_unit'),
            prefix+'screen_quantization_us': {'ms':1000,'us':1,'ns':0.001}.get(_get(result,'timestamp_unit')),
            prefix+'screen_step_us': None,
            prefix+'visual_time_flags': [],
            prefix+'hardware_exposure_us': exposure,
            prefix+'hardware_rx_us': receive,
            prefix+'exposure_delta_us': exposure_delta,
            prefix+'rx_delta_us': receive_delta,
            prefix+'pipeline_delta_us': pipeline_delta,
            prefix+'roi_center_y_fraction': center_y,
            prefix+'roi_center_row_pixels': center_row,
            prefix+'roi_row_fraction_top_to_bottom': row_fraction,
            prefix+'row_position_source': center_source,
            prefix+'roi_exposure_correction_us': correction,
            prefix+'roi_exposure_estimate_us': roi_exposure,
            prefix+'corrected_observed_delta_us': corrected_observed,
            prefix+'ocr_notes': list(_get(result, 'notes', []) or []),
            prefix+'ocr_candidates': list(_get(result,'candidates',[]) or []),
        })
    left, right = row['left_screen_timestamp_us'], row['right_screen_timestamp_us']
    row['left_minus_right_screen_us'] = left-right if left is not None and right is not None else None
    row['pair_agrees'] = left==right if left is not None and right is not None else None
    reasons=[]
    if row['pair_agrees'] is False:
        reasons.append('left_right_screen_values_disagree')
    for side in SIDES:
        if getattr(config,'roi_'+side) is not None and not row[side+'_ocr_accepted']:
            reasons.append(side+'_ocr_'+row[side+'_ocr_status'])
    row['review_reasons']=reasons
    row['needs_review']=bool(reasons)
    left, right = row['left_hardware_exposure_us'], row['right_hardware_exposure_us']
    row['left_minus_right_exposure_us'] = left-right if left is not None and right is not None else None
    return row


def finalize_visual_review(rows, config):
    """A discontinuity implicates both readings; do not blame only the later one.

    This reads only OCR values and changes review flags, never any timestamp.
    A previous false high value can make the next correct value look backwards.
    """
    previous={}
    threshold=max(1_000_000,(config.screen_update_period_us or 0)*10)
    for row in rows:
        for side in SIDES:
            stamp=row.get(side+'_screen_timestamp_us')
            if stamp is None:continue
            if side in previous:
                earlier,earlier_stamp=previous[side]
                step=stamp-earlier_stamp
                if step<0 or step>threshold:
                    reason=side+'_adjacent_to_visual_time_discontinuity'
                    for entry in (earlier,row):
                        if reason not in entry['review_reasons']:entry['review_reasons'].append(reason)
                        entry['needs_review']=True
            previous[side]=(row,stamp)


def _percentile(values, fraction):
    values = sorted(values)
    if len(values) == 1:
        return float(values[0])
    at = (len(values)-1)*fraction
    low = int(at)
    return values[low]+(values[min(low+1,len(values)-1)]-values[low])*(at-low)


def delta_statistics(values: list[int], times_us: list[int] | None = None) -> dict[str, Any]:
    """Milliseconds and relative-time drift; never float-convert Unix epochs."""
    empty = dict(count=0,unit='ms',signed_mean=None,median=None,mae=None,p95_abs=None,
                 std=None,min=None,max=None,drift_ppm=None,drift_ms_per_minute=None)
    if not values:
        return empty
    drift = None
    if times_us is not None and len(times_us) == len(values) and len(values) > 1:
        origin_t, origin_y = times_us[0], values[0]
        xs = [(t-origin_t)/1_000_000 for t in times_us]
        ys = [v-origin_y for v in values]
        xmean, ymean = statistics.fmean(xs), statistics.fmean(ys)
        denom = sum((x-xmean)**2 for x in xs)
        if denom:
            # us of drift per second equals ppm.
            drift = sum((x-xmean)*(y-ymean) for x,y in zip(xs,ys))/denom
    return dict(count=len(values),unit='ms',signed_mean=statistics.fmean(values)/1000,
                median=statistics.median(values)/1000,mae=statistics.fmean(abs(v) for v in values)/1000,
                p95_abs=_percentile([abs(v) for v in values],.95)/1000,
                std=statistics.pstdev(values)/1000,min=min(values)/1000,max=max(values)/1000,
                drift_ppm=drift,drift_ms_per_minute=drift*60/1000 if drift is not None else None)


def summarize_rows(rows, config: AnalysisConfig, *, video_frame_count=None,
                   requested_frame_count=None, cancelled=False, source=None):
    summary = {'measurement':'photographed_clock_observed_offset',
               'clock_sync_verdict':'not_independently_verifiable_from_screen_capture',
               'clock_offset_estimate_us':None,
               'primary_reference':'exposure_start', 'delta_sign':'hardware_minus_screen',
               'interpretation':INTERPRETATION,'statistics_unit':'ms',
               'trend_interpretation':'drift_ppm 是表观拍屏差值的线性趋势，包含显示和调度变化，不等同设备晶振漂移。',
               'processed_frame_count':len(rows),'requested_frame_count':requested_frame_count,
               'video_frame_count':video_frame_count,'cancelled':bool(cancelled),
               'source':str(source) if source is not None else None,
               'calibration_parameters_known':dict(
                   exposure=config.exposure_duration_us is not None,
                   total_sensor_readout=config.sensor_row_readout_us is not None,
                   display_latency=config.display_latency_us is not None),
               'eyes':{}}
    for side in SIDES:
        selected = getattr(config,'roi_'+side) is not None
        accepted = [r for r in rows if r[side+'_ocr_accepted']]
        valid = [r for r in rows if r[side+'_exposure_delta_us'] is not None]
        statuses = {}
        for r in rows:
            status=r[side+'_ocr_status'];statuses[status]=statuses.get(status,0)+1
        deltas = {}
        for key in ('exposure_delta_us','rx_delta_us','pipeline_delta_us','corrected_observed_delta_us'):
            matching=[r for r in rows if r[side+'_'+key] is not None]
            deltas[key.removesuffix('_us')] = delta_statistics(
                [r[side+'_'+key] for r in matching],
                [r[side+'_hardware_exposure_us'] or r[side+'_hardware_rx_us'] for r in matching])
        screen_times=[r[side+'_screen_timestamp_us'] for r in accepted]
        backwards=sum(b<a for a,b in zip(screen_times,screen_times[1:]))
        repeated=sum(b==a for a,b in zip(screen_times,screen_times[1:]))
        summary['eyes'][side]=dict(selected=selected,ocr_accepted_frames=len(accepted),
            ocr_failed_frames=len(rows)-len(accepted) if selected else 0,
            missing_hardware_frames=sum(r[side+'_hardware_exposure_us'] is None for r in rows),
            valid_comparison_frames=len(valid),
            valid_comparison_ratio=len(valid)/len(rows) if rows and selected else None,
            ocr_status_counts=statuses,screen_timestamp_backward_steps=backwards,
            screen_timestamp_repeated_steps=repeated,statistics=deltas,
            visual_timestamp_jump_frames=sum('screen_timestamp_jump' in r.get(side+'_visual_time_flags',[]) for r in rows),
            screen_quantization_us=sorted({r[side+'_screen_quantization_us'] for r in accepted if r[side+'_screen_quantization_us'] is not None}),
            timestamp_units=sorted({r[side+'_screen_timestamp_unit'] for r in accepted if r[side+'_screen_timestamp_unit']}))
        unflagged={}
        for key in ('exposure_delta_us','rx_delta_us','pipeline_delta_us','corrected_observed_delta_us'):
            matching=[r for r in rows if not r.get('needs_review') and r[side+'_'+key] is not None]
            unflagged[key.removesuffix('_us')]=delta_statistics(
                [r[side+'_'+key] for r in matching],
                [r[side+'_hardware_exposure_us'] for r in matching])
        summary['eyes'][side]['unflagged_subset_statistics']=unflagged
        summary['eyes'][side]['unflagged_subset_note']='仅排除自动标记的复核行；不代表经过人工验证，也不证明绝对同步精度。'
    paired=[r for r in rows if r['left_minus_right_screen_us'] is not None]
    summary['left_minus_right_screen']=delta_statistics([r['left_minus_right_screen_us'] for r in paired])
    paired=[r for r in rows if r['left_minus_right_exposure_us'] is not None]
    summary['left_minus_right_exposure']=delta_statistics([r['left_minus_right_exposure_us'] for r in paired])
    summary['pair_compared_frames']=sum(r.get('pair_agrees') is not None for r in rows)
    summary['pair_agreement_frames']=sum(r.get('pair_agrees') is True for r in rows)
    summary['pair_disagreement_frames']=sum(r.get('pair_agrees') is False for r in rows)
    summary['needs_review_frames']=sum(bool(r.get('needs_review')) for r in rows)
    reasons={}
    for row in rows:
        for reason in row.get('review_reasons',[]):reasons[reason]=reasons.get(reason,0)+1
    summary['review_reason_counts']=reasons
    return summary


def source_identity(source) -> dict[str, Any]:
    """Portable sampled identity; does not depend on OS-specific path/inode.

    This detects accidentally loading a different recording with the same name.
    It is explicitly a first/last-frame signature, not a whole-file content hash.
    """
    result={'identity_kind':'size_frame_count_first_last_jpeg_sha256',
            'frame_count':len(source.frames),'file_size_bytes':None,
            'first_jpeg_sha256':None,'last_jpeg_sha256':None}
    try:
        result['file_size_bytes']=Path(source.path).stat().st_size
    except (OSError,TypeError,AttributeError):
        pass
    for key,index in (('first_jpeg_sha256',0),('last_jpeg_sha256',len(source.frames)-1)):
        if index<0:continue
        try:
            data=source.read_jpeg(index)
            if isinstance(data,(bytes,bytearray,memoryview)):
                result[key]=hashlib.sha256(data).hexdigest()
        except (OSError,ValueError,IndexError):
            pass
    return result


def decode_jpeg(data):
    """Use the existing Qt JPEG plugin without loading OpenCV's Qt plugins."""
    from PyQt6.QtGui import QImage
    image=QImage.fromData(data,'JPEG')
    if image.isNull():
        raise ValueError('JPEG 解码失败')
    return image


def analyze_source(source, config: AnalysisConfig, *, ocr=None,
                   on_progress: Callable[[int,int],None] | None = None,
                   on_row: Callable[[dict],None] | None = None,
                   cancelled: Callable[[],bool] | None = None,
                   decoder: Callable | None = None) -> AnalysisResult:
    if ocr is None:
        from screen_ocr import ScreenTimestampOCR
        ocr=ScreenTimestampOCR(confidence_threshold=config.confidence_threshold)
    decoder=decoder or decode_jpeg
    last=min(config.end_frame or len(source.frames),len(source.frames))
    indices=list(range(config.start_frame-1,last,config.stride))
    if config.max_frames is not None:
        indices=indices[:config.max_frames]
    if not indices:
        raise ValueError('指定分析范围没有视频帧')
    result=AnalysisResult(config=asdict(config))
    previous_screen={}
    if on_progress:on_progress(0,len(indices))
    for index in indices:
        if cancelled and cancelled():
            result.cancelled=True
            break
        frame=source.frames[index]
        error=None;image=None;width=height=0
        try:
            image=decoder(source.read_jpeg(index))
            if hasattr(image,'shape'):
                height,width=image.shape[:2]
            else:
                width,height=image.width(),image.height()
        except Exception as exc:
            error=str(exc)
        recognized=[]
        for side in SIDES:
            roi=getattr(config,'roi_'+side)
            if roi is None or image is None:
                recognized.append(None)
                continue
            # Recognition is deliberately given no hardware timestamp or metadata.
            try:
                recognized.append(ocr.recognize(image,roi=roi))
            except (OCRUnavailable,ImportError):
                # Missing optional dependencies are a job configuration failure,
                # not thousands of independent, low-quality frame readings.
                raise
            except Exception as exc:
                recognized.append(dict(status='ocr_error',raw_text='',timestamp_us=None,
                                       confidence=None,notes=[str(exc)]))
        row=compare_frame(index+1,frame.metadata,*recognized,config=config,
                          image_width=width,image_height=height,decode_error=error)
        for side in SIDES:
            screen=row[side+'_screen_timestamp_us']
            if screen is not None:
                if side in previous_screen:
                    step=screen-previous_screen[side]
                    row[side+'_screen_step_us']=step
                    if step<0:
                        row[side+'_visual_time_flags'].append('screen_timestamp_backwards')
                        row['review_reasons'].append(side+'_screen_timestamp_backwards')
                    threshold=max(1_000_000,(config.screen_update_period_us or 0)*10)
                    if step>threshold:
                        row[side+'_visual_time_flags'].append('screen_timestamp_jump')
                        row['review_reasons'].append(side+'_screen_timestamp_jump')
                previous_screen[side]=screen
        row['needs_review']=bool(row['review_reasons'])
        result.rows.append(row)
        if on_row:on_row(row)
        if on_progress:on_progress(len(result.rows),len(indices))
    finalize_visual_review(result.rows,config)
    result.summary=summarize_rows(result.rows,config,video_frame_count=len(source.frames),
        requested_frame_count=len(indices),cancelled=result.cancelled,source=getattr(source,'path',None))
    result.summary['source_identity']=source_identity(source)
    return result


def analyze_video(video_path, config: AnalysisConfig | None = None, *, roi_left=None,
                  roi_right=None, ocr=None, on_progress=None,on_row=None,cancelled=None):
    config=config or AnalysisConfig(roi_left=roi_left,roi_right=roi_right)
    try:
        with MjpegSource(video_path,cancelled=cancelled) as source:
            return analyze_source(source,config,ocr=ocr,on_progress=on_progress,
                                  on_row=on_row,cancelled=cancelled)
    except IndexCancelled:
        result=AnalysisResult(config=asdict(config),cancelled=True)
        result.summary=summarize_rows([],config,cancelled=True,source=video_path)
        result.summary['cancelled_during']='indexing'
        return result


def export_analysis(result: AnalysisResult, output_prefix: str | Path):
    prefix=Path(output_prefix).expanduser()
    if prefix.suffix.lower() in ('.csv','.json'):
        prefix=prefix.with_suffix('')
    prefix.parent.mkdir(parents=True,exist_ok=True)
    csv_path=Path(str(prefix)+'.csv')
    json_path=Path(str(prefix)+'.json')
    fields=list(result.rows[0]) if result.rows else ['frame_number']
    with csv_path.open('w',encoding='utf-8-sig',newline='') as handle:
        writer=csv.DictWriter(handle,fieldnames=fields)
        writer.writeheader()
        for row in result.rows:
            writer.writerow({key:json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict,tuple)) else value
                             for key,value in row.items()})
    document={'schema_version':1,'config':result.config,'summary':result.summary,
              'cancelled':result.cancelled,'row_count':len(result.rows),'csv_file':csv_path.name,
              'rows':result.rows}
    json_path.write_text(json.dumps(document,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    return csv_path,json_path


def _parse_roi(value):
    try:
        roi=tuple(float(v) for v in value.split(','))
        _validate_roi(roi)
        return roi
    except (ValueError,TypeError):
        raise argparse.ArgumentTypeError('格式为 x,y,width,height，归一化到 0..1')


def main(argv=None):
    parser=argparse.ArgumentParser(description='DayanSyncMonitor 拍屏时间戳逐帧对比；输出为表观偏差，不是纯时钟误差')
    parser.add_argument('--video',type=Path,required=True)
    parser.add_argument('--roi-left',type=_parse_roi)
    parser.add_argument('--roi-right',type=_parse_roi)
    parser.add_argument('--output',type=Path,required=True,help='输出 CSV/JSON 公共路径前缀')
    parser.add_argument('--start',type=int,default=1,help='起始帧，从 1 开始')
    parser.add_argument('--end',type=int)
    parser.add_argument('--stride',type=int,default=1)
    parser.add_argument('--limit',type=int)
    parser.add_argument('--confidence',type=float,default=.85)
    parser.add_argument('--exposure-us',type=int)
    parser.add_argument('--readout-us',type=int,help='传感器整帧顶行至底行的读出时差，不是单行周期')
    parser.add_argument('--display-latency-us',type=int)
    parser.add_argument('--screen-update-period-us',type=int)
    args=parser.parse_args(argv)
    try:
        config=AnalysisConfig(roi_left=args.roi_left,roi_right=args.roi_right,start_frame=args.start,
            end_frame=args.end,stride=args.stride,max_frames=args.limit,confidence_threshold=args.confidence,
            exposure_duration_us=args.exposure_us,sensor_row_readout_us=args.readout_us,
            display_latency_us=args.display_latency_us,screen_update_period_us=args.screen_update_period_us)
        result=analyze_video(args.video,config,on_progress=lambda n,total:print(f'\r{n}/{total}',end='',flush=True))
        csv_path,json_path=export_analysis(result,args.output)
    except Exception as exc:
        parser.exit(1,f'\n分析失败：{exc}\n')
    print(f'\nCSV：{csv_path}\n报告：{json_path}')
    print(INTERPRETATION)
    return 0


if __name__=='__main__':
    raise SystemExit(main())
