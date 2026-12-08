"""Integer-microsecond timeline and CSV adapters for local sensor playback.

Recorded timestamps remain intact. Alignment may add an explicit per-sample
clock correction and a separate constant manual offset. This module does not
infer or promise physical clock synchronization.
"""

from __future__ import annotations

import csv
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any


UNIT_FACTORS = {"s": Decimal(1_000_000), "ms": Decimal(1_000), "us": Decimal(1), "ns": Decimal("0.001")}
_UNIT_ALIASES = {"sec": "s", "second": "s", "seconds": "s", "µs": "us", "μs": "us", "microseconds": "us", "milliseconds": "ms", "nanoseconds": "ns"}
_TIME_COLUMNS = [
    "pts_us", "timestamp_us", "unix_timestamp_us", "unix_us", "time_us",
    "timestamp_usec", "timestamp_ns", "unix_ns", "time_ns", "timestamp_ms",
    "unix_ms", "time_ms", "unix_timestamp", "timestamp", "time", "t",
]
_NON_VALUE_COLUMNS = {
    "frame_index", "uvc_sequence", "record_index", "user_data_seq",
    "frame_meta_generation", "imu_generation", "mag_generation",
    "sample_index", "sample_type", "video_frame_time_ref", "frame_id",
    "sample_id", "index", "id", "seq", "sequence",
}


def timestamp_to_us(value: str | int | Decimal, unit: str) -> int:
    """Convert decimal Unix values exactly; sub-microseconds round half-even."""
    unit = _UNIT_ALIASES.get(unit.lower(), unit.lower())
    if unit not in UNIT_FACTORS:
        raise ValueError(f"不支持的时间单位：{unit}")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"无效时间戳：{value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"无效时间戳：{value!r}")
    return int((number * UNIT_FACTORS[unit]).to_integral_value(rounding=ROUND_HALF_EVEN))


def format_unix_us(value: int | None, tz: timezone | None = None) -> str:
    """Format Unix microseconds without first converting the epoch to float."""
    if value is None:
        return "缺失"
    tz = tz or timezone(timedelta(hours=8))
    try:
        stamp = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=int(value))
        return stamp.astimezone(tz).isoformat(sep=" ", timespec="microseconds")
    except (OverflowError, ValueError):
        return f"{value} μs"


@dataclass(frozen=True)
class SampleMatch:
    index: int
    raw_us: int
    aligned_us: int
    delta_us: int
    row: dict[str, Any]
    sample_id: str
    in_range: bool


