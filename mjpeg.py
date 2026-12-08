"""Indexed access to concatenated JPEGs and the capture's private YCTC metadata.

The raw capture is never modified. Times are integer Unix microseconds. An absent
timestamp stays absent in FrameRecord.timestamp_us; estimates are only used by
the playback timeline and are exposed separately.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
import json
import mmap
import os
import statistics
import struct


TIMESTAMP_FIELDS = (
    "left_exposure_start_pts_us",
    "right_exposure_start_pts_us",
    "left_start_line_rx_pts_us",
    "right_start_line_rx_pts_us",
    "pwm_rise_pts_us",
)
_U64_FIELDS = {
    8: "left_start_line_rx_pts_us",
    16: "right_start_line_rx_pts_us",
    40: "left_exposure_start_pts_us",
    48: "right_exposure_start_pts_us",
    72: "pwm_rise_pts_us",
}
_U32_FIELDS = {
    # These words have no verified field names in the accompanying CSV.
    24: "raw_u32_offset_24",
    28: "raw_u32_offset_28",
    32: "left_gpio_trigger_index",
    36: "right_gpio_trigger_index",
    56: "user_data_seq",
    60: "frame_meta_generation",
    80: "video_frame_time_ref",
}


@dataclass
class FrameRecord:
    index: int
    offset: int
    size: int
    metadata: dict[str, int] = field(default_factory=dict)
    timestamp_us: int | None = None
    estimated_timestamp_us: int | None = None

    @property
    def timestamp_is_estimated(self) -> bool:
        return self.timestamp_us is None


class IndexCancelled(Exception):
    """Raised when the caller cancels a scan."""


def parse_yctc(payload: bytes) -> dict[str, int]:
    """Read the known v3 header; unknown versions are not guessed."""
    if len(payload) < 8 or payload[:4] != b"YCTC":
        return {}
    version, declared_size = struct.unpack_from("<HH", payload, 4)
    if version != 3 or len(payload) < 88 or declared_size != len(payload):
        return {}
    result = {"yctc_version": version, "yctc_payload_length": len(payload)}
    result.update({name: struct.unpack_from("<Q", payload, offset)[0]
                   for offset, name in _U64_FIELDS.items()})
    result.update({name: struct.unpack_from("<I", payload, offset)[0]
                   for offset, name in _U32_FIELDS.items()})
    return result


class MjpegSource:
    """Scan once, then read a frame using its byte offset without decoding others.

    progress, if given, is called with an integer percentage (0..100).
    cache_path is an explicitly chosen JSON file, never an implicit sidecar next
    to the original recording. Indexing can be cancelled between JPEGs.
    """

    CACHE_VERSION = 2

    def __init__(self, path: str | Path,
                 timestamp_field: str = "left_exposure_start_pts_us",
                 cache_path: str | Path | None = None,
                 progress: Callable[[int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 fallback_fps: float = 30):
        self.path = Path(path).expanduser().resolve()
        self.frames: list[FrameRecord] = []
        self.errors: list[str] = []
        self.timing_warnings: list[str] = []
        self.timestamps_us: list[int] = []
        self.missing_count = 0
        self.has_unix_timestamps = False
        self.nonmonotonic_count = 0
        self.timestamp_field = timestamp_field
        self.fallback_fps = fallback_fps
        if fallback_fps <= 0:
            raise ValueError("fallback_fps must be positive")
        self._file = self.path.open("rb")
        self._map = None
        self._signature = self._file_signature()
        try:
            if self._signature["size"] == 0:
                raise ValueError("MJPEG file is empty")
            self._map = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
            cache = Path(cache_path) if cache_path is not None else None
            if not (cache and self._load_cache(cache)):
                self._scan(progress, cancelled)
                if cache:
                    self._save_cache(cache)
            elif progress:
                progress(100)
            if not self.frames:
                detail = self.errors[0] if self.errors else "no JPEG start markers"
                raise ValueError(f"No complete JPEG frames found: {detail}")
            self.set_timestamp_field(timestamp_field)
        except BaseException:
            self.close()
            raise

    def _file_signature(self) -> dict:
        stat = os.fstat(self._file.fileno())
        return {"path": str(self.path), "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "inode": stat.st_ino}

    def _load_cache(self, path: Path) -> bool:
        try:
            raw = json.loads(path.read_text())
            if raw["version"] != self.CACHE_VERSION or raw["source"] != self._signature:
                return False
            frames = [FrameRecord(int(r[0]), int(r[1]), int(r[2]), dict(r[3]))
                      for r in raw["frames"]]
            size = self._signature["size"]
            previous_end = 0
            for i, frame in enumerate(frames):
                if frame.index != i or frame.offset < previous_end or frame.size < 4:
                    return False
                end = frame.offset + frame.size
                if end > size or self._map[frame.offset:frame.offset+2] != b"\xff\xd8" or self._map[end-2:end] != b"\xff\xd9":
                    return False
                previous_end = end
            self.frames = frames
            self.errors = list(raw.get("errors", []))
            return bool(frames)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return False

    def _save_cache(self, path: Path) -> None:
        raw = {"version": self.CACHE_VERSION, "source": self._signature,
               "errors": self.errors,
               "frames": [[f.index, f.offset, f.size, f.metadata] for f in self.frames]}
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(raw, separators=(",", ":")))
            temporary.replace(path)
        except OSError:
            # A read-only cache directory must not prevent opening the capture.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _scan(self, progress, cancelled) -> None:
        data = self._map
        size = len(data)
        position = 0
        last_progress = -1
        while position < size:
            if cancelled and cancelled():
                raise IndexCancelled("MJPEG indexing cancelled")
            percent = position * 100 // size
            if progress and percent != last_progress:
                progress(percent)
                last_progress = percent
            start = data.find(b"\xff\xd8", position)
            if start < 0:
                if position < size:
                    self.errors.append(f"Ignored {size-position} trailing bytes at offset {position}")
                break
            if start > position:
                self.errors.append(f"Ignored {start-position} bytes at offset {position}")
            try:
                end, metadata = self._scan_frame(start)
            except (ValueError, IndexError) as exc:
                self.errors.append(f"JPEG at offset {start}: {exc}")
                position = start + 2
                continue
            self.frames.append(FrameRecord(len(self.frames), start, end-start, metadata))
            position = end
        if progress:
            progress(100)

    def _scan_frame(self, start: int) -> tuple[int, dict[str, int]]:
        data, size = self._map, len(self._map)
        position = start + 2
        metadata = {}
        saw_scan = False
        while position < size:
            if data[position] != 0xFF:
                raise ValueError(f"expected JPEG marker at offset {position}")
            while position < size and data[position] == 0xFF:
                position += 1
            if position >= size:
                raise ValueError("truncated marker")
            marker = data[position]
            position += 1
            if marker == 0xD9:
                if not saw_scan:
                    raise ValueError("JPEG has no image scan")
                return position, metadata
            if marker == 0xD8:
                raise ValueError("new JPEG begins before previous EOI")
            if marker == 0 or 0xD0 <= marker <= 0xD7:
                raise ValueError("unexpected entropy marker outside scan")
            if marker == 0x01:
                continue
            if position+2 > size:
                raise ValueError("truncated segment length")
            length = int.from_bytes(data[position:position+2], "big")
            if length < 2 or position+length > size:
                raise ValueError("truncated or invalid segment")
            if marker == 0xEF:
                parsed = parse_yctc(data[position+2:position+length])
                if parsed:
                    metadata.update(parsed)
            position += length
            if marker == 0xDA:
                saw_scan = True
                while True:
                    found = data.find(b"\xff", position)
                    if found < 0:
                        raise ValueError("truncated entropy-coded scan")
                    next_position = found + 1
                    while next_position < size and data[next_position] == 0xFF:
                        next_position += 1
                    if next_position >= size:
                        raise ValueError("truncated entropy marker")
                    code = data[next_position]
                    if code == 0 or 0xD0 <= code <= 0xD7:
                        position = next_position + 1
                        continue
                    position = found
                    break
        raise ValueError("truncated JPEG (missing EOI)")

    def set_timestamp_field(self, field_name: str) -> None:
        if field_name not in TIMESTAMP_FIELDS:
            raise ValueError(f"Unsupported timestamp field: {field_name}")
        self.timestamp_field = field_name
        known = []
        for frame in self.frames:
            value = frame.metadata.get(field_name)
            frame.timestamp_us = int(value) if value and value > 0 else None
            frame.estimated_timestamp_us = None
            if frame.timestamp_us is not None:
                known.append((frame.index, frame.timestamp_us))
        self.missing_count = len(self.frames) - len(known)
        self.has_unix_timestamps = bool(known) and all(
            946_684_800_000_000 <= t < 4_102_444_800_000_000 for _, t in known)
        self.timing_warnings = []
        self.nonmonotonic_count = sum(b[1] < a[1] for a, b in zip(known, known[1:]))
        if self.nonmonotonic_count:
            self.timing_warnings.append("Recorded timestamps move backwards; inspect the device clock before synchronizing")
        if known and not self.has_unix_timestamps:
            self.timing_warnings.append("Timestamp values do not fall in the supported Unix range (2000–2100)")
        values = [None] * len(self.frames)
        for index, value in known:
            values[index] = value
        if not known:
            self.timestamps_us = [round(i * 1_000_000 / self.fallback_fps)
                                  for i in range(len(self.frames))]
            self.timing_warnings.append("No recorded timestamps: playback uses a relative frame-rate timeline")
        else:
            slopes = [(bt-at)//(bi-ai) for (ai,at),(bi,bt) in zip(known, known[1:]) if bt > at]
            nominal_step = int(statistics.median(slopes)) if slopes else round(1_000_000/self.fallback_fps)
            first_i, first_t = known[0]
            for index in range(first_i):
                values[index] = first_t - (first_i-index)*nominal_step
            for (ai,at),(bi,bt) in zip(known, known[1:]):
                for index in range(ai+1,bi):
                    values[index] = at + (bt-at)*(index-ai)//(bi-ai)
            last_i, last_t = known[-1]
            for index in range(last_i+1,len(values)):
                values[index] = last_t + (index-last_i)*nominal_step
            self.timestamps_us = values
        for frame, timeline_time in zip(self.frames,self.timestamps_us):
            if frame.timestamp_us is None:
                frame.estimated_timestamp_us = timeline_time

    def read_jpeg(self, index: int) -> bytes:
        if self._map is None:
            raise ValueError("MJPEG source is closed")
        frame = self.frames[index]
        return self._map[frame.offset:frame.offset+frame.size]

    def close(self) -> None:
        if self._map is not None:
            self._map.close()
            self._map = None
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
