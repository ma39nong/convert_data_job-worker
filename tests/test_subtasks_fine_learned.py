import json
from types import SimpleNamespace

import numpy as np
import pytest

from convest.subtasks import fine_learned as learned
from convest.subtasks.core import atomic_json,sha
from test_subtasks_fine_cycles import setup


def test_portable_forest_numeric_inference_and_sha_protection(tmp_path):
    path=tmp_path/'forest.npz'
    np.savez_compressed(path,trees=np.array([1]),**{'0_left':np.array([1,-1,-1]),'0_right':np.array([2,-1,-1]),
        '0_feature':np.array([0,-2,-2]),'0_threshold':np.array([.5,-2,-2]),'0_positive':np.array([.5,.2,.8])})
    record={'path':str(path),'sha256':sha(path)};forest=learned.PortableForest(record)
    assert np.allclose(forest.predict(np.array([[.4],[.5],[.6]],np.float32)),[.2,.2,.8])
    with pytest.raises(ValueError):forest.predict(np.array([[np.nan]]))
    path.write_bytes(path.read_bytes()+b'changed')
    with pytest.raises(ValueError,match='SHA'):learned.PortableForest(record)


def manifest():
    return {'legacy_model_sha256':'old','validation':{'count_matched_rounds':7,'test_rounds':10},
        'right_offset_frames':12,'references_sha256':'reference'}


def mocked_prediction(monkeypatch,coarse,action=None):
    def feature(*args):
        if action:action()
        return np.array([0]),np.zeros((1,1))
    monkeypatch.setattr(learned,'features',feature)
    monkeypatch.setattr(learned,'predict_rounds',lambda *args:[{'phase':i,'coarse_range':[coarse['segments'][i-1]['start_frame'],coarse['segments'][i-1]['end_frame']],
        'cuts':[18 if i==2 else 40],'candidate_cycles':2,'fold_predictions':[[18 if i==2 else 40]]*5,'same_count_votes':5,'boundary_votes':[5]} for i in [2,4]])


def test_learned_proposal_preserves_coarse_saved_and_other_drafts_and_skips_repeat(tmp_path,monkeypatch):
    ep,store,ws,coarse=setup(tmp_path);mocked_prediction(monkeypatch,coarse)
    original=ws.stage_path(ep.id,'coarse').read_bytes();other=ws.root/'fine-proposals/other.json';atomic_json(other,{'untouched':True});other_raw=other.read_bytes()
    try:
        r=learned.process_one(ws,ep.id,manifest(),[None]*6,'key');assert r['state']=='ready' and r['network_requests']==0
        fine=ws.stages(ep)['fine'];assert not fine['saved_at'] and all(not r['reviewed'] for r in fine['segments'])
        assert ws.stage_path(ep.id,'coarse').read_bytes()==original and other.read_bytes()==other_raw
        learned.validate_alignment(fine['segments'],coarse)
        assert learned.process_one(ws,ep.id,manifest(),[None]*6,'key')['state']=='already_ready'
        ws.save_stage(ep,'fine',fine,confirm_review=True);raw=ws.stage_path(ep.id,'fine').read_bytes()
        assert learned.process_one(ws,ep.id,manifest(),[None]*6,'new-key')['state']=='preserved'
        assert ws.stage_path(ep.id,'fine').read_bytes()==raw and ws.stage_path(ep.id,'coarse').read_bytes()==original
    finally:store.lockfile.close()


def test_coarse_changed_during_computation_never_publishes_stale_proposal(tmp_path,monkeypatch):
    ep,store,ws,coarse=setup(tmp_path)
    def change():
        c=ws.stages(ep)['coarse'];c['segments'][1]['end_frame']-=1;c['segments'][2]['start_frame']-=1;ws.save_stage(ep,'coarse',c,confirm_review=True)
    mocked_prediction(monkeypatch,coarse,change)
    try:
        with pytest.raises(ValueError,match='变化'):learned.process_one(ws,ep.id,manifest(),[None]*6,'key')
        assert not (ws.root/'fine-proposals'/(ep.id+'.json')).exists()
    finally:store.lockfile.close()


def test_batch_skips_failed_item_then_retries_it_without_repeating_success(tmp_path,monkeypatch):
    ep,store,ws,coarse=setup(tmp_path);calls=[]
    monkeypatch.setattr(learned,'load_models',lambda *args:(manifest(),[], 'key'))
    def one(ws,id_,*args):
        calls.append(id_)
        if id_=='a' and calls.count(id_)==1:raise ValueError('temporary error')
        return {'id':id_,'state':'ready'}
    monkeypatch.setattr(learned,'process_one',one)
    try:
        r=learned.run_batch(ws,['a','b']);assert calls==['a','b','a'] and r['failed']==0
        a=r['episodes'][0];assert [e['state'] for e in a['attempts']]==['failed','ready']
        assert r['network_requests']==0 and r['calibrated']==2 and r['preserved']==0
    finally:store.lockfile.close()


