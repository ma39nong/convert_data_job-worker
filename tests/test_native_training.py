"""Actual normal/speedup materialization at all tiers; simulated delivery only."""
from pathlib import Path
import json
import copy
import av
import numpy as np
import pytest
import pyarrow.parquet as pq
from test_gui_native import native_recording
from convest.native import training,workflow,exporter
from convest.native.common import write_json,digest

@pytest.mark.parametrize('robot,dim',[('sharpa',58),('wuji',54)])
@pytest.mark.parametrize('fps',[30,20,10])
def test_actual_native_to_both_tiers(tmp_path,monkeypatch,robot,dim,fps):
    if int(av.__version__.split('.')[0])<17:pytest.skip('native fixture export needs isolated PyAV17')
    raw=native_recording(tmp_path/'episode1',robot);native=exporter.export([raw],tmp_path/'native',robot)
    # Export/storage/media are real; this tiny fixture is not recorder certification.
    workflow.checksums(native);monkeypatch.setattr(workflow,'verify',lambda p:None)
    output=tmp_path/'pair';result=training.build_pair(native,output,fps)
    assert result['status']=='PASSED' and result['fps']==fps
    assert training.verify(output)['fps']==fps
    totals=[]
    for variant in ('normal','speedup'):
        info=json.loads((output/variant/'meta/info.json').read_text());assert info['fps']==fps
        assert info['features']['action']['shape']==[dim]
        data=pq.read_table(output/variant/'data/chunk-000/episode_000000.parquet')
        assert np.allclose(data['timestamp'].to_numpy(),np.arange(len(data))/fps)
        assert info['total_frames']==len(data);totals.append(len(data))
        assert (output/variant/'videos/chunk-000/observation.images.cam0/episode_000000.mp4').exists()
    assert totals[1]<=totals[0]
    assert training.build_pair(native,output,fps)['status']=='PASSED'
    with pytest.raises(ValueError,match='different source/rate'):training.build_pair(native,output,20 if fps!=20 else 10)
    movie=next((output/'normal/videos').rglob('*.mp4'));movie.write_bytes(b'corrupted')
    with pytest.raises(ValueError):training.verify(output)


def test_paths_and_unsupported_rates(tmp_path):
    task={'normal_root':'/train/normal/scene','speedup_root':'/train/speedup/scene','training_fps':20}
    assert str(training.training_root(task,'normal'))=='/train/normal/scene'
    assert str(training.training_root(task,'speedup'))=='/train/speedup/scene'
    old={**task,'training_path_format':'tier-v1'}
    assert str(training.training_root(old,'normal'))=='/train/normal/20hz/scene'
    for fps in (0,15,True,'20'):
        with pytest.raises(ValueError):training.build_pair(tmp_path/'source',tmp_path/'out',fps)

from test_gui_native import native_spec

@pytest.fixture
def aligned_spec(native_spec,monkeypatch):
    from convest.gui import native_delivery
    spec=native_spec;spec['task'].update(materialize_training=True,training_fps=20)
    def run(command,log):
        fps=int(command[command.index('--fps')+1]);assert fps==20
        pair=Path(command[command.index('--out')+1])
        if not pair.exists():
            for variant in ('normal','speedup'):
                for name in ('data','videos','meta'):
                    directory=pair/variant/name;directory.mkdir(parents=True);(directory/'payload').write_text(variant+name)
            write_json(pair/'pair.json',{'fps':fps});write_json(pair/'adatempo.json',[])
        return 0
    monkeypatch.setattr(workflow,'run',run)
    monkeypatch.setattr(training,'verify',lambda p,decode=True:{'status':'PASSED','fps':20})
    return spec


def test_materialized_delivery_cleanup_and_rate_paths(aligned_spec):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive,native_delivery
    spec=aligned_spec;native_recording(Path(spec['task']['source'])/'A/episode1')
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        state=native_worker.load(spec);batch=state['batches'][0]
        assert batch['training_pair']['fps']==20 and set(batch['training_receipts'])=={'normal','speedup'}
        for variant in ('normal','speedup'):
            target=Path(batch['training_receipts'][variant]['receipt']['destination'])
            assert '/'+variant+'/scene/' in str(target)
            assert (target/'videos/payload').exists()
        native_worker.tick(spec,capture,archive)
        state=native_worker.load(spec);batch=state['batches'][0];assert batch['released']
        pair=native_delivery.pair_path(spec,batch)
        assert not (pair/'normal/videos').exists() and (pair/'normal/meta/payload').exists()


