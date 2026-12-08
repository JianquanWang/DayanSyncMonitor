"""Read the CSV written by GloveStudio's standalone sensor-recording button.

The adapter preserves recorded channel order. It never applies the live-input
hardware mapping for a second time, and never treats perf_counter as Unix time.
"""
from __future__ import annotations

import csv
from collections import Counter
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from timeline import CSVLoadResult, Track, timestamp_to_us

BACK_CHANNELS = [f"sensor_{i}" for i in range(12)]
PALM_CHANNELS = [f"palm_{i}" for i in range(210)]


class GloveClockError(ValueError):
    def __init__(self, message: str, *, needs_anchor: bool = False):
        super().__init__(message)
        self.needs_anchor = needs_anchor


def is_glovestudio_csv(columns: list[str]) -> bool:
    fields = set(columns)
    return set(BACK_CHANNELS + PALM_CHANNELS).issubset(fields)


def _positive_decimal(value: Any) -> bool:
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except (InvalidOperation, ValueError):
        return False


def _host_sync(row: dict[str, Any]) -> dict[str, Any]:
    try:
        state = json.loads(row.get("host_time_sync_json") or "{}")
        return state if isinstance(state, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _device_usable(row: dict[str, Any]) -> bool:
    return _positive_decimal(row.get("device_timestamp_ns")) and str(row.get("device_time_quality", "")) == "1"


def _device_host_valid(row: dict[str, Any]) -> bool:
    return _device_usable(row) and _host_sync(row).get("valid") is True


def _hand_label(value: str) -> str:
    return {"1": "左手", "2": "右手", "left": "左手", "right": "右手"}.get(value.lower(), f"手别 {value}" if value else "手套")


def load_glovestudio_tracks(path: str | Path, clock: str = "auto",
                           anchor_unix_us: int | None = None,
                           anchor_sample_index: int = 0) -> CSVLoadResult:
    """Load 12 back and 210 palm channels as separately selectable tracks.

    ``clock='auto'`` chooses device acquisition time only if EVERY row has a
    positive ns stamp, quality=1, and this host's sync state is valid. Otherwise
    it chooses integer host serial-read-return UTC if available on EVERY row,
    otherwise the legacy host processing/write Unix field. It never
    switches time semantics between rows. Explicit ``device`` allows software
    mapped timestamps with quality=1 but reports absent/invalid host state.

    For a file containing only host monotonic seconds, callers must give the
    Unix timestamp of one original CSV row, identified by anchor_sample_index.
    No recording filename or filesystem time is used as an implicit anchor.
    """
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = [str(name).strip() for name in (reader.fieldnames or [])]
        rows = [{str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None} for row in reader]
    if not is_glovestudio_csv(columns):
        raise ValueError("不是 GloveStudio 12 路手背 + 210 路掌心传感器 CSV")
    if not rows:
        raise ValueError("GloveStudio CSV 没有数据行")
    if clock not in ("auto", "device", "host", "monotonic"):
        raise ValueError(f"不支持的手套时间源：{clock}")
    warnings: list[str] = []
    host_valid_count = sum(_device_host_valid(row) for row in rows)
    device_usable_count = sum(_device_usable(row) for row in rows)
    receive_rows = sum(_positive_decimal(row.get("host_receive_utc_ns")) for row in rows)
    have_receive = receive_rows == len(rows)
    have_legacy_host = "timestamp_unix_s" in columns and any(_positive_decimal(row.get("timestamp_unix_s")) for row in rows)
    have_host = have_receive or have_legacy_host
    selected_clock = clock
    if clock == "auto":
        if host_valid_count == len(rows):
            selected_clock = "device"
        elif have_host:
            selected_clock = "host"
            if device_usable_count:
                warnings.append(f"设备时间存在，但仅 {host_valid_count}/{len(rows)} 行具有本电脑有效校时状态；整条录制统一使用主机 Unix 接收时间。可手动选择设备时间。")
        elif "timestamp_s" in columns:
            selected_clock = "monotonic"
        else:
            raise GloveClockError("无法自动选择时间源：设备 quality=1 不能代替本电脑有效校时状态，文件也没有主机 Unix 或单调时间；如需查看未确认本机状态的设备时间，请显式选择设备采集时间。")
    if selected_clock == "host":
        if not have_host:
            raise GloveClockError("文件没有整条可用 host_receive_utc_ns，也没有可用 timestamp_unix_s 电脑时间")
        if have_receive:
            timestamp_column, unit = "host_receive_utc_ns", "ns"
            clock_source = "unix_host_serial_receive"
            semantics = "电脑串口读取返回 UTC 估计（host_receive_utc_ns）；仅接收时间回放，不是设备采样时刻，也不检验采样同步"
        else:
            timestamp_column, unit = "timestamp_unix_s", "s"
            clock_source = "unix_host_receive"  # Existing integrations use this legacy identifier.
            semantics = "电脑处理/写入 Unix 时间（timestamp_unix_s）；不是精确接收或设备采样时刻，也不检验采样同步"
            if "host_receive_utc_ns" in columns:
                warnings.append(f"host_receive_utc_ns 仅 {receive_rows}/{len(rows)} 行有效；整条使用 timestamp_unix_s，不逐行混用时间源。")
        warnings.insert(0, "当前为电脑接收时间回放，不检验设备采样同步；设备时间、质量和原始纳秒字段均保留。")
        unreliable = sum(row.get('host_receive_reliable') == '0' for row in rows)
        jumped = sum(row.get('host_receive_clock_jumped') == '1' for row in rows)
        if unreliable or jumped:
            warnings.append(f"保留 {unreliable} 行接收可信度不足、{jumped} 行电脑时钟跳变标记；未据此删除数据或换用其他时间。")
    elif selected_clock == "device":
        if not device_usable_count:
            raise GloveClockError("没有 quality=1 且 device_timestamp_ns>0 的设备采集时间")
        timestamp_column, unit = "device_timestamp_ns", "ns"
        clock_source = "unix_device_acquisition"
        semantics = "设备采集开始 Unix 时间（软件映射，物理精度未验收）"
        if host_valid_count < device_usable_count:
            warnings.append(f"使用设备软件映射时间：{device_usable_count-host_valid_count} 行缺少/未通过本电脑校时状态；不能据此声称与本电脑精确同步。")
    else:
        timestamp_column, unit = "timestamp_s", "s"
        clock_source = "manual_monotonic_anchor"
        semantics = "主机单调时钟，经用户指定锚点映射到 Unix 时间"
        if timestamp_column not in columns:
            raise GloveClockError("文件没有可用时间源")
        if anchor_unix_us is None:
            raise GloveClockError("此文件仅含 timestamp_s 主机单调时间，不能直接与视频 Unix 时间对齐；请为某一手套帧指定 Unix 时间锚点。", needs_anchor=True)
        if not 0 <= anchor_sample_index < len(rows):
            raise GloveClockError("锚点帧序号超出 CSV 行范围")
        try:
            monotonic_anchor = timestamp_to_us(rows[anchor_sample_index][timestamp_column], "s")
        except (ValueError, TypeError):
            raise GloveClockError("所选锚点帧没有有效单调时间")
        warnings.append("手套单调时间已按用户指定锚点映射；常量锚点不校正时钟漂移。")

    groups: dict[str, list[tuple[int, dict[str, Any], str]]] = {}
    skipped = 0
    rounding = False
    for original_index, row in enumerate(rows):
        if selected_clock == "device" and not _device_usable(row):
            skipped += 1
            continue
        try:
            value = row.get(timestamp_column)
            if selected_clock in ("device", "host") and not _positive_decimal(value):
                raise ValueError("不可用时间戳")
            timestamp = timestamp_to_us(value, unit)
            if selected_clock == "monotonic":
                timestamp = int(anchor_unix_us) + timestamp - monotonic_anchor
            if unit == "ns" and Decimal(str(value)) % 1000:
                rounding = True
        except (ValueError, TypeError, InvalidOperation):
            skipped += 1
            continue
        hand = str(row.get("handedness") or "")
        sample_id = str(row.get("frame_number") or original_index + 1)
        groups.setdefault(hand, []).append((timestamp, row, sample_id))
    if not groups:
        raise GloveClockError("选定时间源没有有效设备帧")
    if skipped:
        warnings.append(f"跳过 {skipped} 行无效或缺失的选定时间戳；没有用其他时钟逐帧补齐。")
    if rounding:
        warnings.append("原始纳秒整数保留在数据行中，公共播放轴精确到微秒，不足 1 μs 使用半偶舍入。")
    if any(str(row.get("simulation", "0")) == "1" for row in rows):
        warnings.append("此 CSV 含 simulation=1 模拟数据。")
    tracks: list[Track] = []
    sorted_rows = 0
    for hand, entries in groups.items():
        unsorted = any(a[0] > b[0] for a, b in zip(entries, entries[1:]))
        if unsorted:
            sorted_rows += len(entries)
            entries.sort(key=lambda entry: entry[0])
        times = [entry[0] for entry in entries]
        track_rows = [entry[1] for entry in entries]
        sample_ids = [entry[2] for entry in entries]
        metadata = {"glovestudio": True, "timestamp_column": timestamp_column, "unit": unit,
                    "timestamp_source": selected_clock, "clock_source": clock_source,
                    "time_semantics": semantics, "handedness": hand,
                    "device_usable_rows": device_usable_count, "host_sync_valid_rows": host_valid_count,
                    "original_row_count": len(rows), "sorted": unsorted,
                    "simulation": any(str(row.get("simulation", "0")) == "1" for row in track_rows),
                    "channel_mapping": "CSV 已应用实时输入映射，播放器保持文件顺序",
                    "anchor_unix_us": anchor_unix_us if selected_clock == "monotonic" else None,
                    "anchor_sample_index": anchor_sample_index if selected_clock == "monotonic" else None}
        metadata.update(
            playback_only=selected_clock == 'host',
            host_receive_available_rows=receive_rows,
            host_receive_usable_whole_file=have_receive,
            host_receive_reliable_rows=sum(row.get('host_receive_reliable') == '1' for row in track_rows),
            host_receive_unreliable_rows=sum(row.get('host_receive_reliable') == '0' for row in track_rows),
            host_receive_unknown_reliability_rows=sum(row.get('host_receive_reliable') not in ('0', '1') for row in track_rows),
            host_receive_clock_jumped_rows=sum(row.get('host_receive_clock_jumped') == '1' for row in track_rows),
            host_receive_clock_ids=sorted({row['host_receive_clock_id'] for row in track_rows if row.get('host_receive_clock_id')}),
            device_time_quality_counts=dict(Counter(row.get('device_time_quality', '') for row in track_rows)))
        label = f"{path.stem} · {_hand_label(hand)}"
        tracks.append(Track(label + " · 手背12路", times, track_rows, sample_ids,
                            str(path.resolve()), "glove_back", metadata=dict(metadata), value_columns=list(BACK_CHANNELS)))
        palm_metadata = dict(metadata, grid_shape=[15, 14], grid_order="palm_i=T(i//14+1)/CH(i%14)")
        tracks.append(Track(label + " · 掌心210路", times, track_rows, sample_ids,
                            str(path.resolve()), "glove_palm", metadata=palm_metadata, value_columns=list(PALM_CHANNELS)))
    if sorted_rows:
        warnings.append(f"检测到时间倒退，已对 {sorted_rows} 行稳定排序；原始 frame_number 保留。")
    return CSVLoadResult(tracks, timestamp_column, unit, skipped, sorted_rows, warnings)
