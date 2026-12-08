"""Recording-scoped glove clock summaries, without replacing strict acceptance.

The point observations and their conditional intervals are useful even when
short ADJUST-pending periods prevent complete frame coverage.  They remain
clock observations, not measured sample errors or an accuracy certificate.
"""
from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path

from clock_evidence import GLOVE_SCHEMA, _wire_check, integer, relative_hands, stats_ns


def _range(recording, scope=None):
    if scope is not None:
        return scope.get('start_unix_ns'), scope.get('end_unix_ns')
    host = recording.get('host_receive') or {}
    return host.get('start_unix_ns'), host.get('end_unix_ns')


def _recording_scope(recording):
    """Bound association by reliable, confirmed rows without repairing bad rows.

    CSV summary ranges include unreliable receive stamps. Re-reading only their
    exact owner fields prevents a bad first/last row from extending the scope.
    Synthetic/old in-memory reports with all stamps reliable can use their
    already-verified summary when the original CSV is unavailable.
    """
    host = recording.get('host_receive') or {}
    flags = host.get('flags') or {}
    empty = dict(start_unix_ns=None, end_unix_ns=None, mapping_keys=[], rows=0)
    if not recording.get('connection_id') or not recording.get('device_quality_usable_rows'):
        return empty
    path = Path(recording.get('path') or '')
    if not path.is_file():
        if (flags.get('reliable', 0) == recording.get('rows') and not flags.get('unreliable') and
                not flags.get('missing')):
            start, end = _range(recording)
            return dict(start_unix_ns=start, end_unix_ns=end,
                        mapping_keys=recording.get('mapping_keys') or [], rows=recording.get('rows', 0))
        return empty
    times, keys = [], set()
    try:
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                try:
                    if (integer(row.get('handedness')) != recording['handedness'] or
                            row.get('simulation') == '1' or integer(row.get('device_timestamp_ns')) <= 0 or
                            row.get('device_time_quality') != '1' or row.get('host_receive_reliable') != '1' or
                            row.get('host_receive_clock_jumped') != '0' or
                            row.get('clock_evidence_id') != recording['connection_id']):
                        continue
                    state = json.loads(row.get('host_time_sync_json') or '{}')
                    if not isinstance(state, dict) or state.get('valid') is not True:
                        continue
                    key = (integer(state.get('session')), integer(state.get('revision')))
                    at = integer(row.get('host_receive_utc_ns'))
                    if at <= 0 or list(key) not in recording.get('mapping_keys', []):
                        continue
                    times.append(at)
                    keys.add(key)
                except (ValueError, TypeError, KeyError):
                    continue
    except (OSError, UnicodeError):
        return empty
    return (dict(start_unix_ns=min(times), end_unix_ns=max(times),
                 mapping_keys=[list(key) for key in sorted(keys)], rows=len(times)) if times else empty)


def _usable_recording(recording, scope=None):
    """A bounded receive window must belong to real, usable device samples."""
    scope = _recording_scope(recording) if scope is None else scope
    start, end = _range(recording, scope)
    host = recording.get('host_receive') or {}
    flags = host.get('flags') or {}
    return bool(recording.get('connection_id') and recording.get('rows') and
                recording.get('device_quality_usable_rows') and scope.get('mapping_keys') and
                start is not None and end is not None and start <= end and
                not recording.get('backwards_in_original_order') and
                not recording.get('simulation_rows') and not host.get('backwards') and
                scope.get('rows', 0) > 0 and not flags.get('clock_jumped'))


def _matches(observation, recording, scope=None):
    scope = _recording_scope(recording) if scope is None else scope
    start, end = _range(recording, scope)
    return bool(_usable_recording(recording, scope) and
                observation.get('connection_id') == recording.get('connection_id') and
                [observation.get('session'), observation.get('revision')] in scope.get('mapping_keys', []) and
                start <= observation.get('at_unix_ns', -1) <= end)


def _identity(observation):
    return observation.get('source'), observation.get('line')