def test_single_variant_failure_keeps_local_and_retry_does_not_resend_normal(aligned_spec,monkeypatch):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive,transport
    spec=aligned_spec;native_recording(Path(spec['task']['source'])/'A/episode1')
    original=transport.transfer;calls=[];fail=[True]
    def flaky(*a,**kw):
        calls.append(str(a[2]))
        if '/speedup/scene/' in str(a[2]) and fail[0]:raise OSError('offline')
        return original(*a,**kw)
    monkeypatch.setattr(transport,'transfer',flaky)
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        state=native_worker.load(spec);batch=state['batches'][0]
        assert batch.get('error') and not batch.get('released')
        assert (Path(batch['path'])/'episodes/000000/dataset/videos/payload').exists()
        fail[0]=False;native_worker.tick(spec,capture,archive)
        batch=native_worker.load(spec)['batches'][0];assert batch['released']
        normals=[p for p in calls if '/normal/scene/' in p and '/.alignment-audits/' not in p]
        assert len(normals)==1


def test_reselect_rate_reuses_verified_202_archive(aligned_spec,monkeypatch):
    from convest.gui import native_delivery,transport
    spec=aligned_spec;source=Path(spec['root'])/'fixture';source.mkdir();(source/'payload').write_text('native')
    from convest.capture.transfer import manifest
    state=dict(owner='worker',recordings={'A/episode1':dict(uid='uid',files=[dict(path='manifest.json',sha256='raw-source')])})
    batch=dict(id='batch',group='A',members=['A/episode1'],path=str(source),files=manifest(source),deliveries={})
    calls=[];original=transport.transfer
    monkeypatch.setattr(transport,'transfer',lambda *a,**kw:calls.append(1) or original(*a,**kw))
    native_delivery.archive(spec,state,batch,lambda:None);first=batch['deliveries']['202']['destination']
    other=copy.deepcopy(spec);other['task']['training_fps']=10;other['root']=str(Path(spec['root']).with_name('f'*20))
    batch2={**batch,'deliveries':{}}
    native_delivery.archive(other,state,batch2,lambda:None)
    assert len(calls)==1 and batch2['deliveries']['202']['destination']==first


def test_bad_speedup_remote_blocks_materialized_cleanup(aligned_spec):
    from convest.capture.worker import context
    from convest.gui import native_worker,raw_archive
    spec=aligned_spec;native_recording(Path(spec['task']['source'])/'A/episode1')
    with context(spec['capture']) as capture,raw_archive.context(spec) as archive:
        native_worker.tick(spec,capture,archive)
        batch=native_worker.load(spec)['batches'][0]
        dest=Path(batch['training_receipts']['speedup']['receipt']['destination'])/'videos/payload';dest.write_text('damaged')
        native_worker.tick(spec,capture,archive);batch=native_worker.load(spec)['batches'][0]
        assert batch['error'] and not batch.get('released')
        assert (Path(batch['training_pair']['path'])/'normal/videos/payload').exists()


def test_rate_settings_validation_and_distinct_queue(tmp_path,monkeypatch):
    from test_gui_group_policies import runtime_environment
    from convest.gui import config
    settings,task=runtime_environment(tmp_path,monkeypatch)
    task.update(input_format='mcap',output_profile='native_indexed_v2',materialize_training=True)
    first=config.validate(settings);r30,_=config.runtime(first,first['tasks'][0])
    task['training_fps']=20;second=config.validate(settings);r20,_=config.runtime(second,second['tasks'][0]);assert r30!=r20
    for value in (15,True,'20'):
        task['training_fps']=value
        with pytest.raises(ValueError,match='采样率'):config.validate(settings)
    task.update(training_fps=20,output_profile='legacy_30hz_v1')
    with pytest.raises(ValueError,match='固定30Hz'):config.validate(settings)
