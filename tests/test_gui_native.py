"""Ordinary native integration: real MCAP/media; no live uploads or source deletion."""
import copy
import importlib
import json
from pathlib import Path
import subprocess
import sys
from fractions import Fraction

import av
import numpy as np
import pytest
import yaml
from mcap.writer import Writer,CompressionType
from rosbags.typesys import Stores,get_typestore,get_types_from_msg
from convest.config import digest
from convest.gui import config
from convest.native.protocol import layout,joint_values
from convest.native import exporter,workflow
from convest.native.common import digest as sha,write_json


def native_recording(root,robot='sharpa'):
    """Tiny standard acquisition; deliberately has no DAgger labels/control records."""
    root.mkdir(parents=True);groups,topic=layout(robot)
    store=get_typestore(Stores.ROS2_HUMBLE)
    video_def='''builtin_interfaces/Time timestamp
string frame_id
uint8[] data
string format
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
'''
    store.register(get_types_from_msg(video_def,'foxglove_msgs/msg/CompressedVideo'))
    joint='sensor_msgs/msg/JointState';video='foxglove_msgs/msg/CompressedVideo';base=1700000000000000000
    encoder=av.CodecContext.create('libx264','w');encoder.width=64;encoder.height=48;encoder.pix_fmt='yuv420p';encoder.time_base=Fraction(1,20)
    encoder.options={'preset':'medium','crf':'18','bf':'0','tune':'zerolatency','x264-params':'repeat-headers=1:annexb=1:keyint=30:scenecut=0:open-gop=0'}
    encoder.color_range=1;encoder.colorspace=1;encoder.color_primaries=1;encoder.color_trc=1
    color=dict(matrix='bt709',range='limited',primaries='bt709',transfer='bt709')
    ctopic='/devices/rig/cameras/head/color/image_h264';counts={};kinds={}
    with (root/'data.mcap').open('wb') as out:
        w=Writer(out,compression=CompressionType.ZSTD,enable_crcs=True);w.start(profile='ros2');schemas={};channels={}
        def put(name,kind,value,t):
            if kind not in schemas:
                text,_=store.generate_msgdef(kind,ros_version=2);schemas[kind]=w.register_schema(kind,'ros2msg',text.encode())
            if name not in channels:channels[name]=w.register_channel(name,'cdr',schemas[kind]);counts[name]=0;kinds[name]=kind
            w.add_message(channels[name],log_time=t+100,publish_time=t,data=bytes(store.serialize_cdr(value,kind)));counts[name]+=1
        for i in range(12):
            t=base+i*50_000_000;stamp=store.types['builtin_interfaces/msg/Time'](t//10**9,t%10**9);header=store.types['std_msgs/msg/Header'](stamp,'')
            for g,(_,names) in groups.items():
                q=np.arange(len(names),dtype=float)*.01+i*.01
                for name in (topic(g),topic(g).replace('/action/command','/state/joints')):
                    put(name,joint,store.types[joint](header,list(reversed(names)),q[::-1].copy(),np.zeros(len(q)),np.zeros(len(q))),t)
            pixels=np.full((48,64,3),50+i,np.uint8);frame=av.VideoFrame.from_ndarray(pixels,format='rgb24');frame.pts=i
            packets=encoder.encode(frame);assert len(packets)==1
            put(ctopic,video,store.types[video](stamp,'head',np.frombuffer(bytes(packets[0]),np.uint8),'h264'),t)
        assert not encoder.encode(None);w.finish()
    (root/'calibration').mkdir();(root/'calibration'/'camera.yaml').write_text('version: test\n')
    devices={'devices':[{'device_id':'rig','channels':[dict(topic=ctopic,type=video,recording='enabled',role='head',serial_number='test-camera',width=64,height=48,fps=20,crf=18,color=color)]}]}
    (root/'devices.yaml').write_text(yaml.safe_dump(devices));(root/'configs').mkdir()
    write_json(root/'episode.json',dict(schema_version=2,episode_id=root.name,episode_uid='ordinary-'+robot,session_id='synthetic',task_id='test',recording_id='test',task_description='Pick a fruit',task_result='unknown',source_type='teleop',source_id='operator',start_time_ns=base,end_time_ns=base+550000100,end_reason='normal',recorder=dict(name='test',version='2',commit='test'),assets=dict(devices_ref=dict(path='devices.yaml',sha256=sha(root/'devices.yaml')),calibration_ref=dict(path='calibration',sha256=sha(root/'calibration')),config_ref=dict(path='configs',sha256=sha(root/'configs')))))
    meta=dict(storage_identifier='mcap',compression_format='',compression_mode='',relative_file_paths=['data.mcap'],message_count=sum(counts.values()),starting_time=dict(nanoseconds=base),duration=dict(nanoseconds=550000100),topics_with_message_count=[dict(topic_metadata=dict(name=k,type=kinds[k],serialization_format='cdr'),message_count=v) for k,v in counts.items()])
    (root/'metadata.yaml').write_text(yaml.safe_dump(dict(rosbag2_bagfile_information=meta)))
    files=[dict(path=p.relative_to(root).as_posix(),size=p.stat().st_size,sha256=sha(p)) for p in sorted(root.rglob('*')) if p.is_file()]
    write_json(root/'manifest.json',dict(status='complete',files=files))
    return root


def test_default_migration_and_identity(tmp_path,monkeypatch):
    from convest.capture import config as capture_config
    monkeypatch.setattr(config,'ROOT',tmp_path/'outputs/gui')
    monkeypatch.setattr(capture_config,'WORKSPACE',tmp_path)
    from convest.config import load_config,WORKSPACE
    monkeypatch.setattr(capture_config,'load_config',lambda p:load_config(WORKSPACE/'configs'/Path(p).name))
    cfg=config.defaults();t=cfg['tasks'][0];t['source']=str(tmp_path/'source');Path(t['source']).mkdir()
    assert t['output_profile']=='native_indexed_v2'
    cfg['training_delivery']['mode']='direct'
    old=copy.deepcopy(cfg);old['tasks'][0].pop('output_profile')
    legacy=config.validate(old);assert legacy['tasks'][0]['output_profile']=='legacy_30hz_v1'
    root0,_=config.runtime(legacy,legacy['tasks'][0]);legacy['tasks'][0].pop('output_profile')
    assert root0==config.runtime(legacy,legacy['tasks'][0])[0]
    root1,spec=config.runtime(config.validate(cfg),config.validate(cfg)['tasks'][0]);assert root1!=root0
    assert '/native-indexed-v2/' in spec['task']['native_root'] and '/normal/native-' not in spec['task']['native_root']
    t['input_format']='rosbag'
    with pytest.raises(ValueError,match='MCAP'):config.validate(cfg)


@pytest.mark.parametrize('robot,dimension',[('sharpa',58),('wuji',54)])
def test_real_export_and_ordinary_loader(tmp_path,robot,dimension):
    if int(av.__version__.split('.')[0])<17:pytest.skip('Run native media tests with isolated PyAV17; the dedicated native suite must include them')
    raw=native_recording(tmp_path/'episode1',robot);before={str(p):sha(p) for p in raw.rglob('*') if p.is_file()}
    output=exporter.export([raw],tmp_path/'native',robot)
    proto=json.loads((output/'meta/platform_protocol.json').read_text())
    assert len(proto['state_spec'])==dimension and proto['stage']['coarse_vocab_id'] is None
    assert all(v['max_age_ns']==150_000_000 for v in proto['load_sampling']['numeric_limits'].values())
    assert not list(output.rglob('*dagger*'))
    from convest.native.loader import NativeLoader
    loader=NativeLoader(output);sample=loader.sample_episode(0,clean_idle=False)
    assert sample['action'].shape[1]==dimension and not any(k.startswith('dagger.') for k in sample)
    assert not list(output.rglob('*normal*'))
    media=next(iter(sample['images'].values()));pixels=loader.decode_frames(media['video'],media['frame_indices'][:3]);assert pixels.shape==(3,48,64,3)
    compressed,traces=loader.speedup([sample],cmax=2.)
    assert compressed[0]['action'].shape[1]==dimension and traces
    assert {str(p):sha(p) for p in raw.rglob('*') if p.is_file()}==before


def test_joint_names_and_rules_are_independent():
    from types import SimpleNamespace
    groups,_=layout('wuji');names=groups['left_hand'][1]
    assert len(names)==20
    msg=SimpleNamespace(name=list(reversed(names)),position=np.arange(20,dtype=float))
    assert joint_values(msg,names).tolist()==list(range(19,-1,-1))
    msg.name[0]=msg.name[1]
    with pytest.raises(ValueError):joint_values(msg,names)
    root=Path(__file__).parents[1]/'src/convest/native'
    for p in root.glob('*.py'):
        assert 'from convest.dagger' not in p.read_text() and 'from .segments' not in p.read_text()


def test_failed_recorder_never_exports_or_marks_success(tmp_path,monkeypatch):
    raw=native_recording(tmp_path/'episode1');calls=[]
    monkeypatch.setattr(workflow,'run',lambda command,log:calls.append(command) or 1)
    with pytest.raises(ValueError,match='录制端核验'):workflow.build(raw,tmp_path/'out',{'robot':'sharpa'})
    assert len(calls)==1 and 'convest.recorder_audit' in calls[0] and 'ordinary' in calls[0]
    assert not (tmp_path/'out').exists() and not list(tmp_path.glob('**/_SUCCESS'))


def test_upstream_sources_unchanged_and_variant_explicit():
    from convest.native.audit import provenance
    proof=provenance();assert proof['variant']=='convest_native_compat_v1' and proof['unmodified_upstream'] is False
    source=Path('/home/user/dagger-convert-ui/tools/conformance')
    if source.exists():
        for p in source.rglob('*'):
            if p.is_file() and '__pycache__' not in p.parts and p.name not in ('COMPATIBILITY.md',):
                dest=Path(__file__).parents[1]/'tools/conformance'/p.relative_to(source)
                assert dest.read_bytes()==p.read_bytes()

@pytest.fixture
def native_spec(tmp_path,monkeypatch):
    from test_gui_group_policies import runtime_environment
    from test_gui import local_transfer,local_verify
    from convest.gui import transport
    settings,task=runtime_environment(tmp_path,monkeypatch)
    task.update(input_format='mcap',output_profile='native_indexed_v2',materialize_training=False,auto_upload_paths=False,batch_group_size=1,
        raw_root=str(tmp_path/'remote/raw'),lerobot_root=str(tmp_path/'remote/data'),
        native_root=str(tmp_path/'remote/train/native-indexed-v2/scene'),normal_root=str(tmp_path/'remote/train/normal/scene'),speedup_root=str(tmp_path/'remote/train/speedup/scene'))
    settings['training_delivery']['mode']='direct'
    root,spec=config.runtime(config.validate(settings),config.validate(settings)['tasks'][0])
    spec['capture'].update(stable_scans=1,stable_seconds=0,poll_seconds=0,retry_seconds=0)
    monkeypatch.setattr(transport,'transfer',local_transfer);monkeypatch.setattr(transport,'verify_backup',local_verify)
    monkeypatch.setattr('convest.gui.raw_archive.transfer',local_transfer);monkeypatch.setattr('convest.gui.raw_archive.verify_backup',local_verify)
    # Only this orchestration fixture replaces the checks. Media/format tests above
    # execute the real exporter; real-A90 runs both official validators separately.
    def fake_build(source,output,task,guard,progress):
        guard();output=Path(output);output.mkdir(parents=True)
        for name in ('data','videos','streams','indices'):
            d=output/'dataset'/name;d.mkdir(parents=True);(d/'payload').write_text(name)
        write_json(output/'native_bundle.json',dict(source_uids=['test-uid'],dataset_fingerprint='fixture'))
        return output
    def fake_verify(root):
        root=Path(root)
        if not(root/'native_bundle.json').exists() and not(root/'native_collection.json').exists():raise ValueError('missing verified fixture')
        return {'frames':12}
    def fake_collect(packages,output,*,batch_id,group):
        import shutil
        output=Path(output);output.mkdir(parents=True)
        for i,p in enumerate(packages):shutil.copytree(p,output/'episodes'/f'{i:06d}')
        write_json(output/'native_collection.json',{'members':len(packages)})
    monkeypatch.setattr(workflow,'build',fake_build);monkeypatch.setattr(workflow,'verify',fake_verify);monkeypatch.setattr(workflow,'collect',fake_collect)
    return spec


def test_native_journal_two_destinations_release_and_restart(native_spec):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=native_spec;raw=native_recording(Path(spec['task']['source'])/'A/episode1')
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        first=native_worker.load(spec);assert len(first['batches'])==1
        b=first['batches'][0];assert set(b['deliveries'])=={'202','28'}
        assert (Path(b['path'])/'episodes/000000/dataset/videos/payload').exists()
        assert not raw.exists()  # Only this generated tmp recording, after verified archive + safe batch.
        native_worker.tick(spec,capture,archive)
        state=native_worker.load(spec);assert state['batches'][0]['released']
        assert not (Path(b['path'])/'episodes/000000/dataset/videos').exists()
        assert (Path(b['path'])/'native_collection.json').exists()
        native_worker.tick(spec,capture,archive)
        assert len(native_worker.load(spec)['batches'])==1


def test_corrupt_remote_retains_native_payload(native_spec):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=native_spec;native_recording(Path(spec['task']['source'])/'A/episode1')
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        b=native_worker.load(spec)['batches'][0]
        remote=Path(b['deliveries']['28']['destination'])/'episodes/000000/dataset/videos/payload';remote.write_text('corrupt')
        native_worker.tick(spec,capture,archive)
        state=native_worker.load(spec)
        assert not state['batches'][0].get('released') and state['batches'][0]['error']
        assert (Path(b['path'])/'episodes/000000/dataset/videos/payload').exists()


def test_failed_conversion_keeps_original_even_after_archive(native_spec,monkeypatch):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=native_spec;raw=native_recording(Path(spec['task']['source'])/'A/episode1')
    def fail(*a,**kw):raise ValueError('format rejected')
    monkeypatch.setattr(workflow,'build',fail)
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        assert raw.is_dir() and not native_worker.load(spec)['batches']
        assert archive.get('sharpa-A','episode1')['state']=='uploaded'


def test_category_c_archive_skips_validators(native_spec,monkeypatch):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=native_spec;raw=native_recording(Path(spec['task']['source'])/'C/episode1')
    def fail(*a,**kw):raise AssertionError('archive only must not run content checker')
    monkeypatch.setattr('convest.mcap_input.integrity',fail)
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        assert not raw.exists() and not native_worker.load(spec)['recordings']


def test_native_failed_retry_budget_and_upload_only_retry_scope(native_spec,monkeypatch):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=native_spec;raw=native_recording(Path(spec['task']['source'])/'A/episode1');calls=[]
    def fail(*a,**kw):calls.append(1);raise ValueError('format rejected')
    monkeypatch.setattr(workflow,'build',fail)
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        for _ in range(4):native_worker.tick(spec,capture,archive)
        assert len(calls)==3 and native_worker.load(spec)['recordings']['A/episode1']['state']=='failed' and raw.exists()
        write_json(Path(spec['root'])/'native-retry.json',{'scope':'upload'})
        native_worker.tick(spec,capture,archive);assert len(calls)==3
        write_json(Path(spec['root'])/'native-retry.json',{'scope':'all'})
        native_worker.tick(spec,capture,archive);assert len(calls)==4


def test_native_journal_rejects_wrong_owned_payload_path(native_spec):
    from convest.gui import native_worker
    spec=native_spec;state=native_worker.load(spec)
    state['recordings']['A/episode1']=dict(group='A',source=str(Path(spec['task']['source'])/'A/episode1'),state='converted',snapshot=[],package='/tmp/unrelated/dataset')
    native_worker.save(spec,state)
    with pytest.raises(ValueError,match='归属'):native_worker.load(spec)


def test_cached_bundle_compares_matching_snapshot_contract(tmp_path,monkeypatch):
    """Source integrity's small file snapshot differs from the queue snapshot."""
    from convest.native.support import signature
    raw=native_recording(tmp_path/'episode1');out=tmp_path/'bundle';out.mkdir()
    monkeypatch.setattr(workflow,'verify',lambda p:None);monkeypatch.setattr(workflow,'require_runtime',lambda:None)
    selected={k:True for k in ('convert_head_depth','convert_wrist_depth','convert_hand_tactile')}
    write_json(out/'load_plan.json',dict(robot='sharpa',optional_modalities=selected))
    write_json(out/'dataset/processing/source_lineage.json',[dict(source_integrity=dict(snapshot=[{'name':'small_integrity_snapshot'}],external_assets=[]))])
    write_json(out/'audit/compat-final.provenance.json',dict(archives=[dict(path=str(raw.resolve()),snapshot_sha256=signature(raw)[0],manifest_sha256=sha(raw/'manifest.json'))]))
    assert workflow.build(raw,out,{'robot':'sharpa'})==out
    with pytest.raises(ValueError,match='设置不同'):workflow.build(raw,out,{'robot':'sharpa','convert_head_depth':False})
    (raw/'events.jsonl').write_text('changed source\n')
    with pytest.raises(ValueError,match='不对应'):workflow.build(raw,out,{'robot':'sharpa'})
