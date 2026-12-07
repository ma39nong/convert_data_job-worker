import hashlib,json,os,sys
from pathlib import Path
import numpy as np
import pytest
from convest.dagger import verification_cache as cache

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
 monkeypatch.setenv('DAGGER_VERIFICATION_CACHE',str(tmp_path/'receipts'));cache._MEMORY.clear()


def test_persistent_package_proof_survives_rename_and_rejects_same_mtime_changes(tmp_path,monkeypatch):
 root=tmp_path/'stage';root.mkdir();data=root/'data';data.write_bytes(b'good');calls=[]
 @cache.verified('test-v1')
 def verify(path):
  calls.append(str(path))
  if (Path(path)/'data').read_bytes()!=b'good':raise ValueError('corrupted')
  if {p.name for p in Path(path).iterdir()}!={'data'}:raise ValueError('inventory')
  return {'status':'PASSED','values':[1]}
 result=verify(root);result['values'].append(2)
 assert verify(root)['values']==[1] and len(calls)==1
 cache._MEMORY.clear();assert verify(root)['status']=='PASSED' and len(calls)==1
 final=tmp_path/'final';root.rename(final);assert verify(final)['status']=='PASSED' and len(calls)==1
 monkeypatch.setenv('DAGGER_VERIFY_FORCE','1');verify(final);assert len(calls)==2
 monkeypatch.delenv('DAGGER_VERIFY_FORCE')
 before=(final/'data').stat();(final/'data').write_bytes(b'evil');os.utime(final/'data',ns=(before.st_atime_ns,before.st_mtime_ns))
 with pytest.raises(ValueError,match='corrupted'):verify(final)
 assert len(calls)==3


def test_rule_change_bad_receipt_and_inventory_force_full_validation(tmp_path,monkeypatch):
 root=tmp_path/'data';root.mkdir();(root/'value').write_text('okay');calls=[]
 @cache.verified('rule-v1')
 def verify(path):
  calls.append(1)
  if len(list(Path(path).iterdir()))!=1:raise ValueError('inventory')
  return {'status':'PASSED'}
 verify(root)
 receipt=next((cache._root()/'packages').glob('*.json'));d=json.loads(receipt.read_text());d['body']['result']['status']='BAD';receipt.write_text(json.dumps(d));cache._MEMORY.clear()
 assert verify(root)['status']=='PASSED' and len(calls)==2
 monkeypatch.setattr(cache,'_scope',lambda:'new-rules');verify(root);assert len(calls)==3
 (root/'extra').write_text('extra')
 with pytest.raises(ValueError,match='inventory'):verify(root)


def test_changed_during_validation_never_gets_a_success_receipt(tmp_path):
 root=tmp_path/'data';root.mkdir();(root/'value').write_text('before')
 @cache.verified('changing')
 def verify(path):(Path(path)/'value').write_text('after');return {'status':'PASSED'}
 with pytest.raises(ValueError,match='input changed'):verify(root)
 assert not list((cache._root()/'packages').glob('*.json'))


def test_manifest_hashes_unchanged_physical_file_once(tmp_path):
 from convest.capture.transfer import manifest as baseline
 root=tmp_path/'payload';root.mkdir();file=root/'file';file.write_bytes(b'abcd')
 start=cache._METRICS['hash_reads'];first=cache.manifest(root);second=cache.manifest(root)
 assert first==second==baseline(root) and cache._METRICS['hash_reads']-start==1
 previous=file.stat();file.write_bytes(b'efgh');os.utime(file,ns=(previous.st_atime_ns,previous.st_mtime_ns))
 assert cache.manifest(root)[0]['sha256']==hashlib.sha256(b'efgh').hexdigest()
 assert cache._METRICS['hash_reads']-start==2


def test_repeated_aligned_verification_does_not_decode_again(tmp_path,monkeypatch):
 from test_dagger_purposes_v2 import fixture
 from convest.dagger import training
 root=tmp_path/'normal';fixture(root)
 original=training.av.open;calls=[]
 def opened(*a,**kw):calls.append(a);return original(*a,**kw)
 monkeypatch.setattr(training.av,'open',opened)
 training.verify(root);cache._MEMORY.clear();training.verify(root)
 assert calls==[]
 monkeypatch.setenv('DAGGER_VERIFY_FORCE','1');training.verify(root);assert len(calls)==1
 monkeypatch.delenv('DAGGER_VERIFY_FORCE')
 file=next((root/'videos').rglob('*.mp4'));old=file.stat();file.write_bytes(b'X'*old.st_size);os.utime(file,ns=(old.st_atime_ns,old.st_mtime_ns))
 with pytest.raises(ValueError,match='校验和'):training.verify(root)