@dataclass
class Track:
    name: str
    timestamps_us: list[int]
    rows: list[dict[str, Any]] = field(default_factory=list)
    sample_ids: list[str] = field(default_factory=list)
    source: str = ""
    kind: str = "sensor"
    offset_us: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    value_columns: list[str] = field(default_factory=list)
    sample_corrections_us: list[int] = field(default_factory=list)
    _axis_cache_key: tuple | None = field(default=None, init=False, repr=False)
    _axis_cache: list[int] = field(default_factory=list, init=False, repr=False)
    _aligned_cache_key: tuple | None = field(default=None, init=False, repr=False)
    _aligned_cache: list[int] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self.timestamps_us = [int(t) for t in self.timestamps_us]
        n = len(self.timestamps_us)
        if self.rows and len(self.rows) != n:
            raise ValueError("数据行数与时间戳数量不一致")
        if self.sample_ids and len(self.sample_ids) != n:
            raise ValueError("设备帧编号与时间戳数量不一致")
        if self.sample_corrections_us and len(self.sample_corrections_us) != n:
            raise ValueError("逐帧补偿数量与时间戳数量不一致")
        self.sample_corrections_us = [int(c) for c in self.sample_corrections_us]
        if not self.sample_ids:
            self.sample_ids = [str(i + 1) for i in range(n)]
        if any(a > b for a, b in zip(self.timestamps_us, self.timestamps_us[1:])):
            order = sorted(range(n), key=self.timestamps_us.__getitem__)
            self.timestamps_us = [self.timestamps_us[i] for i in order]
            if self.rows:
                self.rows = [self.rows[i] for i in order]
            self.sample_ids = [self.sample_ids[i] for i in order]
            if self.sample_corrections_us:
                self.sample_corrections_us = [self.sample_corrections_us[i] for i in order]
            self.metadata["sorted"] = True
        self.offset_us = int(self.offset_us)
        self._corrected_axis()

    def __len__(self) -> int:
        return len(self.timestamps_us)

    @property
    def bounds_us(self) -> tuple[int, int] | None:
        axis = self._corrected_axis()
        if not axis:
            return None
        return axis[0] + self.offset_us, axis[-1] + self.offset_us

    @staticmethod
    def _validate_corrections(timestamps: list[int], corrections: list[int]) -> list[int]:
        if corrections and len(corrections) != len(timestamps):
            raise ValueError('逐帧补偿数量与时间戳数量不一致')
        axis = [raw+correction for raw, correction in zip(timestamps, corrections)] if corrections else timestamps
        if any(a > b for a, b in zip(axis, axis[1:])):
            raise ValueError('补偿后时间戳发生倒退，无法安全建立同步轴；已保留先前时间轴')
        return axis

    def _corrected_axis(self) -> list[int]:
        # Offset remains a scalar in nearest/sample so 100 Hz / IMU tracks do
        # not allocate their full epoch axis on every playback tick. Replacing
        # raw timestamps (legacy callers) also invalidates the cache by id.
        key = (id(self.timestamps_us), len(self.timestamps_us), id(self.sample_corrections_us), len(self.sample_corrections_us))
        if key != self._axis_cache_key:
            self._axis_cache = self._validate_corrections(self.timestamps_us, self.sample_corrections_us)
            self._axis_cache_key = key
        return self._axis_cache

    @property
    def aligned_timestamps_us(self) -> list[int]:
        axis = self._corrected_axis()
        if not self.offset_us:
            return axis
        key = (self._axis_cache_key, self.offset_us)
        if key != self._aligned_cache_key:
            self._aligned_cache = [t+self.offset_us for t in axis]
            self._aligned_cache_key = key
        return self._aligned_cache

    def set_corrections(self, corrections_us: list[int] | None) -> None:
        """Atomically replace software corrections without sorting sample order."""
        corrections = [int(c) for c in corrections_us] if corrections_us else []
        axis = self._validate_corrections(self.timestamps_us, corrections)
        self.sample_corrections_us = corrections
        self._axis_cache_key = (id(self.timestamps_us), len(self.timestamps_us), id(corrections), len(corrections))
        self._axis_cache = axis
        self._aligned_cache_key = None

    def set_timestamps(self, timestamps_us: list[int], corrections_us: list[int] | None = None) -> None:
        """Replace a timestamp basis in place, preserving source frame indices.

        Default clears the old field's corrections. A caller can supply newly
        computed corrections atomically. Use this instead of mutating lists.
        """
        timestamps = [int(t) for t in timestamps_us]
        if len(timestamps) != len(self.timestamps_us):
            raise ValueError('切换时间字段必须保留设备样本数量')
        corrections = [int(c) for c in corrections_us] if corrections_us else []
        axis = self._validate_corrections(timestamps, corrections)
        self.timestamps_us = timestamps
        self.sample_corrections_us = corrections
        self._axis_cache_key = (id(timestamps), len(timestamps), id(corrections), len(corrections))
        self._axis_cache = axis
        self._aligned_cache_key = None

    @property
    def numeric_columns(self) -> list[str]:
        return self.value_columns

    def sample(self, index: int, time_us: int | None = None) -> SampleMatch:
        if not 0 <= index < len(self):
            raise IndexError(f"设备 {self.name} 的帧序号超出范围：{index + 1}")
        raw = self.timestamps_us[index]
        aligned = self._corrected_axis()[index] + self.offset_us
        time_us = aligned if time_us is None else int(time_us)
        bounds = self.bounds_us
        return SampleMatch(index, raw, aligned, aligned - time_us,
                           self.rows[index] if self.rows else {}, self.sample_ids[index],
                           bool(bounds and bounds[0] <= time_us <= bounds[1]))

    def nearest(self, time_us: int) -> SampleMatch | None:
        """Nearest sample; equal-distance ties choose earlier, duplicates first."""
        if not self.timestamps_us:
            return None
        axis = self._corrected_axis()
        target = int(time_us) - self.offset_us
        at = bisect_left(axis, target)
        if at == len(self):
            index = bisect_left(axis, axis[-1])
        elif at == 0:
            index = 0
        elif axis[at] == target:
            index = at
        else:
            before, after = axis[at - 1], axis[at]
            chosen = before if target - before <= after - target else after
            index = bisect_left(axis, chosen)
        return self.sample(index, time_us)


