import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
from convest.dagger.common import write_json,digest
from convest.dagger.native_workflow import checksums
from convest.dagger.purpose_rules import signals,monte_carlo_targets,n_step_advantage
from convest.dagger.purposes_v2 import derive_v2
from convest.dagger.training import DatasetWriter,verify
from convest.dagger.worker import Engine
from convest.dagger.config import defaults


def fixture(root,uid='sample',prompt_templates=None,reason_stage_map=None,prompt_mode=None):
 n=48;fps=10;timeline=np.arange(n,dtype=np.int64)*100_000_000+1_000_000_000
 reasons=['F01_early','F02_retry','F03_roll','F04_other'];owners=[];contexts=[];events=[]
 for i,t in enumerate(timeline):
  identifier=i//12+1;human=3<=i%12<=8
  owners.append([int(t),[2,2,0,0] if human else [1,1,1,1]])
  contexts.append([int(t),dict(mode='HUMAN_LEFT' if human else 'POLICY',intervention_id=identifier if human else None,stage='pickup',generation=identifier,prompt='original pickup')])
  if i%12==3:events.append([int(t),dict(event_type='human_start',intervention_id=identifier,sides=['left'])])
 info=dict(episode_uid=uid,task_result='success',dagger={'segments':[dict(intervention_id=i+1,failure_code=r) for i,r in enumerate(reasons)]})
 control=dict(events=events,contexts=contexts,ownership=owners)
 c={'action':np.ones((n,58),np.float32),'observation.state':np.zeros((n,58),np.float32),'source_timestamp_ns':timeline,
 'dagger.boundary':np.zeros(n,np.int64),'task_index':np.zeros(n,np.int64),'coarse_stage_index':np.ones(n,np.int64),'dagger.task_success':np.ones(n,bool)}
 for purpose in ['bc','recap']:
  m=np.zeros((n,58),bool)
  if purpose=='bc':
   for k in range(4):m[12*k+3:12*k+9,:29]=True
  else:m[:]=True
  c[purpose+'.action_mask']=m;c[purpose+'.action_weight']=m.astype(np.float32);c[purpose+'.max_horizon']=np.tile([1,1,1,1],(n,1));c[purpose+'.excluded']=~m.any(axis=1)
 # One intervention contains two physical pieces but must still count only once.
 c['bc.action_mask'][5]=False;c['bc.action_weight'][5]=0;c['bc.excluded'][5]=True
 w=DatasetWriter(root,fps,'normal',['original pickup'])
 w.add(c,(({'head':np.full((16,16,3),i*4,np.uint8)}, {}) for i in range(n)),dict(source_episode_uid=uid,parent_rows=list(range(n)),episode=info,control=control,prompt_templates=prompt_templates,reason_stage_map=reason_stage_map,prompt_mode=prompt_mode,pre_takeover_s=.2))
 w.finish('native-parent');return timeline,control,info


def test_signals_distinguish_human_pre_window_and_operator_mistake(tmp_path):
 t,c,i=fixture(tmp_path/'normal');s=signals(t,c,i,.2)
 assert (s['feedback'][1:3,:2]==-1).all() and not s['feedback_known'][1:3,2:].any()
 assert (s['feedback'][3:9,:2]==1).all()
 assert not s['feedback_known'][37:45].any() # F04 pre-window and correction unknown, never positive/negative


def test_bc_reason_shards_assign_harvest_without_touching_normal(tmp_path):
 root=tmp_path/'normal';fixture(root);before=digest(root/'checksums.sha256')
 out=tmp_path/'bc';index=derive_v2(root,out,'BC');assert set(index['outputs'])=={'F01_early','F02_retry','F03_roll'}
 assert index['ignored_reason_rows']['F04_other']==6
 for reason in index['outputs']:
  p=out/reason;assert verify(p)['frames'] in (5,6)
  table=pq.read_table(p/'data/chunk-000/episode_000000.parquet').to_pydict()
  tasks=[json.loads(s)['task'] for s in (p/'meta/tasks.jsonl').read_text().splitlines()]
  assert 'picks tomatoes' in tasks[table['task_index'][0]]
  proof=json.loads((p/'processing/episode_000000.json').read_text());assert proof['original_task_indices']==[0]*len(table['action'])
 assert index['outputs']['F01_early']['correction_count']==1
 assert digest(root/'checksums.sha256')==before
 assert derive_v2(root,out,'BC')==index


