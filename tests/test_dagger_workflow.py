from copy import deepcopy
import json
from pathlib import Path
import shutil
import numpy as np
import pyarrow.parquet as pq
import pytest
from dagger_fixture import episode,CARD,seal
from convest.dagger.common import digest,write_json
from convest.dagger.config import defaults,validate,identity
from convest.dagger.worker import Engine
from convest.dagger.batch import verify_package
from convest.dagger.export import load_action_chunk
from convest.dagger.source import archive_units


def config(tmp_path,source):
    cfg=defaults();cfg.update(directory_layout='legacy-v1',output_profile='dagger_masked_30hz_v1',prompt_mode='stage',source=str(source),local_output=str(tmp_path/'output'),batch_size=2,stable_seconds=0,upload_raw=False,upload_202=False,upload_28=False)
    return validate(cfg)


def engine(tmp_path,cfg):return Engine(tmp_path/'ui/runs'/identity(cfg),cfg)


def test_real_mcap_five_interventions_coarse_multiepisode_and_masks(tmp_path):
    a=episode(tmp_path/'raw',interventions=5);b=episode(tmp_path/'raw',name='episode1',interventions=3)
    before={str(p):digest(p) for p in (tmp_path/'raw').rglob('*') if p.is_file()}
    e=engine(tmp_path,config(tmp_path,tmp_path/'raw'));e.tick()
    items=list(e.state['items'].values());assert all(i['state']=='completed' for i in items),items
    assert all(i['validation']['recorder_conformance']=='NOT_CHECKED' for i in items)
    assert all(i['validation']['source_integrity']=='PASSED' for i in items)
    assert len(e.state['batches'])==1
    batch=e.state['batches'][0];assert len(batch['outputs'])==2
    for relative,output in batch['outputs'].items():
        root=Path(output);proof=verify_package(root);assert proof['episodes']==2
        info=json.loads((root/'meta/info.json').read_text());assert info['total_videos']==6
        index=max(range(2),key=lambda j:pq.read_metadata(root/f'data/chunk-000/episode_{j:06d}.parquet').num_rows)
        first=pq.read_table(root/f'data/chunk-000/episode_{index:06d}.parquet').to_pydict()
        assert np.asarray(first['observation.state']).shape[1]==58
        assert np.asarray(first['action']).shape[1]==58
        assert len(set(first['coarse_stage_index']))==5
        assert set(first['recorded_stage'])=={'pickup','harvest_1','adjust_in_hand','harvest_2','return_stem'}
        annotations=json.loads((root/f'annotations/subtasks/coarse/episode_{index:06d}.json').read_text())
        assert [s['label'] for s in annotations['segments']]==['pickup','harvest','adjust','harvest','return']
        assert not any(s['reviewed'] for s in annotations['segments'])
        if relative.startswith('BC'):
            mask=np.array(first['dagger.action_mask']);assert mask[:,:29].any() and not mask[:,29:].any()
            human=int(np.flatnonzero(np.asarray(first['timestamp'])>.5)[0]);chunk=load_action_chunk(Path(next(i for i in items if i['episode']=='episode0')['outputs']['BC']),human,50)
            assert chunk['action_mask'][0,:29].all() and not chunk['action_mask'][0,29:].any()
            assert not chunk['action_mask'][12:].any()
        assert (root/'meta/dagger_batch.json').exists()
        protocol=json.loads((root/'meta/platform_protocol.json').read_text())
        assert protocol['speedup'] is False
        assert protocol['output_profile']=='dagger_masked_30hz_v1'
        assert protocol['native_indexed_v2_compliant'] is False
        nested=json.loads((root/'processing/episode_000000/platform_protocol.json').read_text())
        assert nested['format_certification']['status']=='NOT_CHECKED'
        assert nested['source_integrity']['status']=='PASSED'
        standard=json.loads((root/'meta/stats.json').read_text())
        assert standard['action']['count']==[info['total_frames']]
        from convest.dagger.export import load_training_stats
        trained=load_training_stats(root)
        expected_masked=sum(np.asarray(pq.read_table(root/info['data_path'].format(episode_chunk=j//1000,episode_index=j))['dagger.action_mask'].to_pylist(),bool).sum(axis=0) for j in range(2))
        np.testing.assert_array_equal(trained['action']['dimension_count'],expected_masked)
    assert before=={str(p):digest(p) for p in (tmp_path/'raw').rglob('*') if p.is_file()}
    again=engine(tmp_path,e.cfg);again.tick();assert len(again.state['batches'])==1


def test_all_grades_archive_ab_only_and_manual_seal(tmp_path):
    for grade in 'ABCD':episode(tmp_path/'raw',grade=grade,interventions=1)
    cfg=config(tmp_path,tmp_path/'raw');cfg.update(upload_raw=True,batch_size=20)
    e=engine(tmp_path,cfg);calls=[];asset_calls=[]
    def transfer(server,source,dest,files,identity,progress=lambda **k:None,guard=lambda:None):
        guard();calls.append((str(source),str(dest)));return {'status':'committed'}
    # This case exercises archival only; failed remote recheck retains originals.
    def offline(*args):raise OSError('remote recheck unavailable')
    e.verify_backup=offline
    e.transfer=transfer;e.deliver_assets=lambda *args:asset_calls.append(args);e.tick()
    assert len(calls)==4 and len(asset_calls)==4
    assert {Path(dest) for _,dest in calls}=={Path(cfg['raw_root'])/grade/'episode0' for grade in 'ABCD'}
    assert all(Path(src).name==Path(dest).name for src,dest in calls)
    assert {i['group'] for i in e.state['items'].values() if i['outputs']}=={'A','B'}
    assert all(i['raw_state']=='uploaded' for i in e.state['items'].values())
    assert not e.state['batches'];write_json(e.root/'flush-request.json',{});e.tick()
    assert len(e.state['batches'])==1 and len(e.state['batches'][0]['outputs'])==4
    assert len(calls)==4
    units=archive_units(next((tmp_path/'raw/A').iterdir()));assert len(units)==1
    assert len(Path(units[0]['source']).name)==64


def test_missing_annotations_explicit_enrichment_and_unknown_result(tmp_path):
    path=episode(tmp_path/'raw',interventions=1,missing=True,result='unknown');cfg=config(tmp_path,tmp_path/'raw')
    info=json.loads((path/'episode.json').read_text());info['dagger'].pop('operator_id',None)
    write_json(path/'episode.json',info);seal(path)
    original=digest(path/'episode.json');e=engine(tmp_path,cfg);e.tick();item=next(iter(e.state['items'].values()))
    assert item['state']=='converted',item
    assert set(item['outputs'])=={'BC','RECAP'} and not item['excluded']
    assert not (Path(item['outputs']['BC'])/'meta/annotation_enrichment.json').exists()
    saved=json.loads((Path(item['outputs']['BC'])/'meta/episodes.jsonl').read_text())
    raw=json.loads((path/'episode.json').read_text())
    assert raw['dagger']['round'] is None and raw['dagger']['scenario_tag'] is None
    cfg.update(enrich_missing=True,success_criteria='采摘完成，番茄入篮并放回果梗',max_duration_s=120)
    e=engine(tmp_path,cfg);e.tick();item=next(iter(e.state['items'].values()));assert item['state']=='converted',item
    assert set(item['outputs'])=={'BC','RECAP'} and not item['excluded']
    assert digest(path/'episode.json')==original
    enrichment=json.loads((Path(item['outputs']['BC'])/'meta/annotation_enrichment.json').read_text());assert 'task_definition' in enrichment['filled_fields']
    assert 'operator_id' not in enrichment['dagger'] and 'operator_id' not in enrichment['filled_fields']


def test_crc_failures_and_raw_transfer_retry_do_not_publish(tmp_path):
    path=episode(tmp_path/'raw',interventions=1);cfg=config(tmp_path,tmp_path/'raw');cfg['upload_raw']=True
    data=bytearray((path/'data.mcap').read_bytes());data[-12]^=1;(path/'data.mcap').write_bytes(data);seal(path)
    e=engine(tmp_path,cfg)
    def failed(*a,**k):raise OSError('模拟断线')
    e.transfer=failed;e.tick();item=next(iter(e.state['items'].values()))
    assert item['raw_state']=='retry' and item['state']=='needs_fix' and not item['outputs'];assert not e.state['batches']


def test_config_paths_threshold_and_no_silent_missing_defaults(tmp_path):
    cfg=defaults();assert cfg['batch_size']==20 and not cfg['enrich_missing'];assert cfg['image_mode']=='three'
    cfg.update(raw_root='/another/raw',lerobot_root='/another/lerobot',normal_root='/new/normal',speedup_root='/reserved')
    assert validate(cfg)['normal_root']=='/new/normal'
    before=identity(cfg);cfg['batch_size']=7;assert identity(cfg)==before
    cfg['enrich_missing']=True
    with pytest.raises(ValueError):validate(cfg)
    cfg.update(success_criteria='真实标准',max_duration_s=float('nan'))
    with pytest.raises(ValueError):validate(cfg)


def test_four_view_real_roi_boundary_and_multi_episode_adapter(tmp_path,monkeypatch):
    from convest.dagger import roi
    from convest.dagger.batch import checksum_tree
    import av
    path=episode(tmp_path/'raw',interventions=1);cfg=config(tmp_path,tmp_path/'raw');cfg.update(image_mode='four',batch_size=1)
    def generate(root,timeline,state,settings):
        # Encoder fixture checks view routing, independent of GPU/detector assets.
        source=root/'videos/chunk-000/observation.images.cam0/episode_000000.mp4'
        dest=root/'videos/chunk-000/observation.images.interaction/episode_000000.mp4';dest.parent.mkdir(parents=True);shutil.copyfile(source,dest)
        return dict(dtype='video',shape=[48,64,3],names=['height','width','channel'],info={'video.fps':30})
    monkeypatch.setattr(roi,'generate',generate);e=engine(tmp_path,cfg);e.tick()
    batch=e.state['batches'][0];assert batch['state']=='completed',batch
    for output in batch['outputs'].values():
        root=Path(output);info=json.loads((root/'meta/info.json').read_text());assert info['total_videos']==4
        assert verify_package(root)['status']=='PASSED'
        assert load_action_chunk(root,16,episode_index=0)['action_mask'].shape[1]==58
        # Extra undeclared files invalidate a published artifact.
        (root/'undeclared.txt').write_text('invalid')
        with pytest.raises(ValueError,match='清单'):verify_package(root)


def test_two_servers_upload_retries_reuse_sealed_batch(tmp_path):
    episode(tmp_path/'raw',interventions=1);cfg=config(tmp_path,tmp_path/'raw');cfg.update(batch_size=1,upload_202=True,upload_28=True)
    e=engine(tmp_path,cfg);calls=[];fail=[True]
    def send(server,source,dest,files,identity,*args):
        calls.append(str(dest))
        if server==cfg['training_server'] and fail[0]:fail[0]=False;raise OSError('28 断线')
        return {'status':'committed','token':identity}
    e.transfer=send;e.tick();batch=e.state['batches'][0];assert batch['error']=='28 断线'
    first=batch['deliveries'].copy();batch['retry_after']=0;e.tick()
    assert batch['state']=='completed' and len(batch['deliveries'])==4
    assert len(e.state['batches'])==1 and all('/speedup/' not in p for p in calls)
    assert all(batch['deliveries'][k]==v for k,v in first.items())


def test_stage_labels_follow_applied_context_not_classifier_suggestion():
    from convest.dagger.stages import label_frames
    contexts=[(0,dict(stage='harvest_1',prompt='left pick',suggested_stage='return_stem',mode='POLICY')),
              (1000000000,dict(stage='harvest_1',prompt='left pick',mode='HUMAN_LEFT')),
              (2000000000,dict(stage='harvest_2',prompt='left pick again',mode='POLICY'))]
    out=label_frames(np.array([0,1000000000,2000000000]),contexts,{'episode_uid':'test'})
    assert out['coarse_stage_index'].tolist()==[1,1,2]
    assert out['recorded_stage'].tolist()==['harvest_1','harvest_1','harvest_2']
    assert len(out['tasks'])==1 and out['task_index'].tolist()==[0,0,0]
    goal=label_frames(np.array([0,2000000000]),contexts,{'episode_uid':'test'},prompt_mode='goal');assert len(goal['tasks'])==1
    with pytest.raises(ValueError,match='实际生效'):label_frames(np.array([0]),[(0,dict(stage=None,prompt='pick'))],{'episode_uid':'test'})


def test_causal_roi_selector_import_has_frozen_joint_names():
    from convest.dagger.crop_selector import MCP
    assert len(MCP)==4 and min(MCP)>=7 and max(MCP)<29


def test_closed_reviewed_execution_failure_remains_recap_data(tmp_path):
    path=episode(tmp_path/'raw',interventions=1,result='failure');cfg=config(tmp_path,tmp_path/'raw')
    info=json.loads((path/'episode.json').read_text());info['end_reason']='abort_safety';info['quality']['execution']['outcome']='FAILED'
    write_json(path/'episode.json',info);seal(path)
    e=engine(tmp_path,cfg);e.tick();item=next(iter(e.state['items'].values()))
    assert item['state']=='converted',item
    assert set(item['outputs'])=={'BC','RECAP'} and any('执行中断' in w for w in item['warnings'])
    rows=pq.read_table(Path(item['outputs']['RECAP'])/'data/chunk-000/episode_000000.parquet').to_pydict()
    assert all(rows['dagger.task_success'])  # Reviewed grade A is a successful task.
    assert item['task_result']=='success' and item['recorded_task_result']=='failure'


def test_old_execution_label_is_informational_but_measured_action_semantics_blocked(tmp_path):
    path=episode(tmp_path/'raw',interventions=1);cfg=config(tmp_path,tmp_path/'raw')
    info=json.loads((path/'episode.json').read_text());info['quality']['execution']['outcome']='FAILED'
    write_json(path/'episode.json',info);seal(path)
    e=engine(tmp_path,cfg);e.tick();item=next(iter(e.state['items'].values()));assert item['state']=='converted'
    info['quality']['execution']['outcome']='FINISHED';info['action_semantics']['arms']='measured_state'
    write_json(path/'episode.json',info);seal(path);e.tick()
    items=[i for i in e.state['items'].values() if i['state']!='superseded'];assert items[0]['state']=='needs_fix' and '实际下发' in items[0]['error']
