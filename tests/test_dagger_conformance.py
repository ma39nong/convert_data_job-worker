import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from dagger_fixture import episode, CARD
from convest.dagger import conformance as c
from convest.dagger.common import digest, write_json
from convest.dagger.source import signature
from convest.dagger.export import write_package


def registered(tmp_path, source, *, result='certified', status='pass', partial=False):
    folder=tmp_path/'ui/conformance/episodes'/digest(source/'manifest.json')
    report=dict(verdict=dict(result=result,reasons=[]),partial_run=partial,
                runs=[dict(episode_dir=str(source))],results=[dict(counts_toward_verdict=True,status=status)])
    write_json(folder/'report.json',report)
    write_json(folder/'binding.json',dict(schema='sharpa.dagger.recorder_evidence.v1',
        snapshot_sha256=signature(source)[0],report_sha256=digest(folder/'report.json'),result=result))
    return folder


def test_missing_evidence_is_not_certification_and_old_fake_pass_is_rejected(tmp_path):
    src=episode(tmp_path/'raw')
    assert c.recorder_evidence(src,tmp_path/'ui')['status']=='NOT_CHECKED'
    fake=dict(status='PASSED',episode_uid=json.loads((src/'episode.json').read_text())['episode_uid'],
              manifest_sha256=digest(src/'manifest.json'))
    with pytest.raises(ValueError,match='source integrity'):
        write_package(src,tmp_path/'out',CARD,purpose='bc',cameras={'cam0':'/video'},integrity_report=fake)
    assert not (tmp_path/'out').exists()


@pytest.mark.parametrize('result,status,expected',[
    ('certified','pass','PASSED'),('rejected','fail','FAILED'),('incomplete','indeterminate','INCOMPLETE')])
def test_recorder_status_preserved(tmp_path,result,status,expected):
    src=episode(tmp_path/'raw');registered(tmp_path,src,result=result,status=status)
    proof=c.recorder_evidence(src,tmp_path/'ui')
    assert proof['status']==expected and proof['approval']=='NOT_ASSERTED'


@pytest.mark.parametrize('change',['report','source','contradiction','partial','missing_report'])
def test_evidence_never_reused_after_changes_or_conflicting_result(tmp_path,change):
    src=episode(tmp_path/'raw');folder=registered(tmp_path,src,status='fail' if change=='contradiction' else 'pass',partial=change=='partial')
    if change=='report':(folder/'report.json').write_text('{}')
    if change=='source':(src/'episode.json').write_text((src/'episode.json').read_text()+'\n')
    if change=='missing_report':(folder/'report.json').unlink()
    with pytest.raises(ValueError):c.recorder_evidence(src,tmp_path/'ui')


def test_runner_binds_actual_result_and_does_not_invent_target(tmp_path,monkeypatch):
    src=episode(tmp_path/'raw');target=tmp_path/'target.yaml';target.write_text('target: {}\n')
    runs=tmp_path/'runs.yaml';runs.write_text(yaml.safe_dump({'runs':[{'episode_dir':str(src),'scenario':'S1','run_id':'actual'}]}))
    def run(cmd,check):
        assert cmd[0] and 'convest.recorder_audit' in cmd and 'dagger' in cmd
        assert target.read_text()=='target: {}\n'
        write_json(tmp_path/'out/report.json',dict(verdict=dict(result='incomplete',reasons=['missing target']),
            partial_run=False,runs=[dict(episode_dir=str(src))],results=[dict(counts_toward_verdict=True,status='indeterminate')]))
        return SimpleNamespace(returncode=2)
    monkeypatch.setattr(c.subprocess,'run',run)
    assert c.run_recorder(target,runs,tmp_path/'ui',tmp_path/'out')==2
    assert c.recorder_evidence(src,tmp_path/'ui')['status']=='INCOMPLETE'
    with pytest.raises(ValueError):c.run_recorder(target,runs,tmp_path/'ui',tmp_path/'out')


@pytest.mark.parametrize('schema',['sharpa.dagger.export.v1','dagger-batch-v1'])
def test_native_checker_refuses_masked_export_instead_of_false_certification(tmp_path,monkeypatch,schema):
    package=tmp_path/'package';write_json(package/'meta/platform_protocol.json',dict(schema=schema))
    report=tmp_path/'result.json'
    monkeypatch.setattr('sys.argv',['conformance','lerobot',str(package),'--profile','native_indexed_v2','--report',str(report)])
    monkeypatch.setattr(c.subprocess,'run',lambda *a,**k:pytest.fail('must not run incompatible checker'))
    assert c.main()==2
    assert json.loads(report.read_text())['result']=='UNSUPPORTED_PROFILE'


