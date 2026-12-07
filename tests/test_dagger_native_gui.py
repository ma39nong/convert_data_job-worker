from pathlib import Path
import json
import pytest
from dagger_fixture import episode
from convest.dagger import config
from convest.dagger.common import write_json
from convest.dagger.manager import Manager
from convest.dagger.worker import Engine


@pytest.mark.parametrize('profile',[config.NATIVE,config.LEGACY])
def test_worker_uses_audited_video_runtime_only_for_native(tmp_path,monkeypatch,profile):
    from types import SimpleNamespace
    from convest.dagger import manager as module
    site=tmp_path/'video-runtime';(site/'av').mkdir(parents=True)
    monkeypatch.setenv('DAGGER_AUDIT_SITE',str(site))
    m=Manager(tmp_path/'ui');source=tmp_path/'input';source.mkdir()
    m.settings=config.validate({**m.settings,'source':str(source),'output_profile':profile})
    monkeypatch.setattr(m,'snapshot',lambda:{})
    calls=[]
    monkeypatch.setattr(module.subprocess,'Popen',lambda *args,**kw:(calls.append(kw)or SimpleNamespace(pid=99999999)))
    m.start()
    paths=calls[0]['env']['PYTHONPATH'].split(__import__('os').pathsep)
    assert (str(site) in paths)==(profile==config.NATIVE)
    assert paths[-1]==str(Path(module.__file__).resolve().parents[2])


def test_new_defaults_and_old_settings_keep_distinct_contracts(tmp_path):
    native=config.defaults();assert native['output_profile']==config.NATIVE
    old={k:v for k,v in native.items() if k!='output_profile'}
    assert config.validate(old)['output_profile']==config.LEGACY
    legacy=config.validate(old)
    assert config.identity(native)!=config.identity(legacy)
    write_json(tmp_path/'settings.json',old)
    assert config.load(tmp_path)['output_profile']==config.LEGACY
    assert 'output_profile' not in json.loads((tmp_path/'settings.json').read_text())


def test_native_four_view_does_not_require_roi_assets_to_archive(tmp_path,monkeypatch):
    m=Manager(tmp_path/'ui');cfg=m.settings.copy();cfg.update(source=str(tmp_path/'input'),
        local_output=str(tmp_path/'output'),image_mode='four',upload_raw=False,upload_202=False,upload_28=False)
    Path(cfg['source']).mkdir();cfg['roi']['norm_stats']='';m.save(cfg)
    from convest.dagger import resources
    monkeypatch.setattr(resources,'check',lambda *_:(_ for _ in ()).throw(AssertionError('Native storage does not run ROI')))
    try:
        m.start();assert m.child is not None
    finally:
        m.stop()
        if m.child:m.child.wait(timeout=10)


def test_native_engine_routes_to_native_builder_and_collection_not_legacy_merge(tmp_path,monkeypatch):
    from convest.dagger import native_workflow,worker
    episode(tmp_path/'raw',interventions=1)
    cfg=config.defaults();cfg.update(source=str(tmp_path/'raw'),local_output=str(tmp_path/'output'),
        stable_seconds=0,batch_size=1,upload_raw=False,upload_202=False,upload_28=False,materialize_training=False)
    calls=[]
    def build(source,target,cfg,*,purposes,guard,progress,**kwargs):
        guard();calls.append(('build',purposes,cfg['output_profile']));Path(target).mkdir(parents=True)
        for phase in ('recorder_check','native_export','native_codec_audit','native_audit'):progress(phase)
    def collect(packages,output,**kwargs):
        assert len(packages)==1;calls.append(('collect',kwargs['group']));Path(output).mkdir(parents=True)
    monkeypatch.setattr(native_workflow,'build',build);monkeypatch.setattr(native_workflow,'collect',collect)
    monkeypatch.setattr(native_workflow,'verify',lambda *_:{'status':'PASSED','counts':{'pass':10}})
    monkeypatch.setattr(worker,'inspect',lambda *a,**k:pytest.fail('Custom business gate called'))
    monkeypatch.setattr(worker.source,'annotation',lambda *a,**k:pytest.fail('Custom task card required'))
    monkeypatch.setattr(worker,'write_package',lambda *a,**k:pytest.fail('Legacy exporter called'))
    monkeypatch.setattr(worker,'merge',lambda *a,**k:pytest.fail('Legacy 30Hz merge called'))
    e=Engine(tmp_path/'ui/runs'/config.identity(cfg),cfg);e.tick()
    item=next(iter(e.state['items'].values()));batch=e.state['batches'][0]
    assert item['state']=='completed' and set(item['outputs'])=={'NATIVE'}
    assert item['validation']['publication_conformance']=='PASSED_COMPATIBILITY_VARIANT'
    assert item['validation']['dagger_business']=='NOT_APPLICABLE' and item['warnings']==[]
    assert list(batch['outputs'])[0].startswith('20231115/A/20231115_0_0')
    assert batch['deliveries']=={} and calls[0][0]=='build' and calls[1]==('collect','A')