@dataclass
class SyncSession:
    tracks: list[Track] = field(default_factory=list)

    @property
    def bounds_us(self) -> tuple[int, int] | None:
        bounds = [track.bounds_us for track in self.tracks if track.bounds_us is not None]
        return (min(b[0] for b in bounds), max(b[1] for b in bounds)) if bounds else None

    def matches(self, time_us: int) -> list[SampleMatch | None]:
        return [track.nearest(time_us) for track in self.tracks]

    def seek_sample(self, track_index: int, sample_index: int) -> int:
        return self.tracks[track_index].sample(sample_index).aligned_us

    def advance(self, current_us: int, elapsed_us: int) -> int:
        """Advance forward and clamp to the loaded session bounds."""
        if elapsed_us < 0:
            raise ValueError("播放增量必须为非负微秒")
        current_us, elapsed_us = int(current_us), int(elapsed_us)
        next_us = current_us + elapsed_us
        bounds = self.bounds_us
        if bounds:
            next_us = max(bounds[0], min(bounds[1], next_us))
        return next_us


@dataclass
class CSVLoadResult:
    tracks: list[Track]
    timestamp_column: str
    unit: str
    skipped_rows: int = 0
    sorted_rows: int = 0
    warnings: list[str] = field(default_factory=list)


def inspect_csv(path: str | Path) -> tuple[list[str], list[dict[str, str]]]:
    """Return column names and a small preview for a column-selection dialog."""
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(8192)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(handle, dialect=dialect)
        names = [str(name).strip() for name in (reader.fieldnames or [])]
        rows = []
        for i, row in enumerate(reader):
            if i >= 5:
                break
            rows.append({str(k).strip(): v for k, v in row.items() if k is not None})
        return names, rows


def detect_timestamp_column(columns: list[str]) -> str | None:
    names = {name.lower().strip(): name for name in columns}
    for candidate in _TIME_COLUMNS:
        if candidate in names:
            return names[candidate]
    for name in columns:
        lower = name.lower()
        if "timestamp" in lower or lower.endswith("_pts_us"):
            return name
    return None


