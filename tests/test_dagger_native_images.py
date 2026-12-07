import json
from pathlib import Path
import numpy as np
import pytest
from test_dagger_purposes_v2 import fixture
from convest.dagger.common import digest
from convest.dagger.training import DatasetWriter,verify
from convest.dagger.purposes_v2 import rows,derive_v2
from convest.dagger.native_images import restore,CAMERAS


def inputs(tmp_path,monkeypatch):
 from convest.dagger import native_images
 ref=tmp_path/'reference';fixture(ref)
 info=json.loads((ref/'meta/info.json').read_text());c=rows(ref,0,info);n=len(c['action'])
 c['dagger.normal_segment_id']=np.zeros(n,np.int64)
 source=tmp_path/'native';source.mkdir();(source/'checksums.sha256').write_text('unchanged native parent')
 p=json.loads((ref/'processing/episode_000000.json').read_text());p.update(normal_episode_unit='source_recording_v1',normal_source_segments=[dict(output_start=0,output_end=n,native_child=0,parent_rows=list(range(n)))])
 def audit(i):return dict(available=True,source_frame_index=i,capture_timestamp_ns=int(c['source_timestamp_ns'][i]),delta_ns=0)
 old=tmp_path/'old224';w=DatasetWriter(old,10,'normal',['original pickup'])
 w.add(c,(( {k:np.full((224,224,3),i*4,np.uint8)for k in (*CAMERAS,'interaction')}, {k:audit(i)for k in CAMERAS})for i in range(n)),p)
 w.finish(digest(source/'checksums.sha256'),normal_episode_unit='source_recording_v1')
 class Loader:
  def __init__(self,root):self.lineage={'sample':{}};self.index={'training_episodes':[{'source_episode_uid':'sample'}]}
  def sample_episode(self,*a,**kw):raise AssertionError('Cleaning/alignment must not repeat')
  def configured_cropper(self,*a,**kw):raise AssertionError('ROI must not repeat')
  def image(self,child,camera,stamp):
   i=int((stamp-1_000_000_000)//100_000_000)
   return np.full((40 if camera=='head'else 48,64,3),i*4,np.uint8),audit(i)
 monkeypatch.setattr(native_images,'NativeLoader',Loader);monkeypatch.setattr(native_images,'verify_native',lambda root:None)
 return source,old,c,Loader


def test_restore_native_images_reuses_tables_roi_and_masks(tmp_path,monkeypatch):
 source,old,c,_=inputs(tmp_path,monkeypatch);before=digest(old/'checksums.sha256')
 output=tmp_path/'normal';result=restore(source,old,output,fps=10)
 assert result['episodes']==1 and result['frames']==48
 info=json.loads((output/'meta/info.json').read_text())
 for camera in CAMERAS:assert info['features']['observation.images.'+camera]['shape']==[40 if camera=='head'else 48,64,3]
 assert info['features']['observation.images.interaction']['shape']==[224,224,3]
 assert digest(old/'data/chunk-000/episode_000000.parquet')==digest(output/'data/chunk-000/episode_000000.parquet')
 rel=Path('videos/chunk-000/observation.images.interaction/episode_000000.mp4')
 assert digest(old/rel)==digest(output/rel)
 assert digest(old/'checksums.sha256')==before
 assert restore(source,old,output,fps=10)==result
 for purpose in ('BC','RECAP'):
  path=tmp_path/purpose;index=derive_v2(output,path,purpose)
  for item in index['outputs'].values():
   p=path/item['path'];verify(p)
   features=json.loads((p/'meta/info.json').read_text())['features']
   for camera in CAMERAS:assert features['observation.images.'+camera]['shape']==info['features']['observation.images.'+camera]['shape']
   assert features['observation.images.interaction']['shape']==[224,224,3]


def test_restore_rejects_changed_frame_identity_or_rate(tmp_path,monkeypatch):
 from convest.dagger import native_images
 source,old,_,Loader=inputs(tmp_path,monkeypatch)
 with pytest.raises(ValueError,match='source/rate'):restore(source,old,tmp_path/'bad-rate',fps=30)
 original=Loader.image
 def wrong(self,*args):
  pixels,audit=original(self,*args);audit['source_frame_index']+=1;return pixels,audit
 monkeypatch.setattr(Loader,'image',wrong)
 with pytest.raises(ValueError,match='identity differs'):restore(source,old,tmp_path/'bad-frame',fps=10)
 assert not(tmp_path/'bad-frame').exists()


def test_old_224_cache_cannot_satisfy_new_normal_policy(tmp_path,monkeypatch):
 from convest.dagger import native_workflow
 from convest.dagger.training import build_normal
 source,old,_,_=inputs(tmp_path,monkeypatch)
 monkeypatch.setattr(native_workflow,'verify',lambda root:None)
 with pytest.raises(ValueError,match='image storage policy'):build_normal(source,old,10)
