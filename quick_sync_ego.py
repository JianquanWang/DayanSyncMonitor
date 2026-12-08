"""Readable, read-only Deyi clock results built from the common evidence report."""
from __future__ import annotations

from pathlib import Path
import re

from clock_evidence import CAMERA_SCHEMA, integer, stats_ns


def _uncertainty(observations):
    intervals = [r for r in observations if r.get('valid') and r.get('interval_available')]
    widths = [r['half_width_ns'] for r in intervals]
    return dict(count=len(intervals),
        half_width_min_us=min(widths)/1000 if widths else None,
        half_width_max_us=max(widths)/1000 if widths else None,
        envelope_max_us=max((max(abs(r['lower_ns']), abs(r['upper_ns']))/1000 for r in intervals), default=None),
        intervals_containing_zero=sum(r['lower_ns'] <= 0 <= r['upper_ns'] for r in intervals))


def _callback_windows(records):
    """Use only logged PC callbacks, never the possibly offset device timeline."""
    sessions, active = [], None
    for record in records:
        if record.get('type') == 'session_start':
            active = dict(session=record.get('session_id'), header=record, times=[], frames=[])
            sessions.append(active)
        elif record.get('type') == 'video_frame' and active is not None:
            active['frames'].append(record)
            try:
                stamp = integer((record.get('host_callback_anchor') or {})['unix_ns'])
                if stamp > 0:
                    active['times'].append(stamp)
            except (ValueError, TypeError, KeyError):
                pass
    return sessions


def _observation_time(observation):
    if observation.get('at_unix_ns') is not None:
        return observation['at_unix_ns']
    raw = observation.get('raw') or {}
    for key in ('host_anchor_after', 'host_anchor'):
        try:
            return integer(raw[key]['unix_ns'])
        except (ValueError, TypeError, KeyError):
            pass
    return None


def _video_context(paths, progress, cancelled):
    from mjpeg import IndexCancelled, MjpegSource
    contexts = []
    for value in paths:
        if cancelled and cancelled():
            raise InterruptedError('已取消得一录制读取')
        path = Path(value).expanduser().resolve()
        if progress:
            progress(f'检查得一视频原始时间：{path.name}')
        try:
            with MjpegSource(path, cancelled=cancelled) as source:
                timestamps = [frame.timestamp_us for frame in source.frames if frame.timestamp_us is not None]
                contexts.append(dict(path=str(path), frame_count=len(source.frames),
                    raw_timestamp_count=len(timestamps), raw_start_us=min(timestamps) if timestamps else None,
                    raw_end_us=max(timestamps) if timestamps else None, backward_steps=source.nonmonotonic_count,
                    errors=list(source.errors), _frames=[dict(size=f.size, offset=f.offset, metadata=f.metadata)
                                                        for f in source.frames]))
        except (InterruptedError, IndexCancelled):
            raise InterruptedError('已取消得一录制读取')
        except Exception as exc:
            contexts.append(dict(path=str(path), error=str(exc)))
    return contexts