def test_recap_keeps_every_row_and_original_video_with_separate_masks(tmp_path):
 root=tmp_path/'normal';fixture(root);out=tmp_path/'recap';index=derive_v2(root,out,'RECAP');p=out/'RECAP'
 assert index['outputs']['RECAP']['frames']==48
 c=pq.read_table(p/'data/chunk-000/episode_000000.parquet').to_pydict()
 assert c['recap.trajectory_index']==list(range(48)) and c['dagger.steps_to_end']==list(range(47,-1,-1))
 assert c['recap.is_terminal']==[False]*47+[True]
 assert not np.asarray(c['dagger.action_mask'])[39:45,:].any()
 assert not np.asarray(c['recap.value_mask'])[39:45].any()
 assert c['recap.reward_type'][-1]==1 and not any(c['recap.advantage_ready'])
 original=next((root/'videos').rglob('*.mp4'));copy=next((p/'videos').rglob('*.mp4'));assert digest(original)==digest(copy)


def test_reason_queue_counts_interventions_across_normals_and_manual_flush(tmp_path):
 from convest.dagger.bc_queue import enqueue,tick
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'output'),bc_batch_size=2,upload_raw=False,upload_202=False,upload_28=False)
 e=Engine(tmp_path/'run',cfg)
 for uid in ['one','two','three']:
  normal=tmp_path/uid/'normal';fixture(normal,uid);out=tmp_path/uid/'clips';derive_v2(normal,out,'BC')
  for reason in ['F01_early','F02_retry','F03_roll']:
   enqueue(e,out/reason,'A',uid);enqueue(e,out/reason,'A',uid) # no duplication after restart/retry
  tick(e)
 q=e.state['bc_queue'];assert len(q['batches'])==3
 assert all(len(b['clips'])==2 for b in q['batches'])
 assert sum(c['state']=='pending' for c in q['clips'].values())==3
 # Resume exact durable queue, then seal incomplete reason packs explicitly.
 resumed=Engine(tmp_path/'run',cfg);tick(resumed,force=True);assert len(resumed.state['bc_queue']['batches'])==6
 for b in resumed.state['bc_queue']['batches']:
  assert b['state']=='completed' and verify(b['path'])['variant']=='BC'
 assert all('F04' not in b['reason'] for b in resumed.state['bc_queue']['batches'])


def test_paper_targets_require_explicit_penalty_and_real_critic_values():
 rewards,returns=monte_carlo_targets(True,[2,1,0],failure_cost=10)
 assert rewards.tolist()==[-1,-1,0] and returns.tolist()==[-2,-1,0]
 _,failed=monte_carlo_targets(False,[2,1,0],failure_cost=10);assert failed.tolist()==[-12,-11,-10]
 a,ready=n_step_advantage(rewards,[-3,-2,0],['x']*3,1);assert ready.all() and a.tolist()==[0,1,0]
 _,ready=n_step_advantage(rewards,[np.nan]*3,['x']*3,1);assert not ready.any()


def test_two_idle_holds_are_removed_before_and_after_policy_return():
 from convest.dagger.cleaning import inspect
 origin=1_000_000_000;t=origin+np.arange(200,dtype=np.int64)*10_000_000
 delta=np.full(200,.002);delta[35:65]=0;delta[115:155]=0
 positions=np.tile(np.cumsum(delta)[:,None],(1,7))
 arms=[(t,positions,[str(i) for i in range(7)])]*2
 report=inspect(arms,origin);cuts=[(int(r['start_ns']),int(r['end_ns'])) for r in report['runs']]
 # First quiet run is during human control, second is after policy resumes;
 # detector intentionally accepts no ownership/control-mode input.
 assert any(a<origin+500_000_000<b for a,b in cuts)
 assert any(a<origin+1_300_000_000<b for a,b in cuts)


def test_bc_upload_failure_retries_same_sealed_reason_pack(tmp_path):
 from convest.dagger.bc_queue import enqueue,tick
 root=tmp_path/'normal';fixture(root);clips=tmp_path/'clips';derive_v2(root,clips,'BC')
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),bc_batch_size=1,upload_28=True)
 e=Engine(tmp_path/'run',cfg);enqueue(e,clips/'F01_early','A','batch');calls=[]
 def fail(*args):calls.append(str(args[2]));raise OSError('link down')
 e.transfer=fail;tick(e);q=e.state['bc_queue'];assert len(q['batches'])==1 and q['batches'][0]['state']=='uploading'
 assert (Path(q['batches'][0]['path'])/'data').exists()
 e.transfer=lambda *a:dict(committed=True);e.verify_backup=lambda *a:None;tick(e,force=True)
 assert len(q['batches'])==1 and q['batches'][0]['state']=='completed'
 assert all(c['state']=='delivered' for c in q['clips'].values())
 assert '/F01_early/' in calls[0] and '/A/' not in calls[0]