def test_remote_snapshot_reuses_verified_content_but_ordinary_stays_full(tmp_path,monkeypatch):
 from convest.gui import remote_agent as remote
 root=tmp_path/'published';root.mkdir();file=root/'file';file.write_bytes(b'good')
 request=dict(operation='verify',destination=str(root),token='a'*64,files=[dict(path='file',size=4,sha256=hashlib.sha256(b'good').hexdigest())],reuse_verified=True)
 original=remote.sha;calls=[]
 def hashed(path):calls.append(path);return original(path)
 monkeypatch.setattr(remote,'sha',hashed)
 remote.run(request);remote.run(request);assert len(calls)==1
 ordinary={k:v for k,v in request.items() if k!='reuse_verified'};remote.run(ordinary);assert len(calls)==2
 previous=file.stat();file.write_bytes(b'evil');os.utime(file,ns=(previous.st_atime_ns,previous.st_mtime_ns))
 with pytest.raises(ValueError,match='SHA256'):remote.run(request)
 assert len(calls)==3


def test_one_parquet_write_keeps_exact_bytes_and_schema(tmp_path,monkeypatch):
 from test_dagger_purposes_v2 import fixture
 from convest.dagger import training
 import pyarrow.parquet as pq
 root=tmp_path/'new';writes=[];original=pq.write_table
 def write(*a,**kw):writes.append(1);return original(*a,**kw)
 monkeypatch.setattr(pq,'write_table',write);fixture(root);assert len(writes)==1
 # Reproduce the previous writer's in-memory schema round-trip and second write.
 table=pq.read_table(root/'data/chunk-000/episode_000000.parquet');target=tmp_path/'old.parquet'
 import pyarrow as pa
 info=json.loads((root/'meta/info.json').read_text())
 columns={k:np.asarray(v,dtype=info['features'][k]['dtype'])for k,v in table.to_pydict().items()}
 arrays={k:pa.array(v)if v.ndim==1 else pa.array(v.tolist(),type=pa.list_(pa.from_numpy_dtype(v.dtype)))for k,v in columns.items()}
 original(pa.table(arrays),target,compression='zstd')
 old=pq.read_table(target);old=old.set_column(old.schema.get_field_index('timestamp'),'timestamp',pa.array(columns['timestamp'],type=pa.float32()))
 original(old,target,compression='zstd')
 assert target.read_bytes()==(root/'data/chunk-000/episode_000000.parquet').read_bytes()
 assert table.schema.field('timestamp').type==__import__('pyarrow').float32()


def test_sampling_reuses_cleaning_and_alignment_without_sharing_mutable_results(tmp_path,monkeypatch):
 from dagger_fixture import episode
 from convest.dagger.native import export
 from convest.dagger import native_loader,cleaning
 raw=episode(tmp_path/'raw',interventions=1)
 import yaml
 from dagger_fixture import seal
 from convest.dagger.common import write_json,digest
 color=dict(matrix='bt709',range='limited',primaries='bt709',transfer='bt709')
 channels=[dict(type='foxglove_msgs/msg/CompressedVideo',recording='enabled',topic=f'/devices/cam{i}/cameras/color/color/image_h264',role=role,serial_number=f'fixture-camera-{i}',width=64,height=48,fps=10,crf=18 if i==0 else 16,color=color)for i,role in enumerate(['head','wrist_left','wrist_right'])]
 (raw/'devices.yaml').write_text(yaml.safe_dump({'devices':[{'device_id':'rig','channels':channels}]}))
 info=json.loads((raw/'episode.json').read_text());info['task_description']='Complete the fixture task';info['assets']['devices_ref']={'path':'devices.yaml','sha256':digest(raw/'devices.yaml')}
 (raw/'calibration.yaml').write_text('fixture: true\n');info['assets']['calibration_ref']={'path':'calibration.yaml','sha256':digest(raw/'calibration.yaml')}
 info['dagger']['segments'][0]['failure_code']='F01_early';write_json(raw/'episode.json',info);seal(raw)
 root=export([raw],tmp_path/'native')
 loader=native_loader.NativeLoader(root);counts={'clean':0,'align':0};old_inspect=cleaning.inspect;old_align=native_loader.align
 def inspect(*a,**kw):counts['clean']+=1;return old_inspect(*a,**kw)
 def align(*a,**kw):counts['align']+=1;return old_align(*a,**kw)
 monkeypatch.setattr(cleaning,'inspect',inspect);monkeypatch.setattr(native_loader,'align',align)
 outputs={purpose:loader._sample_episode(0,purpose=purpose,fps=10,prompt_mode='reason') for purpose in ('bc','recap')}
 assert counts=={'clean':1,'align':8}
 for purpose,actual in outputs.items():
  loader._sampling_cache.clear();loader._cleaning_plans.clear();expected=loader._sample_episode(0,purpose=purpose,fps=10,prompt_mode='reason')
  assert actual.keys()==expected.keys()
  for key in actual:np.testing.assert_array_equal(actual[key],expected[key])
 original=outputs['bc']['observation.state'].copy();outputs['bc']['observation.state'][:]=123
 again=loader._sample_episode(0,purpose='bc',fps=10,prompt_mode='reason');np.testing.assert_array_equal(again['observation.state'],original)
 before=counts.copy();loader._sample_episode(0,purpose='bc',fps=20,prompt_mode='reason')
 assert counts['align']==before['align']+8

