"""Build and read independent Local01 and Episode-value indexes. Never alters inputs.

python -m convest.local01 build --source-root FULL --catalog CATALOG.gz --output NEW
python -m convest.local01 check --view NEW
python -m convest.local01 sample --view NEW --index 0
"""
import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
import time
import uuid

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .events import analyse, PARTS, SLICES
from .value import value_rows, unresolved_value_data
from convest.dagger.protocol import GROUPS

VERSION = 'local01-evidence-v1'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def snapshot(root):
    result = []
    for file in sorted(Path(root).rglob('*')):
        if file.is_symlink():
            raise ValueError('Source symlinks are not permitted: ' + str(file))
        if file.is_file():
            st = file.stat()
            result.append([str(file.relative_to(root)), st.st_dev, st.st_ino, st.st_size,
                           st.st_mtime_ns, st.st_ctime_ns])
    return result


class Published:
    def __init__(self, root):
        self.root = Path(root)
        self.manifest_digest = digest(self.root / 'checksums.sha256')
        pairs = [s.split('  ', 1) for s in (self.root / 'checksums.sha256').read_text().splitlines()]
        self.hashes = {name: sha for sha, name in pairs}
        if len(self.hashes) != len(pairs):
            raise ValueError('Duplicate source manifest paths')
        self.used = {}

    def path(self, name):
        path = self.root / name
        if not path.resolve().is_relative_to(self.root.resolve()) or path.is_symlink():
            raise ValueError('Source reference escapes package')
        return path

    def bytes(self, name):
        data = self.path(name).read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if self.hashes.get(name) != actual:
            raise ValueError('Source metadata/numeric SHA mismatch: ' + str(self.path(name)))
        self.used[name] = actual
        return data

    def json(self, name):
        return json.loads(self.bytes(name))

    def table(self, name, columns=None):
        return pq.read_table(pa.BufferReader(self.bytes(name)), columns=columns)


def fixed(values, dtype, width, *, mask=None):
    values = np.asarray(values)
    flat_mask = None if mask is None else np.asarray(mask).reshape(-1)
    return pa.FixedSizeListArray.from_arrays(
        pa.array(values.reshape(-1), type=dtype, mask=flat_mask), width)


def event_schema():
    fields = [('episode_uid', pa.string()), ('event_key', pa.string()), ('intervention_id', pa.int64()),
              ('source_dataset', pa.string()), ('source_episode_index', pa.int64()),
              ('reason', pa.string()), ('accepted_reason', pa.bool_()), ('coarse_stage', pa.string()),
              ('human_start_ns', pa.int64()), ('human_end_ns', pa.int64()), ('event_bound_ns', pa.int64()),
              ('requested_sides', pa.list_(pa.string())), ('observed_human_parts', pa.list_(pa.bool_(), 4)),
              ('part_status', pa.list_(pa.string(), 4)), ('pre_takeover_s', pa.float64()),
              ('prewindow_source', pa.string()), ('follow_trim_s', pa.float64()),
              ('diagnostics', pa.list_(pa.string())), ('label_quality', pa.string()),
              ('positive_part_frames', pa.int64()), ('negative_part_frames', pa.int64()),
              ('positive_rows', pa.int64()), ('negative_rows', pa.int64()), ('same_part_pair', pa.bool_())]
    fields += [(key, pa.list_(pa.int64(), 4)) for key in (
        'first_human_ns_by_part', 'last_human_ns_by_part', 'human_release_ns_by_part', 'policy_resumed_ns_by_part')]
    return pa.schema(fields)