def test_model_scope_requires_explicit_package_and_matching_fps():
    m={'dataset':'/reference','compatible_datasets':['/checked'],'fps':30.}
    assert learned.supports({'dataset':'/checked','fps':30},m)
    assert not learned.supports({'dataset':'/unverified','fps':30},m)
    assert not learned.supports({'dataset':'/checked','fps':15},m)
    assert not learned.supports({'dataset':'/checked','fps':30},{})


def test_catalog_exposes_learned_controls_only_for_supported_unsaved_fine(tmp_path,monkeypatch):
    ep,store,ws,coarse=setup(tmp_path)
    monkeypatch.setattr(learned,'model_scope',lambda output:({'dataset':str(ep.root),'fps':ep.fps},'key'))
    try:
        row=next(e for e in ws.catalog()['episodes'] if e['id']==ep.id)
        assert row['fine_learned_supported'] and row['fine_learned_eligible']
        mocked_prediction(monkeypatch,coarse);learned.process_one(ws,ep.id,manifest(),[None]*6,'key')
        row=next(e for e in ws.catalog()['episodes'] if e['id']==ep.id)
        assert row['fine_learned_ready'] and not row['fine_learned_eligible']
        ws.save_stage(ep,'fine',ws.stages(ep)['fine'],confirm_review=True)
        assert not next(e for e in ws.catalog()['episodes'] if e['id']==ep.id)['fine_learned_eligible']
    finally:store.lockfile.close()


def test_portable_bundle_relocates_and_checks_structure_without_cache_allowlist(tmp_path,monkeypatch):
    import shutil
    from convest.subtasks.core import Episode
    ep,store,ws,coarse=setup(tmp_path)
    try:
        info=json.loads((ep.root/'meta/info.json').read_text());info['robot_type']='dual_fr3_sharpa';info['fps']=30
        atomic_json(ep.root/'meta/info.json',info)
        model=store.output/'fine-learned-models';model.mkdir()
        np.savez_compressed(model/'old.npz',trees=np.array([1]),**{'0_left':np.array([-1]),'0_right':np.array([-1]),
            '0_feature':np.array([-2]),'0_threshold':np.array([-2.]),'0_positive':np.array([.5])})
        m={**manifest(),'version':'fine-learned-source-frames-v1','dataset':str(ep.root),'compatible_datasets':['/old/device'],
            'fps':30.,'step':3,'state_names':learned.selected_state_names(info),'camera':next(k for k,v in info['features'].items() if v['dtype']=='video'),
            'forests':[{'path':str(model/'old.npz'),'sha256':sha(model/'old.npz')}]}
        atomic_json(model/'current.json',m)
        bundle=tmp_path/'bundle';learned.export_bundle(store.output,bundle,ep.root)
        portable=json.loads((bundle/'current.json').read_text())
        assert 'dataset' not in portable and 'compatible_datasets' not in portable
        assert all(not __import__('pathlib').Path(r['path']).is_absolute() for r in portable['forests'])
        moved=tmp_path/'other-computer/models';moved.parent.mkdir();shutil.move(bundle,moved)
        new_data=tmp_path/'other-computer/full-block-more/new-package';shutil.copytree(ep.root,new_data)
        monkeypatch.setenv('SUBTASKS_FINE_MODEL_DIR',str(moved));m,forests,key=learned.load_models('/new/output')
        entry={'dataset':str(new_data),'fps':30}
        assert learned.compatibility(entry,m)==(True,learned.SCENE_NOTE)
        for field,bad in [('robot_type','different_robot'),('fps',15)]:
            changed={**info,field:bad};atomic_json(new_data/'meta/info.json',changed)
            assert not learned.supports(entry,m)
        changed=json.loads(json.dumps(info));changed['features']['observation.state']['names'].reverse();atomic_json(new_data/'meta/info.json',changed)
        assert not learned.supports(entry,m)
        changed=json.loads(json.dumps(info));changed['features'][m['camera']]['shape'][0]+=1;atomic_json(new_data/'meta/info.json',changed)
        assert not learned.supports(entry,m)
        atomic_json(new_data/'meta/info.json',info)
        record=m['forests'][0];__import__('pathlib').Path(record['path']).write_bytes(b'tampered')
        with pytest.raises(ValueError,match='SHA'):learned.load_models('/new/output')
    finally:store.lockfile.close()


def test_pipeline_reuses_qwen_draft_calibrates_once_and_preserves_saved(tmp_path,monkeypatch):
    from convest.subtasks import fine_cycles
    ep,store,ws,coarse=setup(tmp_path);calls=[]
    mocked_prediction(monkeypatch,coarse)
    monkeypatch.setattr(learned,'load_models',lambda output:(manifest(),[None]*6,'model'))
    monkeypatch.setattr(learned,'compatibility',lambda *a:(True,learned.SCENE_NOTE))
    def qwen_once(ws,ep,current,**kwargs):
        calls.append(ep.id)
        atomic_json(ws.root/'fine-proposals'/(ep.id+'.json'),{'source':ep.identity(),'base_annotation_revision':current['revision'],
            'coarse_binding':learned.binding(coarse),'fine_profile':'tomato-single-fruit-cycles-v1','warning':'draft','provenance':{'request_policy':fine_cycles.REQUEST_POLICY,'policy':fine_cycles.POLICY,'model_analysis':{}},'segments':coarse['segments']})
    monkeypatch.setattr(fine_cycles,'process',qwen_once)
    try:
        assert learned.process_qwen(ws,ep,store.load(ep))=='ready'
        assert learned.process_qwen(ws,ep,store.load(ep))=='preserved' and len(calls)==1
        saved=ws.save_stage(ep,'fine',ws.stages(ep)['fine'],confirm_review=True);raw=ws.stage_path(ep.id,'fine').read_bytes()
        monkeypatch.setattr(learned,'load_models',lambda *a:(_ for _ in ()).throw(AssertionError('saved should skip model')))
        assert learned.process_qwen(ws,ep,store.load(ep))=='preserved'
        assert ws.stage_path(ep.id,'fine').read_bytes()==raw
    finally:store.lockfile.close()