def _video_binding(sessions, contexts):
    """Check every frame's structure and every available YCTC value.

    Mutual metadata absence is a reported gap, not a contradictory value.
    Metadata on only one side, or any conflicting field, still rejects a pair.
    A structure-only match cannot associate an external control log.
    """
    matches = []
    for session in sessions:
        frames = session['frames']
        if not frames:
            continue
        for context in contexts:
            actual = context.get('_frames', [])
            if not actual or context.get('errors') or len(frames) != len(actual):
                continue
            checked = metadata_checked = metadata_missing = 0
            for logged, frame in zip(frames, actual):
                if logged.get('frame_byte_offset') != frame['offset'] or logged.get('frame_bytes') != frame['size']:
                    break
                if logged.get('invalid_records', 0) not in (0, None):
                    break
                metadata = [r for r in logged.get('records', []) if r.get('kind') == 'YCTC' and r.get('version') == 3]
                if not metadata and any(r.get('kind') == 'YCTC' for r in logged.get('records', [])):
                    break
                fields = ('left_exposure_start_pts_us', 'right_exposure_start_pts_us',
                          'left_start_line_rx_pts_us', 'right_start_line_rx_pts_us',
                          'user_data_seq', 'frame_meta_generation')
                if not metadata and not frame['metadata']:
                    metadata_missing += 1
                    checked += 1
                    continue
                if len(metadata) != 1 or not frame['metadata'] or not all(
                        k in metadata[0] and k in frame['metadata'] and
                        metadata[0][k] == frame['metadata'][k] for k in fields):
                    break
                metadata_checked += 1
                checked += 1
            if checked == len(actual):
                matches.append(dict(session=session['session'], video_path=context['path'],
                                    checked_frames=checked, metadata_checked_frames=metadata_checked,
                                    metadata_missing_frames=metadata_missing,
                                    binding_quality='complete_metadata' if not metadata_missing else
                                                    'partial_metadata' if metadata_checked else 'structure_only',
                                    usable_for_external_association=metadata_checked > 0,
                                    method='all_frame_offsets_sizes_and_available_YCTC_fields',
                                    frame_epoch_verified=False))
    return matches


_CAMERA_INTERFACES = {'65e8773d-8f56-11d0-a3b9-00a0c9223196',
                      'e5323777-f976-4f5b-9b55-b94699c46e44',
                      '6994ad05-93ef-11d0-a3cc-00a0c9223196'}


def _usb_interface_path(value):
    """Parse only the known logged USB interface spelling; never guess VID/PID."""
    if not isinstance(value, str):
        return None
    path = value.lower()
    if path.startswith('@device:pnp:'):
        path = path[len('@device:pnp:'):]
    match = re.fullmatch(r'(\\\\\?\\usb#[^#\\]+#[^#\\]+)#\{([0-9a-f-]{36})\}\\global', path)
    if not match or match.group(2) not in _CAMERA_INTERFACES:
        return None
    return dict(instance_path=match.group(1), interface_category=match.group(2), normalized_path=path)


def _host_match(control, recorder):
    a, b = control.get('host') or {}, recorder.get('host') or {}
    aid, bid = control.get('host_id') or a.get('host_id'), recorder.get('host_id') or b.get('host_id')
    if aid and bid and aid != bid:
        return None
    if a.get('boot_id') and b.get('boot_id') and a['boot_id'] != b['boot_id']:
        return None
    an, bn = a.get('node') or a.get('computer_name'), b.get('node') or b.get('computer_name')
    if not an or not bn or str(an).casefold() != str(bn).casefold():
        return None
    return dict(method='matching_host_id' if aid and bid else 'matching_host_name',
                control_name=an, recorder_name=bn, host_id=aid if aid and bid else None,
                independent_identity_attestation=False)


def _control_sessions(source):
    sessions, active = [], None
    for row in source.get('raw_records', []):
        kind = row.get('type', row.get('event'))
        if kind == 'session_start':
            active = dict(session=row.get('session_id'), header=row, identities=[])
            sessions.append(active)
        elif kind == 'device_identity' and active is not None and row.get('session_id') == active['session']:
            active['identities'].append(row.get('device') or {})
    return sessions


def _is_control_source(source):
    return (any(s.get('producer') == 'python_control' for s in source.get('camera_sessions', [])) or
            not any(r.get('type') == 'video_frame' for r in source.get('raw_records', [])) and
            any(r.get('type') == 'service_configuration' for r in source.get('raw_records', [])))


def _recorder_candidates(sources, contexts):
    candidates = []
    for source in sources:
        if source.get('schema') != CAMERA_SCHEMA or _is_control_source(source):
            continue
        for session in _callback_windows(source.get('raw_records', [])):
            if not session['times']:
                continue
            times = session['times']
            candidates.append(dict(source=source['path'], session=session['session'],
                header=session['header'], start_unix_ns=min(times), end_unix_ns=max(times),
                callback_rows=len(times), frame_count=len(session['frames']),
                callback_times_monotonic=all(a <= b for a,b in zip(times,times[1:])),
                video_bindings=_video_binding([session], contexts)))
    return candidates


