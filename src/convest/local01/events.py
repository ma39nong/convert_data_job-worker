"""Local01 weak labels on immutable normal rows; no writes and no side guessing."""
from collections import Counter, defaultdict
import math

import numpy as np

from convest.dagger.annotation_policy import reason_mapping
from convest.dagger.protocol import GROUPS, output_topic
from convest.dagger.purpose_rules import annotations

PARTS = tuple(GROUPS)
SLICES = ((0, 7), (7, 29), (29, 36), (36, 58))
OWNERSHIP_MAX_AGE_NS = 50_000_000  # NativeLoader._sample_episode, not an inferred period.


def _clock(records, name, *, strict=True):
    stamps = np.asarray([r[0] for r in records], np.int64)
    if not len(stamps) or np.any(np.diff(stamps) <= (0 if strict else -1)):
        raise ValueError('Missing/nonmonotonic ' + name)
    return stamps


def _window(provenance, native):
    """Use frozen provenance/plan. Missing/conflicting values never get a default."""
    values = [(k, x) for k, x in [('normal_provenance', provenance.get('pre_takeover_s')),
                                 ('native_load_plan', native.get('pre_takeover_s'))] if x is not None]
    if not values:
        return None, 'missing_pre_takeover_parameter'
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
           for _, v in values):
        return None, 'invalid_pre_takeover_parameter'
    if any(v != values[0][1] for _, v in values):
        return None, 'conflicting_pre_takeover_parameters'
    return float(values[0][1]), '+'.join(k for k, _ in values)


def _remaining(known, event_ids, condition, boundary, cap, horizon):
    result = np.zeros_like(cap, dtype=np.int64)
    for part in range(4):
        run = 0
        for i in range(len(known) - 1, -1, -1):
            if (i == len(known) - 1 or boundary[i]
                    or event_ids[i, part] != event_ids[i + 1, part]
                    or condition[i, part] != condition[i + 1, part]):
                run = 0
            run = run + 1 if known[i, part] else 0
            result[i, part] = min(run, int(cap[i, part]), horizon)
    return result


