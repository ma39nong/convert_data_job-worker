import contextlib
import json
from pathlib import Path
import types

import numpy as np
import pytest

from convest.dagger.native import MAP_DTYPE
from convest.dagger.native_audit import corrected_sources, provenance
from convest.dagger.native_identity import camera_identity


@pytest.mark.parametrize('field', ['sensor_id', 'camera_id', 'serial_number', 'serial'])
def test_recorded_camera_identity_aliases(field):
    assert camera_identity({field:'recorded-camera'})['camera_id']=='recorded-camera'
    assert camera_identity({field:'recorded-camera'})['camera_id_source']==field


def test_camera_identity_never_falls_back_to_role_or_topic():
    assert camera_identity({'role':'head','topic':'/devices/cam0/video'})['camera_id'] is None
    with pytest.raises(ValueError,match='serial aliases'):
        camera_identity({'serial_number':'first','serial':'other'})
    value=camera_identity({'sensor_id':'stable-id','serial_number':'physical-serial'})
    assert value['camera_id']=='stable-id' and value['serial']=='physical-serial'


def indexed_module(monkeypatch, corrected):
    from convest.dagger.conformance import TOOLS
    scripts=TOOLS/'lerobot-conformance/scripts'
    monkeypatch.syspath_prepend(str(scripts))
    original,changes=corrected_sources()
    module=types.ModuleType('native_test_indexed')
    exec(compile(changes['indexed.py'] if corrected else original['indexed.py'],
                 str(scripts/'indexed.py'), 'exec'),module.__dict__)
    return module


def row_case(tmp_path, *, times=(-10,10,30), captures=(0,20)):
    times=list(times);captures=list(captures)
    arr=np.zeros(len(captures),dtype=MAP_DTYPE)
    for i,t in enumerate(captures):
        k=min(range(len(times)),key=lambda k:(abs(times[k]-t),times[k]))
        arr[i]=(i,k,times[k],times[0],times[k],times[k]-t,20)
    path='indices/episodes/episode_000000/camera/row_to_frame.npy'
    p=tmp_path/path;p.parent.mkdir(parents=True);np.save(p,arr)
    class Audit:
        root=tmp_path
        metrics={'mapped_rows_checked':0}
        def section(self,*args):return contextlib.nullcontext()
    source={'source_episode_uid':'raw','camera_id':'camera','media_segment_index':0,
            'feature_key':'observation.images.head','sampling_period_ns':20,
            'period_source':'nominal_config','native_rate_hz':50_000_000}
    d={'capture_timestamp_ns':times,'preceding_keyframe_index':[0]*len(times)}
    film=types.SimpleNamespace(pts=times)
    ep={'source_episode_uid':'raw','episode_index':0,'length':len(captures),
        'source_time_range_ns':[min(captures),max(captures)+1]}
    m={'camera_id':'camera','path':path,'rows':len(captures),
       'dtype':MAP_DTYPE.descr,'max_abs_delta_ns':max(abs(int(x)) for x in arr['delta_ns'])}
    return Audit(),ep,m,(source,d,film),captures,{},p


def test_child_edges_use_complete_same_camera_media(monkeypatch,tmp_path):
    original=indexed_module(monkeypatch,False)
    corrected=indexed_module(monkeypatch,True)
    *args,path=row_case(tmp_path)
    with pytest.raises(ValueError,match='最近邻错'):original.row_map(*args)
    assert corrected.row_map(*args)==10
    # Picking the clipped-to-child frame is still rejected. The fix is not a
    # blanket acceptance of producer-provided frame indices.
    bad=np.load(path);bad[0]['source_frame_index']=1;np.save(path,bad)
    with pytest.raises(ValueError,match='最近邻错'):corrected.row_map(*args)


def test_half_period_tolerance_is_unchanged(monkeypatch,tmp_path):
    corrected=indexed_module(monkeypatch,True)
    *args,path=row_case(tmp_path,times=(-11,20),captures=(0,))
    with pytest.raises(ValueError,match='半个采样周期'):corrected.row_map(*args)


def test_cross_source_and_wrong_pts_still_rejected(monkeypatch,tmp_path):
    corrected=indexed_module(monkeypatch,True)
    *args,path=row_case(tmp_path)
    args[1]['source_episode_uid']='different-recording'
    with pytest.raises(ValueError,match='映射跨'):corrected.row_map(*args)
    args[1]['source_episode_uid']='raw'
    bad=np.load(path);bad[0]['source_pts']+=1;np.save(path,bad)
    with pytest.raises(ValueError,match='PTS'):corrected.row_map(*args)


def test_checker_corrections_are_explicit_and_bounded():
    p=provenance()
    assert p['unmodified_upstream'] is False
    assert {v['path'] for v in p['changes']}=={'indexed.py','archive.py'}
    for change in p['changes']:
        assert change['upstream_sha256']!=change['corrected_sha256']
        assert change['diff']