def _associate_control(source, candidates, contexts):
    associations, diagnostics = [], []
    observations = source.get('observations') or []
    for session in _control_sessions(source):
        sid, header = session['session'], session['header']
        times = [_observation_time(r) for r in observations if r.get('session') == sid and r.get('valid')]
        times = [t for t in times if t is not None]
        paths = {identity['device_path'] for identity in session['identities'] if identity.get('device_path')}
        serials = {str(identity['serial_number']) for identity in session['identities'] if identity.get('serial_number')}
        parsed = [(path, _usb_interface_path(path)) for path in paths]
        parsed = [(path, value) for path,value in parsed if value is not None]
        if len(paths) != 1 or len(parsed) != 1 or len(serials) > 1:
            diagnostics.append(f'控制会话 {sid} 缺少唯一的完整 USB 实例接口路径，不能按名称或VID/PID关联录像。')
            continue
        control_path, control = parsed[0]
        matches = []
        for candidate in candidates:
            if not times or max(times) < candidate['start_unix_ns'] or min(times) > candidate['end_unix_ns']:
                continue
            host = _host_match(header, candidate['header'])
            recorder_path = candidate['header'].get('mf_symbolic_link')
            recorder = _usb_interface_path(recorder_path)
            if not host or not recorder or control['instance_path'] != recorder['instance_path']:
                continue
            if not candidate['callback_times_monotonic'] or candidate['callback_rows'] != candidate['frame_count']:
                diagnostics.append('录像回调 UTC 缺失或原始顺序倒退，不能建立可靠范围。')
                continue
            if contexts and not any(b['usable_for_external_association'] for b in candidate['video_bindings']):
                diagnostics.append('录像日志未与所选视频逐帧结构及可用YCTC关联，不能借用其时间范围。')
                continue
            identities = session['identities']
            matches.append(dict(control_session=sid, recorder_source=candidate['source'],
                recorder_session=candidate['session'], start_unix_ns=candidate['start_unix_ns'],
                end_unix_ns=candidate['end_unix_ns'], host_match=host,
                device_path_match=dict(method='same_full_usb_instance_path_known_interface_categories',
                    control_path=control_path, recorder_path=recorder_path,
                    usb_instance_path=control['instance_path'],
                    control_interface_category=control['interface_category'],
                    recorder_interface_category=recorder['interface_category']),
                control_serial_numbers=sorted({str(i['serial_number']) for i in identities if i.get('serial_number')}),
                video_bindings=candidate['video_bindings'], independent_identity_attestation=False,
                limitations=['条件关联：同主机及完整USB实例路径主体一致，允许已知接口类别不同。',
                             '录制器没有独立序列号/SetupAPI实例核验；此处不是强设备身份认证。']))
        if len(matches) == 1:
            associations.extend(matches)
        elif len(matches) > 1:
            diagnostics.append(f'控制会话 {sid} 有 {len(matches)} 个同身份同时段录像候选，保持歧义，不合并。')
        else:
            diagnostics.append(f'控制会话 {sid} 没有唯一同电脑、完整USB实例路径及同时段的录像范围。')
    return dict(matched=bool(associations), associations=associations,
                diagnostics=list(dict.fromkeys(diagnostics)), independent_identity_attestation=False)


def _in_windows(observation, windows):
    at = _observation_time(observation)
    return at is not None and any(observation.get('session') == w['session'] and
                                 w['start_unix_ns'] <= at <= w['end_unix_ns'] for w in windows)