def _uncertainty(observations):
    intervals = [o for o in observations if o.get('interval_available') and
                 all(k in o for k in ('lower_ns', 'upper_ns', 'half_width_ns'))]
    widths = [o['half_width_ns'] for o in intervals]
    return dict(count=len(intervals),
                half_width_min_us=min(widths)/1000 if widths else None,
                half_width_max_us=max(widths)/1000 if widths else None,
                envelope_max_us=max((max(abs(o['lower_ns']), abs(o['upper_ns']))/1000
                                    for o in intervals), default=None),
                intervals_containing_zero=sum(o['lower_ns'] <= 0 <= o['upper_ns'] for o in intervals))


def _adjustment_acks(report, hand, recordings):
    """Count validated successes; never infer that every pending row is covered."""
    successes = []
    seen = set()
    for source in report.get('sources', []):
        if source.get('schema') != GLOVE_SCHEMA or not source.get('complete'):
            continue
        rows = source.get('raw_records') or []
        packets = {}
        for row in rows:
            kind = row.get('type', row.get('event'))
            if kind not in ('request', 'reply'):
                continue
            key = row.get('connection_id'), row.get('request_id', (row.get('reply') or {}).get('request_id'))
            value = row.get('request_hex' if kind == 'request' else 'response_hex', row.get('raw_hex'))
            if value:
                packets.setdefault(key, {})[kind] = value
        for row in rows:
            if row.get('type', row.get('event')) != 'exchange' or row.get('operation') != 8:
                continue
            reply = row.get('reply') or {}
            if reply.get('side') != hand or reply.get('result') != 0 or reply.get('quality') != 1:
                continue
            key = row.get('connection_id'), row.get('request_id')
            if (source['path'], key) in seen:
                continue
            try:
                wire = _wire_check(row, packets)
                if wire['raw_wire_missing']:
                    continue
                request = bytes.fromhex(packets[key]['request'])
                expected = int.from_bytes(request[52:56], 'little')
                if integer(reply['revision']) != expected+1:
                    continue
                at = integer(reply['received']['unix_ns'])
                if not any(r.get('connection_id') == key[0] and
                           (integer(reply['session']), expected) in
                           {tuple(k) for k in r.get('mapping_keys', [])} and
                           _range(r)[0] is not None and _range(r)[0] <= at <= _range(r)[1]
                           for r in recordings):
                    continue
                successes.append(dict(source=source['path'], request_id=row['request_id'],
                                      session=reply['session'], old_revision=expected,
                                      revision=reply['revision'], at_unix_ns=at,
                                      raw_wire_checked=True))
                seen.add((source['path'], key))
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
    return successes


