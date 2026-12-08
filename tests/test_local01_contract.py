"""Required data-contract checks only; no algorithm or training comparisons."""
import gzip
import hashlib
import json
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from convest.local01.events import analyse, PARTS
from convest.local01.value import ending_evidence, value_rows
from convest.local01.export import build, check, read_chunk, read_value_step, snapshot
from convest.dagger.protocol import GROUPS, output_topic


def recording():
    n = 60
    ts = 1_000_000_000 + np.arange(n, dtype=np.int64) * 1_000_000_000 // 30
    own = np.ones((n, 4), np.int8)
    own[12:36] = [2, 2, 0, 0]
    own[36:40] = 0
    modes = ['POLICY' if i < 12 or i >= 40 else 'HUMAN_LEFT' if i < 36 else 'HOLD'
             for i in range(n)]
    ids = np.asarray([1 if 12 <= i < 40 else -1 for i in range(n)], np.int64)
    bc = np.zeros((n, 58), bool)
    bc[21:36, :29] = True
    rec = np.ones((n, 58), bool)
    rec[12:40] = bc[12:40]
    cap = np.repeat((n - np.arange(n))[:, None], 4, axis=1)
    c = {'source_timestamp_ns': ts, 'frame_index': np.arange(n), 'timestamp': np.arange(n) / 30,
         'episode_index': np.zeros(n, np.int64), 'action': np.ones((n, 58), np.float32),
         'observation.state': np.zeros((n, 58), np.float32), 'dagger.ownership': own,
         'dagger.intervention_id': ids, 'task_index': np.zeros(n, np.int64),
         'coarse_stage_index': np.ones(n, np.int64), 'dagger.normal_segment_id': np.zeros(n, np.int64),
         'dagger.boundary': np.asarray([0 if i < 12 else 1 if i < 40 else 2 for i in range(n)]),
         'bc.action_mask': bc, 'bc.max_horizon': cap.copy(),
         'recap.action_mask': rec, 'recap.max_horizon': cap.copy()}
    controls = dict(ownership=[[int(t), x.tolist()] for t, x in zip(ts, own)],
                    contexts=[[int(t), dict(mode=m, intervention_id=int(i) if i > 0 else None,
                                          stage='harvest', generation=0)] for t, m, i in zip(ts, modes, ids)],
                    events=[[int(ts[12]), dict(event_type='human_start', intervention_id=1)],
                            [int(ts[40]), dict(event_type='human_end', intervention_id=1)]])
    ep = dict(episode_uid='fixture', start_time_ns=int(ts[0]), end_time_ns=int(ts[-1]),
              task_result='unknown', end_reason='completed', quality={'grade': 'B'},
              dagger={'segments': [dict(intervention_id=1, failure_code='F01_early')]})
    ctx = dict(episode=ep, effective_group='B', control=controls)
    prov = dict(source_episode_uid='fixture', native_dataset_fingerprint='native', pre_takeover_s=1.,
                context_ref='processing/sources/fixture.json', source_timestamp_ns=ts.tolist(),
                image_audit=[{key: dict(available=True, capture_timestamp_ns=int(t), delta_ns=0)
                              for key in ('head', 'wrist_left', 'wrist_right')} for t in ts], normal_source_segments=[dict(
                    output_start=0, output_end=n, native_child=0, parent_rows=list(range(n)))])
    native = dict(episode_uid='fixture', dataset_fingerprint='native', pre_takeover_s=1.,
                  follow_trim_s=.3, action_max_age_ns=50_000_000,
                  raw_archive='/archive/fixture', source_manifest_sha256='raw', source_integrity={}, streams={})
    for part in PARTS:
        native['streams'][part + '_cmd'] = dict(topic=output_topic(part), sample_index=list(range(n)),
                                               capture_timestamp_ns=(ts - 1_000_000).tolist(),
                                               numeric_bytes_verified=True)
    return c, ctx, prov, native


def test_observed_parts_replace_missing_or_overwide_request_scope():
    c, ctx, p, native = recording()
    for sides in (None, ['left', 'right']):
        if sides is not None:
            ctx['control']['events'][0][1]['sides'] = sides
        result = analyse(c, ctx, p, native)
        assert result['known'][:12, :2].all()
        assert (result['condition'][:12, :2] == 0).all()
        assert not result['known'][:, 2:].any()
        assert result['known'][21:36, :2].all()
        assert not result['known'][12:21].any()
        event = result['events'][0]
        assert event['observed_human_parts'] == [True, True, False, False]
        assert event['human_release_ns_by_part'][0] == int(c['source_timestamp_ns'][36])
        assert event['policy_resumed_ns_by_part'][0] == int(c['source_timestamp_ns'][40])