from test_gui_oss import setup,uploaded,invoke

@pytest.mark.parametrize('purpose,group',[('full','A'),('RECAP','B'),('BC','F02_retry')])
def test_dagger_oss_reopens_each_source_once_and_keeps_cpfs_readback(setup,monkeypatch,purpose,group):
 from convest.config import digest
 from convest.gui import oss_remote
 from convest.capture.transfer import manifest
 source,q=setup
 destination=Path(q['final_root'])/'tomato_sharpa/normal/dagger'/purpose/'20261201'/group/'20261201_1_5'
 q.update(destination=str(destination),dagger_layout=True,reuse_verified=True)
 q['token']=digest({'destination':str(destination),'files':q['files'],'identity':'dagger-test'})
 transit=uploaded(source,q);opens=[];original=Path.open
 def opened(path,*args,**kw):
  if path.is_relative_to(transit) and (args[0]if args else kw.get('mode','r'))=='rb':opens.append(path)
  return original(path,*args,**kw)
 monkeypatch.setattr(Path,'open',opened)
 result=invoke(q,'commit');assert result['transit_cleaned'] and not transit.exists()
 assert len(opens)==len(q['files'])
 assert manifest(destination)==q['files']


def test_dagger_oss_inline_copy_hash_failure_never_publishes_or_cleans(setup):
 source,q=setup;q['reuse_verified']=True;transit=uploaded(source,q)
 (transit/'video.bin').write_bytes(b'X'*(transit/'video.bin').stat().st_size)
 with pytest.raises(ValueError,match='SHA256'):invoke(q,'commit')
 assert transit.exists() and not Path(q['destination']).exists()


def test_raw_integrity_reuses_crc_and_invalidates_external_asset_changes(tmp_path,monkeypatch):
 from dagger_fixture import episode
 from convest.dagger import input_policy
 raw=episode(tmp_path/'raw',interventions=1);original=input_policy.check_integrity;calls=[]
 def checked(*a,**kw):calls.append(1);return original(*a,**kw)
 monkeypatch.setattr(input_policy,'check_integrity',checked)
 one=input_policy.integrity(raw);cache._MEMORY.clear();two=input_policy.integrity(raw)
 assert one==two and len(calls)==1
 info=json.loads((raw/'episode.json').read_text());asset=(raw/info['assets']['task_card_ref']['path']).resolve();data=asset.read_bytes();asset.write_bytes(data+b' ')
 with pytest.raises(ValueError,match='SHA256'):input_policy.integrity(raw)
 assert len(calls)==2


def test_cached_input_keeps_original_asset_symlink_rejection(tmp_path):
 from dagger_fixture import episode
 from convest.dagger import input_policy
 raw=episode(tmp_path/'raw',interventions=1);input_policy.integrity(raw)
 info=json.loads((raw/'episode.json').read_text());asset=(raw/info['assets']['task_card_ref']['path']).resolve()
 original=asset.with_name('original-card.json');asset.rename(original);asset.symlink_to(original.name)
 with pytest.raises(ValueError,match='[Ss]ymlink|符号|软链接'):input_policy.integrity(raw)