def test_pipeline_rejects_missing_or_incompatible_model_before_paid_call(tmp_path,monkeypatch):
    from convest.subtasks import fine_cycles
    ep,store,ws,coarse=setup(tmp_path)
    monkeypatch.setattr(fine_cycles,'process',lambda *a,**k:pytest.fail('paid API must not be called'))
    try:
        with pytest.raises(ValueError,match='本地学习模型不可用'):learned.process_qwen(ws,ep,store.load(ep))
        monkeypatch.setattr(learned,'load_models',lambda *a:(manifest(),[], 'key'))
        monkeypatch.setattr(learned,'compatibility',lambda *a:(False,'机器人类型与本地模型不一致'))
        with pytest.raises(ValueError,match='机器人类型'):learned.process_qwen(ws,ep,store.load(ep))
        assert not (ws.root/'fine-proposals'/(ep.id+'.json')).exists()
    finally:store.lockfile.close()


def test_reference_bootstrap_needs_no_local_model_and_preserves_coarse_and_saved_fine(tmp_path,monkeypatch):
    from convest.subtasks import fine_cycles
    from test_subtasks_fine_cycles import mock_request,response
    ep,store,ws,coarse=setup(tmp_path);calls=[]
    mock_request(monkeypatch,ep,tmp_path,response(ep),calls)
    monkeypatch.setattr(learned,'load_models',lambda *a:pytest.fail('reference bootstrap must not require local model'))
    original=ws.stage_path(ep.id,'coarse').read_bytes()
    try:
        result=ws.process([ep.id],SimpleNamespace(doubao_key=''),mode='fine',provider='qwen',fine_strategy='reference')
        assert result['episodes'][0]['state']=='ready' and len(calls)==1
        draft=ws.stages(ep)['fine'];assert not draft['saved_at'] and all(not s['reviewed'] for s in draft['segments'])
        assert ws.stage_path(ep.id,'coarse').read_bytes()==original
        assert learned.process_qwen(ws,ep,store.load(ep),strategy='reference')=='preserved' and len(calls)==1
        ws.save_stage(ep,'fine',draft,confirm_review=True);saved=ws.stage_path(ep.id,'fine').read_bytes()
        assert learned.process_qwen(ws,ep,store.load(ep),strategy='reference')=='preserved'
        assert ws.stage_path(ep.id,'fine').read_bytes()==saved
    finally:store.lockfile.close()


def test_http_reference_mode_bypasses_only_model_requirement_not_coarse_review(tmp_path,monkeypatch):
    import threading,time,urllib.request,urllib.error
    from convest.subtasks.server import Server
    from convest.subtasks import qwen,fine_cycles
    ep,store,ws,coarse=setup(tmp_path);output=store.output;store.lockfile.close();calls=[]
    monkeypatch.setattr(qwen,'configured',lambda:True)
    monkeypatch.setattr(fine_cycles,'process',lambda *a,**kw:(calls.append(1) or 'ready'))
    server=Server(('127.0.0.1',0),[ep.root],output)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base=f'http://127.0.0.1:{server.server_port}'
    def post(strategy):
        req=urllib.request.Request(base+'/api/workspace/process',data=json.dumps({'ids':[ep.id],'mode':'fine','provider':'qwen','fine_strategy':strategy}).encode(),headers={'X-Subtasks-Token':server.token})
        return json.load(urllib.request.urlopen(req))
    try:
        with pytest.raises(urllib.error.HTTPError):post('calibrated')
        with pytest.raises(urllib.error.HTTPError):post('invalid')
        assert not calls
        j=post('reference');assert j['fine_strategy']=='reference'
        for _ in range(100):
            result=json.load(urllib.request.urlopen(base+'/api/job?id='+j['job']))
            if result['state'] not in {'queued','running'}:break
            time.sleep(.02)
        assert result['state']=='completed' and calls==[1]
        from convest.subtasks.processing_queue import active
        assert active(server.workspace)['fine_strategy']=='reference'
        # Removing reviewed coarse prevents even ordinary Qwen from starting.
        server.workspace.stage_path(ep.id,'coarse').unlink()
        with pytest.raises(urllib.error.HTTPError):post('reference')
        assert calls==[1]
    finally:server.shutdown();server.server_close();thread.join()