def _unexplained_epochs(source):
    """Retain observed epoch changes without a logged SET between raw probes."""
    valid = {r['line']:r for r in source.get('observations', []) if r.get('valid')}
    previous, wrote, active, changes = None, False, None, []
    for row in source.get('raw_records', []):
        kind = row.get('type', row.get('event'))
        if kind == 'session_start':
            previous, wrote, active = None, False, row.get('session_id')
        elif kind == 'clock_set' and row.get('session_id', active) == active:
            wrote = True
        elif kind == 'sync_sample' and row.get('_line') in valid:
            current = valid[row['_line']]
            if previous and current.get('session') == previous.get('session') and current.get('epoch') != previous.get('epoch') and not wrote:
                changes.append(dict(session=current['session'], previous_line=previous['line'], line=current['line'],
                    previous_epoch=previous['epoch'], clock_epoch=current['epoch'],
                    previous_phase=previous.get('phase'), phase=current.get('phase'),
                    previous_write_sequence=previous.get('revision'), write_sequence=current.get('revision'),
                    previous_observation_unix_ns=_observation_time(previous), at_unix_ns=_observation_time(current),
                    explanation='两次有效观测之间未记录clock_set；来源及准确改变时刻未确定。'))
            previous, wrote = current, False
    return changes


def _midpoint_observation(row):
    result = dict(row, linear_host_association_offset_ns=row['offset_ns'],
                  point_estimator='conditional_interval_midpoint' if row.get('interval_available') else
                                  'linear_host_association_unbounded')
    if row.get('interval_available'):
        result['offset_ns'] = (row['lower_ns']+row['upper_ns'])//2
    return result


