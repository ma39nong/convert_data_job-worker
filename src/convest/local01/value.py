"""Evidence-only Episode value index. No reward weights, returns or bins assigned."""
from collections import defaultdict

import numpy as np

from convest.dagger.stages import MAPPING
from convest.dagger.task_outcome import resolve


def ending_evidence(episode, effective_group):
    outcome = resolve(episode, effective_group)
    quality = episode.get('quality') or {}
    execution = quality.get('execution') or {}
    reason = episode.get('end_reason')
    incident = outcome['recording_incident']
    fault_prefixes = ('MCAP录制未完整收尾', '录制器异常退出', '执行/清理失败')
    system_fault = (execution.get('recorder_closed') is False
                    or str(reason or '').startswith(fault_prefixes)
                    or str(execution.get('reason') or '').startswith(fault_prefixes))
    terminal, truncated = None, None
    if reason == 'completed' and outcome['task_result'] == 'success' and not incident:
        status, terminal, truncated = 'explicit_success_completion', True, False
    elif reason == 'timeout':
        status = 'time_limit_truncation'
        terminal, truncated = (None if outcome['task_result'] == 'success' else False), True
    elif system_fault:
        # An exogenous capture fault proves a recording truncation, but not
        # whether the reviewed task had already completed at its final sample.
        status, terminal, truncated = 'recording_or_execution_fault_truncation', None, True
    elif reason in ('operator stop', 'operator_stop'):
        # "operator stop" alone does not say "stopped before task completion".
        status = 'operator_stopped_capture_task_terminal_unconfirmed'
    elif reason in ('abort_unrecoverable', 'abort_safety'):
        if outcome['task_result'] == 'failure':
            status, terminal, truncated = 'explicit_task_failure', True, False
        else:
            status = 'old_abort_conflicts_with_reviewed_outcome'
    elif reason == 'invalid':
        status = 'old_invalid_end_requires_terminal_review'
    else:
        status = 'unconfirmed_ending_mechanism'
    return dict(episode_outcome=outcome['task_result'], outcome_evidence=outcome,
                terminal_status=status, is_terminal=terminal, is_truncated=truncated,
                bootstrap_required=(True if terminal is False and truncated is True else
                                    False if terminal is True else None),
                end_reason=reason, execution_outcome=execution.get('outcome'),
                recorder_closed=execution.get('recorder_closed'), recording_incident=incident,
                terminal_timestamp_basis='last_exported_valid_row_when_explicit_completion_is_evidenced',
                exact_task_completion_timestamp_known=False)