def candidate_schema(horizon):
    mapping = pa.struct([('stream_id', pa.string()), ('topic', pa.string()), ('sample_index', pa.int64()),
                         ('capture_timestamp_ns', pa.int64()), ('resampled_native_child', pa.int64()),
                         ('resampled_native_child_row', pa.int64())])
    return pa.schema([
        ('sample_index', pa.int64()), ('episode_uid', pa.string()), ('intervention_id', pa.int64()),
        ('event_key', pa.string()), ('source_dataset', pa.string()), ('source_episode_index', pa.int64()),
        ('source_timestamp', pa.int64()), ('source_frame_index', pa.int64()), ('body_part', pa.string()),
        ('body_part_id', pa.int8()), ('local01_condition', pa.int8()), ('local01_known', pa.bool_()),
        ('label_source', pa.string()), ('label_quality', pa.string()),
        ('action_mask', pa.list_(pa.bool_(), 58)), ('horizon_mask', pa.list_(pa.bool_(), horizon)),
        ('valid_horizon', pa.int32()), ('start_frame', pa.int64()), ('end_frame', pa.int64()),
        ('coarse_stage', pa.string()), ('coarse_stage_id', pa.int8()),
        ('source_coarse_stage_index', pa.int64()), ('source_action_mapping', mapping)])


def _parent_rows(provenance, n):
    child = np.full(n, -1, np.int64)
    row = np.full(n, -1, np.int64)
    offset = 0
    for seg in provenance['normal_source_segments']:
        a, b = seg['output_start'], seg['output_end']
        if a != offset or not a < b <= n or len(seg['parent_rows']) != b - a:
            raise ValueError('Incomplete resampled-parent mapping')
        child[a:b], row[a:b] = seg['native_child'], seg['parent_rows']
        offset = b
    if offset != n:
        raise ValueError('Uncovered normal source rows')
    return child, row


def candidates(c, result, provenance, native, source, ei, offset, horizon):
    rows, parts = np.nonzero(result['known'])
    total = len(rows)
    cond = result['condition'][rows, parts]
    lengths = result['valid_horizon'][rows, parts]
    ids = result['event_ids'][rows, parts]
    stages = result['coarse_stage_id'][rows, parts]
    stage_names = {1: 'harvest', 2: 'pickup', 3: 'adjust', 4: 'return'}
    action_mask = np.zeros((total, 58), bool)
    for part, (a, b) in enumerate(SLICES):
        action_mask[parts == part, a:b] = True
    hmask = np.arange(horizon)[None, :] < lengths[:, None]
    child, parent_row = _parent_rows(provenance, len(c['source_timestamp_ns']))
    uid = provenance['source_episode_uid']
    mappings = []
    for row, part in zip(rows, parts):
        name = PARTS[part]
        item = result['numeric'][name]
        stream = native['streams'][name + '_cmd']
        mappings.append(dict(stream_id=name + '_cmd', topic=stream['topic'],
                             sample_index=int(item['sample_index'][row]),
                             capture_timestamp_ns=int(item['timestamp'][row]),
                             resampled_native_child=int(child[row]),
                             resampled_native_child_row=int(parent_row[row])))
    data = dict(sample_index=np.arange(offset, offset + total), episode_uid=[uid] * total,
                intervention_id=ids, event_key=[uid + ':' + str(i) for i in ids],
                source_dataset=[str(source)] * total, source_episode_index=np.full(total, ei),
                source_timestamp=c['source_timestamp_ns'][rows], source_frame_index=c['frame_index'][rows],
                body_part=[PARTS[p] for p in parts], body_part_id=parts,
                local01_condition=cond, local01_known=np.ones(total, bool),
                label_source=['observed_human_existing_bc_mask' if x else
                              'policy_prewindow_observed_takeover_part' for x in cond],
                label_quality=['behavioral_weak_candidate_not_semantically_verified'] * total,
                action_mask=fixed(action_mask, pa.bool_(), 58), horizon_mask=fixed(hmask, pa.bool_(), horizon),
                valid_horizon=lengths, start_frame=rows, end_frame=rows + lengths,
                coarse_stage=[stage_names[int(v)] for v in stages], coarse_stage_id=stages,
                source_coarse_stage_index=c['coarse_stage_index'][rows], source_action_mapping=mappings)
    return pa.table(data, schema=candidate_schema(horizon))


