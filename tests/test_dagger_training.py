"""Real encoding, purpose slicing and routing tests for normal-derived datasets."""
import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
from convest.dagger.training import DatasetWriter,derive,verify
from convest.dagger import config
from convest.dagger.worker import Engine


def normal(root,fps,bc_ids=None):
 n=13;c=dict(action=np.ones((n,58),np.float32),**{'observation.state':np.zeros((n,58),np.float32),
 'source_timestamp_ns':np.arange(n,dtype=np.int64)*1_000_000_000//fps+1_000_000_000,
 'dagger.boundary':np.array([0]*6+[1]*7,np.int64),'task_index':np.zeros(n,np.int64),
 'coarse_stage_index':np.zeros(n,np.int64),'dagger.task_success':np.ones(n,bool)})
 for p,ids in [('bc',[1,2,3,8,9] if bc_ids is None else bc_ids),('recap',[0,1,2,3,4,7,8,9,10,11,12])]:
  mask=np.zeros((n,58),bool);mask[ids,:7]=True
  c[p+'.action_mask']=mask;c[p+'.action_weight']=mask.astype(np.float32)
  c[p+'.max_horizon']=np.tile([1,0,0,0],(n,1));c[p+'.excluded']=~mask.any(axis=1)
 w=DatasetWriter(root,fps,'normal',['test prompt'])
 images=(({'head':np.full((16,16,3),i*10,np.uint8),'wrist_left':np.zeros((16,16,3),np.uint8),'wrist_right':np.zeros((16,16,3),np.uint8)}, {}) for i in range(n))
 w.add(c,images,dict(source_episode_uid='uid',parent_rows=list(range(n))))
 return w.finish('native-source-checksum')


@pytest.mark.parametrize('fps',[10,20,30])
def test_real_purpose_videos_contain_only_selected_normal_rows(tmp_path,fps):
 base=tmp_path/'normal';normal(base,fps)
 initial=(base/'checksums.sha256').read_bytes()
 for p,ids in [('BC',[1,2,3,8,9]),('RECAP',[0,1,2,3,4,7,8,9,10,11,12])]:
  out=tmp_path/p;r=derive(base,out,p);assert r['frames']==len(ids)
  entries=[json.loads(s) for s in (out/'meta/episodes.jsonl').read_text().splitlines()]
  actual=[];steps=[]
  for e in entries:
   i=e['episode_index'];proof=json.loads((out/f'processing/episode_{i:06d}.json').read_text());actual+=proof['parent_rows']
   c=pq.read_table(out/f'data/chunk-000/episode_{i:06d}.parquet').to_pydict()
   assert np.asarray(c['dagger.action_mask']).any(axis=1).all()
   assert not np.asarray(c['dagger.action_mask'])[:,7:].any()
   assert len(set(c['dagger.boundary']))==1
   if p=='RECAP':steps+=c['dagger.steps_to_end']
  assert actual==ids
  if p=='RECAP':assert steps==list(range(len(ids)-1,-1,-1))
  assert derive(base,out,p)==r
  assert verify(out)['status']=='PASSED'
 assert (base/'checksums.sha256').read_bytes()==initial


def test_empty_bc_is_explicit_empty_package_and_corruption_is_rejected(tmp_path):
 base=tmp_path/'normal';normal(base,20,bc_ids=[])
 out=tmp_path/'BC';empty=derive(base,out,'BC');assert empty['frames']==empty['episodes']==0
 assert not (out/'videos').exists()
 out=tmp_path/'RECAP';derive(base,out,'RECAP')
 next(out.glob('videos/**/*.mp4')).write_bytes(b'broken')
 with pytest.raises(ValueError,match='校验和'):verify(out)


def test_config_migrates_old_runs_and_isolates_new_rate(tmp_path):
 c=config.defaults();assert c['materialize_training']
 assert config.validate({**c,'purposes':[]})['purposes']==[]
 old={k:v for k,v in c.items() if k not in ('training_fps','materialize_training','bc_root','recap_root')}
 assert config.validate(old)['materialize_training'] is False
 other={**c,'training_fps':20};assert config.identity(c)!=config.identity(other)
 with pytest.raises(ValueError,match='采样率'):config.validate({**c,'training_fps':15})


@pytest.mark.parametrize('purposes',[[],['BC'],['BC','RECAP']])
def test_native_archive_goes_only_to_202_and_derivatives_only_to_28(tmp_path,monkeypatch,purposes):
 from convest.dagger import worker,training_delivery
 cfg=config.defaults();cfg['directory_layout']='legacy-v1';cfg['purpose_layout']='legacy-v1';cfg.update(local_output=str(tmp_path/'out'),upload_raw=False,purposes=purposes)
 e=Engine(tmp_path/'run',cfg);archive=tmp_path/'native';archive.mkdir();(archive/'proof').write_text('original')
 calls=[]
 def materialize(source,target,cfg,log):
  assert source==str(archive)
  result={}
  for v in ['normal',*cfg['purposes']]:
   p=target/v;p.mkdir(parents=True,exist_ok=True);(p/'proof').write_text(v)
   result[v]=dict(status='PASSED',variant=v,frames=5,episodes=1)
  return result
 monkeypatch.setattr(training_delivery,'materialize',materialize)
 monkeypatch.setattr(worker,'verify_package',lambda p:None)
 def transfer(server,source,dest,files,identity):
  calls.append((server['host'],str(dest),Path(source).name));return {'status':'committed'}
 e.transfer=transfer;e.state['items']['one']={'state':'converted'}
 b=dict(id='batch',state='uploading',outputs={'native-indexed-v2/A/batch':str(archive)},members=['one'],deliveries={},error=None)
 e.finish_batch(b)
 assert b['state']=='completed' and len(b['deliveries'])==2+len(purposes)
 assert [c[0] for c in calls].count('192.168.10.202')==1
 assert [c[2] for c in calls if c[0]=='28']==['normal',*purposes]
 assert all('native-indexed-v2' not in d for host,d,_ in calls if host=='28')
 before=list(calls);e.finish_batch(b);assert calls==before


