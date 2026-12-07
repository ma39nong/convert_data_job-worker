import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
from test_dagger_purposes_v2 import fixture
from convest.dagger.common import write_json,digest
from convest.dagger.training import build_normal,verify
from convest.dagger.purposes_v2 import derive_v2,rows


@pytest.mark.parametrize('empty_child',[False,True,'all'])
def test_normal_one_recording_across_native_children_and_control_boundaries(tmp_path,monkeypatch,empty_child):
 from convest.dagger import training,native_workflow
 base=tmp_path/'reference';fixture(base)
 info=json.loads((base/'meta/info.json').read_text());c=rows(base,0,info)
 proof=json.loads((base/'processing/episode_000000.json').read_text())
 mother=tmp_path/'mother';write_json(mother/'meta/platform_manifest.json',{'dataset_fingerprint':'test-parent'})
 for uid in ('one','two'):
  write_json(mother/f'processing/{uid}/dagger_control.json',proof['control'])
 (mother/'checksums.sha256').write_text('fixture parent')
 before=digest(mother/'checksums.sha256')
 class Loader:
  def __init__(self,root):
   self.root=Path(root);self.load_plan={'prompt_mode':'reason','pre_takeover_s':.2}
   self.index={'training_episodes':[{'source_episode_uid':uid} for uid in (['one']*(3 if empty_child else 2)+['two']*(3 if empty_child else 2))]}
   self.lineage={uid:{'episode':{**proof['episode'],'episode_uid':uid}} for uid in ('one','two')}
  def sample_episode(self,ei,purpose,fps,**kwargs):
   a,b=((0,0) if empty_child=='all' else [(0,0),(0,6),(6,48)][ei%3] if empty_child else [(0,6),(6,48)][ei%2]);part={k:v[a:b].copy() for k,v in c.items() if not k.startswith(('bc.','recap.'))}
   for key in training.MASK_KEYS:part[key]=c[purpose+'.'+key.removeprefix('dagger.')][a:b].copy()
   part['dagger.max_horizon'][:]=20
   part['dagger.normal_available']=np.ones(b-a,bool)
   # A genuinely invalid aligned observation is removed, never filled.
   if a==6:part['dagger.normal_available'][4]=False
   return part
  def observation(self,ei,cols,row,preprocess=True):
   assert preprocess is False
   stamp=int(cols['source_timestamp_ns'][row]);value=int((stamp-1_000_000_000)//100_000_000)*4
   return {'images':{'head':np.full((16,16,3),value,np.uint8)},'image_audit':{'source_stamp':stamp}}
 monkeypatch.setattr(training,'NativeLoader',Loader)
 monkeypatch.setattr(native_workflow,'verify',lambda p:None)
 normal=tmp_path/'normal'
 if empty_child=='all':
  with pytest.raises(ValueError,match='No aligned normal frames for source recording: one'):build_normal(mother,normal,10)
  assert not normal.exists()
  return
 result=build_normal(mother,normal,10)
 audit=json.loads((normal/'processing/lineage.json').read_text())
 assert len(audit.get('empty_native_children',[]))==(2 if empty_child else 0)
 assert result['episodes']==2 and result['frames']==94
 for ei in (0,1):
  p=json.loads((normal/f'processing/episode_{ei:06d}.json').read_text())
  assert p['source_episode_uid']==('one','two')[ei]
  assert len(p['normal_source_segments'])>2
  table=pq.read_table(normal/f'data/chunk-000/episode_{ei:06d}.parquet').to_pydict()
  expected=np.delete(c['source_timestamp_ns'],10).tolist()
  assert table['source_timestamp_ns']==expected
  assert set(table['dagger.intervention_id'])=={-1,1,2,3,4}
  assert len(set(table['dagger.boundary']))>1
 assert digest(mother/'checksums.sha256')==before
 output=tmp_path/'BC';index=derive_v2(normal,output,'BC')
 assert set(index['outputs'])=={'F01_early','F02_retry','F03_roll'}
 for reason in index['outputs']:assert verify(output/reason)['episodes']==2
 recap=tmp_path/'RECAP';derive_v2(normal,recap,'RECAP')
 assert verify(recap/'RECAP')['episodes']==2 and verify(recap/'RECAP')['frames']==94
 for ei in (0,1):
  table=pq.read_table(recap/f'RECAP/data/chunk-000/episode_{ei:06d}.parquet').to_pydict()
  assert table['recap.is_terminal']==[False]*46+[True]
  assert table['recap.trajectory_index']==list(range(47))


def test_normal_mapping_rejects_cross_boundary_horizon():
 from convest.dagger.recording import verify_recording
 c={'source_timestamp_ns':[10,20,100,110], 'dagger.normal_segment_id':[0,0,1,1],
    'bc.max_horizon':[[1]*4]*4,'recap.max_horizon':[[1]*4]*4}
 p={'parent_rows':[0,1,0,1],'normal_source_segments':[
  {'output_start':0,'output_end':2,'native_child':0,'parent_rows':[0,1]},
  {'output_start':2,'output_end':4,'native_child':1,'parent_rows':[0,1]}]}
 verify_recording(c,p,4)
 c['bc.max_horizon']=[[1]*4,[2]*4,[1]*4,[1]*4]
 with pytest.raises(ValueError,match='horizon crosses'):verify_recording(c,p,4)


def test_empty_stage_clock_has_no_invented_time_or_labels():
 from convest.dagger.stages import label_frames
 result=label_frames(np.array([],np.int64),[],{'episode_uid':'empty'},prompt_mode='reason')
 assert result['document']['source']['source_start_ns'] is None
 assert result['document']['source']['source_end_ns'] is None
 assert result['document']['segments']==[] and result['tasks']==[]
 for key in ('coarse_stage_index','task_index','training_stage_id','training_stage_known','prompt_source'):
  assert result[key].shape==(0,)
 with pytest.raises(ValueError):label_frames([],[],{'episode_uid':'empty'},prompt_mode='invalid')