def test_normal_delivery_survives_purpose_extraction_failure(tmp_path,monkeypatch):
 from convest.dagger import training_delivery,worker
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),upload_raw=False,upload_202=True,upload_28=True)
 e=Engine(tmp_path/'run',cfg);archive=tmp_path/'native';archive.mkdir();(archive/'proof').write_text('mother')
 def materialize(source,target,cfg,log):
  (target/'normal').mkdir(parents=True,exist_ok=True);(target/'normal/proof').write_text('normal')
  if cfg['purposes']:raise ValueError('BC extraction fails independently')
  return {'normal':dict(status='PASSED',variant='normal',frames=10,episodes=1)}
 monkeypatch.setattr(training_delivery,'materialize',materialize);monkeypatch.setattr(worker,'verify_package',lambda p:None)
 calls=[]
 e.transfer=lambda server,path,destination,*a:(calls.append((server['host'],Path(path).name)) or {'status':'committed'})
 e.state['items']['one']={'state':'converted'}
 b=dict(id='batch',state='uploading',outputs={'native-indexed-v2/A/batch':str(archive)},members=['one'],deliveries={},error=None)
 e.finish_batch(b)
 assert b['error']=='BC extraction fails independently'
 assert calls==[('192.168.10.202','native'),('28','normal')]
 assert '28:normal/A/batch' in b['deliveries'] and 'normal/A/batch' in b['training_outputs']
 assert (archive/'proof').exists()


def test_full_cleaning_removes_confirmed_edge_holds_without_weakening_window():
 from convest.dagger.cleaning import inspect
 t=np.arange(200,dtype=np.int64)*10_000_000
 delta=np.zeros(200);delta[70:130]=.002;q=np.tile(np.cumsum(delta)[:,None],(1,7))
 arms=[(t,q,list('abcdefg'))]*2
 old=inspect(arms,0);new=inspect(arms,0,include_edges=True)
 assert old['deleted_seconds']==0
 assert new['deleted_seconds']>.8
 assert new['motion_window_s']==.1 and new['config']['position_tolerance_rad']==1e-4
 assert all(int(r['start_ns'])>=50_000_000 and int(r['end_ns'])<=t[-1]-50_000_000 for r in new['runs'])


def test_bc_threshold_change_does_not_abandon_pending_queue():
 from convest.dagger.config import identity
 cfg=defaults();assert identity(cfg)==identity({**cfg,'bc_batch_size':cfg['bc_batch_size']+1})


def test_bc_payload_release_requires_reverified_destination_and_keeps_metadata(tmp_path):
 from convest.dagger.bc_queue import enqueue,tick,release_for_batch
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),bc_batch_size=1)
 e=Engine(tmp_path/'run',cfg);normal=tmp_path/'normal';fixture(normal)
 out=Path(cfg['local_output'])/'training'/e.root.name/'A'/'source-batch'/'BC-v2';derive_v2(normal,out,'BC')
 keys=enqueue(e,out/'F01_early','A','source-batch')
 e.transfer=lambda *a:dict(committed=True);e.verify_backup=lambda *a:None;tick(e)
 b=e.state['bc_queue']['batches'][0]
 def reject(*a):raise OSError('remote changed')
 e.verify_backup=reject
 with pytest.raises(OSError):release_for_batch(e,keys)
 assert (Path(b['path'])/'videos').exists() and (out/'F01_early/videos').exists()
 e.verify_backup=lambda *a:None;release_for_batch(e,keys);release_for_batch(e,keys)
 assert not (Path(b['path'])/'videos').exists() and not (out/'F01_early/videos').exists()
 assert (Path(b['path'])/'meta/info.json').exists() and (out/'F01_early/meta/info.json').exists()


