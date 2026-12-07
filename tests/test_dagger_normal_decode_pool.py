import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
from convest.dagger import native_loader as module,training,native_workflow
from convest.dagger.common import write_json,digest
from test_dagger_purposes_v2 import fixture


def loader_for(root):
 info=json.loads((root/'meta/info.json').read_text());movie=next((root/'videos').rglob('*.mp4'))
 with module.av.open(str(movie)) as video:pts=[f.pts for f in video.decode(video=0)]
 index_file=root/'frames.parquet';times=1_000_000_000+np.arange(48,dtype=np.int64)*100_000_000
 pq.write_table(__import__('pyarrow').table({'capture_timestamp_ns':times,'pts':pts,'preceding_keyframe_index':[0]*48}),index_file)
 loader=module.NativeLoader.__new__(module.NativeLoader);loader.root=root;loader._frames={}
 loader.index={'training_episodes':[{'source_episode_uid':'sample'},{'source_episode_uid':'sample'}], 'sources':[dict(source_episode_uid='sample',camera_id='head',feature_key='observation.images.head',frame_index_path=index_file.name,video_path=str(movie.relative_to(root)),sampling_period_ns=100_000_000)]}
 loader.protocol={'cameras':['head'],'video':{'observation.images.head':{'color':{'matrix':'bt709','range':'limited'}}}}
 loader.load_plan={}
 return loader,times


def from_start(loader,child,camera,stamps):
 # Frozen pre-pool decoder reference: each interval starts at video frame zero.
 from convest.dagger.native import nearest
 source=loader.index['sources'][0];frames=pq.read_table(loader.root/source['frame_index_path']).to_pydict()
 times=np.asarray(frames['capture_timestamp_ns'],np.int64)
 with module.av.open(str(loader.root/source['video_path'])) as video:
  stream=video.streams.video[0];stream.thread_count=2;decoded=iter(video.decode(stream));frame=None
  for i,stamp in zip(nearest(times,np.asarray(stamps,np.int64)),stamps):
   i=int(i);delta=int(times[i])-int(stamp)
   if 2*abs(delta)>source['sampling_period_ns']:
    yield None,{'available':False,'delta_ns':delta};continue
   while frame is None or frame.pts<frames['pts'][i]:frame=next(decoded)
   assert frame.pts==frames['pts'][i]
   yield module.rgb_array(frame,{'matrix':'bt709','range':'limited'}),{'available':True,'source_frame_index':i,'capture_timestamp_ns':int(times[i]),'delta_ns':delta}


def test_pool_keeps_pixels_audits_and_closes_on_errors(tmp_path):
 root=tmp_path/'reference';fixture(root);loader,times=loader_for(root)
 with module.ImageDecoderPool() as pool:
  for child,stamps in [(0,times[[2,2,3,10]]),(0,times[11:15]),(1,times[30:35]),(1,times[[32,34]]),(0,times[[0,1]]),(0,[times[-1]+500_000_000])]:
   expected=list(from_start(loader,child,'head',stamps))
   actual=list(loader.image_sequence(child,'head',stamps,decoder_pool=pool))
   for (pixels,audit),(old,old_audit) in zip(actual,expected):
    assert audit==old_audit
    if old is None:assert pixels is None
    else:np.testing.assert_array_equal(pixels,old)
 assert not pool.readers
 with pytest.raises(RuntimeError):
  with pool:
   list(loader.image_sequence(0,'head',times[:1],decoder_pool=pool));raise RuntimeError('consumer failed')
 assert not pool.readers


def test_pool_decodes_once_across_forward_intervals(tmp_path,monkeypatch):
 root=tmp_path/'reference';fixture(root);loader,times=loader_for(root)
 original=module.av.open;counts={'opens':0,'frames':0}
 class Reader:
  def __init__(self,*a,**kw):self.reader=original(*a,**kw);counts['opens']+=1
  def __getattr__(self,name):return getattr(self.reader,name)
  def __enter__(self):return self
  def __exit__(self,*a):self.close()
  def decode(self,*a,**kw):
   for frame in self.reader.decode(*a,**kw):counts['frames']+=1;yield frame
 monkeypatch.setattr(module.av,'open',Reader)
 selections=[times[2:5],times[20:24],times[40:44]]
 for stamps in selections:list(from_start(loader,0,'head',stamps))
 assert counts=={'opens':3,'frames':73}
 counts.update(opens=0,frames=0)
 with module.ImageDecoderPool() as pool:
  for stamps in selections:list(loader.image_sequence(0,'head',stamps,decoder_pool=pool))
 assert counts['opens']==1 and counts['frames']<=44


def test_normal_outputs_identical_across_children_and_roi(tmp_path,monkeypatch):
 root=tmp_path/'reference';fixture(root);prototype,times=loader_for(root)
 info=json.loads((root/'meta/info.json').read_text());c={k:np.asarray(v,dtype=info['features'][k]['dtype']) for k,v in pq.read_table(root/'data/chunk-000/episode_000000.parquet').to_pydict().items()}
 proof=json.loads((root/'processing/episode_000000.json').read_text())
 write_json(root/'meta/platform_manifest.json',{'dataset_fingerprint':'test'})
 write_json(root/'processing/sample/dagger_control.json',proof['control'])
 class Cropper:
  def __init__(self):self.history=[]
  def apply(self,obs):
   ctx=obs['_crop_context'];self.history.append((ctx['source_monotonic_ns'],ctx['session']))
   self.last={'selected_timestamp':ctx['source_monotonic_ns'],'session':ctx['session'],'history_length':len(self.history)}
   return {'observation/interaction_image':np.full((224,224,3),obs['observation/image'][0,0],np.uint8)}
 class Loader(module.NativeLoader):
  def __init__(self,path):
   self.__dict__.update(prototype.__dict__);self._frames={};self.load_plan={'prompt_mode':'reason','pre_takeover_s':.2}
   self.lineage={'sample':{'episode':proof['episode']}};self.cropper=Cropper()
  def configured_cropper(self,uid):return self.cropper
  def observation(self,*a,**kw):return super().observation(*a,apply_roi=True,**kw)
  def sample_episode(self,ei,purpose,fps,**kw):
   a,b=[(0,24),(24,48)][ei];part={k:v[a:b].copy() for k,v in c.items() if not k.startswith(('bc.','recap.'))}
   for key in training.MASK_KEYS:part[key]=c[purpose+'.'+key.removeprefix('dagger.')][a:b].copy()
   part['dagger.normal_available']=np.ones(b-a,bool);part['dagger.normal_available'][3]=False
   return part
 monkeypatch.setattr(training,'NativeLoader',Loader);monkeypatch.setattr(native_workflow,'verify',lambda p:None)
 fast=tmp_path/'fast';old=tmp_path/'old'
 training.build_normal(root,fast,10)
 class NoSharedPool:
  def __enter__(self):return None
  def __exit__(self,*args):pass
 monkeypatch.setattr(training,'ImageDecoderPool',NoSharedPool)
 training.build_normal(root,old,10)
 assert {p.relative_to(fast):digest(p) for p in fast.rglob('*') if p.is_file()}=={p.relative_to(old):digest(p) for p in old.rglob('*') if p.is_file()}
 assert training.verify(fast)['frames']==46