def test_delivery_failure_keeps_completed_receipts_and_local_packages(tmp_path,monkeypatch):
 from convest.dagger import worker,training_delivery
 cfg=config.defaults();cfg['directory_layout']='legacy-v1';cfg['purpose_layout']='legacy-v1';cfg.update(local_output=str(tmp_path/'out'),upload_raw=False)
 e=Engine(tmp_path/'run',cfg);a=tmp_path/'native';a.mkdir();(a/'proof').write_text('original')
 def make(source,target,cfg,log):
  for v in ['normal','BC','RECAP']:
   p=target/v;p.mkdir(parents=True,exist_ok=True);(p/'proof').write_text(v)
  return {v:dict(status='PASSED',variant=v,frames=5,episodes=1) for v in ['normal','BC','RECAP']}
 monkeypatch.setattr(training_delivery,'materialize',make);monkeypatch.setattr(worker,'verify_package',lambda p:None)
 calls=[]
 def fail(server,source,dest,files,identity):
  calls.append(Path(source).name)
  if Path(source).name=='BC':raise OSError('interrupted')
  return dict(status='committed')
 e.transfer=fail;e.state['items']['one']={'state':'converted'}
 b=dict(id='batch',state='uploading',outputs={'native-indexed-v2/A/batch':str(a)},members=['one'],deliveries={},error=None)
 e.finish_batch(b);assert b['state']=='uploading' and b['error']=='interrupted'
 assert len(b['deliveries'])==2 and all(Path(p).exists() for p in b['training_outputs'].values())
 def ok(server,source,dest,files,identity):calls.append(Path(source).name);return dict(status='committed')
 e.transfer=ok;e.finish_batch(b);assert b['state']=='completed'
 assert calls.count('native')==calls.count('normal')==1 and calls.count('BC')==2


@pytest.mark.parametrize('directory_layout',['legacy-v1','date-range-v1'])
def test_layered_cleanup_checks_all_four_destinations_before_any_delete(tmp_path,monkeypatch,directory_layout):
 from convest.dagger import retention
 from convest.capture.transfer import manifest
 from convest.config import digest
 from convest.dagger.common import write_json
 cfg=config.defaults();cfg['directory_layout']=directory_layout;cfg['purpose_layout']='legacy-v1';cfg.update(local_output=str(tmp_path/'local'))
 e=Engine(tmp_path/'run',cfg);b=dict(id='batch',state='completed',members=['one'],outputs={},training_outputs={},deliveries={},delivery_proofs={})
 if directory_layout=='date-range-v1':b.update(recording_date='20261204',package_names={'A':'20261204_184_203'})
 def package(p,kind):
  for d in ('data','videos','streams') if kind=='native' else ('data','videos'):
   (p/d).mkdir(parents=True);(p/d/'payload').write_text(d)
  (p/'meta').mkdir();(p/'meta/retained.json').write_text('{}')
 rel='20261204/A/20261204_184_203' if directory_layout=='date-range-v1' else 'native-indexed-v2/A/batch'
 archive=Path(cfg['local_output'])/'batches'/e.root.name/rel
 member=archive/'episodes/000000';package(member/'dataset','native');write_json(archive/'native_collection.json',{'members':[{'path':'episodes/000000'}]});b['outputs'][rel]=str(archive)
 roots=[archive]
 def proof(key,path,server,destination):
  files=manifest(path);b['deliveries'][key]={'status':'committed'};b['delivery_proofs'][key]=dict(files=files,server=server,destination=str(destination),identity=digest(['dagger-batch',b['id'],key,files]))
 proof('202:'+rel,archive,cfg['data_server'],Path(cfg['lerobot_root'])/rel)
 for v,key in [('normal','normal_root'),('BC','bc_root'),('RECAP','recap_root')]:
  p=Path(cfg['local_output'])/'training'/e.root.name/'A/batch'/v;package(p,'training');roots.append(p)
  from convest.dagger.directory_layout import training_destination
  rel=v+'/A/batch';b['training_outputs'][rel]=str(p);proof('28:'+rel,p,cfg['training_server'],training_destination(cfg,b,v,'A'))
 single=Path(cfg['local_output'])/'.episodes'/e.root.name/'one/NATIVE';package(single/'dataset','native')
 e.state['items']['one']=dict(id='one',release={'status':'released'},outputs={'NATIVE':str(single)},output_files={'NATIVE':manifest(single)})
 monkeypatch.setattr(retention,'verify_package',lambda p:None);monkeypatch.setattr(retention,'verify_raw',lambda *a:None)
 def reject(server,dest,files,identity):
  if '/BC/' in str(dest):raise OSError('BC remote corrupted')
 e.verify_backup=reject
 with pytest.raises(OSError):retention.release_batch(e,b)
 assert (member/'dataset/videos/payload').exists() and all((p/'videos/payload').exists() for p in roots[1:])
 e.verify_backup=lambda *a:None;retention.release_batch(e,b)
 assert b['release']['status']=='released' and not (member/'dataset/videos').exists()
 assert all(not (p/'videos').exists() and (p/'meta/retained.json').exists() for p in roots[1:])
 assert not (single/'dataset/streams').exists()
 retention.release_batch(e,b)