def _point_summary(report, hand, scopes):
    name = {1:'左手', 2:'右手'}[hand]
    device = {1:'left', 2:'right'}[hand]
    recordings = [r for r in report.get('recordings', []) if r.get('handedness') == hand]
    complete = {s['path'] for s in report.get('sources', []) if s.get('complete')}
    observations = [o for o in report.get('observations', [])
                    if o.get('source_kind') == 'glove' and o.get('device') == device and
                    o.get('valid') and o.get('recording_eligible', True) and o.get('source') in complete and
                    o.get('phase') in ('tracking', 'stream') and
                    any(_matches(o, r, scopes[id(r)]) for r in recordings)]
    totals = Counter()
    states = Counter()
    for r in recordings:
        for key in ('rows', 'positive_device_timestamp_rows', 'device_quality_usable_rows',
                    'host_sync_valid_rows', 'rows_inside_clock_observation_window'):
            totals[key] += r.get(key, 0)
        states.update(r.get('host_sync_state_counts') or {})
    total = totals['rows']
    positive, quality = totals['positive_device_timestamp_rows'], totals['device_quality_usable_rows']
    confirmed, covered = totals['host_sync_valid_rows'], totals['rows_inside_clock_observation_window']
    raw_count = sum(not o.get('raw_wire_missing') and
                    set(o.get('raw_wire_checked', [])) >= {'request', 'reply'} for o in observations)
    reasons = ['偏差符号为手套时钟减电脑 UTC；统计只含本手录制接收窗口内、同连接及会话/修订的有效观测。',
               '往返区间是有假设的软件模型；不是逐帧物理采样误差保证，未独立认证同步精度。']
    if not recordings:
        reasons.append('没有加载此手的采集 CSV；历史日志不能代替本次录制证据。')
    elif not positive or not quality:
        reasons.append(f'非零设备时间 {positive}/{total}，质量1 {quality}/{total}；不能用电脑写入/接收时间补造采样时间。')
    if total and covered != total:
        reasons.append(f'同会话/修订的双观测窗口覆盖 {covered}/{total} 帧；未覆盖处不外推误差。')
    if total and quality != total:
        reasons.append(f'设备时间质量1仅 {quality}/{total} 帧；观测统计不证明其他帧有效。')
    if not observations:
        reasons.append('没有可关联到本次录制的完整来源有效验时观测，误差无法估计。')
    if any(not _usable_recording(r, scopes[id(r)]) for r in recordings):
        reasons.append('部分采集缺少可靠接收窗口/有效设备映射，或存在时钟倒退、跳变、模拟行；这些记录不能提供验时关联。')
    unreliable = sum((r.get('host_receive') or {}).get('flags', {}).get('unreliable', 0) for r in recordings)
    missing = sum((r.get('host_receive') or {}).get('flags', {}).get('missing', 0) for r in recordings)
    if unreliable or missing:
        reasons.append(f'电脑接收打点不可靠 {unreliable} 行、缺失 {missing} 行；这些行不提供关联边界，'
                       '同期测量仅关联到其余可靠且已确认映射的行范围，不将坏行改为有效。')
    if observations and raw_count != len(observations):
        reasons.append(f'仅 {raw_count}/{len(observations)} 条观测具备且通过请求/应答原始包校验；其余只复算解码时间字段。')
    acks = _adjustment_acks(report, hand, recordings)
    if states['pending']:
        reasons.append(f'{states["pending"]} 帧为上位机调时待确认 pending，保留原始无效状态；不能仅凭 pending 认定设备失步。'
                       f'本录制窗口检出 {len(acks)} 笔通过原始包校验的成功 ADJUST 确认；未据此将所有 pending 帧改为有效。')
    if observations:
        if raw_count != len(observations):
            state, status = '有同期解码字段观测（缺原始包）', 'decoded_observations'
        elif covered == total and confirmed == total and quality == total and not (unreliable or missing):
            state, status = '有同期软件验时证据', 'software_evidence'
        else:
            state, status = '有同期软件验时证据（部分覆盖）', 'partial_software_evidence'
        if len(observations) < 2:
            state, status = '仅一条同期软件观测', 'partial_software_evidence'
            reasons.append('单条观测不能证明持续跟踪或建立持续覆盖。')
    else:
        state, status = '无法判断', 'unverifiable'
    window_values = [_range(r, scopes[id(r)]) for r in recordings if _range(r, scopes[id(r)])[0] is not None]
    return dict(comparison=name+'与电脑', state=state, status=status,
                scope='本手录制期间的时钟观测',
                offset_stats=stats_ns([o['offset_ns'] for o in observations]),
                uncertainty=_uncertainty(observations),
                coverage_text=f'非零 {positive}/{total}；质量1 {quality}/{total}；主机确认 {confirmed}/{total}；'
                              f'窗口覆盖 {covered}/{total}；接收存疑 {unreliable+missing}；同期观测 {len(observations)}（原始包 {raw_count}）',
                reasons=reasons, observations=observations, recordings=recordings,
                reliable_row_scope=[dict(path=r.get('path'), **scopes[id(r)]) for r in recordings],
                pending_rows=states['pending'], adjustment_acks=acks,
                recording_start_unix_ns=min((a for a,b in window_values), default=None),
                recording_end_unix_ns=max((b for a,b in window_values), default=None),
                physical_accuracy_certified=False)


