"""Offline OCR for screen-displayed Unix values, independent of camera clocks.

Only visible digits are parsed. No camera timestamp is accepted by this module,
and neither missing digits nor ambiguous alternatives are repaired from timing.
RapidOCR is optional; model files ship with rapidocr-onnxruntime's wheel.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
from typing import Any


_DIGITS = re.compile(r"(?<!\d)(?:[0-9]{19}|[0-9]{16}|[0-9]{13})(?!\d)")
_EPOCH_MIN_US = 946_684_800_000_000   # 2000-01-01 UTC
_EPOCH_MAX_US = 4_102_444_800_000_000 # 2100-01-01 UTC


class OCRUnavailable(RuntimeError):
    """Optional local OCR dependencies are unavailable or failed to initialize."""


@dataclass(frozen=True)
class TimestampParseResult:
    timestamp_us: int | None
    unit: str | None
    status: str
    candidates: tuple[tuple[str, int, str], ...] = ()


@dataclass
class OCRResult:
    raw_text: str = ""
    timestamp_us: int | None = None
    confidence: float = 0.0
    status: str = "not_found"
    # Four points in original, full-frame normalized coordinates, if available.
    bbox: list[list[float]] | None = None
    notes: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    timestamp_unit: str | None = None


def _ns_to_us(value: int) -> int:
    quotient, remainder = divmod(value, 1000)
    return quotient + int(remainder > 500 or (remainder == 500 and quotient % 2))


def parse_timestamp_text(text: str) -> TimestampParseResult:
    """Strictly parse 13-digit ms, 16-digit us, or 19-digit ns Unix numbers.

    Punctuation around a value is permitted. We do not join separated digit
    groups or map O/I/S to 0/1/5. Two distinct timestamps are ambiguous, even if
    one would be closer to an external clock. Exact repeats are harmless.
    """
    found = []
    for match in _DIGITS.finditer(str(text)):
        value = match.group()
        count = len(value)
        unit = {13: "ms", 16: "us", 19: "ns"}[count]
        numeric = int(value)
        stamp = numeric * 1000 if unit == "ms" else numeric if unit == "us" else _ns_to_us(numeric)
        if _EPOCH_MIN_US <= stamp < _EPOCH_MAX_US:
            found.append((value, stamp, unit))
    distinct = {stamp for _, stamp, _ in found}
    if not distinct:
        return TimestampParseResult(None, None, "not_found")
    if len(distinct) != 1:
        return TimestampParseResult(None, None, "ambiguous", tuple(found))
    return TimestampParseResult(found[0][1], found[0][2], "ok", tuple(found))


def _dependencies():
    qt_variables=('QT_QPA_PLATFORM_PLUGIN_PATH','QT_QPA_FONTDIR')
    previous={name:os.environ.get(name) for name in qt_variables}
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise OCRUnavailable("缺少本地 OCR 图像依赖。请执行 setup.bat --ocr 或 ./setup.sh --ocr。") from exc
    # Some OpenCV wheels point Qt at their private Qt5 plugins on import. Restore
    # only values that this import changed to OpenCV's own directory; preserve
    # pre-existing user settings and all unrelated environment variables.
    cv2_directory=str(Path(cv2.__file__).resolve().parent)
    for name,old in previous.items():
        new=os.environ.get(name)
        if new!=old and new and new.startswith(cv2_directory+os.sep):
            if old is None:
                os.environ.pop(name,None)
            else:
                os.environ[name]=old
    return cv2, np


def image_to_bgr(image):
    """Accept a numpy BGR image or an RGB/RGBA Qt QImage; return owned BGR data."""
    cv2, np = _dependencies()
    if isinstance(image, np.ndarray):
        if image.ndim == 2:
            result = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        elif image.ndim == 3 and image.shape[2] == 3:
            result = image
        elif image.ndim == 3 and image.shape[2] == 4:
            result = cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
        else:
            raise ValueError("OCR 图像必须是灰度、BGR 或 BGRA 像素数组")
        if result.dtype != np.uint8:
            raise ValueError("OCR 图像必须是 uint8 像素")
        return np.ascontiguousarray(result)
    try:
        from PyQt6.QtGui import QImage
        if isinstance(image, QImage):
            if image.isNull():
                raise ValueError("不能识别空图像")
            rgb = image.convertToFormat(QImage.Format.Format_RGB888)
            pointer = rgb.constBits()
            pointer.setsize(rgb.sizeInBytes())
            array = np.frombuffer(pointer, dtype=np.uint8).reshape(rgb.height(), rgb.bytesPerLine())
            array = array[:, :rgb.width()*3].reshape(rgb.height(), rgb.width(), 3)
            return cv2.cvtColor(array, cv2.COLOR_RGB2BGR)
    except ImportError:
        pass
    raise ValueError("OCR 图像类型不受支持")


def _crop(image, roi):
    """Return crop, inverse pixel homography and original width/height."""
    cv2, np = _dependencies()
    height, width = image.shape[:2]
    if not height or not width:
        raise ValueError("不能识别空图像")
    if roi is None:
        return image, np.eye(3), width, height
    try:
        array = np.asarray(roi, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("ROI 必须是归一化 (x,y,width,height) 或四个角点") from exc
    if not np.isfinite(array).all():
        raise ValueError("ROI 坐标必须是有限数")
    if array.shape == (4,):
        x, y, rw, rh = array.tolist()
        if x < 0 or y < 0 or rw <= 0 or rh <= 0 or x+rw > 1.000001 or y+rh > 1.000001:
            raise ValueError("矩形 ROI 必须位于原始画面 [0,1] 范围内")
        x0, y0 = max(0, int(math.floor(x*width))), max(0, int(math.floor(y*height)))
        x1, y1 = min(width, int(math.ceil((x+rw)*width))), min(height, int(math.ceil((y+rh)*height)))
        if x1-x0 < 4 or y1-y0 < 4:
            raise ValueError("ROI 太小，至少需要 4×4 原始像素")
        inverse = np.array([[1.,0.,x0],[0.,1.,y0],[0.,0.,1.]])
        return image[y0:y1,x0:x1], inverse, width, height
    if array.shape != (4,2) or (array < 0).any() or (array > 1).any():
        raise ValueError("四点 ROI 按左上、右上、右下、左下排列，坐标范围为 [0,1]")
    points = array.astype(np.float32) * np.array([width,height],dtype=np.float32)
    if not cv2.isContourConvex(points) or abs(cv2.contourArea(points)) < 16:
        raise ValueError("四点 ROI 必须是有面积的凸四边形")
    crop_w = round(max(np.linalg.norm(points[1]-points[0]), np.linalg.norm(points[2]-points[3])))
    crop_h = round(max(np.linalg.norm(points[3]-points[0]), np.linalg.norm(points[2]-points[1])))
    if crop_w < 4 or crop_h < 4:
        raise ValueError("ROI 太小，至少需要 4×4 原始像素")
    destination = np.array([[0,0],[crop_w-1,0],[crop_w-1,crop_h-1],[0,crop_h-1]],dtype=np.float32)
    forward = cv2.getPerspectiveTransform(points,destination)
    inverse = np.linalg.inv(forward)
    return cv2.warpPerspective(image,forward,(crop_w,crop_h)), inverse, width, height


def _original_box(box, inverse, width, height):
    cv2, np = _dependencies()
    try:
        points=np.asarray(box,dtype=np.float32).reshape(1,4,2)
        mapped=cv2.perspectiveTransform(points,inverse)[0]
        return [[float(x/width),float(y/height)] for x,y in mapped]
    except (ValueError, TypeError, cv2.error):
        return None


class ScreenTimestampOCR:
    """A local offline OCR engine, with optional injected backend for testing."""
    def __init__(self, engine: str = "rapidocr", confidence_threshold: float = .85,
                 backend=None, verify_reading: bool = True):
        if engine != "rapidocr":
            raise ValueError("目前支持 rapidocr 本地离线 OCR")
        if not 0 <= confidence_threshold <= 1:
            raise ValueError("OCR 置信度门限必须在 [0,1] 内")
        self.engine = engine
        self.confidence_threshold = float(confidence_threshold)
        self._backend = backend
        self.verify_reading = bool(verify_reading)

    def _get_backend(self):
        if self._backend is None:
            _dependencies()
            try:
                from rapidocr_onnxruntime import RapidOCR
                import onnxruntime
                onnxruntime.disable_telemetry_events()
                # Bounded CPU worker counts prevent an OCR job from starving Qt.
                self._backend = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                                         det_limit_side_len=640, det_limit_type='max',
                                         use_cls=False)
            except ImportError as exc:
                raise OCRUnavailable("未安装本地 OCR。请执行 setup.bat --ocr 或 ./setup.sh --ocr。") from exc
            except Exception as exc:
                raise OCRUnavailable(f"本地 OCR 初始化失败：{exc}") from exc
        return self._backend

    def recognize(self, image, roi=None) -> OCRResult:
        """Recognize one selected screen region without using camera metadata.

        roi is normalized ``(x,y,width,height)`` or four normalized corners.
        The backend's detected text must contain one unambiguous Unix number;
        uncertainty is reported rather than choosing a timestamp from a clock.
        """
        bgr = image_to_bgr(image)
        cropped,inverse,width,height = _crop(bgr,roi)
        backend = self._get_backend()
        try:
            output = backend(cropped)
            # rapidocr-onnxruntime returns (items, timing); mocks may return items.
            items = output[0] if isinstance(output,tuple) else output
            items = items or []
        except Exception as exc:
            return OCRResult(status="engine_error",notes=[str(exc)])
        raw, candidates = [], []
        for item in items:
            try:
                box,text,confidence = item[:3]
                text=str(text);confidence=float(confidence)
            except (TypeError,ValueError,IndexError):
                continue
            if not math.isfinite(confidence):
                continue
            raw.append(text)
            parsed=parse_timestamp_text(text)
            for digits,stamp,unit in parsed.candidates:
                candidates.append(dict(raw_text=text,digits=digits,timestamp_us=stamp,
                                       timestamp_unit=unit,confidence=confidence,
                                       bbox=_original_box(box,inverse,width,height)))
        text="\n".join(raw)
        if not candidates:
            return OCRResult(raw_text=text,status="not_found")
        # Distinct image readings remain ambiguous even if one is low confidence.
        # The user must narrow the ROI or reject the frame; do not pick a best fit.
        if len({c['timestamp_us'] for c in candidates})!=1:
            return OCRResult(raw_text=text,confidence=max(c['confidence'] for c in candidates),
                             status="ambiguous",candidates=candidates,
                             notes=["选区包含不同时间数字，未选择任何一个；请缩小 ROI。"])
        best=max(candidates,key=lambda c:c['confidence'])
        if best['confidence'] < self.confidence_threshold:
            return OCRResult(raw_text=text,confidence=best['confidence'],status="low_confidence",
                             bbox=best['bbox'],candidates=candidates,
                             notes=["文字置信度低于门限，未输出时间戳。"])
        notes=[]
        if self.verify_reading and hasattr(backend,'text_rec') and best['bbox'] is not None:
            # A monitor update can leave old/new digit strokes in one exposure.
            # Independently read a binarized version of the detected line. This
            # uses only pixels, never an expected timestamp or camera offset.
            cv2,np=_dependencies()
            try:
                line,_,_,_=_crop(bgr,best['bbox'])
                gray=cv2.cvtColor(line,cv2.COLOR_BGR2GRAY)
                _,binary=cv2.threshold(gray,0,255,cv2.THRESH_BINARY|cv2.THRESH_OTSU)
                binary=cv2.copyMakeBorder(binary,4,4,4,4,cv2.BORDER_CONSTANT,value=0)
                binary=cv2.cvtColor(binary,cv2.COLOR_GRAY2BGR)
                verification=backend(binary,use_det=False,use_cls=False)
                verification=verification[0] if isinstance(verification,tuple) else verification
                secondary=[]
                for item in verification or []:
                    if len(item)<2:continue
                    line_text,line_confidence=str(item[0]),float(item[1])
                    parsed=parse_timestamp_text(line_text)
                    for digits,stamp,unit in parsed.candidates:
                        secondary.append(dict(raw_text=line_text,digits=digits,timestamp_us=stamp,
                                              timestamp_unit=unit,confidence=line_confidence,
                                              bbox=best['bbox'],method='binary_line_check'))
                candidates.extend(secondary)
                distinct={item['timestamp_us'] for item in secondary}
                if distinct!={best['timestamp_us']}:
                    return OCRResult(raw_text=text,confidence=best['confidence'],status='unstable',
                                     bbox=best['bbox'],candidates=candidates,
                                     notes=['原图与二值图读数不一致或无法复核，可能存在更新叠影；未输出时间戳。'])
                confidence=max(item['confidence'] for item in secondary)
                if confidence<self.confidence_threshold:
                    return OCRResult(raw_text=text,confidence=min(best['confidence'],confidence),
                                     status='low_confidence',bbox=best['bbox'],candidates=candidates,
                                     notes=['二次识别置信度低于门限，未输出时间戳。'])
                best=dict(best,confidence=min(best['confidence'],confidence))
                notes.append('原图与二值图读数一致；仅为像素识别一致性检查。')
            except Exception as exc:
                return OCRResult(raw_text=text,confidence=best['confidence'],status='unstable',
                                 bbox=best['bbox'],candidates=candidates,
                                 notes=[f'二次像素校验失败：{exc}'])
        if best['timestamp_unit']=='ms':
            notes.append("画面数字单位为毫秒，数字量化步长为 1 ms；未代表微秒测量精度。")
        if best['timestamp_unit']=='ns' and int(best['digits'])%1000:
            notes.append("原始纳秒数字保留在 candidates，公共比较轴按半偶规则舍入到微秒。")
        return OCRResult(raw_text=text,timestamp_us=best['timestamp_us'],confidence=best['confidence'],
                         status="ok",bbox=best['bbox'],notes=notes,candidates=candidates,
                         timestamp_unit=best['timestamp_unit'])