def test_source_hardware_checks_still_reject_wrong_identity_and_role(monkeypatch):
    from convest.dagger.conformance import TOOLS
    monkeypatch.syspath_prepend(str(TOOLS/'lerobot-conformance/scripts'))
    from common import MissingEvidence,require
    from bits import color
    _,changes=corrected_sources()
    text=changes['archive.py']
    start=text.index('    ch = devices.get(topic, {})',text.index('def compare_source_video'))
    end=text.index('    if s["publication"]["mode"]',start)
    namespace=dict(MissingEvidence=MissingEvidence,require=require,color=color,sps=())
    exec('def check(a,s,devices,config,topic="/camera"):\n'+text[start:end],namespace)
    audit=types.SimpleNamespace(section=lambda *args:contextlib.nullcontext())
    source={'video_path':'head.mp4','camera_id':'recorded-serial','feature_key':'observation.images.head'}
    cfg={'_hardware':{'serial':'recorded-serial','device_id':'rig'}}
    channel={'serial_number':'recorded-serial','device_id':'rig','role':'head',
             'color':{'matrix':'bt709','primaries':'bt709','transfer':'iec61966-2-1','range':'limited'}}
    namespace['check'](audit,source,{'/camera':channel},cfg)
    with pytest.raises(ValueError,match='身份不符'):
        namespace['check'](audit,{**source,'camera_id':'other'},{'/camera':channel},cfg)
    with pytest.raises(ValueError,match='serial 不符'):
        namespace['check'](audit,source,{'/camera':channel},{'_hardware':{'serial':'other'}})
    with pytest.raises(ValueError,match='角色'):
        namespace['check'](audit,source,{'/camera':{**channel,'role':'wrist_left'}},cfg)
    with pytest.raises(MissingEvidence,match='硬件 ID'):
        namespace['check'](audit,source,{'/camera':{k:v for k,v in channel.items() if k!='serial_number'}},cfg)


def codec_case(tmp_path):
    from convest.dagger.common import digest,write_json
    from convest.dagger.native_codec_evidence import CODEC_RULES
    root=tmp_path/'dataset';root.mkdir()
    write_json(root/'meta/info.json',{'total_episodes':1,'total_frames':1})
    path='videos/head.mp4';(root/path).parent.mkdir();(root/path).write_bytes(b'codec-fixture')
    write_json(root/'meta/platform_index.json',{'sources':[{'source_episode_uid':'raw',
        'source_topic':'/head','video_path':path,'publication':{'mode':'remux'}}]})
    write_json(root/'meta/platform_protocol.json',{'config_compliance':{'status':'not_evaluated'},
        'integrity':{},'lineage':{'generator':{'commit':'a'*40}},'video':{'head':{'publication':{}}}})
    write_json(root/'meta/platform_manifest.json',{'files':[{'path':path,
        'size':(root/path).stat().st_size,'sha256':digest(root/path)}]})
    binding=tmp_path/'binding.json';write_json(binding,{'package':str(root),'manifest_sha256':digest(root/'meta/platform_manifest.json')})
    report=tmp_path/'audit.json';write_json(report,{'package':str(root),'profile':'native_indexed_v2',
        'result':'fail','rules':{rule:{'counts':{'pass':1},'examples':[]} for rule in CODEC_RULES}})
    return root,report,binding


def test_measured_codec_evidence_does_not_claim_publication_approval(tmp_path):
    from convest.dagger.native_codec_evidence import record
    root,report,binding=codec_case(tmp_path)
    evidence=record(root,report,binding)
    assert evidence['status']=='PASSED'
    assert evidence['publication_certified'] is False and evidence['human_approval_asserted'] is False
    assert evidence['source_report_result']=='fail'  # Other audit scopes are independent.
    protocol=json.loads((root/'meta/platform_protocol.json').read_text())
    assert protocol['config_compliance']['status']=='passed'
    assert not (root/'_SUCCESS').exists()


@pytest.mark.parametrize('change',['unverified','changed_video','changed_manifest','other_package'])
def test_codec_evidence_cannot_be_claimed_with_incomplete_or_stale_proof(tmp_path,change):
    from convest.dagger.native_codec_evidence import record
    root,report,binding=codec_case(tmp_path)
    if change=='changed_video':(root/'videos/head.mp4').write_bytes(b'changed-media')
    elif change=='changed_manifest':
        with (root/'meta/platform_manifest.json').open('a') as f:f.write('\n')
    else:
        p=json.loads(report.read_text())
        if change=='unverified':p['rules']['video.colour']['counts']={'unverified':1}
        else:p['package']=str(tmp_path/'other')
        report.write_text(json.dumps(p))
    with pytest.raises(ValueError):record(root,report,binding)
    assert not (root/'processing/codec_compliance.json').exists()


def test_run_labels_compatibility_in_report_not_only_sidecar(tmp_path,monkeypatch):
    from convest.dagger import native_audit
    from convest.dagger.common import write_json,digest
    root=tmp_path/'dataset';write_json(root/'meta/platform_manifest.json',{'dataset_fingerprint':'fixture'})
    report=tmp_path/'check.json'
    def fake_run(command,**kwargs):
        scripts=Path(command[2]).parent
        _,changed=native_audit.corrected_sources()
        assert all((scripts/name).read_text()==value for name,value in changed.items())
        write_json(report,{'result':'pass','spec_sha256':'upstream-version-marker'})
        return types.SimpleNamespace(returncode=0)
    monkeypatch.setattr(native_audit.subprocess,'run',fake_run)
    assert native_audit.run(root,[],report)==0
    p=json.loads(report.read_text());trace=json.loads(report.with_suffix('.provenance.json').read_text())
    assert p['unmodified_upstream'] is False
    assert p['validator_variant']=='convest_native_compat_v1'
    assert trace['report_sha256']==digest(report)
    assert trace['upstream_declared_spec_sha256']=='upstream-version-marker'
    assert 'packaged_contract_sha256' in trace
    assert not (root/'_SUCCESS').exists()