def test_unknown_reason_and_no_human_evidence_are_never_negative():
    c, ctx, p, native = recording()
    ctx['episode']['dagger']['segments'][0]['failure_code'] = 'F04_other'
    result = analyse(c, ctx, p, native)
    assert not result['known'].any() and (result['condition'] == -1).all()
    ctx['episode']['dagger']['segments'][0]['failure_code'] = 'F01_early'
    ctx['control']['ownership'] = [[t, [0, 0, 0, 0]] for t, _ in ctx['control']['ownership']]
    result = analyse(c, ctx, p, native)
    assert not result['known'].any()
    assert 'no_observed_human_ownership' in result['events'][0]['diagnostics']


def test_no_arbitrary_prewindow_and_no_future_control_or_action_mapping():
    c, ctx, p, native = recording()
    p.pop('pre_takeover_s')
    native.pop('pre_takeover_s')
    result = analyse(c, ctx, p, native)
    assert not ((result['condition'] == 0) & result['known']).any()
    assert ((result['condition'] == 1) & result['known']).any()
    c, ctx, p, native = recording()
    native['streams']['left_arm_cmd']['capture_timestamp_ns'] = (c['source_timestamp_ns'] + 1).tolist()
    result = analyse(c, ctx, p, native)
    assert not result['known'][0, 0]  # first source command is in the future


def test_horizon_stops_at_takeover_cleaning_and_missing_labels():
    c, ctx, p, native = recording()
    c['dagger.normal_segment_id'][6:] = 1
    result = analyse(c, ctx, p, native)
    assert result['valid_horizon'][0, 0] == 6
    assert result['valid_horizon'][6, 0] == 6
    assert result['valid_horizon'][11, 0] == 1
    assert result['valid_horizon'][21, 0] == 15
    assert result['valid_horizon'][35, 0] == 1
    assert not result['known'][36:].any()


def test_nearest_camera_must_not_cross_control_boundary():
    c, ctx, p, native = recording()
    p['image_audit'][11]['wrist_left'].update(
        capture_timestamp_ns=int(c['source_timestamp_ns'][12]),
        delta_ns=int(c['source_timestamp_ns'][12] - c['source_timestamp_ns'][11]))
    result = analyse(c, ctx, p, native)
    assert not result['known'][11].any()
    assert result['valid_horizon'][10, 0] == 1


def test_value_reward_and_ending_evidence_are_separate_from_local_labels():
    c, ctx, p, native = recording()
    local = analyse(c, ctx, p, native)
    rows, summary = value_rows(c, ctx, p, local, fps=30, tasks=['Harvest'])
    assert len(rows) == 60 and rows[-1]['is_terminal'] is True
    assert not rows[12]['is_terminal']  # a takeover is not an Episode terminal
    assert all(r['scalar_reward'] is None and r['return_target'] is None for r in rows)
    assert summary['reward_coverage']['local_operation_result'] is False
    fault = dict(ctx['episode'], end_reason='录制器异常退出', quality={'execution': {'outcome': 'FAILED'}})
    ending = ending_evidence(fault, 'B')
    assert ending['episode_outcome'] == 'success'  # do not undo reviewed A/B outcome
    assert ending['is_terminal'] is None and ending['is_truncated'] is True
    assert ending['bootstrap_required'] is None
    timeout = ending_evidence(dict(episode_uid='timeout', end_reason='timeout', task_result='unknown'), None)
    assert timeout['is_terminal'] is False and timeout['is_truncated'] is True
    assert timeout['bootstrap_required'] is True
    unknown = ending_evidence(dict(ctx['episode'], end_reason=None), 'B')
    assert unknown['is_terminal'] is None and unknown['is_truncated'] is None


def test_takeover_reward_evidence_does_not_require_local_positive_reason():
    c, ctx, p, native = recording()
    ctx['episode']['dagger']['segments'][0]['failure_code'] = 'F04_other'
    local = analyse(c, ctx, p, native)
    assert not local['known'].any()
    rows, summary = value_rows(c, ctx, p, local, fps=30, tasks=['Harvest'])
    assert rows[11]['reward_components']['policy_predecessor_event_ids'] == [1]
    assert rows[12]['reward_components']['takeover_start_ids'] == [1]
    assert summary['takeover_links'][0]['cost_value'] is None


def published_fixture(root, c, ctx, prov):
    def js(name, data):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))
    js('meta/info.json', dict(variant='normal', fps=30,
                             data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',
                             video_path='videos/{video_key}/episode_{episode_index:06d}.mp4',
                             features={'observation.images.head': {'dtype': 'video'},
                                       **{key: {'dtype': 'float32', 'names': [n for _, names in GROUPS.values() for n in names]}
                                          for key in ('action', 'observation.state')}}))
    js('meta/episodes.jsonl', dict(episode_index=0, length=60, source_episode_uid='fixture'))
    js('meta/tasks.jsonl', dict(task_index=0, task='Harvest'))
    js('processing/sources/fixture.json', ctx)
    js('processing/episode_000000.json', prov)
    js('processing/lineage.json', dict(source='native'))
    js('_SUCCESS', dict(lineage_sha256=hashlib.sha256((root / 'processing/lineage.json').read_bytes()).hexdigest()))
    target = root / 'data/chunk-000/episode_000000.parquet'
    target.parent.mkdir(parents=True)
    pq.write_table(pa.table({k: v.tolist() for k, v in c.items()}), target)
    video = root / 'videos/observation.images.head/episode_000000.mp4'
    video.parent.mkdir(parents=True)
    video.write_bytes(b'existing-video-reference-not-decoded-by-indexer')
    paths = [p for p in sorted(root.rglob('*')) if p.is_file()]
    (root / 'checksums.sha256').write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest() + '  '
                                                 + str(p.relative_to(root)) + '\n' for p in paths))


