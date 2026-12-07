"""Real MCAP/media equivalence for ordinary per-recording output and shared work."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys

import av
import numpy as np
import pyarrow.parquet as pq
import pytest

from convest.native import exporter,workflow,training,verification,video
from convest.native.loader import NativeLoader,NativeCollectionLoader
from convest.native.common import digest,write_json
from test_gui_native import native_recording


def slice_sample(sample,ids):
    result={k:(v[ids] if isinstance(v,np.ndarray) and len(v)==len(sample['action']) else v)
            for k,v in sample.items() if k!='images'}
    result['segment_id']=np.zeros(len(ids),np.int64)
    result['images']={k:{**v,'frame_indices':v['frame_indices'][ids],'pts':v['pts'][ids]} for k,v in sample['images'].items()}
    return result


def decoded(path):
    with av.open(str(path)) as reader:return np.asarray([f.to_ndarray(format='rgb24') for f in reader.decode(video=0)])


def test_gaps_stay_internal_one_episode_and_one_source_decode(tmp_path,monkeypatch):
    raw=native_recording(tmp_path/'raw');source=exporter.export([raw],tmp_path/'source','sharpa')
    workflow.checksums(source);monkeypatch.setattr(workflow,'verify',lambda p:None)
    sample=NativeLoader(source).sample_episode(0,fps=20)
    pieces=[slice_sample(sample,np.arange(0,4)),slice_sample(sample,np.arange(7,11))]
    expected_speedup,_=NativeLoader.speedup(pieces,cmax=3.,fps=20)
    monkeypatch.setattr(NativeCollectionLoader,'episodes',lambda self,**kw:iter(copy.deepcopy(pieces)))
    inputs={m['video'] for p in pieces for m in p['images'].values()};opens=[];original=av.open
    def counted(path,*args,**kwargs):
        if str(path) in inputs and (not args or args[0]=='r') and kwargs.get('mode','r')=='r':opens.append(str(path))
        return original(path,*args,**kwargs)
    monkeypatch.setattr(video.av,'open',counted)
    result=training.build_pair(source,tmp_path/'pair',20)
    assert len(opens)==len(inputs)
    for variant,expected in [('normal',pieces),('speedup',expected_speedup)]:
        base=tmp_path/'pair'/variant
        info=json.loads((base/'meta/info.json').read_text());assert info['total_episodes']==1
        table=pq.read_table(base/'data/chunk-000/episode_000000.parquet')
        assert np.array_equal(np.asarray(table['action'].to_pylist()),np.concatenate([p['action'] for p in expected]))
        assert np.array_equal(table['source_timestamp_ns'].to_numpy(),np.concatenate([p['source_timestamp_ns'] for p in expected]))
        media=[p['images']['observation.images.head'] for p in expected]
        frames=np.concatenate([m['frame_indices'] for m in media])
        baseline=tmp_path/(variant+'-old.mp4')
        training._write_video(media[0]['video'],frames,baseline,20,media[0]['color'])
        assert np.array_equal(decoded(baseline),decoded(base/'videos/chunk-000/observation.images.cam0/episode_000000.mp4'))
    assert result['variants']['normal']['frames']==8
    proof=json.loads((tmp_path/'pair/speedup/processing/episode_000000.json').read_text())
    indices=np.asarray(proof['source_index'])
    assert np.all(np.diff(indices)>=0) and indices[-1]>=4


def test_integrity_entry_and_export_share_one_full_scan(tmp_path,monkeypatch):
    from convest import mcap_input
    raw=native_recording(tmp_path/'raw');calls=[];original=mcap_input._single_pass_messages
    def counted(*args):calls.append(1);return original(*args)
    monkeypatch.setattr(mcap_input,'_single_pass_messages',counted)
    first=verification.integrity(raw)
    assert verification.integrity(raw)==first
    exporter.export([raw],tmp_path/'native','sharpa')
    assert len(calls)==1
    file=raw/'data.mcap';payload=bytearray(file.read_bytes());payload[len(payload)//2]^=1;file.write_bytes(payload)
    with pytest.raises(Exception):verification.integrity(raw)
    assert len(calls)==2


def test_light_validation_never_seeds_full_validation(tmp_path):
    calls=[];root=tmp_path/'package';root.mkdir();(root/'data').write_text('stable')
    @verification.verified('ordinary-test-mode')
    def check(root,decode=True):
        calls.append(decode);return {'decode':decode}
    assert check(root,decode=False)=={'decode':False}
    assert check(root)=={'decode':True}
    assert check(root)=={'decode':True}
    assert calls==[False,True]
    (root/'data').write_text('changed')
    check(root)
    assert calls==[False,True,True]


def test_one_native_audit_matches_previous_two_passes(tmp_path):
    from convest.native import audit,codec_evidence
    from convest.native.support import TOOLS
    raw=native_recording(tmp_path/'raw');old=exporter.export([raw],tmp_path/'old','sharpa')
    new=tmp_path/'new';shutil.copytree(old,new)
    baseline=tmp_path/'baseline.json'
    subprocess.run([sys.executable,'-B',str(TOOLS/'lerobot-conformance/scripts/check_lerobot.py'),str(old),
        '--profile','native_indexed_v2','--phase','staging','--archive',str(raw),'--report',str(baseline)],check=False)
    binding=tmp_path/'old-binding.json';write_json(binding,dict(package=str(old),manifest_sha256=digest(old/'meta/platform_manifest.json')))
    codec_evidence.record(old,baseline,binding)
    old_report=tmp_path/'old-report.json';assert audit.run(old,[raw],old_report)==0
    binding=tmp_path/'new-binding.json';write_json(binding,dict(package=str(new),manifest_sha256=digest(new/'meta/platform_manifest.json')))
    new_report=tmp_path/'new-report.json'
    assert audit.run(new,[raw],new_report,merged=True,codec_report=tmp_path/'codec.json',codec_binding=binding)==0
    a,b=[json.loads(p.read_text()) for p in (old_report,new_report)]
    assert {k:v['counts']for k,v in a['rules'].items()}=={k:v['counts']for k,v in b['rules'].items()}
    assert a['metrics']==b['metrics'] and b['full_audits']==b['metadata_refreshes']==1
