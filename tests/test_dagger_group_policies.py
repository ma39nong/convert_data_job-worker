from copy import deepcopy
from pathlib import Path
import pytest
from dagger_fixture import episode
from convest.dagger import config,worker,retention,native_workflow,training_delivery
from convest.dagger.group_policies import policy,converting

def policies():
 return {g:dict(upload=True,convert=g in 'AB',delete_raw=False) for g in 'ABCD'}

def test_policy_migration_validation_identity():
 cfg=config.defaults();cfg.update(upload_raw=False,upload_202=False)
 old={k:v for k,v in cfg.items() if k!='group_policies'}
 migrated=config.validate(old)
 assert migrated['group_policies'] is None and not policy(migrated,'A')['delete_raw']
 assert converting(migrated)==('A','B') and config.identity(migrated)==config.identity(cfg)
 cfg['group_policies']=policies();assert config.identity(cfg)!=config.identity(migrated)
 for grade,key in [('C','convert'),('A','delete_raw')]:
  bad=deepcopy(cfg);bad['group_policies'][grade][key]=True
  if key=='delete_raw':bad['group_policies'][grade]['upload']=False
  with pytest.raises(ValueError):config.validate(bad)

def test_each_group_archival_and_conversion_switch(tmp_path):
 cfg=config.defaults();cfg['group_policies']=policies();cfg['group_policies']['A'].update(upload=False,convert=False)
 e=worker.Engine(tmp_path/'run',cfg);item=dict(group='A',raw_state='pending',state='ready')
 e.archive(item);e.convert(item)
 assert item['raw_state']=='disabled' and item['state']=='archive_only'
 for g in 'ABCD':
  item=dict(group=g,raw_state='uploaded',state='archive_only')
  retention.release_raw(e,item) # delete disabled, never touch missing path/credentials

def test_native_D_converts_seals_and_delivers_normal_recap(tmp_path,monkeypatch):
 # Exercise the existing real MCAP/control reader; replace costly native encoding and network.
 episode(tmp_path/'raw',grade='D',interventions=1)
 cfg=config.defaults();cfg.update(source=str(tmp_path/'raw'),local_output=str(tmp_path/'out'),stable_seconds=0,batch_size=1,upload_raw=False,upload_202=False,upload_28=True)
 cfg['group_policies']=policies()
 for p in cfg['group_policies'].values():p.update(upload=False,convert=False)
 cfg['group_policies']['D']['convert']=True;cfg['purposes']=['RECAP']
 def build(source,target,*a,**kw):Path(target).mkdir(parents=True)
 def collect(packages,output,**kw):
  assert kw['group']=='D';Path(output).mkdir(parents=True)
 monkeypatch.setattr(native_workflow,'build',build);monkeypatch.setattr(native_workflow,'collect',collect)
 monkeypatch.setattr(native_workflow,'verify',lambda *_:{'counts':{'pass':1}})
 monkeypatch.setattr(worker,'verify_package',lambda *_:None)
 def materialize(source,target,cfg,log):
  result={}
  for variant in ['normal',*cfg['purposes']]:
   p=target/('RECAP-v2/RECAP' if variant=='RECAP' else variant);p.mkdir(parents=True,exist_ok=True)
   (p/'payload').write_text(variant);result[variant]=dict(local_path=str(p),variant=variant,frames=2,episodes=1)
  return result
 monkeypatch.setattr(training_delivery,'materialize',materialize)
 e=worker.Engine(tmp_path/'run',cfg);sent=[]
 e.transfer=lambda server,path,target,*a,**kw:(sent.append((server['host'],str(target))) or {'committed':True})
 e.tick();item=next(iter(e.state['items'].values()))
 assert item['state']=='completed',item
 assert item['raw_state']=='disabled'
 assert len(sent)==3 and sent[0][0]=='192.168.10.202'
 assert '/D/' in sent[0][1] and all('/D/' in p for _,p in sent)
 assert all('/20231115/D/20231115_0_0' in p for _,p in sent)
 assert any('/normal/' in p for _,p in sent) and any('/RECAP/' in p for _,p in sent)
 assert Path(item['source']).exists()

def test_converted_raw_waits_for_batch(tmp_path):
 cfg=config.defaults();cfg['group_policies']=policies();cfg['group_policies']['A']['delete_raw']=True
 e=worker.Engine(tmp_path/'run',cfg)
 retention.release_raw(e,dict(group='A',raw_state='uploaded',state='converted'))
 assert not e.state['batches'] # no credentials or filesystem accessed before safe seal

def test_only_archive_direct_C_and_delete_off_preserves_source(tmp_path):
 p=episode(tmp_path/'raw',grade='C',interventions=1)
 cfg=config.defaults();cfg.update(source=str(p.parent),local_output=str(tmp_path/'out'),stable_seconds=0)
 cfg['group_policies']=policies()
 for g in 'ABCD':cfg['group_policies'][g]['convert']=False
 e=worker.Engine(tmp_path/'run',cfg);sent=[]
 e.transfer=lambda server,path,target,*a,**kw:(sent.append(str(target)) or {'committed':True})
 e.deliver_assets=lambda *a,**k:None
 e.tick();item=next(iter(e.state['items'].values()))
 assert item['state']=='archive_only' and item['raw_state']=='uploaded'
 assert len(sent)==1 and '/C/' in sent[0] and p.exists() and not e.state['batches']

@pytest.mark.parametrize('state',['ready','needs_fix','converting'])
def test_conversion_wait_or_failure_keeps_raw(tmp_path,state):
 cfg=config.defaults();cfg['group_policies']=policies();cfg['group_policies']['D'].update(convert=True,delete_raw=True)
 e=worker.Engine(tmp_path/'run',cfg)
 retention.release_raw(e,dict(group='D',state=state,raw_state='uploaded'))


def test_policy_save_reload_preserves_choices(tmp_path):
 from convest.dagger.manager import Manager
 m=Manager(tmp_path/'ui');cfg=m.settings.copy();cfg['group_policies']=policies()
 cfg['group_policies']['D'].update(convert=True,upload=False)
 m.save(cfg);assert Manager(tmp_path/'ui').settings['group_policies']==cfg['group_policies']