def analyse(columns, context, provenance, native, *, horizon=50, negative_window_s=None):
    """Return per-row/per-part labels and event audit, retaining Unknown explicitly.

    Condition -1 is an internal Unknown sentinel, not a negative condition.
    The exported condition is null when known=False. Labels are behavioral weak
    feedback, not verified error attribution or a learned critic advantage.
    """
    if type(horizon) is not int or horizon < 1:
        raise ValueError('horizon must be a positive integer')
    c = columns
    ts = np.asarray(c['source_timestamp_ns'], np.int64)
    n = len(ts)
    if not n or np.any(np.diff(ts) <= 0):
        raise ValueError('Source sample clock must strictly increase')
    for key in ('action', 'observation.state'):
        if np.shape(c[key]) != (n, 58) or not np.isfinite(c[key]).all():
            raise ValueError('Expected finite canonical58 ' + key)
    if context['episode']['episode_uid'] != provenance['source_episode_uid']:
        raise ValueError('Source UID mismatch')
    if native['dataset_fingerprint'] != provenance['native_dataset_fingerprint']:
        raise ValueError('Native fingerprint does not bind normal provenance')
    if native['episode_uid'] != provenance['source_episode_uid']:
        raise ValueError('Native action clock UID mismatch')
    control = context['control']
    st = _clock(control['ownership'], 'ownership')
    ct = _clock(control['contexts'], 'contexts', strict=False)
    owners = np.asarray([r[1] for r in control['ownership']], np.int8)
    if owners.shape != (len(st), 4) or not np.isin(owners, [0, 1, 2]).all():
        raise ValueError('Ownership must be N x 4 hold/policy/human')
    contexts = [r[1] for r in control['contexts']]
    ci = np.searchsorted(ct, st, side='right') - 1
    native_context = [contexts[max(int(i), 0)] for i in ci]
    native_ids = np.asarray([v.get('intervention_id') if type(v.get('intervention_id')) is int else -1
                             for v in native_context], np.int64)
    modes = np.asarray([str(v.get('mode', '')) for v in native_context])
    native_human_mode = np.asarray([v.startswith('HUMAN') for v in modes])
    oi = np.searchsorted(st, ts, side='right') - 1
    safe_oi = np.maximum(oi, 0)
    row_ci = np.searchsorted(ct, ts, side='right') - 1
    age = ts - st[safe_oi]
    clock_known = (oi >= 0) & (row_ci >= 0) & (age >= 0) & (age <= OWNERSHIP_MAX_AGE_NS)
    row_owners = owners[safe_oi]
    row_context = [contexts[max(int(i), 0)] for i in row_ci]
    row_ids = np.asarray([v.get('intervention_id') if type(v.get('intervention_id')) is int else -1
                          for v in row_context], np.int64)
    row_modes = np.asarray([str(v.get('mode', '')) for v in row_context])
    row_human_mode = np.asarray([v.startswith('HUMAN') for v in row_modes])
    owner_agrees = np.asarray(c['dagger.ownership']) == row_owners
    id_agrees = np.asarray(c['dagger.intervention_id']) == row_ids
    reliable = clock_known[:, None] & owner_agrees & id_agrees[:, None]
    # Native RGB uses nearest sampling within the published half-period, so a
    # camera may be slightly before OR after the numeric target. Never let an
    # image from the other side of a control transition label a local action.
    audits = provenance.get('image_audit', [])
    camera_keys = sorted({k for row in audits for k, v in row.items()
                          if isinstance(v, dict) and 'capture_timestamp_ns' in v})
    image_aligned = np.ones((n, 4), bool)
    image_future = np.zeros(n, bool)
    row_signatures = [tuple(v.get(k) for k in ('stage', 'generation', 'mode', 'intervention_id'))
                      for v in row_context]
    if len(audits) != n or len(camera_keys) != 3:
        image_aligned[:] = False
    else:
        for key in camera_keys:
            frames = [row.get(key, {}) for row in audits]
            captured = np.asarray([v.get('capture_timestamp_ns', int(t)) for v, t in zip(frames, ts)], np.int64)
            valid_frame = np.asarray([v.get('available') is True
                                      and type(v.get('capture_timestamp_ns')) is int
                                      and v.get('delta_ns') == int(stamp - t)
                                      for v, stamp, t in zip(frames, captured, ts)])
            image_future |= captured > ts
            co = np.searchsorted(st, captured, side='right') - 1
            cc = np.searchsorted(ct, captured, side='right') - 1
            sc = np.maximum(co, 0)
            image_context = [contexts[max(int(i), 0)] for i in cc]
            signatures = [tuple(v.get(k) for k in ('stage', 'generation', 'mode', 'intervention_id'))
                          for v in image_context]
            fresh = ((co >= 0) & (cc >= 0) & (captured - st[sc] <= OWNERSHIP_MAX_AGE_NS)
                     & valid_frame & np.asarray([a == b for a, b in zip(signatures, row_signatures)]))
            image_aligned &= fresh[:, None] & (owners[sc] == row_owners)
        for i, audit in enumerate(audits):
            interaction = audit.get('interaction', {})
            if interaction.get('uses_future_frames') is True or interaction.get('image_available') is False:
                image_aligned[i] = False
    reliable &= image_aligned
    masks = {}
    caps = {}
    for purpose in ('bc', 'recap'):
        mask = np.asarray(c[purpose + '.action_mask'], bool)
        cap = np.asarray(c[purpose + '.max_horizon'], np.int64)
        if mask.shape != (n, 58) or cap.shape != (n, 4) or np.any(cap < 0):
            raise ValueError('Invalid existing mask/horizon contract')
        # A partly valid body part is not promoted to a wholly reliable label.
        masks[purpose] = np.stack([mask[:, a:b].all(axis=1) for a, b in SLICES], axis=1)
        caps[purpose] = cap
    mapping = reason_mapping(context.get('reason_stage_map'))
    registry = annotations(context['episode'])
    starts, ends = defaultdict(list), defaultdict(list)
    for stamp, event in control['events']:
        kind = event.get('event_type', event.get('event'))
        identifier = event.get('intervention_id')
        if kind in ('human_start', 'human_end') and type(identifier) is int:
            (starts if kind == 'human_start' else ends)[identifier].append((int(stamp), event))
    identifiers = sorted(set(starts) | set(ends) | set(registry)
                         | set(int(x) for x in native_ids[(owners == 2).any(axis=1)] if x > 0))
    condition = np.full((n, 4), -1, np.int8)
    event_ids = np.full((n, 4), -1, np.int64)
    selected_cap = np.zeros((n, 4), np.int64)
    stage_ids = np.zeros((n, 4), np.int8)
    conflicts = np.zeros((n, 4), bool)
    events = []
    pre_s, pre_source = _window(provenance, native)
    if negative_window_s is not None:
        if (isinstance(negative_window_s,bool) or not isinstance(negative_window_s,(int,float))
                or not math.isfinite(negative_window_s) or negative_window_s<=0):
            raise ValueError('Explicit negative window must be finite and positive')
        pre_s, pre_source = float(negative_window_s), 'recap_generation.negative_window_s'
    stage_numbers = {'harvest': 1, 'pickup': 2, 'adjust': 3, 'return': 4}
    numeric = {}
    for part, name in enumerate(PARTS):
        stream = native['streams'][name + '_cmd']
        if stream['topic'] != output_topic(name):
            raise ValueError('Native action topic/body-part mismatch')
        stamps = np.asarray(stream['capture_timestamp_ns'], np.int64)
        if (not len(stamps) or np.any(np.diff(stamps) <= 0)
                or len(stream['sample_index']) != len(stamps) or not stream.get('numeric_bytes_verified')):
            raise ValueError('Unverified/nonmonotonic native action mapping')
        index = np.searchsorted(stamps, ts, side='right') - 1
        selected = np.maximum(index, 0)
        delta = ts - stamps[selected]
        valid = (index >= 0) & (delta >= 0) & (delta <= native['action_max_age_ns'])
        numeric[name] = dict(index=index, timestamp=stamps[selected], valid=valid,
                             sample_index=np.asarray(stream['sample_index'], np.int64)[selected])
        reliable[:, part] &= valid

    def assign(rows, part, ident, value, stage):
        overlap = rows & (condition[:, part] >= 0) & (event_ids[:, part] != ident)
        conflicts[overlap, part] = True
        rows = rows & ~overlap & ~conflicts[:, part]
        condition[rows, part] = value
        event_ids[rows, part] = ident
        stage_ids[rows, part] = stage_numbers[stage]
        selected_cap[rows, part] = caps['bc' if value else 'recap'][rows, part]

    for ident in identifiers:
        reason = registry.get(ident, {}).get('code')
        stage = mapping.get(reason)
        begin = starts.get(ident, [])
        finish = ends.get(ident, [])
        diagnostics = []
        start = begin[0][0] if len(begin) == 1 else None
        end = finish[0][0] if len(finish) == 1 else None
        if len(begin) != 1:
            diagnostics.append('missing_or_duplicate_human_start')
        if len(finish) != 1:
            diagnostics.append('missing_or_duplicate_human_end')
        if end is not None and start is not None and end < start:
            diagnostics.append('end_before_start')
        if finish and finish[0][1].get('incomplete'):
            diagnostics.append('incomplete_end_marker')
        if not stage:
            diagnostics.append('unaccepted_or_missing_reason')
        raw_human = ((native_ids == ident)[:, None] & (owners == 2)
                     & native_human_mode[:, None] & (ci >= 0)[:, None])
        if start is not None:
            raw_human &= (st >= start)[:, None]
        if end is not None:
            raw_human &= (st < end)[:, None]
        observed = raw_human.any(axis=0)
        if not observed.any():
            diagnostics.append('no_observed_human_ownership')
        declared = begin[0][1].get('sides') if len(begin) == 1 else None
        if not declared:
            diagnostics.append('missing_sides_preserved')
        declared_parts = np.asarray([s in (declared or []) for s in ('left', 'left', 'right', 'right')])
        if np.any(declared_parts & ~observed):
            diagnostics.append('declared_scope_wider_than_observed')
        if pre_s is None:
            diagnostics.append(pre_source)
        valid_event = start is not None and len(finish) <= 1 and (end is None or end >= start)
        later_starts = [v[0] for k, seq in starts.items() if k != ident
                        for v in seq if start is not None and v[0] > start]
        next_start = min(later_starts) if later_starts else None
        bound = min([int(st[-1]) + 1, *later_starts])
        if end is not None:
            bound = min(bound, end)
        if end is not None and next_start is not None and end > next_start:
            diagnostics.append('end_overlaps_next_intervention')
            valid_event = False
        if valid_event and stage:
            for part in range(4):
                if not observed[part]:
                    continue
                human = ((row_ids == ident) & (row_owners[:, part] == 2) & row_human_mode
                         & reliable[:, part] & masks['bc'][:, part] & (caps['bc'][:, part] > 0)
                         & (ts >= start) & (ts < bound))
                assign(human, part, ident, 1, stage)
                if pre_s is None:
                    continue
                # The last *continuous policy run* before the request, not a
                # backwards search through holds, previous corrections or gaps.
                last = int(np.searchsorted(st, start, side='left')) - 1
                if (last < 0 or start - st[last] > OWNERSHIP_MAX_AGE_NS
                        or owners[last, part] != 1 or modes[last] != 'POLICY'):
                    diagnostics.append(PARTS[part] + ':policy_not_observed_at_takeover')
                    continue
                first = last
                while (first > 0 and owners[first - 1, part] == 1 and modes[first - 1] == 'POLICY'
                       and st[first] - st[first - 1] <= OWNERSHIP_MAX_AGE_NS):
                    first -= 1
                negative = ((ts >= start - round(pre_s * 1e9)) & (ts < start)
                            & (oi >= first) & (oi <= last) & (row_owners[:, part] == 1)
                            & (row_modes == 'POLICY') & reliable[:, part]
                            & masks['recap'][:, part] & (caps['recap'][:, part] > 0))
                assign(negative, part, ident, 0, stage)
        event = dict(episode_uid=provenance['source_episode_uid'], intervention_id=ident,
                     event_key=provenance['source_episode_uid'] + ':' + str(ident),
                     reason=reason, accepted_reason=bool(stage), coarse_stage=stage,
                     human_start_ns=start, human_end_ns=end, event_bound_ns=bound,
                     requested_sides=declared, observed_human_parts=observed.tolist(),
                     part_status=['human_observed' if x else 'unknown_no_human_evidence' for x in observed],
                     pre_takeover_s=pre_s, prewindow_source=pre_source,
                     follow_trim_s=native.get('follow_trim_s'), diagnostics=sorted(set(diagnostics)),
                     label_quality='behavioral_weak_candidate_not_semantically_verified')
        first_human, last_human, released, resumed = [], [], [], []
        for part in range(4):
            indices = np.flatnonzero(raw_human[:, part])
            first_human.append(int(st[indices[0]]) if len(indices) else None)
            last_human.append(int(st[indices[-1]]) if len(indices) else None)
            release, resume = None, None
            if len(indices):
                j = int(indices[-1]) + 1
                if (j < len(st) and st[j] - st[j - 1] <= OWNERSHIP_MAX_AGE_NS
                        and owners[j, part] != 2):
                    release = int(st[j])
                options = np.flatnonzero((np.arange(len(st)) >= j) & (owners[:, part] == 1)
                                         & (modes == 'POLICY'))
                if len(options):
                    candidate = int(st[options[0]])
                    if ((next_start is None or candidate < next_start)
                            and (end is None or candidate <= end + OWNERSHIP_MAX_AGE_NS)):
                        resume = candidate
            released.append(release)
            resumed.append(resume)
        event.update(first_human_ns_by_part=first_human, last_human_ns_by_part=last_human,
                     human_release_ns_by_part=released, policy_resumed_ns_by_part=resumed)
        events.append(event)
    condition[conflicts] = -1
    event_ids[conflicts] = -1
    known = (condition >= 0) & reliable & ~conflicts
    selected_cap[~known] = 0
    # Every source discontinuity remains a boundary even if output time is compact.
    boundary = np.zeros(n, bool)
    boundary[-1] = True
    boundary[:-1] |= np.diff(ts) > OWNERSHIP_MAX_AGE_NS
    boundary[:-1] |= np.any(row_owners[1:] != row_owners[:-1], axis=1)
    for key in ('dagger.normal_segment_id', 'dagger.boundary', 'coarse_stage_index', 'task_index'):
        if key in c:
            boundary[:-1] |= np.asarray(c[key])[1:] != np.asarray(c[key])[:-1]
    signatures = [tuple(v.get(k) for k in ('stage', 'generation', 'mode', 'intervention_id'))
                  for v in row_context]
    boundary[:-1] |= np.asarray([a != b for a, b in zip(signatures, signatures[1:])])
    bounds = _remaining(known, event_ids, condition, boundary, selected_cap, horizon)
    known &= bounds > 0
    condition[~known] = -1
    for event in events:
        select = event_ids == event['intervention_id']
        positive = select & known & (condition == 1)
        negative = select & known & (condition == 0)
        event.update(positive_part_frames=int(positive.sum()), negative_part_frames=int(negative.sum()),
                     positive_rows=int(positive.any(axis=1).sum()), negative_rows=int(negative.any(axis=1).sum()),
                     same_part_pair=bool((positive.any(axis=0) & negative.any(axis=0)).any()))
        if not positive.any():
            event['diagnostics'].append('no_valid_positive_rows')
        if not negative.any():
            event['diagnostics'].append('no_valid_negative_rows')
    report = dict(rows=n, positive_rows=int(((condition == 1) & known).any(axis=1).sum()),
                  negative_rows=int(((condition == 0) & known).any(axis=1).sum()),
                  positive_part_frames=int(((condition == 1) & known).sum()),
                  negative_part_frames=int(((condition == 0) & known).sum()),
                  unknown_part_frames=int((~known).sum()), ownership_or_context_mismatch=int((~reliable).sum()),
                  image_control_boundary_part_frames=int((~image_aligned).sum()),
                  rows_with_later_camera_capture=int(image_future.sum()),
                  overlapping_candidate_part_frames=int(conflicts.sum()),
                  by_part={name: dict(positive=int((known[:, p] & (condition[:, p] == 1)).sum()),
                                      negative=int((known[:, p] & (condition[:, p] == 0)).sum()),
                                      unknown=int((~known[:, p]).sum())) for p, name in enumerate(PARTS)},
                  diagnostics=dict(Counter(x for e in events for x in e['diagnostics'])))
    return dict(condition=condition, known=known, event_ids=event_ids, valid_horizon=bounds,
                coarse_stage_id=stage_ids, numeric=numeric, events=events, statistics=report,
                observation_event_aligned=image_aligned)