def test_reason_threshold_combines_ab_without_losing_source_grade(tmp_path):
 from convest.dagger.bc_queue import enqueue,tick
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),bc_batch_size=2,upload_28=False)
 e=Engine(tmp_path/'run',cfg)
 for grade,uid in [('A','one'),('B','two')]:
  normal=tmp_path/uid/'normal';fixture(normal,uid);out=tmp_path/uid/'clips';derive_v2(normal,out,'BC');enqueue(e,out/'F01_early',grade,uid)
 tick(e);b=e.state['bc_queue']['batches'][0]
 assert len(e.state['bc_queue']['batches'])==1 and b['groups']==['A','B'] and len(b['clips'])==2
 assert Path(b['path']).parent.name=='F01_early'


def test_custom_correction_instruction_reaches_actual_bc_package(tmp_path):
 from convest.dagger.stages import templates
 custom=templates();custom['harvest']='Pick the selected fruit'
 normal=tmp_path/'normal';fixture(normal,prompt_templates=custom)
 before=(normal/'checksums.sha256').read_bytes()
 output=tmp_path/'BC';derive_v2(normal,output,'BC')
 for reason in ['F01_early','F02_retry','F03_roll']:
  package=output/reason
  task_map={r['task_index']:r['task'] for r in map(json.loads,(package/'meta/tasks.jsonl').read_text().splitlines())}
  for path in package.glob('data/**/*.parquet'):
   rows=pq.read_table(path).to_pydict()
   assert {task_map[i] for i in rows['task_index']}=={'Pick the selected fruit'}
  assert verify(package)['status']=='PASSED'
 assert (normal/'checksums.sha256').read_bytes()==before


def test_sequential_bc_matches_original_decoder_and_outputs(tmp_path, monkeypatch):
 from convest.dagger import purposes_v2 as module
 root=tmp_path/'normal';fixture(root)
 info=json.loads((root/'meta/info.json').read_text())
 audits=[{'source_row':i} for i in range(48)]
 cursor=module.ImageCursor(root,0,info)
 try:
  # Forward, adjacent, overlap, backward and repeated selections.
  for start,end in [(3,5),(6,9),(15,21),(20,22),(0,2),(0,2),(40,48)]:
   actual=list(cursor.cut(start,end,audits));expected=list(module.cut_images(root,0,info,start,end,audits))
   assert len(actual)==len(expected)
   for (images,audit),(old_images,old_audit) in zip(actual,expected):
    assert audit==old_audit and images.keys()==old_images.keys()
    for camera in images:np.testing.assert_array_equal(images[camera],old_images[camera])
 finally:cursor.close()
 fast=tmp_path/'fast';module.derive_v2(root,fast,'BC')
 monkeypatch.setattr(module.ImageCursor,'cut',lambda self,start,end,audits:module.cut_images(root,0,info,start,end,audits))
 baseline=tmp_path/'baseline';module.derive_v2(root,baseline,'BC')
 a={p.relative_to(fast):digest(p) for p in fast.rglob('*') if p.is_file()}
 b={p.relative_to(baseline):digest(p) for p in baseline.rglob('*') if p.is_file()}
 assert a==b  # Includes encoded videos, numeric tables, provenance and checksums.


def test_bc_pack_hashes_shared_input_once_per_boundary_and_detects_changes(tmp_path,monkeypatch):
 from convest.dagger import bc_queue
 root=tmp_path/'normal';fixture(root)
 proof_file=root/'processing/episode_000000.json';p=json.loads(proof_file.read_text())
 for entry in p['episode']['dagger']['segments'][:3]:entry['failure_code']='F01_early'
 write_json(proof_file,p);checksums(root)
 shard=tmp_path/'shard';derive_v2(root,shard,'BC');shard=shard/'F01_early'
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'))
 engine=Engine(tmp_path/'run',cfg);bc_queue.enqueue(engine,shard,'A','batch')
 clips=list(engine.state['bc_queue']['clips'].values());assert len(clips)==3
 original=bc_queue.verify;calls=[]
 def tracked(path):
  if Path(path)==shard:calls.append(path)
  return original(path)
 monkeypatch.setattr(bc_queue,'verify',tracked)
 result=bc_queue.pack(clips,tmp_path/'pack');assert result['episodes']==3 and len(calls)==2
 original_rows=bc_queue.rows
 def changed(*args):
  value=original_rows(*args)
  # Even content restored to the original bytes changes ctime and is rejected.
  file=shard/'meta/tasks.jsonl';data=file.read_bytes();file.write_bytes(data)
  return value
 monkeypatch.setattr(bc_queue,'rows',changed)
 with pytest.raises(ValueError,match='changed'):
  bc_queue.pack(clips,tmp_path/'changed')
 assert not (tmp_path/'changed').exists()