def test_export_and_numeric_chunk_are_read_only_and_unknown_is_nullable(tmp_path):
    c, ctx, prov, native = recording()
    source = tmp_path / 'full/B/batch'
    published_fixture(source, c, ctx, prov)
    catalog = tmp_path / 'catalog.json.gz'
    with gzip.open(catalog, 'wt') as stream:
        json.dump(dict(records=[native]), stream)
    before = snapshot(tmp_path / 'full')
    out = tmp_path / 'local01'
    result = build(tmp_path / 'full', catalog, out)
    assert result['status'] == check(out)['status'] == 'PASSED'
    assert before == snapshot(tmp_path / 'full')
    labels = pq.read_table(out / 'samples/local01_labels.parquet').to_pydict()
    assert labels['local01_condition'][0] == [0, 0, None, None]
    sample = read_chunk(out, 0)
    assert sample['action'].shape == sample['action_mask'].shape == (50, 58)
    assert not sample['action_mask'][:, 7:].any()  # first view supervises left arm only
    assert not sample['action_mask'][12:].any()
    assert sample['sample']['source_action_mapping']['capture_timestamp_ns'] <= sample['sample']['source_timestamp']
    assert not list(out.rglob('*.mp4'))
    value = pq.read_table(out / 'value/episode_value_index.parquet').to_pydict()
    assert value['return_target'] == [None] * 60
    assert value['is_terminal'] == [False] * 59 + [True]
    value_input = read_value_step(out, 59)
    assert 'action' not in value_input
    assert value_input['state'].shape == (58,) and value_input['return_target'] is None
    config = json.loads((out / 'value/reward_configuration.json').read_text())
    assert config['discount_factor'] is None and config['bin_edges'] is None
    with pytest.raises(ValueError, match='new directory'):
        build(tmp_path / 'full', catalog, out)


def test_terminal_revision_changes_only_ending_and_keeps_parent_source_immutable(tmp_path):
    from convest.local01.terminal_review import review_terminal, apply_review
    c,ctx,prov,native=recording()
    ctx['episode']['end_reason']='operator stop'
    ctx['episode']['quality']['execution']=dict(outcome='FINISHED',recorder_closed=True)
    source=tmp_path/'full/B/batch';published_fixture(source,c,ctx,prov)
    catalog=tmp_path/'catalog.gz'
    with gzip.open(catalog,'wt') as stream:json.dump(dict(records=[native]),stream)
    parent=tmp_path/'v1';build(tmp_path/'full',catalog,parent)
    before=snapshot(parent);before_source=snapshot(tmp_path/'full')
    old=pq.read_table(parent/'value/episode_value_index.parquet')
    assert old['is_terminal'][-1].as_py() is None
    raw=dict(episode=ctx['episode'],raw_root='/raw/fixture',episode_sha256='raw',events_sha256='events')
    full=dict(episode=ctx['episode'],effective_group='B',first_export_ns=int(c['source_timestamp_ns'][0]),
              last_export_ns=int(c['source_timestamp_ns'][-1]),owner_last_ns=int(c['source_timestamp_ns'][-1]),
              last_contexts=[],events=[],context_sha256=hashlib.sha256((source/'processing/sources/fixture.json').read_bytes()).hexdigest())
    review=review_terminal(raw,full,(full['first_export_ns'],full['last_export_ns']),user_success_confirmed=True)
    review['frames']=60
    audit=tmp_path/'audit.json';audit.write_text(json.dumps(dict(records=[review])))
    identity=tmp_path/'identity.json';identity.write_text('{}')
    out=tmp_path/'v2';result=apply_review(parent,audit,out,identity)
    assert result['parent_view_unchanged'] and result['source_tree_unchanged']
    assert snapshot(parent)==before and snapshot(tmp_path/'full')==before_source
    new=pq.read_table(out/'value/episode_value_index.parquet')
    assert new['is_terminal'][-1].as_py() is True and new['terminal_row_is_proxy'][-1].as_py()
    for key in old.column_names:
        if key not in ('terminal_status','is_terminal','is_truncated','bootstrap_required'):assert old[key].equals(new[key])
    assert (out/'samples/local01_candidates.parquet').read_bytes()==(parent/'samples/local01_candidates.parquet').read_bytes()
