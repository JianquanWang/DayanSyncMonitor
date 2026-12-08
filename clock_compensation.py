"""Offline piecewise correction from SDK SET-time verification logs.

``clock_error_us`` is device minus host, hence correction is its NEGATIVE.
Each error is an estimate observed after that SET. Hold it only until the next
SET in the same run; interpolation across SETs or extrapolation after the final
probe would invent an unmeasured clock model. Original recording values never
change. These corrections do not establish physical exposure accuracy.
"""
from __future__ import annotations

import json
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Iterable


def _decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f'{name} 必须是有限数值')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f'{name} 必须是有限数值') from exc
    if not result.is_finite():
        raise ValueError(f'{name} 必须是有限数值')
    return result


def _positive_int(value: Any, name: str) -> int:
    number = _decimal(value, name)
    if number <= 0 or number != number.to_integral_value():
        raise ValueError(f'{name} 必须是正整数')
    return int(number)


def _percentile(values: list[Decimal], p: Decimal) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    at = Decimal(len(ordered)-1) * p
    lo = int(at)
    hi = min(lo+1, len(ordered)-1)
    return ordered[lo] + (ordered[hi]-ordered[lo]) * (at-lo)


@dataclass(frozen=True)
class SyncProbe:
    write_us: int
    error_us: Decimal
    index: int
    healthy: bool
    line: int
    read_rtt_us: Decimal
    session_id: int

    @property
    def correction_us(self) -> int:
        """Round the signed additive correction to the playback's integer µs."""
        return int((-self.error_us).to_integral_value(rounding=ROUND_HALF_EVEN))


@dataclass(frozen=True)
class CorrectionDecision:
    applied: bool
    correction_us: int = 0
    error_us: Decimal | None = None
    probe_index: int | None = None
    reason: str = ''
    probe: SyncProbe | None = None


@dataclass(frozen=True)
class SyncRun:
    session_id: int
    probes: tuple[SyncProbe, ...]
    _writes: tuple[int, ...] = field(init=False, repr=False)
    cadence_us: Decimal | None = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, '_writes', tuple(p.write_us for p in self.probes))
        deltas = [Decimal(b.write_us-a.write_us) for a, b in zip(self.probes, self.probes[1:])]
        if any(delta <= 0 for delta in deltas):
            raise ValueError('同一运行的写时目标必须严格递增')
        object.__setattr__(self, 'cadence_us', _percentile(deltas, Decimal('.5')))

    @property
    def label(self) -> str:
        return f'第 {self.session_id} 次运行 · {len(self.probes)} 次校时'

    @property
    def bounds_us(self) -> tuple[int, int] | None:
        return (self._writes[0], self._writes[-1]) if self._writes else None

    def evaluate(self, raw_us: int) -> CorrectionDecision:
        """Use a post-write estimate on [this SET target, next SET target)."""
        if not self._writes:
            return CorrectionDecision(False, reason='该运行没有校时记录')
        at = bisect_right(self._writes, int(raw_us)) - 1
        if at < 0:
            return CorrectionDecision(False, reason='早于该运行首条校时记录')
        probe = self.probes[at]
        detail = dict(error_us=probe.error_us, probe_index=probe.index, probe=probe)
        if at >= len(self.probes)-1:
            return CorrectionDecision(False, reason='最后一条校时记录之后不外推', **detail)
        if self.probes[at+1].index != probe.index+1:
            return CorrectionDecision(False, reason='校时记录序号不连续，区段内可能有未记录的写时', **detail)
        if not probe.healthy:
            return CorrectionDecision(False, reason='该校时区段 mapper_healthy=false', **detail)
        gap = self._writes[at+1]-probe.write_us
        if self.cadence_us is None or Decimal(gap) > self.cadence_us * Decimal('2.5'):
            return CorrectionDecision(False, reason='校时日志间隔超过该运行中位周期的 2.5 倍', **detail)
        return CorrectionDecision(True, correction_us=probe.correction_us,
                                  reason='同一校时区段内保持写后估计', **detail)

    def coverage(self, timestamps: Iterable[int]) -> dict[str, Any]:
        total = covered = 0
        reasons: Counter[str] = Counter()
        for stamp in timestamps:
            total += 1
            decision = self.evaluate(stamp)
            if decision.applied:
                covered += 1
            else:
                reasons[decision.reason] += 1
        return {'total': total, 'covered': covered, 'uncovered': total-covered,
                'reasons': dict(reasons)}

    def build_corrections(self, timestamps: Iterable[int]) -> list[int]:
        corrections = []
        reasons: Counter[str] = Counter()
        for stamp in timestamps:
            decision = self.evaluate(stamp)
            corrections.append(decision.correction_us)
            if not decision.applied:
                reasons[decision.reason] += 1
        if reasons:
            counts = '；'.join(f'{reason}：{count} 帧' for reason, count in reasons.items())
            raise ValueError(f'日志无法覆盖 {sum(reasons.values())}/{len(corrections)} 个播放时间戳；{counts}')
        return corrections

    def summary(self, start_us: int | None = None, end_us: int | None = None) -> dict[str, Any]:
        """Stats of probes whose SET target is in the inclusive selected window.

        All selected probes are retained, including unhealthy ones; UI should
        show unhealthy_count and use coverage separately to authorize correction.
        Only small offsets become floats here; epoch timestamps remain integers.
        """
        selected = [p for p in self.probes if (start_us is None or p.write_us >= start_us)
                    and (end_us is None or p.write_us <= end_us)]
        errors = [p.error_us for p in selected]
        absolute = [abs(e) for e in errors]
        result: dict[str, Any] = {'count': len(selected), 'unhealthy_count': sum(not p.healthy for p in selected),
            'error_min_us': None, 'error_max_us': None, 'mae_us': None,
            'p95_abs_us': None, 'max_abs_us': None, 'within_500_count': 0}
        if errors:
            result.update(error_min_us=float(min(errors)), error_max_us=float(max(errors)),
                          mae_us=float(sum(absolute)/len(absolute)),
                          p95_abs_us=float(_percentile(absolute, Decimal('.95'))),
                          max_abs_us=float(max(absolute)),
                          within_500_count=sum(e <= 500 for e in absolute))
        return result


