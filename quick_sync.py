"""One file-only entry point for Deyi Ego and GloveStudio timing reports."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

import clock_evidence as ce
from quick_sync_glove import glove_summary
from quick_sync_ego import ego_summary


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise InterruptedError('已取消验时')


def _kind(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix in ('.mjpeg', '.mjpg'):
        return 'video'
    if suffix == '.csv':
        with path.open(encoding='utf-8-sig', newline='') as stream:
            columns = csv.DictReader(stream).fieldnames or []
        return 'evidence' if {'sensor_0', 'palm_209', 'handedness'}.issubset(columns) else None
    if suffix not in ('.json', '.jsonl'):
        return None
    # JSONL headers are small; avoid reading an entire telemetry log twice.
    if suffix == '.jsonl':
        with path.open(encoding='utf-8-sig') as stream:
            first = next((line for line in stream if line.strip()), '')
        try:
            head = json.loads(first)
        except ValueError:
            return None
    else:
        records = ce.read_records(path)
        head = records[0] if records else {}
    if not isinstance(head, dict):
        return None
    if head.get('schema') in (ce.GLOVE_SCHEMA, ce.CAMERA_SCHEMA, ce.PACKAGE_SCHEMA):
        return 'evidence'
    if 'written_system_time_us' in head and 'clock_error_us' in head:
        return 'evidence'
    return None


def discover(paths, progress=None, cancelled=None):
    """Inspect chosen directories only, never crawl unrelated subdirectories."""
    evidence, videos, warnings, seen = [], [], [], set()
    candidates = []
    for value in paths:
        _check_cancel(cancelled)
        path = Path(value).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f'输入不存在：{path}')
        if path.is_dir():
            candidates.extend((p, False) for p in sorted(path.iterdir()) if p.is_file())
        else:
            candidates.append((path, True))
    for path, explicit in candidates:
        _check_cancel(cancelled)
        path = path.resolve()
        if path in seen:
            continue
        seen.add(path)
        if progress:
            progress(f'识别 {path.name}')
        try:
            kind = _kind(path)
        except (OSError, UnicodeError, ValueError) as exc:
            if explicit:
                raise ValueError(f'无法识别 {path.name}：{exc}') from exc
            warnings.append(f'跳过无法识别的文件 {path.name}：{exc}')
            continue
        if kind == 'evidence':
            evidence.append(path)
        elif kind == 'video':
            videos.append(path)
            # The controller saves its evidence separately from the recorder.
            # Keep all discovered sources visible in the report; association
            # and recording-time filtering happen in ego_summary, not by name.
            candidates.extend((candidate, False) for candidate in
                              sorted(path.parent.glob('DeyiEgo_*.clock_evidence*.jsonl')))
        elif explicit:
            raise ValueError(f'不是支持的得一 / GloveStudio 验时文件：{path.name}')
    if not evidence and not videos:
        raise ValueError('所选目录没有支持的录制或验时文件。子目录请分别添加；需要同步清单、C6 / 得一原始日志，或旧 SDK sync.json。')
    return evidence, videos, warnings


def _missing(comparison, reason):
    return dict(comparison=comparison, state='证据不足', status='unverifiable',
                scope='未加载对应证据', offset_stats={}, uncertainty={}, coverage_text=reason,
                reasons=[reason], observations=[], physical_accuracy_certified=False)


def _cross_summary(report, glove_rows, camera_rows):
    accepted = {(o['source'], o['line']) for row in glove_rows for o in row.get('observations', [])}
    # Only accepted recording-time glove points and complete raw camera sources.
    complete = {s['path'] for s in report['sources'] if s.get('complete')}
    camera_accepted = {(o['source'], o['line']) for row in camera_rows
                       if row.get('phase') != 'pre_set' and row.get('role') != 'pre_set'
                       for o in row.get('observations', []) if o.get('phase') != 'pre_set'}
    selected = [o for o in report['observations'] if o.get('source') in complete and
                ((o.get('source'), o.get('line')) in camera_accepted or
                 (o.get('source'), o.get('line')) in accepted)]
    cross = ce.cross_camera_glove(selected)
    rows = []
    incomplete_camera_points = any(row.get('source') not in complete and
                                   (row.get('offset_stats') or {}).get('count') for row in camera_rows)
    for hand, name in (('left', '左手'), ('right', '右手')):
        pairs = [p for p in cross['comparisons'] if p['hand'] == hand]
        reasons = [cross['note'], '正号表示得一时钟领先手套。不同电脑、身份缺失或无同期证据时不作比较。']
        if incomplete_camera_points:
            reasons.append('得一独立日志含有效观测，但源会话缺少完整结束或存在缺口；严格跨设备区间组合未使用该源，分别与电脑的观测仍保留。')
        rows.append(dict(comparison=f'得一 Ego 与{name}',
            state='有条件组合观测' if pairs else '无法组合',
            status='conditional_comparison' if pairs else 'unverifiable',
            scope='同电脑、同时段验时观测；未认证物理采样 / 曝光',
            offset_stats=ce.stats_ns([-p['glove_minus_camera_ns'] for p in pairs]),
            uncertainty=dict(count=len(pairs), envelope_max_us=max((max(abs(p['lower_ns']), abs(p['upper_ns']))/1000 for p in pairs), default=None)),
            coverage_text=f'可组合观测 {len(pairs)}；仅同主机及 ≤0.5 秒的有效观测',
            reasons=reasons,
            observations=[], pairs=pairs, physical_accuracy_certified=False))
    return rows


def analyse(paths, progress=None, cancelled=None):
    evidence, videos, scan_warnings = discover(paths, progress, cancelled)
    report = ce.analyse_paths(evidence, progress, cancelled)
    _check_cancel(cancelled)
    hands = glove_summary(report)
    cameras = ego_summary(report, videos, progress, cancelled)
    if not hands:
        hands = [_missing(name, '未加载手套采集 CSV 和关联 C6 验时证据。')
                 for name in ('左手与电脑', '右手与电脑', '左手与右手')]
    if not cameras:
        cameras = [_missing('得一 Ego 与电脑', '需要得一原始双端验时日志；只有视频或画面数字不能确定时钟误差。')]
    primary = [row for row in cameras if row.get('role') == 'post_set_min_rtt']
    rows = (primary + hands + [row for row in cameras if row not in primary]) if primary else cameras + hands
    if any(s.get('schema') == ce.CAMERA_SCHEMA for s in report['sources']) and report['recordings']:
        rows += _cross_summary(report, hands, cameras)
    report.update(schema='dayan.quick_sync_report.v1',
        generated_at=datetime.now(timezone.utc).isoformat(),
        input_paths=list(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in paths)),
        video_paths=[str(p) for p in videos], summary_rows=rows)
    report['warnings'] = scan_warnings + report['warnings']
    for manifest in report.get('manifests', []):
        raw = manifest.get('raw') or {}
        requested = raw.get('requested_total_frames')
        counts = raw.get('claimed_frame_counts') or {}
        if isinstance(requested, int) and isinstance(counts, dict) and all(isinstance(v, int) for v in counts.values()):
            saved = sum(counts.values())
            if saved < requested:
                report['warnings'].append(f'{Path(manifest["path"]).name}：采集请求 {requested} 帧，实际保存 {saved} 帧，结束原因 {raw.get("reason", "unknown")}；日志写完不代表采集达到请求长度。')
    report['notes'] += ['汇总统计使用各行注明的录制 / 日志范围；不同范围不能直接合并成整段精度保证。',
        '人工偏移与播放器补偿不参与验时，避免将人为对齐当成同步成功。',
        '平均绝对值、P95 和最大绝对值是软件偏差点估计；条件区间另列。没有独立物理基准时不认证微秒级采样 / 曝光精度。']
    return report


def number_ms(value):
    return '无法估计' if value is None else f'{value/1000:.3f}'


def uncertainty_text(row):
    uncertainty = row.get('uncertainty') or {}
    if uncertainty.get('half_width_max_us') is not None:
        return number_ms(uncertainty.get('half_width_min_us'))+'–'+number_ms(uncertainty['half_width_max_us'])
    if uncertainty.get('anchor_uncertainty_sum_max_us') is not None:
        return '锚点合计 '+number_ms(uncertainty['anchor_uncertainty_sum_max_us'])
    return '无法估计'


def row_details(row):
    lines = ['## '+row['comparison'], '', row.get('state', ''), '', row.get('scope', ''), '', row.get('coverage_text', '')]
    if row.get('source'):
        lines += ['', '来源：'+row['source']]
    start, end = row.get('recording_start_unix_ns'), row.get('recording_end_unix_ns')
    if start is None:
        window = row.get('observation_window') or {}
        start, end = window.get('start_unix_ns'), window.get('end_unix_ns')
    if start is not None and end is not None:
        def stamp(ns):
            return datetime.fromtimestamp(ns//1_000_000_000, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')+f'.{ns%1_000_000_000:09d} UTC'
        lines += ['', '统计时间范围：'+stamp(start)+' 至 '+stamp(end)]
    uncertainty = row.get('uncertainty') or {}
    if uncertainty.get('half_width_max_us') is not None:
        lines += ['', '**条件区间半宽：'+number_ms(uncertainty.get('half_width_min_us'))+' 至 '+
                  number_ms(uncertainty['half_width_max_us'])+' ms。**']
        lines += ['', f'包含零的条件区间：{uncertainty.get("intervals_containing_zero", 0)}/{uncertainty.get("count", 0)}。']
    if uncertainty.get('anchor_uncertainty_sum_max_us') is not None:
        lines += ['', '**相对锚点上报不确定度合计：'+number_ms(uncertainty.get('anchor_uncertainty_sum_min_us'))+
                  ' 至 '+number_ms(uncertainty['anchor_uncertainty_sum_max_us'])+' ms；事件间隔漂移未独立约束。**']
    if uncertainty.get('envelope_max_us') is not None:
        lines += ['', '条件模型最大绝对端点：'+number_ms(uncertainty['envelope_max_us'])+' ms；不含未约束的物理延迟 / 漂移。']
    lines += ['', *['- '+str(reason) for reason in row.get('reasons', [])]]
    return '\n'.join(lines)+'\n'


def markdown(report):
    lines = ['# DayanSyncMonitor 一键验时报告', '',
             '单位：ms。所有偏差为前者时钟减后者时钟。P95 使用绝对值最近秩分位数。', '',
             '**统计是软件时钟观测；物理采样 / 曝光精度未独立验收。**', '',
             '| 比较 | 证据结论 | 观测数 | 平均绝对偏差 | P95绝对偏差 | 最大绝对偏差 | 条件区间半宽 / 锚点不确定度 |',
             '|---|---|---:|---:|---:|---:|---|']
    for row in report['summary_rows']:
        stats = row.get('offset_stats') or {}
        cells = [row['comparison'], row['state'], str(stats.get('count', 0))] + [
            number_ms(stats.get(k)) for k in ('mean_absolute_us', 'p95_absolute_us', 'maximum_absolute_us')]+[uncertainty_text(row)]
        lines.append('| ' + ' | '.join(str(c).replace('|', '\\|').replace('\n', ' ') for c in cells) + ' |')
    for row in report['summary_rows']:
        lines += ['', row_details(row)]
    lines += ['', '## 输入文件', '', *['- '+p for p in report['input_paths']], '',
              '## 判定边界', '', *['- '+n for n in report['notes']]]
    if report['warnings']:
        lines += ['', '## 警告', '', *['- '+w for w in report['warnings']]]
    return '\n'.join(lines)+'\n'


def export(report, prefix):
    prefix = Path(prefix)
    if prefix.suffix.lower() in ('.md', '.json', '.csv'):
        prefix = prefix.with_suffix('')
    files = [prefix.with_suffix('.md'), prefix.with_suffix('.json'),
             prefix.with_name(prefix.name+'_summary.csv'), prefix.with_name(prefix.name+'_observations.csv')]
    if any(p.exists() for p in files):
        raise FileExistsError('报告文件已存在，请使用新的名称；原文件不会覆盖。')
    prefix.parent.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        with files[0].open('x', encoding='utf-8') as stream:
            written.append(files[0]); stream.write(markdown(report))
        with files[1].open('x', encoding='utf-8') as stream:
            written.append(files[1]); json.dump(report, stream, ensure_ascii=False, indent=2,
                default=lambda x: str(x) if isinstance(x, (Decimal, Path)) else repr(x))
        with files[2].open('x', encoding='utf-8-sig', newline='') as stream:
            written.append(files[2])
            fields = ['comparison', 'state', 'scope', 'count', 'signed_mean_ms', 'mean_absolute_ms',
                      'p95_absolute_ms', 'maximum_absolute_ms', 'conditional_uncertainty_ms', 'coverage', 'physical_accuracy_certified']
            writer = csv.DictWriter(stream, fieldnames=fields); writer.writeheader()
            for row in report['summary_rows']:
                stats = row.get('offset_stats') or {}
                item = dict(comparison=row['comparison'], state=row['state'], scope=row.get('scope', ''),
                            count=stats.get('count', 0), conditional_uncertainty_ms=uncertainty_text(row),
                            coverage=row.get('coverage_text', ''), physical_accuracy_certified=False)
                for output, key in (('signed_mean_ms','mean_us'), ('mean_absolute_ms','mean_absolute_us'),
                                    ('p95_absolute_ms','p95_absolute_us'), ('maximum_absolute_ms','maximum_absolute_us')):
                    item[output] = stats[key]/1000 if stats.get(key) is not None else ''
                writer.writerow(item)
        with files[3].open('x', encoding='utf-8-sig', newline='') as stream:
            written.append(files[3])
            fields = ['source_kind', 'source', 'line', 'device', 'phase', 'session', 'revision', 'epoch',
                      'valid', 'reason', 'at_unix_ns', 'offset_ns', 'lower_ns', 'upper_ns', 'half_width_ns', 'rtt_ns']
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
            writer.writeheader(); writer.writerows(report['observations'])
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return tuple(files)


def main():
    parser = argparse.ArgumentParser(description='得一 Ego / GloveStudio 一键离线验时（只读）')
    parser.add_argument('paths', nargs='+', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    report = analyse(args.paths)
    print('\n'.join(str(p) for p in export(report, args.output)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
