"""Recording incidents must not fabricate terminal task failure supervision."""
import copy
import json

import numpy as np
import pyarrow.parquet as pq
import pytest

from convest.dagger.task_outcome import resolve
from convest.dagger import purposes_v2
from convest.dagger.common import digest
from test_dagger_purposes_v2 import fixture


@pytest.mark.parametrize('raw,execution,review,expected', [
    ('success', {}, {}, 'success'),
    ('failure', {}, {}, 'failure'),
    (None, {'outcome': 'FINISHED', 'returncode': 130, 'recorder_closed': True}, {}, 'unknown'),
    ('failure', {'outcome': 'FAILED'}, {}, 'unknown'),
    ('success', {'recorder_closed': False}, {}, 'unknown'),
    ('failure', {'outcome': 'FAILED'}, {'outcome': 'failure'}, 'failure'),
    ('failure', {'outcome': 'FAILED'}, {'outcome': 'success'}, 'success'),
    (None, {'outcome': 'FINISHED'}, {'outcome': 'success'}, 'success'),
])
def test_resolve_keeps_raw_evidence_and_uses_explicit_review(raw, execution, review, expected):
    episode = dict(task_result=raw, quality=dict(execution=execution, operator_review=review,
                   annotation={'task_result': 'failure'}))
    before = copy.deepcopy(episode)
    result = resolve(episode)
    assert result['task_result'] == expected
    assert result['result_known'] == (expected in ('success', 'failure'))
    assert result['recorded_task_result'] == raw
    assert episode == before


@pytest.mark.parametrize('reason', ['MCAP录制未完整收尾：MCAP encoding queue overflow',
                                   '录制器异常退出', '执行/清理失败，退出码1'])
def test_legacy_recording_error_without_execution_block_is_unknown(reason):
    assert resolve({'task_result': 'failure', 'end_reason': reason})['task_result'] == 'unknown'


@pytest.mark.parametrize('review,expected,reward', [(None, 'unknown', 3), ('failure', 'failure', 2), ('success', 'success', 1)])
def test_actual_recap_and_bc_keep_valid_rows_and_separate_outcome(tmp_path, monkeypatch, review, expected, reward):
    normal = tmp_path/'normal'
    fixture(normal)
    original_context = purposes_v2.context
    def context(root, provenance):
        ctx = original_context(root, provenance)
        ctx['episode'].update(task_result='failure', end_reason='MCAP录制未完整收尾：MCAP encoding queue overflow',
                              quality=dict(execution=dict(outcome='FAILED', recorder_closed=True),
                                           operator_review=dict(outcome=review)))
        return ctx
    monkeypatch.setattr(purposes_v2, 'context', context)
    before = digest(normal/'checksums.sha256')
    purposes_v2.derive_v2(normal, tmp_path/'recap', 'RECAP')
    root = tmp_path/'recap/RECAP'
    cols = pq.read_table(root/'data/chunk-000/episode_000000.parquet').to_pydict()
    assert len(cols['action']) == 48
    assert cols['recap.result_known'] == [expected != 'unknown']*48
    assert cols['dagger.task_success'] == [expected == 'success']*48
    assert cols['recap.reward_type'] == [0]*47+[reward]
    assert cols['recap.is_terminal'] == [False]*47+[True]
    if expected == 'unknown':
        assert not np.asarray(cols['recap.value_mask']).any()
        assert not np.asarray(cols['dagger.action_mask']).any()
    proof = json.loads((root/'processing/episode_000000.json').read_text())
    assert proof['task_result'] == expected
    assert proof['task_outcome']['recorded_task_result'] == 'failure'
    assert proof['task_outcome']['recording_incident']
    # RECAP reuses byte-identical normal videos; BC is still independently usable.
    for video in (root/'videos').rglob('*.mp4'):
        assert digest(video) == digest(normal/video.relative_to(root))
    clips = tmp_path/'bc'
    index = purposes_v2.derive_v2(normal, clips, 'BC')
    assert set(index['outputs']) == {'F01_early', 'F02_retry', 'F03_roll'}
    assert all(v['episodes'] == 1 for v in index['outputs'].values())
    assert digest(normal/'checksums.sha256') == before
