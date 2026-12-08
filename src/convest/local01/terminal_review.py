"""Review successful Episode closure separately from exact success timing.

The caller supplies independently read raw metadata and published row bounds.
No terminal event or successful physical instant is invented. A terminal at the
last retained row is an explicit cleaned-Episode endpoint convention.
"""
from convest.dagger.task_outcome import resolve


def review_terminal(raw, full, metadata_range, *, user_success_confirmed):
    episode = raw['episode']
    uid = episode['episode_uid']
    if full['episode']['episode_uid'] != uid:
        raise ValueError('Raw/published Episode UID mismatch')
    start, end = episode.get('start_time_ns'), episode.get('end_time_ns')
    first, last = full['first_export_ns'], full['last_export_ns']
    if (type(start) is not int or type(end) is not int or not start <= first <= last <= end
            or full['episode'].get('start_time_ns') != start
            or full['episode'].get('end_time_ns') != end):
        raise ValueError('Raw/published time bounds do not agree')
    if not (metadata_range[0] == start and first <= last <= metadata_range[1] <= end):
        raise ValueError('Raw metadata clock does not cover the retained trajectory')
    outcome = resolve(full['episode'], full.get('effective_group'))
    if not user_success_confirmed or outcome['task_result'] != 'success':
        raise ValueError('This review requires confirmed task success')
    quality = episode.get('quality') or {}
    execution = quality.get('execution') or {}
    recording = (episode.get('run_summary') or {}).get('recording.json') or {}
    capture_failed = (recording.get('status') == 'FAILED' or bool(recording.get('error'))
                      or bool(episode.get('recording_error'))
                      or str(episode.get('end_reason') or '').startswith(('MCAP录制未完整收尾', '录制器异常退出')))
    closed = execution.get('recorder_closed') is True
    if recording.get('status') == 'COMPLETE' and not capture_failed:
        closed = True
    missing = []
    if capture_failed:
        missing += ['确认成功状态已进入故障前录制的源视频帧/原始时间戳，或有时间定位的成功复核记录',
                    '确认录制故障未丢失任务成功尾段的证据；若已丢失，需对应尾段或成功终态观测']
        status, terminal, truncated = 'success_capture_failed_terminal_mapping_unconfirmed', None, True
    elif not closed:
        missing += ['原始采集停止/录制关闭凭据（现有迁移后的文件完整性不能替代历史停止原因）',
                    '成功状态与原始录制末端关联的源帧/时间戳或有定位的人工复核记录']
        status, terminal, truncated = 'success_legacy_closure_unconfirmed', None, None
    else:
        status, terminal, truncated = 'reviewed_success_closed_recording', True, False
    events = full['events']
    selected = [(t, e) for t, e in events
                if e.get('event_type', e.get('event')) in ('run_end', 'dispatch_failure')]
    # A process run_end, stage switch, or human_end does not certify task success.
    return dict(
        episode_uid=uid, episode_id=episode.get('episode_id'), raw_root=raw['raw_root'],
        episode_outcome='success', task_success_confirmed=True,
        success_evidence='user-confirmed all 140 A/B tasks successful, 2026-12-08; reviewed-grade-outcome-v2',
        terminal_status=status, is_terminal=terminal, is_truncated=truncated,
        bootstrap_required=False if terminal is True else None,
        recorded_end_reason=episode.get('end_reason'), execution_outcome=execution.get('outcome'),
        recording_status=recording.get('status'), recording_error=recording.get('error') or episode.get('recording_error'),
        recorder_closed=execution.get('recorder_closed'), capture_closure_confirmed=bool(closed and not capture_failed),
        execution_incident=outcome['recording_incident'], recording_capture_failed=capture_failed,
        raw_start_ns=start, raw_end_ns=end, metadata_start_ns=metadata_range[0],
        metadata_end_ns=metadata_range[1], metadata_vs_episode_end_delta_ns=end-metadata_range[1],
        first_export_ns=first, last_export_ns=last, recording_end_gap_ns=end-last,
        owner_last_ns=full['owner_last_ns'], last_contexts=full['last_contexts'][-2:],
        terminal_source_timestamp=end if terminal is True else None,
        terminal_row_basis='last_retained_row_of_reviewed_successful_closed_episode' if terminal is True else None,
        terminal_row_is_proxy=terminal is True, exact_task_completion_timestamp_known=False,
        exact_task_completion_timestamp=None,
        exact_timing_missing='无独立定位的任务完成事件/成功帧；录制结束时间及阶段切换不等于最早成功时间',
        end_events=[dict(timestamp=t, event=e.get('event_type', e.get('event')), reason=e.get('reason'))
                    for t, e in selected],
        no_success_timestamp_in_reviewed_event_schema=True,
        missing_evidence=missing,
        source_hashes=dict(raw_episode_sha256=raw['episode_sha256'], raw_events_sha256=raw['events_sha256'],
                           published_context_sha256=full['context_sha256']))


