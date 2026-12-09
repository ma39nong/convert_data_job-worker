import gzip
import hashlib
import json
from pathlib import Path
import threading
import urllib.request
from types import SimpleNamespace
import numpy as np
import pyarrow.parquet as pq
import pytest
from test_local01_contract import recording,published_fixture
from convest.local01.config import defaults,validate
from convest.local01.events import analyse
from convest.local01.export import snapshot,read_chunk
from convest.local01.generation import generate,check_view


def fixture(tmp_path):
    c,ctx,prov,native=recording();root=tmp_path/'full/B/batch'
    published_fixture(root,c,ctx,prov)
    cat=tmp_path/'catalog.gz'
    with gzip.open(cat,'wt') as f:json.dump(dict(records=[native]),f)
    cfg=defaults();cfg.update(mode='local_intervention',source_root=str(tmp_path/'full'),native_catalog=str(cat),output_root=str(tmp_path/'views'))
    return cfg,c,ctx,prov,native


def test_config_rejects_bad_values_and_keeps_legacy_full_defaults():
    from convest.dagger.config import defaults as ddefaults,validate as dvalidate
    c=ddefaults();assert c['pre_takeover_s']==1 and c['follow_trim_s']==.3
    assert c['recap_generation']['mode']=='full_episode' and c['recap_generation']['negative_window_s']==2
    del c['recap_generation'];assert dvalidate(c)['recap_generation']==defaults()
    c['recap_root']='/tmp/project/RECAP'
    assert dvalidate(c)['recap_generation']['output_root']=='/tmp/project/RECAP'
    for n in [0,-1,float('nan'),float('inf'),True,'2']:
        with pytest.raises(ValueError):validate(dict(defaults(),negative_window_s=n))
    with pytest.raises(ValueError):validate(dict(defaults(),output_root=defaults()['source_root']+'/new'))


def test_explicit_window_extends_negative_only_and_preserves_boundaries():
    c,ctx,p,n=recording();ts=c['source_timestamp_ns'];own=np.ones((60,4),np.int8);own[42:58]=[2,2,0,0]
    ids=np.where((np.arange(60)>=42)&(np.arange(60)<58),1,-1)
    c['dagger.ownership']=own;c['dagger.intervention_id']=ids
    for (t,v),i in zip(ctx['control']['contexts'],range(60)):
        v.update(mode='HUMAN_LEFT' if 42<=i<58 else 'POLICY',intervention_id=1 if 42<=i<58 else None)
    ctx['control']['ownership']=[[int(t),v.tolist()] for t,v in zip(ts,own)]
    ctx['control']['events']=[[int(ts[42]),dict(event_type='human_start',intervention_id=1)],[int(ts[58]),dict(event_type='human_end',intervention_id=1)]]
    c['bc.action_mask'][:]=False;c['bc.action_mask'][51:58,:29]=True
    c['recap.action_mask'][:]=True;c['recap.action_mask'][42:58]=c['bc.action_mask'][42:58]
    a=analyse(c,ctx,p,n,negative_window_s=1);b=analyse(c,ctx,p,n,negative_window_s=2)
    assert ((a['condition']==0)&a['known']).sum()==60
    assert ((b['condition']==0)&b['known']).sum()==84
    assert np.array_equal(a['condition']==1,b['condition']==1)
    assert not b['known'][:42,2:].any() and b['valid_horizon'][41,0]==1
    custom=analyse(c,ctx,p,n,negative_window_s=.5)
    assert ((custom['condition']==0)&custom['known']).sum()==30
    assert b['events'][0]['prewindow_source']=='recap_generation.negative_window_s'


def test_local_view_is_configured_versioned_read_only_and_reusable(tmp_path):
    cfg,c,ctx,p,n=fixture(tmp_path);before=snapshot(tmp_path/'full')
    version=dict(git_commit='test',source_tree_sha256='abc')
    r=generate(cfg,version);out=Path(r['output']);assert '/local/2.0s/v1-' in str(out)
    assert check_view(out)['same_part_pair_events']==1 and before==snapshot(tmp_path/'full')
    meta=json.loads((out/'meta/generation.json').read_text())
    assert meta['config']==validate(cfg) and meta['code_version']==version
    assert meta['labels']['negative_window_s']==2 and meta['labels']['positive_follow_trim_s']==.3
    assert 'fixture' in meta['source_identities'] and all(p.is_symlink() for p in out.rglob('*.mp4'))
    info=json.loads((out/'meta/info.json').read_text());assert info['codebase_version']=='v2.1'
    table=pq.read_table(out/'data/chunk-000/episode_000000.parquet')
    assert table['action'].to_pylist()==c['action'].tolist()
    assert table['source_timestamp_ns'].to_pylist()==c['source_timestamp_ns'].tolist()
    assert sum(table['quality_known'].to_pylist())==27
    assert table['recap.local01_known'][0].as_py()==[True,True,False,False]
    assert table['quality_label'][15].as_py()!=table['quality_label'][15].as_py() # Unknown NaN, never zero.
    with pytest.raises(ValueError,match='LeRobotDataset'):
        read_chunk(out,0)
    assert generate(cfg,version)['status']=='REUSED'
    cfg['negative_window_s']=.5;other=generate(cfg,version)
    assert other['output']!=r['output'] and out.exists()
    assert before==snapshot(tmp_path/'full')