def _control_summary(source, candidates, contexts):
    association = _associate_control(source, candidates, contexts)
    windows = [dict(session=a['control_session'], start_unix_ns=a['start_unix_ns'], end_unix_ns=a['end_unix_ns'],
                    recorder_source=a['recorder_source'], recorder_session=a['recorder_session'])
               for a in association['associations']]
    observations = source.get('observations') or []
    scoped = [o for o in observations if _in_windows(o, windows)] if windows else list(observations)
    unexplained = _unexplained_epochs(source)
    if windows:
        unexplained = [e for e in unexplained if _in_windows(e, windows)]
    prefix = []
    for window in windows:
        valid_times = [_observation_time(o) for o in observations if o.get('valid') and o.get('session') == window['session']]
        valid_times = [t for t in valid_times if t is not None]
        before = max((t for t in valid_times if t < window['start_unix_ns']), default=None)
        after = min((t for t in valid_times if t > window['end_unix_ns']), default=None)
        prefix.append(dict(session=window['session'], last_before_unix_ns=before, first_after_unix_ns=after,
                           observations_bracket_recording=before is not None and after is not None))
    valid = [_midpoint_observation(o) for o in scoped if o.get('valid') and o.get('offset_ns') is not None]
    phase_points = {phase:[o for o in valid if o.get('phase') == phase] for phase in ('pre_set','post_set')}
    batches = {}
    for o in phase_points['post_set']:
        if o.get('revision') is not None:
            key = (o['session'], o['revision'])
            if key not in batches or o['rtt_ns'] < batches[key]['rtt_ns']:
                batches[key] = o
    selected = sorted(batches.values(), key=lambda o:o['line'])
    plans = [('post_set_min_rtt','post_set','得一 Ego 与电脑（GloveStudio校时后·每轮最小RTT）',selected),
             ('post_set_all','post_set','得一 Ego 与电脑（GloveStudio校时后·全部样本）',phase_points['post_set']),
             ('pre_set_all','pre_set','得一 Ego 与电脑（GloveStudio校时前·全部样本）',phase_points['pre_set'])]
    result = []
    for role, phase, comparison, points in plans:
        point_lines = {o['line']:o for o in points}
        failures = [o for o in scoped if not o.get('valid') and o.get('phase') in (phase,'unknown')]
        failure_lines = {o['line'] for o in failures}
        retained = [point_lines[o['line']] if o['line'] in point_lines else o for o in scoped
                    if o['line'] in point_lines or o['line'] in failure_lines]
        widths = _uncertainty(points)
        raw_checked = sum(set(o.get('raw_wire_checked', [])) == {'request','response'} for o in points)
        reasons = list(source.get('warnings') or [])+list(association['diagnostics'])
        reasons += ['按原始四打点复算；点估计采用条件区间中点，与GloveStudio偏差显示定义一致，线性主机关联点另存。',
                    '写前、写后及每轮最小RTT分别统计；没有按偏差大小删点，全部样本统计另列。',
                    '这是已观测交换的软件时钟偏差；不认证逐帧物理采样/曝光精度。']
        if windows:
            reasons += ['条件关联至录制器电脑回调时间窗，未使用设备时间戳裁剪；首帧前、末帧后观测不并入统计。',
                        '同主机及完整USB实例路径主体一致，但缺少录制端序列号/SetupAPI实例认证。']
            for link in association['associations']:
                for binding in link['video_bindings']:
                    reasons.append(f'关联视频结构核对 {binding["checked_frames"]} 帧；可用YCTC一致 {binding["metadata_checked_frames"]} 帧，双方均缺YCTC {binding["metadata_missing_frames"]} 帧；缺失帧不补造设备时间。')
        else:
            reasons.append('未关联唯一录像范围，以下仅为独立校时日志范围，不能直接当作本次录像误差。')
        if not source.get('complete'):
            reasons.append('原日志缺少完整结束或有证据缺口，保留complete=false；已提供的可读前缀不等于完整会话。')
        if prefix and not all(p['observations_bracket_recording'] for p in prefix):
            reasons.append('录制窗口未被本控制日志前后有效观测同时包围，边界覆盖存在缺口。')
        if widths['count'] != len(points):
            reasons.append('部分观测缺少可用条件区间，保留无界线性点估计，不能把它宣称为区间中点或精度界限。')
        if unexplained:
            reasons.append(f'范围内观测到 {len(unexplained)} 次无已记录clock_set解释的epoch改变；日志未记录改变来源，不能确定具体内部时基重建或写时路径，不能宣称整段稳定同步。')
        if not points:
            state, status = '无法判断', 'unverifiable'
        elif unexplained:
            state, status = '有验时观测；轮间时基发生变化', 'clock_changes_observed'
        elif not windows:
            state, status = '独立校时日志观测（未关联录像）', 'unbound_log_observations'
        elif not source.get('complete') or failures or not all(p['observations_bracket_recording'] for p in prefix):
            state, status = '有同期软件验时观测（日志前缀/部分覆盖）', 'partial_evidence'
        elif raw_checked != len(points):
            state, status = '有解码字段观测（缺原始包）', 'decoded_observations'
        elif widths['count'] != len(points):
            state, status = '有偏差点估计，部分条件区间缺失', 'estimates_only'
        else:
            state, status = '有同期软件双端验时观测（条件关联）', 'conditional_software_observations'
        times = [_observation_time(o) for o in points]
        result.append(dict(comparison=comparison,state=state,status=status,
            scope='条件关联的本次录像电脑回调范围内；'+('每轮最小RTT写后观测' if role=='post_set_min_rtt' else '写后全部样本' if phase=='post_set' else '写前全部样本') if windows else
                  '独立GloveStudio校时日志范围，未绑定录制帧', source=source['path'],role=role,phase=phase,
            point_estimator='conditional_interval_midpoint' if widths['count'] == len(points) else
                            'mixed_conditional_midpoint_and_unbounded_linear',
            offset_stats=stats_ns([o['offset_ns'] for o in points]),
            linear_host_association_stats=stats_ns([o['linear_host_association_offset_ns'] for o in points]),
            all_sample_stats=stats_ns([o['offset_ns'] for o in phase_points[phase]]),
            all_sample_count=len(phase_points[phase]),uncertainty=widths,
            coverage_text=(f'录像范围内有效观测 {len(points)}' if windows else f'未关联日志有效观测 {len(points)}')+
                          f'；本阶段全部样本 {len(phase_points[phase])}；原始包复核 {raw_checked}/{len(points)}；失败/无效 {len(failures)}',
            reasons=list(dict.fromkeys(reasons)),observations=retained,physical_accuracy_certified=False,
            recording_windows=windows,recording_associated=bool(windows),conditional_recording_association=association,
            recording_start_unix_ns=min((w['start_unix_ns'] for w in windows),default=None),
            recording_end_unix_ns=max((w['end_unix_ns'] for w in windows),default=None),
            observation_window=dict(start_unix_ns=min(times) if times else None,end_unix_ns=max(times) if times else None),
            source_complete=bool(source.get('complete')),prefix_readable=bool(source.get('prefix_readable')),
            prefix_recording_diagnostics=prefix,prefix_brackets_recording=bool(prefix) and all(p['observations_bracket_recording'] for p in prefix),
            unexplained_epoch_changes=unexplained,unexplained_epoch_change_count=len(unexplained),
            video_bindings=[b for a in association['associations'] for b in a['video_bindings']],
            video_contexts=[{k:v for k,v in c.items() if not k.startswith('_')} for c in contexts],
            frame_epoch_verified=False,legacy_model_only=False,outside_scope_observations=len(observations)-len(scoped)))
    return result