def _value_schema():
    components = pa.struct([
        ('task_outcome_available', pa.bool_()), ('outcome_at_export_end', pa.bool_()),
        ('elapsed_source_delta_ns', pa.int64()), ('elapsed_clean_delta_ns', pa.int64()),
        ('takeover_start_ids', pa.list_(pa.int64())), ('policy_predecessor_event_ids', pa.list_(pa.int64())),
        ('human_control', pa.list_(pa.bool_(), 4)), ('local_feedback', pa.list_(pa.int8(), 4)),
        ('local_operation_success', pa.bool_()), ('recording_incident', pa.bool_())])
    return pa.schema([
        ('episode_uid', pa.string()), ('timestep_index', pa.int64()), ('source_timestamp', pa.int64()),
        ('source_frame_index', pa.int64()), ('observation_reference', pa.string()),
        ('state_reference', pa.string()), ('action_reference', pa.string()), ('source_mapping', pa.string()),
        ('task_prompt', pa.string()), ('coarse_stage', pa.string()), ('recorded_stage', pa.string()),
        ('source_coarse_stage_index', pa.int64()), ('ownership', pa.list_(pa.int8(), 4)),
        ('ownership_mapping_known', pa.list_(pa.bool_(), 4)),
        ('action_mapping_known', pa.list_(pa.bool_(), 4)),
        ('observation_event_aligned', pa.list_(pa.bool_(), 4)),
        ('intervention_id', pa.int64()), ('terminal_status', pa.string()), ('is_terminal', pa.bool_()),
        ('is_truncated', pa.bool_()), ('bootstrap_required', pa.bool_()), ('episode_outcome', pa.string()),
        ('existing_recap_is_terminal', pa.bool_()), ('existing_recap_reward_type', pa.int8()),
        ('reward_components', components), ('scalar_reward', pa.float64()), ('return_target', pa.float64()),
        ('return_status', pa.string()), ('source_time_gap_after', pa.bool_())])