def test_full_mode_inherits_published_labels_without_local_relabel(tmp_path):
    cfg,c,ctx,p,n=fixture(tmp_path);paired=tmp_path/'RECAP/B/batch';published_fixture(paired,c,ctx,p)
    info=json.loads((paired/'meta/info.json').read_text());info['variant']='RECAP';(paired/'meta/info.json').write_text(json.dumps(info))
    files=[p for p in paired.rglob('*') if p.is_file() and p.name!='checksums.sha256']
    (paired/'checksums.sha256').write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+str(p.relative_to(paired))+'\n' for p in sorted(files)))
    cfg['mode']='full_episode';before=snapshot(tmp_path/'full');label_before=snapshot(tmp_path/'RECAP')
    r=generate(cfg,dict(source_tree_sha256='full'));table=pq.read_table(Path(r['output'])/'value/full_episode_index.parquet')
    assert table['recap.action_mask'].to_pylist()==c['recap.action_mask'].tolist()
    assert 'local01_condition' not in table.column_names
    assert snapshot(tmp_path/'full')==before and snapshot(tmp_path/'RECAP')==label_before


def test_worker_passes_unified_config_to_ssh_and_persists_result(tmp_path,monkeypatch):
    from convest.local01 import worker
    cfg=__import__('convest.dagger.config',fromlist=['defaults']).defaults();cfg['recap_generation']['mode']='local_intervention'
    monkeypatch.setattr(worker,'code_bundle',lambda:(b'zip',{'source_tree_sha256':'test'}));requests=[]
    def remote(cmd,**kw):
        requests.append((cmd,json.loads(kw['input'])))
        return SimpleNamespace(stdout=json.dumps(dict(status='PASSED',output='/new/local_2.0s/version')))
    monkeypatch.setattr(worker.subprocess,'run',remote)
    worker.run(tmp_path,cfg)
    assert requests[0][1]['config']==cfg['recap_generation']
    assert cfg['recap_generation']['python'] in requests[0][0][-1]
    assert json.loads((tmp_path/'runtime.json').read_text())['state']=='completed'


def test_http_submission_uses_existing_manager_worker_and_spec(tmp_path,monkeypatch):
    from convest.gui.server import Server
    from convest.dagger import config
    from convest.gui import config as ordinary
    import convest.dagger.manager as manager
    monkeypatch.setattr(config,'ROOT',tmp_path/'dagger');monkeypatch.setattr(ordinary,'ROOT',tmp_path/'ordinary')
    calls=[]
    def launch(cmd,**kw):calls.append(cmd);return SimpleNamespace(pid=99999999,poll=lambda:0)
    monkeypatch.setattr(manager.subprocess,'Popen',launch)
    s=Server(('127.0.0.1',0));t=threading.Thread(target=s.serve_forever,daemon=True);t.start();url=f'http://127.0.0.1:{s.server_port}'
    try:
        b=json.load(urllib.request.urlopen(url+'/api/dagger/bootstrap'));cfg=b['snapshot']['settings'];cfg['recap_generation']['mode']='local_intervention'
        cfg['recap_generation']['negative_window_s']=2.5
        request=urllib.request.Request(url+'/api/dagger/recap-generate',data=json.dumps(cfg).encode(),headers={'Content-Type':'application/json','X-Workflow-Token':b['token']})
        response=json.load(urllib.request.urlopen(request));assert response['recap_job'] is not None
        assert 'convest.dagger.worker' in calls[0] and '--recap-view' in calls[0]
        spec=Path(calls[0][calls[0].index('--spec')+1]);assert json.loads(spec.read_text())['recap_generation']==cfg['recap_generation']
    finally:s.shutdown();s.server_close();t.join()


def test_completed_campaign_does_not_hide_current_label_job(monkeypatch):
    from convest.gui.server import Server
    import convest.gui.dagger_campaign as campaign
    base=dict(runtime=dict(state='running',operation='recap_view'),progress=dict(phase='recap_labels'),recap_job=dict(result={}))
    monkeypatch.setattr(campaign,'attached_snapshot',lambda b,p:dict(b,runtime=dict(state='stopped'),progress=dict(phase='old'),items=['history']))
    server=SimpleNamespace(dagger=SimpleNamespace(snapshot=lambda:base))
    result=Server.dagger_snapshot(server)
    assert result['runtime']==base['runtime'] and result['progress']==base['progress'] and result['items']==['history']


def test_version_name_increments_and_reuses_fingerprint(tmp_path):
    from convest.local01.generation import plan
    cfg,*_=fixture(tmp_path)
    first=plan(cfg,dict(source_tree_sha256='first'))
    out=Path(first['output']);assert out.name.startswith('v1-')
    (out/'meta').mkdir(parents=True)
    (out/'meta/generation.json').write_text(json.dumps(first))
    assert plan(cfg,dict(source_tree_sha256='first'))['output']==str(out)
    second=plan(cfg,dict(source_tree_sha256='second'))
    assert Path(second['output']).name=='v2-'+out.name.split('-')[1]
    assert first['generation_id']!=second['generation_id']