def infer_timestamp_unit(column: str, values: list[str]) -> str:
    lower = column.lower().strip()
    for unit, endings in (("ns", ("_ns", "_nsec", "nanosecond")), ("us", ("_us", "_usec", "_µs", "microsecond")), ("ms", ("_ms", "_msec", "millisecond")), ("s", ("_s", "_sec", "seconds"))):
        if any(lower.endswith(ending) for ending in endings):
            return unit
    numbers: list[Decimal] = []
    for value in values[:100]:
        try:
            number = abs(Decimal(value.strip()))
            if number.is_finite():
                numbers.append(number)
        except (InvalidOperation, AttributeError):
            continue
    if not numbers:
        return "s"
    magnitude = sorted(numbers)[len(numbers) // 2]
    if magnitude >= Decimal("1e17"):
        return "ns"
    if magnitude >= Decimal("1e14"):
        return "us"
    if magnitude >= Decimal("1e11"):
        return "ms"
    return "s"


def _value_columns(columns: list[str], rows: list[dict[str, Any]], timestamp_column: str) -> list[str]:
    result: list[str] = []
    for name in columns:
        lower = name.lower()
        if name == timestamp_column or lower in _NON_VALUE_COLUMNS or "pts_" in lower or "timestamp" in lower or lower.endswith("_trigger_index"):
            continue
        samples = [row.get(name) for row in rows[:100] if row.get(name) not in (None, "")]
        if samples:
            try:
                if all(Decimal(str(value)).is_finite() for value in samples):
                    result.append(name)
            except InvalidOperation:
                pass
    # Physical axes precede ancillary measurements in the default selector.
    priority = {"x": 0, "y": 1, "z": 2, "x_raw": 3, "y_raw": 4, "z_raw": 5}
    return sorted(result, key=lambda name: (priority.get(name.lower(), 100), columns.index(name)))


def load_csv_tracks(path: str | Path, timestamp_column: str | None = None,
                    unit: str = "auto", split_column: str | None = "auto") -> CSVLoadResult:
    """Load numeric-timestamp CSV data without silently losing invalid rows.

    Invalid timestamp rows are counted and excluded. Stable sorting preserves
    acquisition order for duplicate timestamps. Original fields stay in rows;
    sample_ids retain the original frame/sample identifier when present.
    """
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(8192)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(handle, dialect=dialect)
        columns = [str(name).strip() for name in (reader.fieldnames or [])]
        rows = [{str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None} for row in reader]
    if not columns:
        raise ValueError("CSV 没有表头")
    timestamp_column = timestamp_column or detect_timestamp_column(columns)
    if timestamp_column not in columns:
        raise ValueError("未找到时间戳列，请在导入界面明确选择")
    requested_unit = unit
    if unit == "auto":
        unit = infer_timestamp_unit(timestamp_column, [row.get(timestamp_column) or "" for row in rows[:100]])
    unit = _UNIT_ALIASES.get(unit.lower(), unit.lower())
    if unit not in UNIT_FACTORS:
        raise ValueError(f"不支持的时间单位：{unit}")
    if split_column == "auto":
        split_column = next((name for name in columns if name.lower() == "sample_type"), None)
    if split_column and split_column not in columns:
        raise ValueError(f"不存在的分组列：{split_column}")
    id_column = next((name for candidate in ("sample_id", "frame_id", "frame_index", "index", "id") for name in columns if name.lower() == candidate), None)
    groups: dict[str, list[tuple[int, dict[str, Any], str]]] = {}
    skipped = 0
    submicro = False
    for row_index, row in enumerate(rows):
        try:
            raw_value = row.get(timestamp_column)
            timestamp = timestamp_to_us(raw_value, unit)
            if unit == "ns" and Decimal(str(raw_value)) % 1000:
                submicro = True
        except (ValueError, TypeError, InvalidOperation):
            skipped += 1
            continue
        group = str(row.get(split_column) or "未分组") if split_column else ""
        identity = str(row.get(id_column) or row_index + 1) if id_column else str(row_index + 1)
        groups.setdefault(group, []).append((timestamp, row, identity))
    if not groups:
        raise ValueError(f"CSV 没有有效时间戳（已跳过 {skipped} 行）")
    warnings: list[str] = []
    if requested_unit == "auto":
        warnings.append(f"自动识别时间列 {timestamp_column}，单位 {unit}；导入时可手动修改。")
    if skipped:
        warnings.append(f"跳过 {skipped} 行无效或缺失时间戳。")
    if submicro:
        warnings.append("纳秒时间转换到微秒，存在不足 1 μs 的舍入；原始数值保留在数据行中。")
    tracks: list[Track] = []
    sorted_rows = 0
    for group, entries in groups.items():
        unsorted = any(a[0] > b[0] for a, b in zip(entries, entries[1:]))
        if unsorted:
            sorted_rows += len(entries)
            entries.sort(key=lambda entry: entry[0])
        track_rows = [entry[1] for entry in entries]
        label = f"{path.stem} · {group}" if group else path.stem
        tracks.append(Track(label, [entry[0] for entry in entries], track_rows,
                            [entry[2] for entry in entries], str(path.resolve()), "sensor",
                            metadata={"timestamp_column": timestamp_column, "unit": unit, "split_column": split_column, "group": group, "sorted": unsorted},
                            value_columns=_value_columns(columns, track_rows, timestamp_column)))
    if sorted_rows:
        warnings.append(f"检测到时间乱序，已对 {sorted_rows} 行进行稳定排序；原始设备编号保留。")
    return CSVLoadResult(tracks, timestamp_column, unit, skipped, sorted_rows, warnings)