def test_optional_task_metadata_missing_or_null_never_invents_values(tmp_path):
    from convest.dagger.metadata import validate_annotation,task_registry
    from convest.dagger.source import annotation
    from convest.dagger.config import defaults
    src=episode(tmp_path/'raw',missing=True)
    before=(src/'episode.json').read_bytes();info=json.loads(before)
    card,enriched=annotation(src,defaults())
    assert enriched is None and card['max_duration_s'] is None
    ids=[row['intervention_id'] for row in info['dagger']['segments']]
    for remove in (False,True):
        if remove:
            info['dagger'].pop('round');info['dagger'].pop('scenario_tag')
        validate_annotation({k:info[k] for k in ('task_result','end_reason','dagger')},ids)
    task_registry(card)
    with pytest.raises(ValueError):task_registry(card,require_duration=True)
    assert (src/'episode.json').read_bytes()==before


@pytest.mark.parametrize('field,value',[('round',True),('round',-1),('scenario_tag','invented')])
def test_optional_does_not_accept_invalid_supplied_values(tmp_path,field,value):
    from convest.dagger.metadata import validate_annotation
    src=episode(tmp_path/'raw');info=json.loads((src/'episode.json').read_text());info['dagger'][field]=value
    ids=[r['intervention_id'] for r in info['dagger']['segments']]
    with pytest.raises(ValueError):validate_annotation({k:info[k] for k in ('task_result','end_reason','dagger')},ids)


def test_invalid_duration_still_rejected():
    from convest.dagger.metadata import task_registry
    for value in (-1,0,float('nan'),True,'120'):
        with pytest.raises(ValueError):task_registry(dict(CARD,max_duration_s=value))


def test_timestamp_arrow_storage_preserves_float32_and_old_double_is_rejected(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from convest.dagger.batch import verify_package,checksum_tree
    src=episode(tmp_path/'raw')
    output=tmp_path/'package'
    write_package(src,output,CARD,purpose='bc',numeric_only=True,cameras={})
    parquet=output/'data/chunk-000/episode_000000.parquet'
    table=pq.read_table(parquet)
    assert table.schema.field('timestamp').type==pa.float32()
    assert json.loads((output/'meta/info.json').read_text())['features']['timestamp']['dtype']=='float32'
    table=table.set_column(table.schema.get_field_index('timestamp'),'timestamp',table['timestamp'].cast(pa.float64()))
    pq.write_table(table,parquet);checksum_tree(output)
    with pytest.raises(ValueError,match='float32'):verify_package(output)


def test_hashed_shared_roots_are_resolved_without_allowing_external_files(tmp_path):
    ep=tmp_path/'A/episode1';ep.mkdir(parents=True)
    shared=tmp_path/'_shared'/('a'*64);shared.mkdir(parents=True)
    devices=shared/'devices.yaml';devices.write_text('devices: []\n')
    write_json(ep/'episode.json',dict(assets={'devices_ref':dict(path='../../_shared/'+('a'*64)+'/devices.yaml',sha256=digest(devices))}))
    assert c.recording_context(ep)==dict(shared_dir=str(shared.resolve()),assets_root=str((tmp_path/'_shared').resolve()))
    devices.write_text('changed')
    with pytest.raises(ValueError,match='SHA'):c.recording_context(ep)


def test_storage_stats_and_training_masked_stats_remain_distinct(tmp_path):
    import numpy as np
    import pyarrow.parquet as pq
    from convest.dagger.export import load_training_stats
    src=episode(tmp_path/'raw');out=tmp_path/'package'
    write_package(src,out,CARD,purpose='bc',numeric_only=True,cameras={})
    rows=pq.read_table(out/'data/chunk-000/episode_000000.parquet').to_pydict()
    mask=np.asarray(rows['dagger.action_mask'],bool);actions=np.asarray(rows['action'])
    standard=json.load(open(out/'meta/stats.json'));training=load_training_stats(out)
    assert standard['action']['count']==[len(actions)]
    assert standard['observation.state']['count']==[len(actions)]
    np.testing.assert_allclose(standard['action']['mean'],actions.mean(axis=0))
    np.testing.assert_array_equal(training['action']['dimension_count'],mask.sum(axis=0))
    assert np.any(mask.sum(axis=0)==0)
    assert training['action']['count'][0]==np.any(mask,axis=1).sum()<len(actions)
    # Explicit old-file fallback remains compatible with historical masked data.
    masked=(out/'meta/dagger_masked_stats.json').read_bytes()
    (out/'meta/dagger_masked_stats.json').unlink();(out/'meta/stats.json').write_bytes(masked)
    old=load_training_stats(out)
    np.testing.assert_array_equal(old['action']['mean'],training['action']['mean'])