def build(source_root, catalog_path, output, *, horizon=50, generation=None):
    source_root, output = Path(source_root).resolve(), Path(output).absolute()
    negative_window_s = None
    if generation is not None:
        from .config import validate, label_configuration
        generation = dict(generation, config=validate(generation['config']))
        if generation['config']['mode'] != 'local_intervention':
            raise ValueError('Local01 builder requires local_intervention mode')
        if Path(generation['config']['source_root']).resolve()!=source_root or horizon!=generation['config']['horizon']:
            raise ValueError('RECAP generation/source contract mismatch')
        negative_window_s = generation['config']['negative_window_s']
    if output.exists() or output.resolve().is_relative_to(source_root):
        raise ValueError('Output must be a new directory outside the input tree')
    with gzip.open(catalog_path, 'rt') as stream:
        catalog = json.load(stream)
    natives = {r['episode_uid']: r for r in catalog['records']}
    if len(natives) != len(catalog['records']):
        raise ValueError('Duplicate native catalog UID')
    before = snapshot(source_root)
    stage = output.with_name('.' + output.name + '-' + uuid.uuid4().hex + '.partial')
    for name in ('meta', 'events', 'samples', 'value', 'lineage'):
        (stage / name).mkdir(parents=True)
    sample_path = stage / 'samples/local01_candidates.parquet'
    label_path = stage / 'samples/local01_labels.parquet'
    event_path = stage / 'events/intervention_index.parquet'
    value_path = stage / 'value/episode_value_index.parquet'
    event_writer = pq.ParquetWriter(event_path, event_schema(), compression='zstd')
    sample_writer = pq.ParquetWriter(sample_path, candidate_schema(horizon), compression='zstd')
    value_writer = pq.ParquetWriter(value_path, _value_schema(), compression='zstd')
    label_writer = None
    all_events, stats, sources, value_summaries, seen = [], [], {}, [], set()
    frames = sample_count = 0
    parameter_values = Counter()
    try:
        for infofile in sorted(source_root.rglob('meta/info.json')):
            root = infofile.parent.parent
            if any(p.startswith('.') for p in root.relative_to(source_root).parts):
                continue
            published = Published(root)
            info = published.json('meta/info.json')
            if info.get('variant') != 'normal' or info.get('fps') != 30:
                raise ValueError('Local01 input must be published 30Hz full/normal')
            expected_names = [n for _, names in GROUPS.values() for n in names]
            if any(info['features'].get(key, {}).get('names') != expected_names
                   for key in ('action', 'observation.state')):
                raise ValueError('Source canonical58 joint names/order is not explicit')
            proof = published.json('_SUCCESS')
            lineage = published.json('processing/lineage.json')
            if proof['lineage_sha256'] != published.used['processing/lineage.json']:
                raise ValueError('Source completion proof mismatch')
            entries = [json.loads(s) for s in published.bytes('meta/episodes.jsonl').decode().splitlines()]
            tasks = [json.loads(s)['task'] for s in published.bytes('meta/tasks.jsonl').decode().splitlines()]
            paired_root = source_root.parent / 'RECAP' / root.relative_to(source_root)
            paired = Published(paired_root) if (paired_root / 'checksums.sha256').exists() else None
            for ep in entries:
                uid, ei, n = ep['source_episode_uid'], ep['episode_index'], ep['length']
                if uid in seen:
                    raise ValueError('Duplicate normal recording UID: ' + uid)
                seen.add(uid)
                native = natives[uid]
                data_name = info['data_path'].format(episode_chunk=ei // 1000, episode_index=ei)
                table = published.table(data_name)
                c = {k: np.asarray(v) for k, v in table.to_pydict().items()}
                if len(table) != n or not np.array_equal(c['frame_index'], np.arange(n)):
                    raise ValueError('Source frame order mismatch')
                if not np.allclose(c['timestamp'], np.arange(n) / 30, atol=1e-5):
                    raise ValueError('Source output clock is not continuous 30Hz')
                prov_name = f'processing/episode_{ei:06d}.json'
                provenance = published.json(prov_name)
                context = published.json(provenance['context_ref'])
                grade = context.get('effective_group') or (context['episode'].get('quality') or {}).get('grade')
                if grade not in ('A', 'B'):
                    raise ValueError('Only existing A/B derivatives are in scope')
                context = {**context, 'effective_group': grade}
                if (provenance['source_timestamp_ns'] != c['source_timestamp_ns'].tolist()
                        or len(provenance['image_audit']) != n):
                    raise ValueError('Normal row/provenance/image mapping mismatch')
                result = analyse(c, context, provenance, native, horizon=horizon, negative_window_s=negative_window_s)
                candidates_table = candidates(c, result, provenance, native, root, ei, sample_count, horizon)
                sample_writer.write_table(candidates_table)
                sample_count += len(candidates_table)
                labels = pa.table(dict(
                    episode_uid=[uid] * n, source_frame_index=c['frame_index'], source_timestamp=c['source_timestamp_ns'],
                    local01_condition=fixed(result['condition'], pa.int8(), 4, mask=~result['known']),
                    local01_known=fixed(result['known'], pa.bool_(), 4),
                    intervention_id_by_part=fixed(result['event_ids'], pa.int64(), 4),
                    valid_horizon=fixed(result['valid_horizon'], pa.int64(), 4)))
                if label_writer is None:
                    label_writer = pq.ParquetWriter(label_path, labels.schema, compression='zstd')
                label_writer.write_table(labels)
                for event in result['events']:
                    event.update(source_dataset=str(root), source_episode_index=ei)
                    parameter_values[str(event['pre_takeover_s'])] += 1
                if result['events']:
                    event_writer.write_table(pa.Table.from_pylist(result['events'], schema=event_schema()))
                all_events.extend(result['events'])
                stats.append(dict(episode_uid=uid, grade=grade, **result['statistics']))
                recap = None
                if paired is not None:
                    rt = paired.table(data_name, columns=['source_timestamp_ns', 'recap.reward_type', 'recap.is_terminal'])
                    recap = rt.to_pydict()
                    if recap['source_timestamp_ns'] != c['source_timestamp_ns'].tolist():
                        raise ValueError('Paired RECAP clock mismatch')
                vrows, vs = value_rows(c, context, provenance, result, fps=30, tasks=tasks, recap=recap)
                for row in vrows:
                    ref = dict(dataset=str(root), episode_index=ei, frame_index=row['source_frame_index'])
                    row['observation_reference'] = json.dumps({**ref, 'video_keys': [k for k, v in info['features'].items() if v['dtype'] == 'video'], 'audit': prov_name}, separators=(',', ':'))
                    row['state_reference'] = json.dumps({**ref, 'parquet': data_name, 'column': 'observation.state'}, separators=(',', ':'))
                    row['action_reference'] = json.dumps({**ref, 'parquet': data_name, 'column': 'action'}, separators=(',', ':'))
                    row['source_mapping'] = 'lineage/source_mapping.json#/episodes/' + uid
                value_writer.write_table(pa.Table.from_pylist(vrows, schema=_value_schema()))
                value_summaries.append(vs)
                for key, feature in info['features'].items():
                    if feature['dtype'] != 'video':
                        continue
                    name = info['video_path'].format(episode_chunk=ei // 1000, episode_index=ei, video_key=key)
                    if name not in published.hashes or not published.path(name).is_file() or published.path(name).stat().st_size <= 0:
                        raise ValueError('Missing published video reference')
                slim = {k: v for k, v in native.items() if k != 'streams'}
                slim['streams'] = {k: {a: b for a, b in v.items() if a not in ('capture_timestamp_ns', 'sample_index')}
                                   for k, v in native['streams'].items()}
                sources[uid] = dict(dataset=str(root), episode_index=ei, frames=n, parquet=data_name,
                                    provenance=prov_name, context=provenance['context_ref'], native=slim,
                                    source_manifest_sha256=published.manifest_digest,
                                    video_references={k: info['video_path'].format(episode_chunk=ei // 1000, episode_index=ei, video_key=k)
                                                      for k, v in info['features'].items() if v['dtype'] == 'video'})
                frames += n
                print('INDEXED', uid, n, len(candidates_table), flush=True)
            if digest(root / 'checksums.sha256') != published.manifest_digest:
                raise ValueError('Source manifest changed while indexing')
            if paired and digest(paired_root / 'checksums.sha256') != paired.manifest_digest:
                raise ValueError('Paired reward source changed while indexing')
    finally:
        event_writer.close()
        sample_writer.close()
        value_writer.close()
        if label_writer:
            label_writer.close()
    if not seen or snapshot(source_root) != before:
        raise ValueError('No input recordings or source tree changed')
    summary = dict(recordings=len(seen), frames=frames, events=len(all_events), candidate_part_samples=sample_count,
                   positive_candidate_rows=sum(s['positive_rows'] for s in stats),
                   negative_candidate_rows=sum(s['negative_rows'] for s in stats),
                   positive_part_samples=sum(s['positive_part_frames'] for s in stats),
                   negative_part_samples=sum(s['negative_part_frames'] for s in stats),
                   unknown_part_frames=sum(s['unknown_part_frames'] for s in stats),
                   events_with_positive=sum(e['positive_rows'] > 0 for e in all_events),
                   events_with_negative=sum(e['negative_rows'] > 0 for e in all_events),
                   same_part_pair_events=sum(e['same_part_pair'] for e in all_events),
                   events_with_observed_human=sum(any(e['observed_human_parts']) for e in all_events),
                   accepted_reason_events=sum(e['accepted_reason'] for e in all_events),
                   reason_distribution=dict(Counter(e['reason'] for e in all_events)),
                   by_part={p: {key: sum(s['by_part'][p][key] for s in stats)
                                for key in ('positive', 'negative', 'unknown')} for p in PARTS},
                   episodes_without_intervention=sum(not any(e['episode_uid'] == u for e in all_events) for u in seen),
                   prewindow_parameters=dict(parameter_values), source_tree_unchanged=True,
                   diagnostics=dict(Counter(x for e in all_events for x in e['diagnostics'])))
    write_json(stage / 'meta/event_statistics.json', dict(summary=summary, episodes=stats))
    write_json(stage / 'events/unresolved_events.json', [e for e in all_events if
               not e['positive_rows'] or not e['negative_rows'] or any(x in e['diagnostics'] for x in (
                   'missing_or_duplicate_human_start', 'missing_or_duplicate_human_end', 'incomplete_end_marker',
                   'end_before_start', 'end_overlaps_next_intervention'))])
    write_json(stage / 'lineage/source_mapping.json', dict(schema=VERSION, episodes=sources,
                                                         native_catalog_sha256=digest(catalog_path)))
    write_json(stage / 'lineage/source_snapshot.json', dict(root=str(source_root), before=before,
                                                          after=snapshot(source_root), unchanged=True))
    coverage = dict(recordings=len(value_summaries), frames=frames, episode_coverage=1.0,
                    terminal_status_distribution=dict(Counter(v['ending']['terminal_status'] for v in value_summaries)),
                    outcome_distribution=dict(Counter(v['ending']['episode_outcome'] for v in value_summaries)),
                    reward_field_coverage={k: sum(v['reward_coverage'][k] for v in value_summaries)
                                           for k in value_summaries[0]['reward_coverage']},
                    takeover_events=len(all_events), return_targets_materialized=0,
                    recorded_duration_available=sum(v['recorded_duration_s'] is not None for v in value_summaries),
                    ownership_mapping_known_rows=sum(v['ownership_mapping_known_rows'] for v in value_summaries),
                    action_mapping_known_rows=sum(v['action_mapping_known_rows'] for v in value_summaries),
                    observation_event_aligned_rows=sum(v['observation_event_aligned_rows'] for v in value_summaries),
                    takeover_events_linked_to_policy_step=sum(x['preceding_policy_timestep_global'] is not None
                                                             for v in value_summaries for x in v['takeover_links']),
                    unknown_terminal_episodes=[v['episode_uid'] for v in value_summaries if not v['terminal_evidence_confirmed']])
    write_json(stage / 'value/coverage.json', coverage)
    write_json(stage / 'value/episodes.json', value_summaries)
    write_json(stage / 'value/unresolved_data.json', unresolved_value_data(value_summaries))
    write_json(stage / 'value/reward_configuration.json', dict(
        status='unassigned', task_success_weight=None, task_failure_weight=None, elapsed_time_weight=None,
        takeover_cost=None, takeover_attribution_rule=None, discount_factor=None,
        return_normalization=None, bin_edges=None, bin_count_requested=201, bins_materialized=False))
    write_json(stage / 'meta/protocol.json', dict(
        version=VERSION, parts=[dict(id=i, name=p, channels=[a, b], names=list(GROUPS[p][1])) for i, (p, (a, b)) in enumerate(zip(PARTS, SLICES))],
        local01=dict(conditions={'0': 'weak negative candidate', '1': 'weak positive candidate', 'null': 'Unknown, no local supervision'},
                     known='N x 4, retained independently', action_mask='58 bool; only the selected part',
                     horizon_mask=f'{horizon} bool; contiguous prefix, never jump over a boundary',
                     label_source='observed ownership plus approved reason and existing valid action masks; not semantic proof'),
        source_frame_index='Frame in referenced cleaned normal LeRobot episode, not a universal raw camera frame',
        source_action_mapping='Causal ZOH native topic sample_index and publish timestamp; raw MCAP identity in lineage',
        parent_rows='Resampled native-child row index, not the original MCAP message index',
        time='Raw int64 source ns for event association; continuous 30Hz cleaned index for storage',
        value=dict(inputs=['observation_reference', 'state_reference', 'task_prompt', 'coarse_stage'],
                   action_reference='Audit/provenance only, NOT a Value Model input',
                   reward_components='Evidence only; no cost, discount, reward scale or bin range chosen',
                   terminal='Only final exported row can carry Episode ending; intervention/cleaning boundaries are not terminal',
                   unknown_terminal='Nullable flags; existing RECAP terminal retained separately',
                   scalar_return='Null until explicit unified reward configuration; never substitute zero'),
        verification='Used metadata and numeric SHA checked; existing video certification inherited, file references checked; no full video re-decode',
        training_started=False))
    write_json(stage / 'meta/info.json', dict(schema=VERSION, created_ns=time.time_ns(), fps=30,
                                             horizon=horizon, summary=summary, source_root=str(source_root)))
    if generation is not None:
        write_json(stage / 'meta/generation.json', dict(**generation, labels=label_configuration(generation['config']),
                   native_catalog_sha256=digest(catalog_path), source_identities={u:dict(dataset=s['dataset'],
                       source_manifest_sha256=s['source_manifest_sha256'],native_fingerprint=s['native']['dataset_fingerprint'])
                       for u,s in sources.items()}))
    files = [dict(path=str(p.relative_to(stage)), size=p.stat().st_size, sha256=digest(p))
             for p in sorted(stage.rglob('*')) if p.is_file()]
    manifest = dict(files=files)
    if generation is not None:
        manifest['generation'] = generation
    write_json(stage / 'manifest.json', manifest)
    write_json(stage / '_SUCCESS', dict(manifest_sha256=digest(stage / 'manifest.json'), source_tree_unchanged=True))
    output.parent.mkdir(parents=True, exist_ok=True)
    stage.rename(output)
    return dict(status='PASSED', output=str(output), local01=summary, value=coverage)


def check(view):
    view = Path(view)
    if json.loads((view/'meta/info.json').read_text()).get('local_recap_format')=='local-recap-lerobot-v1':
        from .lerobot_export import verify
        return verify(view)
    manifest = json.loads((view / 'manifest.json').read_text())
    if json.loads((view / '_SUCCESS').read_text())['manifest_sha256'] != digest(view / 'manifest.json'):
        raise ValueError('View completion proof mismatch')
    for row in manifest['files']:
        file = view / row['path']
        if (not file.resolve().is_relative_to(view.resolve()) or file.stat().st_size != row['size']
                or digest(file) != row['sha256']):
            raise ValueError('View SHA mismatch: ' + row['path'])
    info = json.loads((view / 'meta/info.json').read_text())
    for name, count in [('samples/local01_candidates.parquet', info['summary']['candidate_part_samples']),
                        ('samples/local01_labels.parquet', info['summary']['frames']),
                        ('events/intervention_index.parquet', info['summary']['events']),
                        ('value/episode_value_index.parquet', info['summary']['frames'])]:
        if pq.ParquetFile(view / name).metadata.num_rows != count:
            raise ValueError('View coverage mismatch: ' + name)
    return dict(status='PASSED', files=len(manifest['files']), **info['summary'])


def read_chunk(view, index):
    """Read numeric targets and video references, without decoding/copying video."""
    view = Path(view)
    info = json.loads((view / 'meta/info.json').read_text())
    if info.get('local_recap_format')=='local-recap-lerobot-v1':
        raise ValueError('Standard Local RECAP uses LeRobotDataset / OpenPI DataLoader; read_chunk is legacy audit-only')
    pf = pq.ParquetFile(view / 'samples/local01_candidates.parquet')
    if index < 0 or index >= pf.metadata.num_rows:
        raise IndexError(index)
    offset = 0
    for group in range(pf.num_row_groups):
        count = pf.metadata.row_group(group).num_rows
        if index < offset + count:
            row = pf.read_row_group(group).slice(index - offset, 1).to_pylist()[0]
            break
        offset += count
    source = json.loads((view / 'lineage/source_mapping.json').read_text())['episodes'][row['episode_uid']]
    root = Path(source['dataset'])
    if digest(root / 'checksums.sha256') != source['source_manifest_sha256']:
        raise ValueError('Referenced normal changed after Local01 publication')
    data = pq.read_table(root / source['parquet'], columns=['source_timestamp_ns', 'action', 'observation.state'])
    start, length, horizon = row['source_frame_index'], row['valid_horizon'], info['horizon']
    if data['source_timestamp_ns'][start].as_py() != row['source_timestamp']:
        raise ValueError('Candidate/source row mismatch')
    action = np.zeros((horizon, 58), np.float32)
    action[:length] = np.asarray(data['action'].slice(start, length).to_pylist(), np.float32)
    weight = np.asarray(row['horizon_mask'])[:, None] & np.asarray(row['action_mask'])[None, :]
    action[~weight] = 0
    return dict(sample=row, state=np.asarray(data['observation.state'][start].as_py(), np.float32),
                action=action, action_mask=weight,
                image_references={k: dict(path=str(root / p), frame_index=start)
                                  for k, p in source['video_references'].items()})


def read_value_step(view, index):
    """Value input references/state/target only. Action is not a model input."""
    view = Path(view)
    if json.loads((view/'meta/info.json').read_text()).get('local_recap_format')=='local-recap-lerobot-v1':
        raise ValueError('Standard Local RECAP uses LeRobotDataset / OpenPI DataLoader; read_value_step is legacy audit-only')
    pf = pq.ParquetFile(view / 'value/episode_value_index.parquet')
    if not 0 <= index < pf.metadata.num_rows:
        raise IndexError(index)
    offset = 0
    for group in range(pf.num_row_groups):
        count = pf.metadata.row_group(group).num_rows
        if index < offset + count:
            row = pf.read_row_group(group).slice(index - offset, 1).to_pylist()[0]
            break
        offset += count
    source = json.loads((view / 'lineage/source_mapping.json').read_text())['episodes'][row['episode_uid']]
    root = Path(source['dataset'])
    if digest(root / 'checksums.sha256') != source['source_manifest_sha256']:
        raise ValueError('Value source changed after publication')
    table = pq.read_table(root / source['parquet'], columns=['source_timestamp_ns', 'observation.state'])
    i = row['source_frame_index']
    if table['source_timestamp_ns'][i].as_py() != row['source_timestamp']:
        raise ValueError('Value/source row mismatch')
    return dict(episode_uid=row['episode_uid'], timestep_index=row['timestep_index'],
                state=np.asarray(table['observation.state'][i].as_py(), np.float32),
                task_prompt=row['task_prompt'], coarse_stage=row['coarse_stage'],
                image_references={k: dict(path=str(root / p), frame_index=i)
                                  for k, p in source['video_references'].items()},
                return_target=row['return_target'], reward_components=row['reward_components'],
                is_terminal=row['is_terminal'], is_truncated=row['is_truncated'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    build_parser = commands.add_parser('build')
    for name in ('source-root', 'catalog', 'output'):
        build_parser.add_argument('--' + name, required=True)
    build_parser.add_argument('--horizon', type=int, default=50)
    for name in ('check', 'sample', 'value-sample'):
        command = commands.add_parser(name)
        command.add_argument('--view', required=True)
        if name in ('sample', 'value-sample'):
            command.add_argument('--index', type=int, default=0)
    args = parser.parse_args()
    if args.command == 'build':
        result = build(args.source_root, args.catalog, args.output, horizon=args.horizon)
    elif args.command == 'check':
        result = check(args.view)
    elif args.command == 'sample':
        item = read_chunk(args.view, args.index)
        result = dict(sample=item['sample'], state_shape=list(item['state'].shape),
                      action_shape=list(item['action'].shape), supervised_elements=int(item['action_mask'].sum()),
                      image_references=item['image_references'])
    else:
        item = read_value_step(args.view, args.index)
        result = {**item, 'state': dict(shape=list(item['state'].shape))}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