def glove_summary(report: dict) -> list[dict]:
    """Build three recording-scoped rows; never promote historical points.

    ``offset_stats`` are microseconds (``clock_evidence.stats_ns`` convention).
    The observations retain original integer nanoseconds for reproducibility.
    """
    if not report.get('recordings') and not any(o.get('source_kind') == 'glove'
                                                for o in report.get('observations', [])):
        return []
    scopes = {id(r): _recording_scope(r) for r in report.get('recordings', [])}
    hands = [_point_summary(report, hand, scopes) for hand in (1, 2)]
    overlaps = []
    for left in hands[0]['recordings']:
        for right in hands[1]['recordings']:
            if not _usable_recording(left, scopes[id(left)]) or not _usable_recording(right, scopes[id(right)]):
                continue
            if left['connection_id'] != right['connection_id']:
                continue
            la, lb = _range(left, scopes[id(left)])
            ra, rb = _range(right, scopes[id(right)])
            start, end = max(la, ra), min(lb, rb)
            if start <= end:
                overlaps.append((start, end, left['connection_id']))
    accepted = {_identity(o) for h in hands for o in h['observations']}
    # Feed all original-order glove events to the existing barrier-aware pairer.
    # Rejected/other-revision events become explicit barriers rather than being
    # removed: otherwise a valid pair could accidentally bridge a failed epoch.
    scoped = []
    for observation in report.get('observations', []):
        if observation.get('source_kind') != 'glove':
            continue
        in_overlap = any(start <= observation.get('at_unix_ns', -1) <= end and
                         observation.get('connection_id') == connection
                         for start, end, connection in overlaps)
        if _identity(observation) in accepted and in_overlap:
            scoped.append(observation)
        else:
            scoped.append(dict(observation, valid=False))
    relative = relative_hands(scoped)
    pairs = relative['pairs']
    accepted_pair_keys = {(p['source'], p['left_line']) for p in pairs} | {
                          (p['source'], p['right_line']) for p in pairs}
    pair_observations = [o for o in scoped if o.get('valid') and _identity(o) in accepted_pair_keys]
    raw_count = sum(set(o.get('raw_wire_checked', [])) >= {'request', 'reply'} and
                    not o.get('raw_wire_missing') for o in pair_observations)
    reasons = [relative['note'],
               '只使用两手录制接收窗口的交集；各自与电脑比较仍使用各自完整窗口，不丢弃边界处离群观测。',
               '锚点对可能复用相邻观测，不能当作独立统计样本；不是逐帧物理同步误差保证。']
    if not pairs:
        reasons.append('缺少录制重叠区间内同接收器的有效公共 BLE 锚点对；不能用相同行号或最近采样帧差代替。')
    full = all(h['status'] == 'software_evidence' for h in hands)
    if not pairs:
        state, status = '无法判断', 'unverifiable'
    elif raw_count != len(pair_observations):
        state, status = '有同期相对解码观测（缺原始包）', 'decoded_observations'
        reasons.append('部分锚点缺少请求/应答原始包，只能复算解码字段。')
    elif full:
        state, status = '有同期软件相对验时证据', 'software_evidence'
    else:
        state, status = '有同期软件相对验时证据（部分覆盖）', 'partial_software_evidence'
    uncertainty = dict(count=len(pairs),
        anchor_uncertainty_sum_min_us=min((p['anchor_uncertainty_sum_ns']/1000 for p in pairs), default=None),
        anchor_uncertainty_sum_max_us=max((p['anchor_uncertainty_sum_ns']/1000 for p in pairs), default=None),
        event_gap_min_ms=min((p['event_gap_ns']/1e6 for p in pairs), default=None),
        event_gap_max_ms=max((p['event_gap_ns']/1e6 for p in pairs), default=None))
    relative_row = dict(comparison='左手与右手', state=state, status=status,
                        scope='本次双手录制重叠期间的相邻 BLE 锚点观测',
                        offset_stats=relative['offset'], uncertainty=uncertainty,
                        coverage_text=f'录制交集内相邻公共 BLE 锚点对 {len(pairs)}；非同时事件，间隔内漂移未约束',
                        reasons=reasons, observations=pair_observations, pairs=pairs,
                        physical_accuracy_certified=False)
    return [*hands, relative_row]