@dataclass(frozen=True)
class SyncLog:
    path: Path
    sessions: list[SyncRun]

    @classmethod
    def load(cls, path: str | Path) -> 'SyncLog':
        path = Path(path)
        data = path.read_bytes()
        try:
            # PowerShell 5 redirection commonly emits UTF-16 with a BOM.
            text = data.decode('utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
        except UnicodeError as exc:
            raise ValueError('sync 日志编码无效；请使用 UTF-8 或带 BOM 的 UTF-16') from exc
        records = _records(text)
        runs: list[SyncRun] = []
        probes: list[SyncProbe] = []
        session_id = 1
        for line, raw in records:
            try:
                if not isinstance(raw, dict):
                    raise ValueError('校时记录必须是 JSON 对象')
                missing = {'index', 'written_system_time_us', 'clock_error_us', 'read_rtt_us', 'mapper_healthy'} - raw.keys()
                if missing:
                    raise ValueError('缺少字段：' + ', '.join(sorted(missing)))
                index = _positive_int(raw['index'], 'index')
                written = _positive_int(raw['written_system_time_us'], 'written_system_time_us')
                error = _decimal(raw['clock_error_us'], 'clock_error_us')
                rtt = _decimal(raw['read_rtt_us'], 'read_rtt_us')
                if rtt <= 0:
                    raise ValueError('read_rtt_us 必须为正数')
                healthy = raw['mapper_healthy']
                if not isinstance(healthy, bool):
                    raise ValueError('mapper_healthy 必须是 JSON true/false')
                if 'payload_hex' in raw:
                    try:
                        payload = bytes.fromhex(raw['payload_hex'])
                    except (ValueError, TypeError) as exc:
                        raise ValueError('payload_hex 无效') from exc
                    if len(payload) != 16 or int.from_bytes(payload[:8], 'little') != written:
                        raise ValueError('payload_hex 与 written_system_time_us 不一致')
                if probes and (index <= probes[-1].index or written <= probes[-1].write_us):
                    runs.append(SyncRun(session_id, tuple(probes)))
                    probes = []
                    session_id += 1
                probes.append(SyncProbe(written, error, index, healthy, line, rtt, session_id))
            except ValueError as exc:
                raise ValueError(f'sync 日志第 {line} 行/条记录：{exc}') from exc
        if probes:
            runs.append(SyncRun(session_id, tuple(probes)))
        if not runs:
            raise ValueError('sync 日志没有校时记录')
        return cls(path.resolve(), runs)


def _records(text: str) -> list[tuple[int, Any]]:
    def loads(value: str):
        return json.loads(value, parse_float=Decimal,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f'非有限 JSON 数值：{value}')))
    try:
        document = loads(text)
    except (json.JSONDecodeError, ValueError):
        records = []
        for line, value in enumerate(text.splitlines(), 1):
            if not value.strip():
                continue
            try:
                records.append((line, loads(value)))
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f'sync 日志第 {line} 行不是有效 JSON：{exc}') from exc
        return records
    if isinstance(document, list):
        return list(enumerate(document, 1))
    if isinstance(document, dict):
        if isinstance(document.get('loop'), dict) and isinstance(document['loop'].get('records'), list):
            return list(enumerate(document['loop']['records'], 1))
        if isinstance(document.get('records'), list):
            return list(enumerate(document['records'], 1))
        if 'written_system_time_us' in document:
            return [(1, document)]
    raise ValueError('不是受支持的 SDK sync JSONL 或 loop.records 报告')
