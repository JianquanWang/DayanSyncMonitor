"""Offline, integer-first inspection of clock evidence; opens no device.

Intervals below are conditional software models. They do not certify sensor
sampling or camera exposure against an independent physical clock.
"""
from __future__ import annotations

import argparse
from binascii import crc_hqx
from collections import Counter
import csv
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from statistics import mean
import struct
from typing import Any, Callable

GLOVE_SCHEMA = 'glovestudio.clock_evidence.v1'
PACKAGE_SCHEMA = 'glovestudio.sync_recording.v1'
CAMERA_SCHEMA = 'zxcz.clock_evidence'
VERDICT = '软件时钟证据检验；物理采样/曝光精度未独立验收'


def integer(value: Any) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError('时间字段需要精确整数，不能使用浮点数或布尔值')
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip() and value.strip().lstrip('-').isdigit():
        return int(value)
    raise ValueError(f'无效整数：{value!r}')


def file_hash(path: Path) -> str:
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def stats_ns(values: list[int]) -> dict:
    if not values:
        return {'count': 0}
    absolute = sorted(abs(x) for x in values)
    percentile = lambda p: absolute[min(len(absolute)-1, (len(absolute)*p+99)//100-1)] / 1000
    return dict(count=len(values), mean_us=mean(values)/1000,
                mean_absolute_us=mean(absolute)/1000, p95_absolute_us=percentile(95),
                p99_absolute_us=percentile(99), maximum_absolute_us=absolute[-1]/1000,
                minimum_us=min(values)/1000, maximum_us=max(values)/1000)


def read_records(path: Path) -> list[dict]:
    raw = path.read_bytes()
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    text = raw.decode(encoding)
    try:
        value = json.loads(text, parse_float=Decimal)
        if isinstance(value, dict) and isinstance(value.get('loop'), dict):
            value = value['loop'].get('records', [])
        if not isinstance(value, list):
            value = [value]
        return [dict(row, _line=i+1) if isinstance(row, dict) else
                {'type': 'parse_error', 'error': '记录不是JSON对象', '_line': i+1}
                for i, row in enumerate(value)]
    except json.JSONDecodeError:
        records = []
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, parse_float=Decimal)
                if not isinstance(row, dict):
                    raise ValueError('记录不是JSON对象')
                records.append(dict(row, _line=number))
            except (json.JSONDecodeError, ValueError) as exc:
                records.append({'type': 'parse_error', 'error': str(exc), '_line': number, 'raw_text': line})
        return records


def safe_member(manifest: Path, filename: str) -> Path:
    relative = Path(filename)
    candidate = (manifest.parent/relative).resolve()
    if relative.is_absolute() or not candidate.is_relative_to(manifest.parent.resolve()):
        raise ValueError(f'数据包路径必须位于清单目录内：{filename}')
    if not candidate.is_file():
        raise ValueError(f'数据包文件不存在：{filename}')
    return candidate


def load_package(path: str | Path) -> dict:
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if data.get('schema') != PACKAGE_SCHEMA:
        raise ValueError('不是 GloveStudio 同步录制数据包清单')
    recordings, evidence = [], []
    for key, result in [('glove_recordings', recordings), ('clock_evidence', evidence)]:
        for item in data.get(key, []):
            if not isinstance(item, dict) or not item.get('file'):
                raise ValueError(f'{key} 缺少 file')
            member = safe_member(path, item['file'])
            expected = item.get('sha256')
            if expected and file_hash(member).lower() != str(expected).lower():
                raise ValueError(f'文件哈希与清单不一致：{member.name}')
            if key == 'glove_recordings' and integer(item.get('handedness')) not in (1, 2):
                raise ValueError('录制清单必须明确左手1或右手2')
            result.append(dict(item, path=member))
    if not recordings:
        raise ValueError('数据包没有 glove_recordings')
    return dict(manifest=path, manifest_path=str(path), raw=data, recordings=recordings, evidence=evidence,
                clock_paths=[str(item['path']) for item in evidence])


def _stamp(value: dict) -> tuple[int, int, int, int]:
    if not isinstance(value, dict) or value.get('reliable') is not True or value.get('jumped'):
        raise ValueError('电脑打点无效、缺少可靠性标记或发生时钟跳变')
    utc, mono = integer(value['unix_ns']), integer(value['mono_ns'])
    span, gap = integer(value.get('span_ns', 0)), integer(value.get('io_gap_ns', 0))
    if not (0 <= span <= 100_000 and 0 <= gap <= 250_000):
        raise ValueError('电脑打点跨度/调度间隔超过模型门限')
    return utc, mono, span, gap


def glove_measurement(row: dict) -> dict:
    """Recompute C6 application/anchor observations without GloveStudio imports."""
    sent, reply = row['sent'], row['reply']
    u1, m1, s1, g1 = _stamp(sent)
    u4, m4, s4, g4 = _stamp(reply['received'])
    op = integer(reply['operation'])
    if op not in (1, 7) or op != integer(row['operation']):
        raise ValueError('不是受支持的 C6 验时操作')
    if integer(reply['result']) != 0 or integer(reply['protocol']) != 2:
        raise ValueError('固件返回失败或不是protocol2')
    if integer(reply['session']) <= 0:
        raise ValueError('缺少有效校时会话')
    if integer(reply['side']) not in (1, 2) or integer(reply['quality']) != 1:
        raise ValueError('手别不明确或设备时间质量不是1')
    if integer(reply['request_id']) != integer(row['request_id']) or integer(reply['echo_ns']) != u1:
        raise ValueError('请求序号/回显与电脑发送打点不一致')
    elapsed = m4-m1
    if not 0 <= elapsed <= 1_000_000_000 or abs((u4-u1)-elapsed) > 500_000:
        raise ValueError('交换超时、单调时钟倒退或电脑UTC关联跳变')
    guards = s1+s4+g1+g4
    anchor = reply.get('anchor')
    if op == 7:
        if not isinstance(anchor, dict) or not integer(reply.get('capabilities', 0)) & 2:
            raise ValueError('缺少公共BLE事件锚点')
        rx, tx = integer(anchor['usb_rx_ns']), integer(anchor['usb_tx_ns'])
        local, dongle = integer(anchor['glove_local_ns']), integer(anchor['dongle_local_ns'])
        utc, uncertainty = integer(anchor['glove_unix_ns']), integer(anchor['uncertainty_ns'])
        if (rx <= 0 or tx < rx or min(local, dongle, utc) <= 0 or
                not 0 < uncertainty <= 500_000 or abs(dongle-rx) > 500_000_000):
            raise ValueError('BLE事件锚点不完整、过期或不确定度超限')
        delay = elapsed-(tx-rx)
        pc_anchor = (u1+u4)//2+dongle-(rx+tx)//2
        offset = utc-pc_anchor
        half = delay//2+uncertainty+guards
        extras = dict(glove_local_ns=local, dongle_local_ns=dongle,
                      glove_unix_ns=utc, anchor_uncertainty_ns=uncertainty, method='ble_anchor')
    else:
        rx, tx = integer(reply['rx_local_ns']), integer(reply['tx_local_ns'])
        if tx < rx:
            raise ValueError('设备本地时钟倒退')
        local_elapsed = tx-rx
        rate = integer(reply.get('rate_tenths_ppm', 0)) if integer(reply.get('capabilities', 0)) & 1 else 0
        if abs(rate) > 2000:
            raise ValueError('设备速率校正超出200ppm范围')
        product = local_elapsed*rate
        correction = abs(product)//10_000_000
        processing = local_elapsed+(-correction if product < 0 else correction)
        delay = elapsed-processing
        r2, r3 = integer(reply['rx_unix_ns']), integer(reply['tx_unix_ns'])
        if min(r2, r3) <= 0 or r3 < r2:
            raise ValueError('缺少已映射的设备UTC时间或UTC倒退')
        offset = ((r2-u1)+(r3-u4))//2
        half = delay//2+guards
        extras = dict(method='application')
    if delay < 0:
        raise ValueError('往返耗时小于设备处理时间')
    sample = row.get('sample')
    recompute_matches = None
    if isinstance(sample, dict) and sample.get('offset_ns') is not None:
        recompute_matches = abs(offset-integer(sample['offset_ns'])) <= 1
    return dict(at_unix_ns=u4, offset_ns=offset, lower_ns=offset-half, upper_ns=offset+half,
                half_width_ns=half, rtt_ns=delay, full_rtt_ns=elapsed,
                producer_sample_matches=recompute_matches, **extras)


def _camera_wire(row: dict) -> dict:
    checked = []
    header = struct.Struct('<2sBBHBBHHHHI')
    for name in ('request', 'response'):
        value = row.get('raw_'+name+'_hex', row.get(name+'_hex'))
        if row.get('raw_'+name+'_hex') is not None and row.get(name+'_hex') is not None and row['raw_'+name+'_hex'] != row[name+'_hex']:
            raise ValueError('相机原始包别名字段矛盾')
        if not value:
            continue
        wire = bytes.fromhex(value)
        if len(wire) != 60:
            raise ValueError('相机原始XU包必须为60字节')
        magic, version, opcode, obj, target, flags, rid, status, session, size, offset = header.unpack_from(wire)
        if (magic, version, opcode, obj, target, flags, rid, status, session, offset) != (
                b'XU', 1, 10, 13, 0, 0 if name == 'request' else 1,
                integer(row['request_id']), 0, 0, 0):
            raise ValueError('相机原始XU帧头/请求序号不一致')
        if not 0 <= size <= 40 or any(wire[20+size:]) or (name == 'request' and size != 0):
            raise ValueError('相机原始XU长度或padding无效')
        if name == 'response':
            payload, fields, pos = wire[20:20+size], {}, 0
            while pos < len(payload):
                if len(payload)-pos < 4:
                    raise ValueError('相机原始TLV头截断')
                field, length = struct.unpack_from('<HH', payload, pos)
                pos += 4
                if field in fields or length > len(payload)-pos:
                    raise ValueError('相机原始TLV重复或截断')
                fields[field] = payload[pos:pos+length]
                pos += length
            if 4 in fields:
                raise ValueError('相机返回重放的同步应答')
            for field, key in [(1, 't2_us'), (2, 't3_us'), (3, 'clock_epoch')]:
                if len(fields.get(field, b'')) != 8 or int.from_bytes(fields[field], 'little') != integer(row[key]):
                    raise ValueError(f'相机原始{key}与解码记录不一致')
        checked.append(name)
    return dict(raw_wire_checked=checked, raw_wire_missing=[x for x in ('request','response') if x not in checked])


def camera_measurement(row: dict, host: dict | None = None) -> dict:
    """Recompute both native Windows QPC and Python monotonic-ns probes.

    QPC conversion stays rational until outward rounding of the small error
    interval. Missing API bounds preserve a point estimate, never a bound.
    """
    host = host or {}
    if 'valid' in row and not isinstance(row['valid'], bool):
        raise ValueError('相机valid必须是JSON布尔值')
    if row.get('valid') is False:
        raise ValueError(str(row.get('discarded_reason') or row.get('error') or '相机观测标记无效'))
    wire_result = _camera_wire(row)
    before, after = row['host_anchor_before'], row['host_anchor_after']
    frequencies = [integer(v) for v in (row.get('qpc_frequency_hz'), host.get('qpc_frequency_hz'),
                   before.get('qpc_frequency_hz'), after.get('qpc_frequency_hz')) if v is not None]
    if frequencies and (min(frequencies) <= 0 or len(set(frequencies)) != 1):
        raise ValueError('相机QPC频率缺失、无效或不一致')
    frequency = frequencies[0] if frequencies else None
    def clock_value(value, ticks, ns):
        if ticks in value:
            if frequency is None:
                raise ValueError('相机QPC时间缺少qpc_frequency_hz')
            return Fraction(integer(value[ticks])*1_000_000_000, frequency)
        return Fraction(integer(value[ns]))
    def anchor_interval(anchor):
        u = integer(anchor['unix_ns'])
        b = clock_value(anchor, 'qpc_before_ticks', 'mono_before_ns')
        a = clock_value(anchor, 'qpc_after_ticks', 'mono_after_ns')
        quantum = anchor.get('wall_quantum_ns', host.get('wall_quantum_ns'))
        q = integer(quantum) if quantum is not None else 0
        extra = integer(anchor.get('read_uncertainty_ns', 0))
        if u <= 0 or a < b or q < 0 or extra < 0:
            raise ValueError('相机主机时钟锚点无效')
        precise = anchor.get('precise', host.get('wall_precise_available'))
        return u-a-q-extra, u-b+q+extra, b, a, precise is True and quantum is not None
    lo1, hi1, b1, a1, bounded1 = anchor_interval(before)
    lo2, hi2, b2, a2, bounded2 = anchor_interval(after)
    elapsed = a2-b1
    if elapsed < 0:
        raise ValueError('相机主机单调时钟倒退')
    budget_fraction = elapsed/2000
    budget = -(-budget_fraction.numerator//budget_fraction.denominator)
    if max(lo1, lo2) > min(hi1, hi2)+budget:
        raise ValueError('相机采样期间电脑UTC关联不连续')
    host_lo, host_hi = min(lo1, lo2)-budget, max(hi1, hi2)+budget
    t1 = clock_value(row, 't1_qpc_ticks', 't1_ns')
    t4 = clock_value(row, 't4_qpc_ticks', 't4_ns')
    t2, t3 = integer(row['t2_us']), integer(row['t3_us'])
    epoch = integer(row['clock_epoch'])
    if not b1 <= t1 <= t4 <= a2:
        raise ValueError('相机交换时间不在主机前后锚点包围时段内')
    if ('t1_qpc_ticks' in row or 't4_qpc_ticks' in row) and not a1 <= t1 <= t4 <= b2:
        raise ValueError('相机QPC交换与前后锚点读取顺序不符')
    rtt = t4-t1-(t3-t2)*1000
    lower, upper = t3*1000-t4-host_hi-1000, t2*1000-t1-host_lo+1000
    if t4 < t1 or min(t2, t3) <= 0 or t3 < t2 or rtt < 0 or lower > upper or epoch <= 0:
        raise ValueError('相机交换时间顺序/epoch无效')
    mid1, mid2 = (b1+a1)/2, (b2+a2)/2
    if mid2 <= mid1:
        raise ValueError('相机电脑前后锚点没有正时间跨度')
    weight = ((t1+t4)/2-mid1)/(mid2-mid1)
    wall1, wall2 = integer(before['unix_ns'])-mid1, integer(after['unix_ns'])-mid2
    estimate = ((t2+t3)*1000-t1-t4)/2-(wall1+weight*(wall2-wall1))
    floor = lambda value: value.numerator//value.denominator
    ceil = lambda value: -(-value.numerator//value.denominator)
    result = dict(at_unix_ns=integer(after['unix_ns']), offset_ns=floor(estimate),
                  rtt_ns=ceil(rtt), method='camera_raw_four_timestamps',
                  interval_available=bounded1 and bounded2,
                  host_association_rate_budget_ppm=500, device_timestamp_quantization_ns=1000,
                  qpc_conversion='exact_fraction' if frequency else 'integer_monotonic_ns', **wire_result)
    if result['interval_available']:
        lo, hi = floor(lower), ceil(upper)
        result.update(lower_ns=lo, upper_ns=hi, half_width_ns=(hi-lo+1)//2)
    else:
        result['interval_reason'] = '未声明精确电脑墙钟读取或量化界限；仅保留点估计'
    return result


def _python_camera_control_header(row: dict) -> bool:
    """Recognize the Python ClockEvidence writer's reason-only end contract.

    A native recorder end must still declare boolean completion. A generic
    camera JSONL cannot opt into successful completion with only a reason.
    """
    if 'capture_path' in row or 'video_output_path' in row:
        return False
    host = row.get('host') or {}
    device = row.get('device') or {}
    clock_fields = (isinstance(host, dict) and
                    host.get('monotonic_source') in
                    ('QPC/perf_counter_ns', 'CLOCK_MONOTONIC_RAW', 'perf_counter_ns') and
                    isinstance(host.get('wall_clock_source'), str) and
                    bool(host['wall_clock_source']))
    sdk_fields = (isinstance(row.get('sdk_source_sha256'), dict) and
                  isinstance(device, dict) and device.get('backend') in
                  ('windows-ks', 'linux-ioctl', 'pyusb', 'auto'))
    return bool(clock_fields or sdk_fields)


def _analyse_camera_file(path: Path, rows: list[dict]) -> dict:
    """Handle the actual SDK header-inherited JSONL format independently."""
    observations, warnings, sessions = [], [], []
    header, active, host, host_id, generation, identity = None, None, {}, None, 0, None
    file_problem = False
    problem_events = {'parse_error', 'worker_error', 'service_error', 'evidence_unavailable', 'clock_set_error',
                      'control_error', 'control_lock_abandoned', 'host_clock_jump', 'clock_invalid'}
    barrier_events = problem_events | {'clock_set', 'epoch_change', 'clock_epoch_change'}
    for row in rows:
        kind = row.get('type', row.get('event'))
        if kind == 'session_start':
            generation += 1
            identity = None
            header = row
            host = row.get('host') or {}
            host_id = row.get('host_id') or host.get('host_id')
            active = dict(session_id=row.get('session_id'), ended=False, complete=True,
                          capture_expected='capture_path' in row or 'video_output_path' in row,
                          capture_result_seen=False, start_line=row['_line'], header=row,
                          producer='python_control' if _python_camera_control_header(row) else
                                   'native_capture' if 'capture_path' in row or 'video_output_path' in row else
                                   'camera_log',
                          device_identities=[])
            if row.get('schema') != CAMERA_SCHEMA or row.get('schema_version', 1) != 1:
                active['complete'] = False
                header = None
            sessions.append(active)
            continue
        if row.get('schema', CAMERA_SCHEMA) != CAMERA_SCHEMA or row.get('schema_version', 1) != 1:
            file_problem = True
            warnings.append(f'第{row["_line"]}行：不支持的相机schema/schema_version')
            if active:
                active['complete'] = False
            header = None
        if kind in ('device_identity', 'device_ready'):
            if active is not None:
                if row.get('session_id', active['session_id']) != active['session_id']:
                    active['complete'] = False
                    file_problem = True
                    warnings.append(f'第{row["_line"]}行：设备身份session_id与当前会话头不符')
                active['device_identities'].append(row)
        if kind == 'capture_end' and active is not None:
            active['capture_result_seen'] = True
            active['capture_completed'] = row.get('capture_completed') is True and row.get('capture_exit_code') == 0
            if not active['capture_completed']:
                active['complete'] = False
                warnings.append(f'第{row["_line"]}行：录制/输出关闭失败')
        if kind == 'session_end' and active is not None:
            active['ended'] = True
            declared = [row[k] for k in ('complete', 'completed') if k in row]
            python_reason_end = (active['producer'] == 'python_control' and
                                 row.get('reason') in ('stopped', 'complete'))
            invalid_completion = ((not declared and not python_reason_end) or
                                  any(type(value) is not bool for value in declared) or
                                  not all(value is True for value in declared))
            active['end_line'] = row['_line']
            active['end_record'] = row
            active['completion_contract'] = 'boolean_flags' if declared else 'python_reason' if python_reason_end else 'missing'
            failed = (invalid_completion or
                      row.get('reason') in ('error', 'exception') or row.get('worker_stop_timeout') or
                      row.get('worker_exit_code', 0) or row.get('observer_completed') is False or
                      row.get('capture_result_recorded') is False or row.get('capture_completed') is False or
                      row.get('capture_exit_code') not in (None, 0) or row.get('evidence_status') == 'incomplete' or
                      row.get('error') or row.get('dropped_records', 0))
            if failed:
                active['complete'] = False
                warnings.append(f'第{row["_line"]}行：相机会话报告未完成或失败')
            continue
        if kind in barrier_events:
            generation += 1
            identity = None
            if kind in problem_events:
                file_problem = True
                warning = f'第{row["_line"]}行：{kind}：{row.get("error", row.get("reason", "证据不可用"))}'
                warnings.append(warning)
                if active:
                    active['complete'] = False
                observations.append(dict(source=str(path), source_kind='camera', line=row['_line'],
                    device='camera', connection_id=active.get('session_id') if active else None,
                    session=active.get('session_id') if active else None, revision=None, epoch=None,
                    phase='unknown', segment=generation, host=host, host_id=host_id,
                    producer=active.get('producer') if active else None,
                    session_start_line=active.get('start_line') if active else None,
                    valid=False, reason=warning, interval_available=False, raw=row))
        if kind not in ('sync_sample', 'sync_error'):
            continue
        session = row.get('session_id', active.get('session_id') if active else None)
        new_identity = (session, row.get('write_sequence'), row.get('clock_epoch'))
        if identity is not None and identity != new_identity:
            generation += 1
        identity = new_identity
        observation = dict(source=str(path), source_kind='camera', line=row['_line'], device='camera',
            connection_id=session, session=session, revision=row.get('write_sequence'), epoch=row.get('clock_epoch'),
            phase=row.get('phase', 'unknown'), segment=generation, host=host, host_id=host_id,
            producer=active.get('producer') if active else None,
            session_start_line=active.get('start_line') if active else None,
            interval_available=False, valid=False, raw=row)
        try:
            if header is None or active is None:
                raise ValueError('相机观测缺少有效会话头')
            if active['ended']:
                active['complete'] = False
                raise ValueError('session_end后出现交换，缺少新的session_start')
            if session != active['session_id']:
                raise ValueError('相机观测session_id与当前会话头不符')
            if kind == 'sync_error':
                raise ValueError(str(row.get('error') or '相机交换失败'))
            observation.update(camera_measurement(row, host))
            observation.update(valid=True, reason='')
            if observation.get('raw_wire_missing'):
                warnings.append(f'第{row["_line"]}行：缺少原始交换包，仅复算解码时间字段。')
            if not observation['interval_available']:
                warnings.append(f'第{row["_line"]}行：{observation["interval_reason"]}')
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            observation['reason'] = str(exc)
            generation += 1
        observations.append(observation)
    for session in sessions:
        if not session['ended'] or session['capture_expected'] and not session['capture_result_seen']:
            session['complete'] = False
            warnings.append(f'相机会话 {session["session_id"]} 缺少结束或录制结果证据')
    complete = bool(sessions) and not file_problem and all(s['complete'] for s in sessions)
    parse_error_lines = [row['_line'] for row in rows if row.get('type', row.get('event')) == 'parse_error']
    last_record_line = max((row['_line'] for row in rows
                            if row.get('type', row.get('event')) != 'parse_error'), default=0)
    trailing_parse_errors = [line for line in parse_error_lines if line > last_record_line]
    return dict(path=str(path), sha256=file_hash(path), schema=CAMERA_SCHEMA,
                observations=observations, warnings=list(dict.fromkeys(warnings)), complete=complete,
                completeness_kind='connection_end' if complete else 'incomplete',
                raw_records=rows, camera_sessions=sessions,
                session_headers=[session['header'] for session in sessions],
                device_identity_records=[row for session in sessions for row in session['device_identities']],
                prefix_readable=bool(sessions) and not parse_error_lines,
                prefix_readability_note='仅说明已提供JSON记录可解析；不代表会话已结束、来源完整或逐帧已验时。',
                valid_prefix_end_line=min(parse_error_lines)-1 if parse_error_lines else max((r['_line'] for r in rows), default=0),
                parse_error_lines=parse_error_lines, trailing_parse_errors=trailing_parse_errors,
                session_end_missing=[session['session_id'] for session in sessions if not session['ended']])


def _wire_check(row: dict, wire: dict) -> dict:
    key = (row.get('connection_id'), row.get('request_id'))
    packets = wire.get(key, {})
    checked = []
    for name, size, signature in [('request', 64, b'\xa5\x5a\xc6'), ('reply', 96, b'\xa5\x5a\x04')]:
        if name not in packets:
            continue
        data = bytes.fromhex(packets[name])
        if (len(data) != size or data[:3] != signature or int.from_bytes(data[3:5], 'little') != size or
                crc_hqx(data[:-2], 0) != int.from_bytes(data[-2:], 'little')):
            raise ValueError(f'{name} 原始包长度、帧头或CRC错误')
        if int.from_bytes(data[8:12], 'little') != integer(row['request_id']):
            raise ValueError(f'{name} 原始包序号与exchange不一致')
        reply = row['reply']
        if name == 'request':
            if int.from_bytes(data[12:20], 'little') != integer(reply['session']):
                raise ValueError('request原始session与reply不一致')
            if data[6] not in (0, integer(reply['side'])):
                raise ValueError('request原始目标手别与reply不一致')
            if data[5] != integer(row['operation']) or int.from_bytes(data[20:28], 'little') != integer(row['sent']['unix_ns']):
                raise ValueError('request原始操作/回显与exchange不一致')
        else:
            fields = dict(operation=data[5], side=data[6], result=data[7],
                request_id=int.from_bytes(data[8:12], 'little'), session=int.from_bytes(data[12:20], 'little'),
                echo_ns=int.from_bytes(data[20:28], 'little'), revision=int.from_bytes(data[72:76], 'little'),
                quality=data[76], protocol=data[78], capabilities=data[79],
                rate_tenths_ppm=int.from_bytes(data[92:94], 'little', signed=True))
            for field, value in fields.items():
                if integer(reply.get(field, 0)) != value:
                    raise ValueError(f'reply原始{field}与exchange不一致')
            if data[5] == 7:
                anchor = reply['anchor']
                anchor_fields = dict(zip(('usb_rx_ns', 'usb_tx_ns', 'glove_local_ns', 'dongle_local_ns', 'glove_unix_ns'),
                                         struct.unpack_from('<5Q', data, 28)))
                anchor_fields.update(uncertainty_ns=int.from_bytes(data[68:70], 'little')*1000,
                                     event_counter=int.from_bytes(data[70:72], 'little'))
                for field, value in anchor_fields.items():
                    if integer(anchor[field]) != value:
                        raise ValueError(f'reply原始anchor.{field}与exchange不一致')
            else:
                for field, value in zip(('rx_local_ns', 'tx_local_ns', 'rx_unix_ns', 'tx_unix_ns', 'calibrated_local_ns'),
                                         struct.unpack_from('<5Q', data, 28)):
                    if integer(reply[field]) != value:
                        raise ValueError(f'reply原始{field}与exchange不一致')
        checked.append(name)
    return dict(raw_wire_checked=checked, raw_wire_missing=[x for x in ('request', 'reply') if x not in checked])


def analyse_file(path: str | Path) -> dict:
    path = Path(path).resolve()
    rows = read_records(path)
    schema = next((r.get('schema') for r in rows if r.get('schema')), None)
    observations, warnings = [], []
    if schema == CAMERA_SCHEMA:
        return _analyse_camera_file(path, rows)
    if schema not in (GLOVE_SCHEMA, CAMERA_SCHEMA):
        from clock_compensation import SyncLog
        log = SyncLog.load(path)
        for run in log.sessions:
            for probe in run.probes:
                observations.append(dict(source=str(path), source_kind='legacy_sdk', line=probe.line,
                    device='camera', connection_id=run.session_id, phase='legacy', segment=run.session_id,
                    session=run.session_id, epoch=None, revision=None, valid=probe.healthy,
                    reason='' if probe.healthy else 'mapper_healthy=false', host={}, at_unix_ns=probe.write_us*1000,
                    offset_ns=int(probe.error_us*1000), rtt_ns=int(probe.read_rtt_us*1000),
                    interval_available=False, method='legacy_model_point', raw=None))
        return dict(path=str(path), sha256=file_hash(path), schema='legacy_sdk.sync.json',
                    observations=observations, warnings=['旧SDK日志仅提供模型点估计，不能构造原始往返区间或独立物理误差。'], complete=True)
    host, host_id, generation, ended = {}, None, 0, False
    integrity_errors = []
    last_boundary = None
    wire = {}
    identities = {}
    for row in rows:
        kind = row.get('type', row.get('event'))
        if schema == GLOVE_SCHEMA and kind in ('request', 'reply'):
            text = row.get('request_hex' if kind == 'request' else 'response_hex', row.get('raw_hex'))
            if text:
                wire.setdefault((row.get('connection_id'), row.get('request_id', (row.get('reply') or {}).get('request_id'))), {})[kind] = text
    for row in rows:
        kind = row.get('type', row.get('event'))
        if kind == 'session_start':
            generation += 1
            host = row.get('host') or {}
            host_id = row.get('host_id') or host.get('host_id')
            ended = False
        if kind in ('session_end', 'snapshot_boundary'):
            last_boundary = row
            if kind == 'session_end':
                ended = True
            if (schema == GLOVE_SCHEMA and row.get('complete') is not True) or row.get('complete') is False or row.get('error') or row.get('dropped_records', 0):
                integrity_errors.append(f'第{row["_line"]}行：证据边界报告不完整/error/drop：{row.get("error") or row.get("dropped_records", 0)}')
        if kind in ('clock_invalid', 'epoch_change', 'clock_set', 'parse_error', 'host_clock_jump'):
            generation += 1
            if kind in ('parse_error', 'clock_invalid', 'host_clock_jump'):
                warning = f'第{row["_line"]}行：{kind}：{row.get("error", row.get("reason", "时钟已失效"))}'
                warnings.append(warning)
                observations.append(dict(source=str(path), source_kind='glove' if schema == GLOVE_SCHEMA else 'camera',
                    line=row['_line'], valid=False, reason=warning, device='unknown', connection_id=row.get('connection_id'),
                    phase='unknown', segment=generation, session=None, revision=None, epoch=None, host=host, host_id=host_id,
                    interval_available=False, raw=row))
        is_glove = schema == GLOVE_SCHEMA
        if is_glove:
            if kind not in ('exchange', 'exchange_error') or row.get('operation') not in (1, 7):
                continue
            reply = row.get('reply') or {}
            side = reply.get('side', row.get('side'))
            device = {1: 'left', 2: 'right'}.get(side, 'unknown')
            session, revision, epoch = reply.get('session'), reply.get('revision'), None
        else:
            if kind not in ('sync_sample', 'sync_error'):
                continue
            device, session, revision, epoch = 'camera', row.get('session_id'), row.get('write_sequence'), row.get('clock_epoch')
        identity = (session, revision, epoch)
        if device in identities and identities[device] != identity:
            generation += 1
        identities[device] = identity
        observation = dict(source=str(path), source_kind='glove' if is_glove else 'camera',
            line=row['_line'], device=device, connection_id=row.get('connection_id', row.get('session_id')),
            phase=row.get('phase', 'unknown'), segment=generation, session=session, revision=revision, epoch=epoch,
            host=host, host_id=host_id, interval_available=False, valid=False, raw=row)
        try:
            if row.get('schema') != schema:
                raise ValueError('同一日志中schema不一致')
            if ended:
                integrity_errors.append(f'第{row["_line"]}行：结束后出现未归属新会话的交换')
                raise ValueError('session_end后出现交换，缺少新的session_start')
            if kind in ('exchange_error', 'sync_error'):
                raise ValueError(str(row.get('error', '固件交换失败')))
            observation.update(glove_measurement(row) if is_glove else camera_measurement(row))
            if is_glove:
                observation.update(_wire_check(row, wire))
            if observation.get('producer_sample_matches') is False:
                warnings.append(f'第{row["_line"]}行：独立复算偏差与生产端sample不同；以原始打点复算为准。')
            if observation.get('raw_wire_missing'):
                warnings.append(f'第{row["_line"]}行：缺少原始交换包 {observation["raw_wire_missing"]}，仅复算解码时间字段。')
            observation.update(valid=True, reason='', interval_available=True)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            observation['reason'] = str(exc)
            generation += 1
        observations.append(observation)
    last_kind = rows[-1].get('type', rows[-1].get('event')) if rows else None
    prefix = last_kind == 'snapshot_boundary' and last_boundary and last_boundary.get('complete') is True
    complete = bool((ended or prefix) and not integrity_errors)
    if not ended and not prefix:
        warnings.append('日志没有session_end或完整snapshot_boundary前缀快照；缺失尾部不能当作成功。')
    warnings.extend(integrity_errors)
    if not host:
        warnings.append('缺少主机身份，无法将此源与另一日志认证为同一电脑时钟域。')
    return dict(path=str(path), sha256=file_hash(path), schema=schema, observations=observations,
                warnings=warnings, complete=complete, completeness_kind='connection_end' if ended else 'prefix_snapshot' if prefix else 'unclosed', raw_records=rows)


def _segment_key(row: dict) -> tuple:
    return tuple(row.get(k) for k in ('source', 'connection_id', 'device', 'session', 'revision', 'epoch', 'segment', 'phase'))


def group_segments(rows: list[dict]) -> list[dict]:
    grouped = {}
    for row in rows:
        grouped.setdefault(_segment_key(row), []).append(row)
    result = []
    for key, items in grouped.items():
        valid = [r for r in items if r['valid']]
        times = [r['at_unix_ns'] for r in valid if 'at_unix_ns' in r]
        result.append(dict(zip(('source', 'connection_id', 'device', 'session', 'revision', 'epoch', 'segment', 'phase'), key),
            total=len(items), valid=len(valid), failed=len(items)-len(valid),
            start_unix_ns=min(times) if times else None, end_unix_ns=max(times) if times else None,
            offset=stats_ns([r['offset_ns'] for r in valid]), rtt=stats_ns([r['rtt_ns'] for r in valid]),
            uncertainty=stats_ns([r['half_width_ns'] for r in valid if 'half_width_ns' in r]),
            maximum_model_absolute_envelope_us=max((max(abs(r['lower_ns']), abs(r['upper_ns']))/1000
                for r in valid if r.get('interval_available')), default=None)))
    return result


def host_compatible(left: dict, right: dict) -> bool:
    a, b = left.get('host') or {}, right.get('host') or {}
    aid, bid = left.get('host_id') or a.get('host_id'), right.get('host_id') or b.get('host_id')
    if aid and bid:
        same = aid == bid
    else:
        same = bool(a.get('node') and a.get('node') == b.get('node'))
    return same and not (a.get('boot_id') and b.get('boot_id') and a['boot_id'] != b['boot_id'])


def relative_hands(rows: list[dict], max_gap_ns: int = 500_000_000) -> dict:
    pairs, previous, identities = [], {}, {}
    for row in rows:  # Original evidence order; never sort over an invalid barrier.
        if row.get('source_kind') != 'glove':
            continue
        stream = (row['source'], row['connection_id'])
        if not row.get('valid'):
            previous.pop(stream, None)
            continue
        if row.get('method') != 'ble_anchor' or row.get('phase') not in ('tracking', 'stream'):
            continue
        identity = (row['session'], row['revision'], row['segment'])
        hand_key = stream+(row['device'],)
        if hand_key in identities and identities[hand_key] != identity:
            previous.pop(stream, None)
        identities[hand_key] = identity
        older = previous.get(stream)
        if (older and older['device'] != row['device'] and older['segment'] == row['segment'] and
                0 <= row['at_unix_ns']-older['at_unix_ns'] <= max_gap_ns and
                abs(row['dongle_local_ns']-older['dongle_local_ns']) <= max_gap_ns):
            left, right = (older, row) if older['device'] == 'left' else (row, older)
            value = (left['glove_unix_ns']-left['dongle_local_ns'])-(right['glove_unix_ns']-right['dongle_local_ns'])
            pairs.append(dict(left_line=left['line'], right_line=right['line'], source=row['source'],
                left_minus_right_ns=value, event_gap_ns=abs(left['dongle_local_ns']-right['dongle_local_ns']),
                anchor_uncertainty_sum_ns=left['anchor_uncertainty_ns']+right['anchor_uncertainty_ns'],
                left_session=left['session'], right_session=right['session'], left_revision=left['revision'], right_revision=right['revision']))
        previous[stream] = row
    return dict(pairs=pairs, offset=stats_ns([p['left_minus_right_ns'] for p in pairs]),
                note='同接收器相邻公共BLE锚点直接比较手套UTC−接收器local；事件并非同时，间隔内漂移未独立约束，不是两手真实采样误差上界。')


def cross_camera_glove(rows: list[dict], max_gap_ns: int = 500_000_000) -> dict:
    camera_segments = {}
    for row in rows:
        if row.get('source_kind') == 'camera' and row.get('valid') and row.get('interval_available'):
            camera_segments.setdefault(_segment_key(row), []).append(row)
    comparisons, incompatible, uncovered = [], 0, 0
    for glove in rows:
        if glove.get('source_kind') != 'glove' or not glove.get('valid') or not glove.get('interval_available') or glove.get('phase') not in ('tracking', 'stream'):
            continue
        candidates = []
        known_host = False
        for segment in camera_segments.values():
            if not host_compatible(glove, segment[0]):
                continue
            known_host = True
            times = [r['at_unix_ns'] for r in segment]
            if not min(times) <= glove['at_unix_ns'] <= max(times):
                continue
            closest = min(segment, key=lambda r: abs(r['at_unix_ns']-glove['at_unix_ns']))
            gap = abs(closest['at_unix_ns']-glove['at_unix_ns'])
            if gap <= max_gap_ns:
                candidates.append((gap, closest))
        if not candidates:
            if known_host:
                uncovered += 1
            else:
                incompatible += 1
            continue
        gap, camera = min(candidates, key=lambda x: x[0])
        comparisons.append(dict(glove_source=glove['source'], glove_line=glove['line'], hand=glove['device'],
            camera_source=camera['source'], camera_line=camera['line'], observation_gap_ns=gap,
            glove_minus_camera_ns=glove['offset_ns']-camera['offset_ns'],
            lower_ns=glove['lower_ns']-camera['upper_ns'], upper_ns=glove['upper_ns']-camera['lower_ns'],
            requires_unmeasured_drift_allowance=gap != 0))
    return dict(comparisons=comparisons, offset=stats_ns([r['glove_minus_camera_ns'] for r in comparisons]),
                missing_or_different_host=incompatible, outside_evidence_window=uncovered,
                note='仅同主机、同有效时段内最近观测（≤0.5秒）组合条件区间，不插值/外推；非同时观测仍需额外漂移预算。最近帧差不等于时钟误差；相机曝光延迟未由本报告验收。')


def inspect_recording(item: dict, rows: list[dict]) -> dict:
    path = item['path']
    hand = integer(item['handedness'])
    connection = item.get('clock_evidence_id')
    eligible = [r for r in rows if r.get('recording_eligible', True)]
    windows = [s for s in group_segments(eligible) if connection and s['connection_id'] == connection and
               s['device'] == {1: 'left', 2: 'right'}[hand] and s['valid'] >= 2 and s['phase'] in ('stream', 'tracking')]
    total = valid = backwards = duplicates = covered = simulation = 0
    positive_device = device_usable = host_valid = 0
    quality_counts, state_counts, protocol_counts = Counter(), Counter(), Counter()
    host_times, host_gaps, host_flags = [], [], Counter()
    host_backwards = host_duplicates = 0
    mapping_keys = set()
    previous = None
    issues = []
    issue_count = 0
    def issue(number, row, reason):
        nonlocal issue_count
        issue_count += 1
        if len(issues) < 128:
            issues.append(dict(csv_line=number+1, frame_number=row.get('frame_number'), reason=reason,
                               device_timestamp_ns=row.get('device_timestamp_ns')))
    with path.open('r', encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            if item.get('split_hand') and str(row.get('handedness')) != str(hand):
                continue
            total += 1
            simulation += row.get('simulation') == '1'
            quality_counts[str(row.get('device_time_quality', ''))] += 1
            protocol_counts[str(row.get('wire_protocol_version', ''))] += 1
            try:
                state = json.loads(row.get('host_time_sync_json') or '{}')
                if not isinstance(state, dict):
                    state = {}
            except (ValueError, TypeError):
                state = {}
            state_counts[str(state.get('state', 'missing'))] += 1
            host_valid += state.get('valid') is True
            try:
                received = integer(row.get('host_receive_utc_ns'))
                if received <= 0:
                    raise ValueError('接收打点不为正')
                if host_times:
                    gap = received-host_times[-1]
                    host_gaps.append(gap)
                    host_backwards += gap < 0
                    host_duplicates += gap == 0
                host_times.append(received)
                host_flags['reliable' if row.get('host_receive_reliable') == '1' else 'unreliable'] += 1
                host_flags['clock_jumped'] += row.get('host_receive_clock_jumped') == '1'
            except (ValueError, TypeError):
                host_flags['missing'] += 1
            try:
                timestamp = integer(row.get('device_timestamp_ns'))
                if timestamp <= 0:
                    raise ValueError('设备采样时间不为正')
                positive_device += 1
                device_usable += row.get('device_time_quality') == '1'
                if previous is not None:
                    if timestamp < previous:
                        backwards += 1
                        issue(total, row, '原始CSV顺序的设备时间倒退；检验不排序')
                    duplicates += timestamp == previous
                previous = timestamp
                if row.get('device_time_quality') != '1':
                    raise ValueError('device_time_quality不是1')
                if not isinstance(state, dict) or state.get('valid') is not True:
                    raise ValueError('缺少本电脑有效校时状态')
                if integer(row.get('handedness')) != hand:
                    raise ValueError('CSV手别与清单不一致')
            except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
                issue(total, row, '无效设备时间：'+str(exc))
                continue
            valid += 1
            try:
                host = row.get('host_receive_utc_ns')
                # Old CSV receive/write seconds never silently substitute for
                # an exact acquisition-owner read-return stamp in acceptance.
                at = integer(host)
                if at <= 0:
                    raise ValueError('缺少精确主机接收打点')
                if not row.get('clock_evidence_id') or row.get('clock_evidence_id') != connection:
                    raise ValueError('行连接ID缺失或与清单不一致')
                if row.get('host_receive_reliable') != '1' or row.get('host_receive_clock_jumped') != '0':
                    raise ValueError('主机接收打点不可靠或时钟跳变')
                if state.get('session') is None or state.get('revision') is None:
                    raise ValueError('缺少帧映射session/revision')
                mapping_keys.add((integer(state['session']), integer(state['revision'])))
                if any(w['start_unix_ns'] <= at <= w['end_unix_ns'] and
                       state['session'] == w['session'] and state['revision'] == w['revision'] for w in windows):
                    covered += 1
                else:
                    issue(total, row, '不在同连接、会话、修订的有效观测窗口内；不外推')
            except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
                issue(total, row, '未覆盖：'+str(exc))
    start = min(host_times) if host_times else None
    end = max(host_times) if host_times else None
    matches = [r for r in rows if connection and r.get('connection_id') == connection and
               r.get('device') == {1:'left', 2:'right'}[hand] and r.get('valid') and 'at_unix_ns' in r]
    during = [r for r in matches if start is not None and start <= r['at_unix_ns'] <= end]
    earlier = [r for r in matches if start is not None and r['at_unix_ns'] < start]
    last = max((r['at_unix_ns'] for r in earlier), default=None)
    return dict(path=str(path), sha256=file_hash(path), handedness=hand, connection_id=connection,
                rows=total, valid_device_time_rows=valid, invalid_device_time_rows=total-valid,
                positive_device_timestamp_rows=positive_device, device_quality_usable_rows=device_usable,
                host_sync_valid_rows=host_valid, device_time_quality_counts=dict(quality_counts),
                mapping_keys=[list(key) for key in sorted(mapping_keys)],
                host_sync_state_counts=dict(state_counts), wire_protocol_counts=dict(protocol_counts),
                backwards_in_original_order=backwards, duplicate_timestamps=duplicates,
                rows_inside_clock_observation_window=covered, uncovered_rows=total-covered,
                simulation_rows=simulation, timestamp_source='device_timestamp_ns only; never host fallback',
                row_issue_count=issue_count, row_issues=issues, row_issues_truncated=issue_count > len(issues),
                host_receive=dict(start_unix_ns=start, end_unix_ns=end,
                    duration_s=(end-start)/1e9 if start is not None else None,
                    rows=len(host_times), flags=dict(host_flags), backwards=host_backwards,
                    duplicates=host_duplicates, interval=stats_ns(host_gaps),
                    semantics='电脑串口读取返回打点；不是设备采样时间，不是同步误差'),
                clock_observations=dict(valid_total=len(matches), during_recording=len(during),
                    before_recording=len(earlier), after_recording=len(matches)-len(earlier)-len(during),
                    last_before_unix_ns=last, age_at_start_s=(start-last)/1e9 if last is not None else None,
                    historical_offset=stats_ns([r['offset_ns'] for r in earlier]),
                    during_offset=stats_ns([r['offset_ns'] for r in during])),
                note='覆盖仅指帧的精确主机接收打点位于同会话/修订观测窗口，不能把窗口内每帧宣称为已独立测量误差。')


def recording_assessment(recordings: list[dict], observations: list[dict], sources: list[dict]) -> dict:
    """Keep recording-time conclusions separate from older clock observations."""
    checks, by_hand, messages = [], {}, []
    complete_sources = {s['path'] for s in sources if s.get('complete')}
    for hand, name in ((1, '左手'), (2, '右手')):
        items = [r for r in recordings if r['handedness'] == hand]
        total = sum(r['rows'] for r in items)
        valid = sum(r['valid_device_time_rows'] for r in items)
        covered = sum(r['rows_inside_clock_observation_window'] for r in items)
        current = [o for o in observations if o.get('valid') and o.get('source_kind') == 'glove' and
                   o.get('device') == {1:'left', 2:'right'}[hand] and
                   o.get('recording_eligible', True) and
                   any(o.get('connection_id') == r['connection_id'] and
                       [o.get('session'), o.get('revision')] in r.get('mapping_keys', []) and
                       r['host_receive']['start_unix_ns'] is not None and
                       r['host_receive']['start_unix_ns'] <= o.get('at_unix_ns', -1) <= r['host_receive']['end_unix_ns']
                       for r in items)]
        reasons = []
        if not total:
            reasons.append('没有加载此手的采集 CSV，不能评估录制期间的同步。')
        if total and valid != total:
            reasons.append(f'有效设备采样时间 {valid}/{total}；电脑接收时间不能补成采样时刻。')
        if items and not sum(r['positive_device_timestamp_rows'] for r in items):
            reasons.append('全部 device_timestamp_ns 不为正，缺少可比较的设备采样时间。')
        if total and covered != total:
            reasons.append(f'同连接、会话和修订的验时窗口仅覆盖 {covered}/{total} 帧。')
        if total and not current:
            reasons.append('实际采集接收时间范围内，没有与 CSV 会话/修订匹配且来源完整的有效 C6 验时观测。')
        if any(r['backwards_in_original_order'] for r in items):
            reasons.append('设备时间在原始顺序中倒退。')
        if any(r['host_receive']['backwards'] for r in items):
            reasons.append('电脑接收 UTC 在原始顺序中倒退，不能确认连续时间覆盖。')
        if any(r['simulation_rows'] for r in items):
            reasons.append('采集包含模拟行，不能评估真实设备。')
        if any(o['source'] not in complete_sources for o in current):
            reasons.append('关联证据文件缺少完整结束或前缀快照边界。')
        supported = bool(total and not reasons and len(current) >= 2)
        if current and len(current) < 2:
            reasons.append('录制期间观测不足两条，不能建立持续覆盖。')
        historical = []
        for r in items:
            info = r['clock_observations']
            if info['age_at_start_s'] is not None:
                historical.append(f'{name}最后一次录制前验时早 {info["age_at_start_s"]:.3f} 秒；历史偏差不作为本次误差。')
        messages.extend(historical)
        item = dict(comparison=name+'与电脑', state='有软件验时证据' if supported else '无法判断',
                    status='software_evidence' if supported else 'unverifiable',
                    error_us=stats_ns([o['offset_ns'] for o in current]).get('mean_us') if supported else None,
                    error_semantics='录制期有效观测的设备减电脑 UTC 均值；不是逐帧或物理误差',
                    coverage_text=f'设备时间 {valid}/{total}；窗口覆盖 {covered}/{total}；录制期观测 {len(current)}',
                    reasons=reasons or ['仅有软件双端时钟观测，物理采样精度仍未独立测量。'],
                    observation_stats=stats_ns([o['offset_ns'] for o in current]), recording_rows=total,
                    current_observations=len(current), physical_accuracy_certified=False)
        checks.append(item)
        by_hand[hand] = (supported, items, current)
    overlaps = [(max(a['host_receive']['start_unix_ns'], b['host_receive']['start_unix_ns']),
                 min(a['host_receive']['end_unix_ns'], b['host_receive']['end_unix_ns']), a['connection_id'])
                for a in by_hand[1][1] for b in by_hand[2][1]
                if a['connection_id'] and a['connection_id'] == b['connection_id'] and
                a['host_receive']['start_unix_ns'] is not None and b['host_receive']['start_unix_ns'] is not None]
    accepted = {(o['source'], o['line']) for _, _, current in by_hand.values() for o in current}
    scoped = [o for o in observations if o.get('recording_eligible', True) and (
              o.get('source_kind') == 'glove' and not o.get('valid') or
              (o.get('source'), o.get('line')) in accepted and any(
                  start <= o.get('at_unix_ns', -1) <= end and o.get('connection_id') == conn
                  for start, end, conn in overlaps))]
    pairs = relative_hands(scoped)
    supported = by_hand[1][0] and by_hand[2][0] and bool(pairs['pairs'])
    checks.append(dict(comparison='左手与右手', state='有软件相对验时证据' if supported else '无法判断',
        status='software_evidence' if supported else 'unverifiable',
        error_us=pairs['offset'].get('mean_us') if supported else None,
        coverage_text=f'录制重叠区间内公共 BLE 锚点对 {len(pairs["pairs"])}',
        reasons=[pairs['note']] if supported else ['需要两手有效设备采样时间，以及录制期间同接收器的公共 BLE 锚点证据；不能用相同帧号或主机接收差代替。'],
        physical_accuracy_certified=False))
    any_recordings = bool(recordings)
    all_supported = all(c['status'] == 'software_evidence' for c in checks)
    return dict(status='software_evidence' if all_supported else 'insufficient_recording_evidence' if any_recordings else 'no_recording',
        summary='本次录制具有软件验时观测；物理采样同步精度未独立验收。' if all_supported else
                '本次录制缺少有效采样时间或同期验时证据，无法判定双手及相对电脑的同步误差。' if any_recordings else
                '当前仅加载校时日志；请同时导入采集清单或手套 CSV，以判断录制期间的覆盖。',
        checks=checks, history_note='\n'.join(messages) or '历史日志中的有效偏差不自动代表后来录制的状态。',
        physical_accuracy_certified=False)


def _csv_inputs(path: Path) -> tuple[list[dict], list[Path]]:
    """Resolve portable adjacent manifests before using unbundled CSV/logs."""
    for candidate in sorted(path.parent.glob('*.sync.json')):
        try:
            manifest = json.loads(candidate.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            continue
        if manifest.get('schema') == PACKAGE_SCHEMA and any(
                entry.get('file') == path.name for entry in manifest.get('glove_recordings', [])):
            return [], [candidate]
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if not {'sensor_0', 'palm_209', 'handedness'}.issubset(reader.fieldnames or []):
            raise ValueError('仅支持 GloveStudio 手套 CSV；其他设备请加载对应校时证据。')
        hands, connections = set(), set()
        for row in reader:
            if row.get('handedness') in ('1', '2'):
                hands.add(int(row['handedness']))
            if row.get('clock_evidence_id'):
                connections.add(row['clock_evidence_id'])
    if not hands:
        raise ValueError('CSV 缺少有效手别。')
    items = [dict(path=path, handedness=hand, split_hand=True,
                  clock_evidence_id=next(iter(connections)) if len(connections) == 1 else None) for hand in sorted(hands)]
    logs = []
    for candidate in sorted(path.parent.glob('*.jsonl')):
        records = read_records(candidate)
        if records and records[0].get('schema') in (GLOVE_SCHEMA, CAMERA_SCHEMA):
            logs.append(candidate)
    return items, logs


def analyse_paths(paths: list[str | Path], progress: Callable[[str], None] | None = None,
                  cancelled: Callable[[], bool] | None = None) -> dict:
    files, packages, seen, warnings, standalone = [], [], set(), [], []
    pending = [Path(p).resolve() for p in paths]
    while pending:
        if cancelled and cancelled():
            raise InterruptedError('已取消离线读取')
        path = pending.pop(0)
        if path in seen:
            continue
        seen.add(path)
        if progress:
            progress(f'读取 {path.name}')
        if path.is_dir():
            manifests = sorted(path.glob('*.sync.json'))
            csv_paths = []
            for candidate in sorted(path.glob('*.csv')):
                with candidate.open(encoding='utf-8-sig', newline='') as stream:
                    columns = csv.DictReader(stream).fieldnames or []
                if {'sensor_0', 'palm_209', 'handedness'}.issubset(columns):
                    csv_paths.append(candidate)
                else:
                    warnings.append(f'文件夹中跳过非 GloveStudio 采集 CSV：{candidate.name}')
            children = manifests + sorted(path.glob('*.jsonl')) + csv_paths
            if not children:
                raise ValueError('文件夹中没有同步清单、JSONL 证据或 GloveStudio CSV。')
            pending.extend(children)
            continue
        if path.suffix.lower() == '.csv':
            items, related = _csv_inputs(path)
            standalone.extend(items)
            pending.extend(related)
            continue
        records = read_records(path)
        if records and records[0].get('schema') == PACKAGE_SCHEMA:
            package = load_package(path)
            packages.append(package)
            pending.extend(e['path'] for e in package['evidence'])
            for evidence in package['evidence']:
                if evidence.get('complete') is not True:
                    warnings.append(f'{evidence["path"].name}：清单未标记证据完整')
        else:
            files.append(analyse_file(path))
    observations = [r for source in files for r in source['observations']]
    inadmissible = {source['path'] for source in files if not source.get('complete')}
    for package in packages:
        for entry in package['evidence']:
            matching = [source for source in files if source['path'] == str(entry['path'])]
            ids = {record.get('connection_id') for source in matching for record in source.get('raw_records', []) if record.get('connection_id')}
            if entry.get('complete') is not True:
                inadmissible.add(str(entry['path']))
            if entry.get('connection_id') and ids != {entry['connection_id']}:
                inadmissible.add(str(entry['path']))
                warnings.append(f'{entry["path"].name}：清单connection_id与日志不一致；不能认证此连接来源。')
    for observation in observations:
        observation['recording_eligible'] = observation['source'] not in inadmissible
    items = [item for package in packages for item in package['recordings']] + standalone
    unique_items = {(str(item['path']), item['handedness'], item.get('clock_evidence_id')):item for item in items}
    recordings = [inspect_recording(item, observations) for item in unique_items.values()]
    for file in files:
        warnings.extend(f'{Path(file["path"]).name}：{w}' for w in file['warnings'])
    for row in recordings:
        if not any(o.get('connection_id') == row['connection_id'] and o.get('source_kind') == 'glove' for o in observations):
            warnings.append(f'{Path(row["path"]).name}：没有匹配连接的C6原始证据；覆盖量为0。')
        if row['invalid_device_time_rows'] or row['backwards_in_original_order']:
            warnings.append(f'{Path(row["path"]).name}：设备时间无效行{row["invalid_device_time_rows"]}，原始顺序倒退{row["backwards_in_original_order"]}；原文件未修改。')
    return dict(schema='dayan.offline_clock_report.v1', verdict=VERDICT, physical_accuracy_certified=False,
                sources=files, observations=observations, segments=group_segments(observations),
                relative_hands=relative_hands(observations), camera_glove=cross_camera_glove(observations),
                recording_assessment=recording_assessment(recordings, observations, files),
                recordings=recordings, manifests=[dict(path=str(p['manifest']), sha256=file_hash(p['manifest']), raw=p['raw']) for p in packages],
                warnings=warnings, notes=[
                    '所有offset符号为设备时钟减电脑UTC。统计与区间为软件模型，不是独立物理测量。',
                    '不使用快照offset作为逐帧误差，不把帧近邻匹配差当作时钟误差。',
                    '按session/revision/epoch/无效事件分段；不跨段插值或外推。',
                    '没有C6原始证据的旧采集文件不能追溯补造验时数据。'])


def export_report(report: dict, prefix: str | Path) -> tuple[Path, Path]:
    prefix = Path(prefix)
    if prefix.suffix.lower() in ('.json', '.csv'):
        prefix = prefix.with_suffix('')
    js, csv_path = prefix.with_suffix('.json'), prefix.with_suffix('.csv')
    if js.exists() or csv_path.exists():
        raise FileExistsError('报告文件已存在，请选择新的名称；不覆盖原文件。')
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps(report, ensure_ascii=False, indent=2,
                             default=lambda v: str(v) if isinstance(v, (Decimal, Path)) else repr(v)), encoding='utf-8')
    fields = ['source_kind', 'source', 'line', 'device', 'connection_id', 'phase', 'session', 'revision', 'epoch',
              'segment', 'valid', 'reason', 'at_unix_ns', 'offset_ns', 'lower_ns', 'upper_ns', 'half_width_ns', 'rtt_ns', 'method']
    with csv_path.open('x', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(report['observations'])
    return js, csv_path


def main() -> int:
    parser = argparse.ArgumentParser(description='DayanSyncMonitor 离线软件时钟证据检验（不打开硬件）')
    parser.add_argument('paths', nargs='+', type=Path, help='GloveStudio同步录制清单、C6证据、Ego原始证据或旧SDKsync.json')
    parser.add_argument('--output', type=Path, required=True, help='输出报告前缀，同时生成JSON和CSV')
    args = parser.parse_args()
    report = analyse_paths(args.paths)
    files = export_report(report, args.output)
    print(VERDICT)
    print('\n'.join(str(p) for p in files))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