def apply_review(view, audit, output, code_identity):
    """Publish a new index revision, retaining v1 and all source data unchanged."""
    import json
    from pathlib import Path
    import shutil
    import uuid
    from collections import Counter
    import pyarrow as pa
    import pyarrow.parquet as pq
    from .export import check, snapshot, digest, write_json, Published
    from .value import unresolved_value_data

    view, output = Path(view).resolve(), Path(output).absolute()
    if output.exists() or output.resolve().is_relative_to(view):
        raise ValueError('Review output must be a new directory')
    check(view)
    before_view = snapshot(view)
    info = json.loads((view/'meta/info.json').read_text())
    source_root = Path(info['source_root'])
    if output.resolve().is_relative_to(source_root.resolve()):
        raise ValueError('Review output cannot be inside source data')
    before_source = snapshot(source_root)
    report = json.loads(Path(audit).read_text())
    reviews = {r['episode_uid']: r for r in report['records']}
    sources = json.loads((view/'lineage/source_mapping.json').read_text())['episodes']
    if len(reviews) != len(report['records']) or set(reviews) != set(sources):
        raise ValueError('Review coverage differs from original view')
    stage = output.with_name('.'+output.name+'.'+uuid.uuid4().hex+'.partial')

    # Index files only, never original media. Hardlinks would change parent ctime.
    shutil.copytree(view, stage, copy_function=shutil.copy2)
    summaries = json.loads((view/'value/episodes.json').read_text())
    pf = pq.ParquetFile(view/'value/episode_value_index.parquet')
    if pf.num_row_groups != len(summaries):
        raise ValueError('Expected one value row group per Episode')
    target = stage/'value/episode_value_index.parquet'
    target.unlink()
    writer = None
    try:
        for i, summary in enumerate(summaries):
            uid = summary['episode_uid']; r = reviews[uid]; source = sources[uid]
            pub = Published(source['dataset'])
            if pub.manifest_digest != source['source_manifest_sha256']:
                raise ValueError('Published source identity changed')
            pub.bytes(source['context'])
            if digest(pub.path(source['context'])) != r['source_hashes']['published_context_sha256']:
                raise ValueError('Review context changed')
            table = pf.read_row_group(i)
            ts = table['source_timestamp']
            if (set(table['episode_uid'].to_pylist()) != {uid} or table.num_rows != r['frames']
                    or ts[0].as_py() != r['first_export_ns'] or ts[-1].as_py() != r['last_export_ns']):
                raise ValueError('Review row bounds do not bind source')
            source_ts = pub.table(source['parquet'], columns=['source_timestamp_ns'])['source_timestamp_ns']
            if not source_ts.equals(ts):
                raise ValueError('Review/source time series mismatch')
            n = table.num_rows
            previous_status = summary['ending']['terminal_status']
            for key in ('terminal_status', 'is_terminal', 'is_truncated', 'bootstrap_required'):
                values = table[key].to_pylist(); values[-1] = r[key]
                table = table.set_column(table.schema.get_field_index(key), key,
                                         pa.array(values, type=table.schema.field(key).type))
            for key, dtype, default, final in (
                ('terminal_source_timestamp', pa.int64(), None, r['terminal_source_timestamp']),
                ('terminal_row_is_proxy', pa.bool_(), False, r['terminal_row_is_proxy']),
                ('terminal_row_basis', pa.string(), None, r['terminal_row_basis']),
                ('recording_end_gap_ns', pa.int64(), None, r['recording_end_gap_ns']),
                ('exact_task_completion_timestamp_known', pa.bool_(), False, False)):
                table = table.append_column(key, pa.array([default]*(n-1)+[final], type=dtype))
            assert table['return_target'].null_count == n and table['scalar_reward'].null_count == n
            if writer is None:
                writer = pq.ParquetWriter(target, table.schema, compression='zstd')
            writer.write_table(table)
            summary['terminal_review'] = dict(r, previous_terminal_status=previous_status)
            summary['ending'].update({k:r[k] for k in ('terminal_status','is_terminal','is_truncated',
                'bootstrap_required','terminal_row_basis','terminal_source_timestamp','terminal_row_is_proxy',
                'exact_task_completion_timestamp_known','missing_evidence')})
            summary['ending']['terminal_timestamp_basis'] = r['terminal_row_basis']
            summary['terminal_evidence_confirmed'] = r['is_terminal'] is not None
    finally:
        if writer is not None:
            writer.close()
    write_json(stage/'value/episodes.json', summaries)
    coverage = json.loads((view/'value/coverage.json').read_text())
    coverage.update(terminal_status_distribution=dict(Counter(r['terminal_status'] for r in reviews.values())),
                    unknown_terminal_episodes=[u for u,r in reviews.items() if r['is_terminal'] is None],
                    terminal_confirmed_episodes=sum(r['is_terminal'] is True for r in reviews.values()),
                    exact_task_completion_timestamp_known_episodes=0)
    write_json(stage/'value/coverage.json', coverage)
    unresolved = unresolved_value_data(summaries)
    unresolved['terminal_evidence'] = [r for r in reviews.values() if r['missing_evidence']]
    write_json(stage/'value/unresolved_data.json', unresolved)
    write_json(stage/'value/terminal_review.json', report)
    protocol = json.loads((view/'meta/protocol.json').read_text())
    protocol['value']['terminal_review'] = 'v2: confirmed task success plus certified capture closure; last retained row is an explicit cleaned-Episode endpoint proxy, not the exact physical success instant. Capture failure/unknown legacy closure remains unresolved; execution fault alone is not capture failure.'
    write_json(stage/'meta/protocol.json', protocol)
    info['terminal_review_revision'] = 'v2-20261208'
    write_json(stage/'meta/info.json', info)
    write_json(stage/'meta/code_identity.json', json.loads(Path(code_identity).read_text()))
    write_json(stage/'lineage/terminal_review.json', dict(parent_view=str(view),
               parent_manifest_sha256=digest(view/'manifest.json'), audit_sha256=digest(audit)))
    assert snapshot(source_root) == before_source and snapshot(view) == before_view
    files = [dict(path=str(p.relative_to(stage)),size=p.stat().st_size,sha256=digest(p))
             for p in sorted(stage.rglob('*')) if p.is_file() and p.name not in ('manifest.json','_SUCCESS')]
    write_json(stage/'manifest.json',dict(files=files))
    write_json(stage/'_SUCCESS',dict(manifest_sha256=digest(stage/'manifest.json'),source_tree_unchanged=True))
    output.parent.mkdir(parents=True,exist_ok=True)
    stage.rename(output)
    verified = check(output)
    return dict(status='PASSED',output=str(output),check=verified,value=coverage,
                parent_view_unchanged=snapshot(view)==before_view,source_tree_unchanged=snapshot(source_root)==before_source)


if __name__ == '__main__':
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('view','audit','output','code-identity'):
        parser.add_argument('--'+name,required=True)
    args = parser.parse_args()
    print(json.dumps(apply_review(args.view,args.audit,args.output,args.code_identity),ensure_ascii=False))