def ego_summary(report: dict, video_paths: list[Path], progress=None, cancelled=None) -> list[dict]:
    """Return independent per-source result rows; all time statistics use µs.

    Native recorder probes are scoped by its own logged PC callback times.
    An imported MJPEG is bound only after every frame's byte offset, byte size
    and original YCTC values agree. This never invents a frame clock epoch.
    Legacy SDK correction records remain a separate model-point-only row.
    """
    sources = [source for source in report.get('sources', []) if source.get('schema') in
               (CAMERA_SCHEMA, 'legacy_sdk.sync.json')]
    if not sources:
        return []
    contexts = _video_context(video_paths, progress, cancelled) if video_paths else []
    control_sources = [source for source in sources if _is_control_source(source)]
    candidates = _recorder_candidates(sources, contexts)
    result = []
    for source in control_sources:
        if cancelled and cancelled():
            raise InterruptedError('已取消得一验时')
        result.extend(_control_summary(source, candidates, contexts))
    for source in sources:
        if cancelled and cancelled():
            raise InterruptedError('已取消得一验时')
        legacy = source.get('schema') == 'legacy_sdk.sync.json'
        if source in control_sources:
            continue
        observations = source.get('observations') or [r for r in report.get('observations', [])
                                                    if r.get('source') == source['path']]
        sessions = _callback_windows(source.get('raw_records', []))
        windows = [(s['session'], min(s['times']), max(s['times'])) for s in sessions if s['times']]
        if windows and not legacy:
            scoped = [r for r in observations if any(r.get('session') == sid and
                       (_observation_time(r) is None or start <= _observation_time(r) <= end)
                       for sid, start, end in windows)]
            scope = '本日志录制回调时间范围内的验时观测'
        else:
            scoped = list(observations)
            scope = '旧SDK日志模型点估计' if legacy else '校时日志观测范围，未绑定录制帧'
        valid = [r for r in scoped if r.get('valid') and r.get('offset_ns') is not None]
        uncertainty = _uncertainty(scoped)
        failures = [r for r in scoped if not r.get('valid')]
        source_failures = [r for r in observations if not r.get('valid')]
        outside_scope_failures = len(source_failures)-len(failures)
        raw_checked = sum(set(r.get('raw_wire_checked') or []) == {'request', 'response'} for r in valid)
        reasons = list(source.get('warnings') or [])
        if legacy:
            state, status = '仅旧校时模型点估计', 'estimates_only'
            reasons.append('clock_error_us 来自原校时模型；缺少原始双端打点，不能升级为独立验时或精度界限。')
        elif not valid:
            state, status = '无法判断', 'unverifiable'
            reasons.append('所选时间范围没有有效的得一双端验时观测。')
        elif not uncertainty['count']:
            state, status = '有偏差点估计，条件区间不可用', 'estimates_only'
        elif not source.get('complete') or failures:
            state, status = '有软件验时观测，证据存在缺口', 'partial_evidence'
        elif raw_checked != len(valid):
            state, status = '有解码字段观测（缺原始包）', 'decoded_observations'
        elif uncertainty['count'] != len(valid):
            state, status = '有软件观测，部分条件区间缺失', 'partial_evidence'
        else:
            state, status = '有软件双端验时观测', 'software_observations'
        if raw_checked < len(valid) and not legacy:
            reasons.append(f'有效观测中原始请求和响应均通过复核 {raw_checked}/{len(valid)}，其余仅复算解码字段。')
        if failures:
            reasons.append(f'保留 {len(failures)} 条失败/无效观测，未按误差大小筛选。')
        if outside_scope_failures:
            reasons.append(f'源日志另有 {outside_scope_failures} 条初始化、范围外或未定时失败；未混入录制期样本计数，原始原因仍保留。')
        if windows:
            reasons.append('按本日志电脑回调时间选取同期观测；首帧前、末帧后观测不并入本次统计。')
        bindings = _video_binding(sessions, contexts)
        if contexts and not bindings:
            reasons.append('所选视频未通过完整逐帧内容关联；仅有文件名或时间相近不能认定同一录制。')
        for binding in bindings:
            if binding['metadata_missing_frames']:
                reasons.append(f'视频与日志逐帧结构及 {binding["metadata_checked_frames"]} 帧可用YCTC一致；'
                               f'{binding["metadata_missing_frames"]} 帧双方均缺少元数据，保留为部分关联。')
            if not binding['usable_for_external_association']:
                reasons.append('全部帧均无可核对YCTC；仅结构匹配，不用于关联外部控制日志。')
        for context in contexts:
            if context.get('error'):
                reasons.append(f'视频 {Path(context["path"]).name} 无法读取：{context["error"]}')
            elif context.get('errors'):
                reasons.append(f'视频 {Path(context["path"]).name} 有解析错误：'+ '；'.join(context['errors']))
            if context.get('backward_steps'):
                reasons.append(f'视频原始时间戳倒退 {context["backward_steps"]} 次；不将播放插值作为验时。')
            if context.get('raw_timestamp_count', 0) < context.get('frame_count', 0):
                reasons.append(f'视频原始设备时间仅覆盖 {context["raw_timestamp_count"]}/{context["frame_count"]} 帧；不使用估算帧时刻填补证据。')
        reasons.append('视频 SEI 不含已确认的逐帧 clock_epoch；回调所见 epoch 不能视作曝光所属 epoch。')
        reasons.append('结果只描述已观测交换的软件时钟偏差；观测间隙、物理曝光精度和电脑相对外部UTC准确度未验收。')
        times = [r['at_unix_ns'] for r in valid if r.get('at_unix_ns') is not None]
        result.append(dict(comparison=('得一录制器旁路验时' if control_sources and not legacy else '得一 Ego 与电脑') + ('（旧模型）' if legacy else ''),
            state=state, status=status, scope=scope, source=source['path'],
            offset_stats=stats_ns([r['offset_ns'] for r in valid]), uncertainty=uncertainty,
            coverage_text=f'范围内有效观测 {len(valid)}；失败/无效 {len(failures)}；原始包复核 {raw_checked}/{len(valid)}'+
                          (f'；源范围外/未定时失败 {outside_scope_failures}' if outside_scope_failures else ''),
            reasons=list(dict.fromkeys(reasons)), observations=scoped, physical_accuracy_certified=False,
            recording_windows=[dict(session=sid, start_unix_ns=start, end_unix_ns=end) for sid, start, end in windows],
            observation_window=dict(start_unix_ns=min(times) if times else None, end_unix_ns=max(times) if times else None),
            video_bindings=bindings,
            video_contexts=[{k:v for k,v in c.items() if not k.startswith('_')} for c in contexts],
            frame_epoch_verified=False, legacy_model_only=legacy,
            source_failure_count=len(source_failures),scoped_failure_count=len(failures),
            outside_scope_failure_count=outside_scope_failures,
            outside_scope_observations=len(observations)-len(scoped)))
    return result