def value_rows(columns, context, provenance, local, *, fps, tasks, recap=None):
    """Produce complete ordered rows; missing Return remains null, never zero."""
    c = columns
    ts = np.asarray(c['source_timestamp_ns'], np.int64)
    n = len(ts)
    ctrl = context['control']
    ct = np.asarray([t for t, _ in ctrl['contexts']], np.int64)
    contexts = [v for _, v in ctrl['contexts']]
    ci = np.searchsorted(ct, ts, side='right') - 1
    owner_stamps = np.asarray([t for t, _ in ctrl['ownership']], np.int64)
    native_owners = np.asarray([v for _, v in ctrl['ownership']], np.int8)
    native_ci = np.searchsorted(ct, owner_stamps, side='right') - 1
    native_modes = [contexts[max(int(i), 0)].get('mode') if i >= 0 else None for i in native_ci]
    oi = np.searchsorted(owner_stamps, ts, side='right') - 1
    safe_oi = np.maximum(oi, 0)
    control_known = ((oi >= 0) & (ci >= 0)
                     & (ts - owner_stamps[safe_oi] <= 50_000_000))[:, None]
    control_known = control_known & (native_owners[safe_oi] == np.asarray(c['dagger.ownership']))
    end = ending_evidence(context['episode'], context.get('effective_group'))
    starts_on_row, policy_cost_refs = defaultdict(list), defaultdict(list)
    event_links = []
    own = np.asarray(c['dagger.ownership'])
    for event in local['events']:
        stamp = event['human_start_ns']
        if stamp is None:
            continue
        after = int(np.searchsorted(ts, stamp, side='left'))
        before = after - 1
        if after < n:
            starts_on_row[after].append(event['intervention_id'])
        # Reward attribution is independent of accepted Local01 reasons and
        # feedback windows: even an F04 or a request with no human-follow can
        # carry an auditable request cost later, if explicitly configured.
        native_before = int(np.searchsorted(owner_stamps, stamp, side='left')) - 1
        native_policy = False
        native_stage = None
        if native_before >= 0 and stamp - owner_stamps[native_before] <= 50_000_000:
            k = int(np.searchsorted(ct, owner_stamps[native_before], side='right')) - 1
            native_policy = k >= 0 and contexts[k].get('mode') == 'POLICY'
            native_stage = MAPPING.get(contexts[k].get('stage')) if k >= 0 else None
        preceding = []
        eligible_global = np.zeros(n, bool)
        for part in range(4):
            first = native_before
            if native_policy and native_owners[native_before, part] == 1:
                while (first > 0 and native_owners[first - 1, part] == 1
                       and native_modes[first - 1] == 'POLICY'
                       and owner_stamps[first] - owner_stamps[first - 1] <= 50_000_000):
                    first -= 1
                eligible = ((ts < stamp) & (oi >= first) & (oi <= native_before)
                            & (own[:, part] == 1) & control_known[:, part])
                eligible &= np.asarray([MAPPING.get(contexts[max(int(k), 0)].get('stage')) == native_stage
                                        for k in ci])
                eligible_global |= eligible
            else:
                eligible = np.zeros(n, bool)
            rows = np.flatnonzero(eligible)
            step = int(rows[-1]) if len(rows) else None
            if (not event['observed_human_parts'][part] or not native_policy
                    or native_owners[native_before, part] != 1):
                step = None
            preceding.append(step)
            if step is not None:
                policy_cost_refs[step].append(event['intervention_id'])
        global_candidates = np.flatnonzero(eligible_global)
        global_step = int(global_candidates[-1]) if len(global_candidates) and native_policy else None
        if global_step is not None:
            policy_cost_refs[global_step].append(event['intervention_id'])
        event_links.append(dict(event_key=event['event_key'], human_start_ns=stamp,
                                preceding_exported_timestep=before if before >= 0 else None,
                                following_exported_timestep=after if after < n else None,
                                preceding_policy_timestep_by_part=preceding,
                                preceding_policy_timestep_global=global_step,
                                native_policy_sample_ns=int(owner_stamps[native_before]) if native_policy else None,
                                source_policy_stage=native_stage,
                                actual_human_observed=any(event['observed_human_parts']),
                                cost_value=None, cost_attribution='evidence_reference_only_no_cost_assigned'))
    source_start = context['episode'].get('start_time_ns')
    source_end = context['episode'].get('end_time_ns')
    recorded_duration = ((source_end - source_start) / 1e9
                         if type(source_start) is int and type(source_end) is int and source_end >= source_start
                         else None)
    rows = []
    for i in range(n):
        state = contexts[max(int(ci[i]), 0)]
        identifier = state.get('intervention_id')
        last = i == n - 1
        local_labels = [int(local['condition'][i, p]) if local['known'][i, p] else None for p in range(4)]
        rows.append(dict(
            episode_uid=provenance['source_episode_uid'], timestep_index=i, source_timestamp=int(ts[i]),
            source_frame_index=int(c['frame_index'][i]),
            task_prompt=tasks[int(c['task_index'][i])], coarse_stage=MAPPING.get(state.get('stage')),
            recorded_stage=state.get('stage'), source_coarse_stage_index=int(c['coarse_stage_index'][i]),
            ownership=own[i].astype(int).tolist(),
            ownership_mapping_known=control_known[i].tolist(),
            action_mapping_known=[bool(local['numeric'][p]['valid'][i]) for p in local['numeric']],
            observation_event_aligned=local['observation_event_aligned'][i].tolist(),
            intervention_id=identifier if type(identifier) is int else None,
            terminal_status=end['terminal_status'] if last else 'continuing',
            is_terminal=end['is_terminal'] if last else False,
            is_truncated=end['is_truncated'] if last else False,
            bootstrap_required=end['bootstrap_required'] if last else False,
            episode_outcome=end['episode_outcome'],
            existing_recap_is_terminal=bool(recap['recap.is_terminal'][i]) if recap is not None else None,
            existing_recap_reward_type=int(recap['recap.reward_type'][i]) if recap is not None else None,
            reward_components=dict(
                task_outcome_available=end['episode_outcome'] in ('success', 'failure'),
                outcome_at_export_end=last,
                elapsed_source_delta_ns=int(ts[i + 1] - ts[i]) if not last else 0,
                elapsed_clean_delta_ns=((i + 1) * 1_000_000_000 // fps - i * 1_000_000_000 // fps) if not last else 0,
                takeover_start_ids=sorted(set(starts_on_row[i])),
                policy_predecessor_event_ids=sorted(set(policy_cost_refs[i])),
                human_control=(own[i] == 2).tolist(),
                local_feedback=local_labels, local_operation_success=None,
                recording_incident=end['recording_incident']),
            scalar_reward=None, return_target=None,
            return_status='pending_explicit_reward_discount_and_scale_configuration',
            source_time_gap_after=bool(not last and ts[i + 1] - ts[i] > 50_000_000)))
    summary = dict(episode_uid=provenance['source_episode_uid'], frames=n,
                   ending=end, recorded_duration_s=recorded_duration,
                   retained_source_span_s=(int(ts[-1]) - int(ts[0])) / 1e9,
                   cleaned_duration_s=(n - 1) / fps,
                   duration_semantics='recording/retained elapsed time; independent task completion latency not annotated',
                   takeover_events=len(local['events']), takeover_links=event_links,
                   reward_coverage=dict(reviewed_task_outcome=end['episode_outcome'] in ('success', 'failure'), elapsed_time=True, takeover_events=True,
                                        local_operation_result=False, numeric_step_reward=False,
                                        scalar_return=False, distributional_bins=False),
                   observation_state_action_linked=True, timestep_order_valid=True,
                   ownership_mapping_known_rows=int(control_known.all(axis=1).sum()),
                   observation_event_aligned_rows=int(local['observation_event_aligned'].all(axis=1).sum()),
                   action_mapping_known_rows=int(np.stack([v['valid'] for v in local['numeric'].values()], axis=1).all(axis=1).sum()),
                   terminal_evidence_confirmed=end['is_terminal'] is not None,
                   return_materialized=False)
    return rows, summary


def unresolved_value_data(summaries):
    return dict(
        terminal_evidence=[dict(episode_uid=v['episode_uid'], **v['ending'])
                           for v in summaries if not v['terminal_evidence_confirmed']],
        control_mapping=[dict(episode_uid=v['episode_uid'], frames=v['frames'],
                              known_rows=v['ownership_mapping_known_rows']) for v in summaries
                         if v['ownership_mapping_known_rows'] != v['frames']],
        action_mapping=[dict(episode_uid=v['episode_uid'], frames=v['frames'],
                             known_rows=v['action_mapping_known_rows']) for v in summaries
                        if v['action_mapping_known_rows'] != v['frames']],
        observation_event_alignment=[dict(episode_uid=v['episode_uid'], frames=v['frames'],
                                          aligned_rows=v['observation_event_aligned_rows']) for v in summaries
                                     if v['observation_event_aligned_rows'] != v['frames']],
        local_operation_outcome='No independently confirmed per-operation success/failure field; not inferred from takeover or feedback',
        scalar_reward_and_return='Not materialized; explicit reward components, attribution, discount and normalization configuration required',
        bins='No 201-bin labels, clipping range or bin edges assigned')