def test_native_audit_failure_preserves_raw_and_never_seals_or_uploads(tmp_path,monkeypatch):
    from convest.dagger import native_workflow
    path=episode(tmp_path/'raw',interventions=1)
    before=(path/'manifest.json').read_bytes()
    cfg=config.defaults();cfg.update(source=str(tmp_path/'raw'),local_output=str(tmp_path/'output'),
        stable_seconds=0,batch_size=1,upload_raw=False,upload_202=True,upload_28=True)
    monkeypatch.setattr(native_workflow,'build',lambda *a,**k:(_ for _ in ()).throw(ValueError('audit rejected')))
    e=Engine(tmp_path/'ui/runs'/config.identity(cfg),cfg)
    e.transfer=lambda *a,**k:pytest.fail('Unverified output uploaded')
    e.tick();item=next(iter(e.state['items'].values()))
    assert item['state']=='needs_fix' and item['validation']['publication_conformance']=='FAILED'
    assert not item['outputs'] and not e.state['batches'] and (path/'manifest.json').read_bytes()==before


def test_native_load_plan_is_applied_without_changing_stored_data():
    from convest.dagger.native_loader import NativeLoader
    loader=NativeLoader.__new__(NativeLoader);loader.load_plan={'purposes':['BC'],'fps':30,
        'prompt_mode':'goal','follow_trim_s':.7,'pre_takeover_s':2.0}
    seen={}
    def sample(ei,**kwargs):seen.update(kwargs);return ei
    loader._sample_episode=sample
    assert loader.sample_episode(3,purpose='bc')==3
    assert seen['prompt_mode']=='goal' and seen['follow_trim_s']==.7
    with pytest.raises(ValueError,match='未选择'):loader.sample_episode(3,purpose='recap')


def test_four_view_load_plan_actually_invokes_causal_roi():
    import numpy as np
    from convest.dagger.native_loader import NativeLoader
    loader=NativeLoader.__new__(NativeLoader);loader.load_plan={'image_mode':'four'}
    loader.index={'training_episodes':[{'source_episode_uid':'source-one'}]}
    loader.protocol={'cameras':{'head':'head','wrist_left':'left','wrist_right':'right'}}
    loader.image=lambda *args:(np.zeros((48,64,3),np.uint8),{'available':True})
    seen=[]
    class Crop:
        last={'uses_future_frames':False}
        def apply(self,observation):
            seen.append(observation['_crop_context'])
            return {'observation/interaction_image':np.ones((224,224,3),np.uint8)}
    loader.configured_cropper=lambda uid:Crop()
    columns={'source_timestamp_ns':np.array([123],np.int64),'observation.state':np.zeros((1,58),np.float32)}
    result=loader.observation(0,columns,0)
    assert set(result['images'])=={'head','wrist_left','wrist_right','interaction'}
    assert seen[0]['session']=='source-one:0' and seen[0]['offline_causal']
    seen.clear();raw=loader.observation(0,columns,0,apply_roi=False)
    assert len(raw['images'])==3 and not seen


def test_sequential_observation_preserves_roi_calls_and_closes_decoders():
    import numpy as np
    from convest.dagger.native_loader import NativeLoader
    loader=NativeLoader.__new__(NativeLoader);loader.load_plan={'image_mode':'four'}
    loader.index={'training_episodes':[{'source_episode_uid':'one'}]};loader.protocol={'cameras':{'head':'head'}}
    cols={'source_timestamp_ns':np.array([10,10,20]),'observation.state':np.zeros((3,58))}
    loader.image=lambda ei,c,stamp:(np.full((4,4,3),stamp,np.uint8),{'stamp':int(stamp)})
    closed=[]
    def sequence(ei,c,stamps):
        try:
            for stamp in stamps:yield loader.image(ei,c,int(stamp))
        finally:closed.append(c)
    loader.image_sequence=sequence
    class Crop:
        def __init__(self):self.calls=[];self.last={}
        def apply(self,obs):
            self.calls.append(obs['_crop_context']);self.last={'calls':len(self.calls)}
            return {'observation/interaction_image':obs['observation/image'].copy()}
    first,second=Crop(),Crop()
    indexed=[loader.observation(0,cols,i,cropper=first)for i in range(3)]
    sequential=list(loader.observations(0,cols,range(3),cropper=second))
    assert first.calls==second.calls and closed==['head']
    for a,b in zip(indexed,sequential):
        assert a['image_audit']==b['image_audit']
        for c in a['images']:np.testing.assert_array_equal(a['images'][c],b['images'][c])
