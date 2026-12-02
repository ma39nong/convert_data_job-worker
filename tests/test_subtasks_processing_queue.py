import json
from types import SimpleNamespace

import pytest

from convest.subtasks.core import Store
from convest.subtasks.workspace import Workspace
from convest.subtasks import processing_queue as queue
from test_subtasks import dataset


def workspace(tmp_path):
    eps=[dataset(tmp_path/name,recording=name) for name in ['one','two','three']]
    store=Store([ep.root for ep in eps],tmp_path/'review')
    return Workspace(store),[ep.id for ep in eps]


def test_errors_retry_only_after_initial_pass_and_do_not_loop_forever(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path);calls=[]
    def process(selected,server,**kw):
        id_=selected[0];calls.append((id_,kw['retry_namespace']))
        state='failed' if id_==ids[1] or (id_==ids[0] and not kw['retry_namespace']) else 'ready'
        return {'episodes':[{'id':id_,'state':state,'error':'bad response' if state=='failed' else ''}]}
    monkeypatch.setattr(ws,'process',process)
    try:
        batch=queue.create(ws,ids,'coarse');result=queue.run(ws,None,batch['id'])
        assert [i for i,_ in calls]==ids+[ids[0],ids[1]]
        assert all(token is None for _,token in calls[:3])
        assert all(token for _,token in calls[3:])
        assert [r['state'] for r in result['episodes']]==['ready','failed','ready']
        assert len(result['episodes'][1]['attempts'])==2
        assert queue.active(ws)['state']=='completed'
        assert queue.summary(ws)['retry_completed']==2
    finally:ws.store.lockfile.close()


def test_resume_keeps_completed_items_and_continues_interrupted_item(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path);calls=[]
    def crash(selected,server,**kw):
        id_=selected[0];calls.append(id_)
        if id_==ids[1]:raise KeyboardInterrupt()
        return {'episodes':[{'id':id_,'state':'ready'}]}
    monkeypatch.setattr(ws,'process',crash)
    try:
        batch=queue.create(ws,ids,'coarse')
        with pytest.raises(KeyboardInterrupt):queue.run(ws,None,batch['id'])
        assert queue.active(ws)['initial_done']==[ids[0]]
        resumed=Workspace(ws.store)
        monkeypatch.setattr(resumed,'process',lambda selected,server,**kw:(calls.append(selected[0]) or {'episodes':[{'id':selected[0],'state':'ready'}]}))
        queue.run(resumed,None,batch['id'])
        assert calls==[ids[0],ids[1],ids[1],ids[2]]
        assert queue.active(resumed)['state']=='completed'
    finally:ws.store.lockfile.close()


def test_remaining_normal_is_grade_ordered_and_preserves_saved_excluded(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path)
    rows=[]
    for id_,grade,date in zip(ids,['B','A','A'],['1101','1104','1102']):
        rows.append(dict(id=id_,variant='normal',remote_directory=f'/normal/{grade}/{date}_lerobot',episode_index=0,
                         excluded=False,coarse_saved=False,coarse_ready=False,human_reviewed=False))
    monkeypatch.setattr(ws,'catalog',lambda:{'episodes':rows})
    try:
        assert queue.remaining(ws)==[ids[2],ids[1],ids[0]]
        rows[2]['coarse_saved']=True;rows[1]['excluded']=True
        assert queue.remaining(ws)==[ids[0]]
        rows[0]['variant']='speedup';assert queue.remaining(ws)==[]
    finally:ws.store.lockfile.close()


def test_server_automatically_resumes_durable_batch(tmp_path,monkeypatch):
    from convest.subtasks.server import Server
    ws,ids=workspace(tmp_path);roots=list(ws.store.roots);output=ws.store.output
    batch=queue.create(ws,ids,'coarse');batch['state']='running';batch['initial_done']=[ids[0]]
    batch['results'][ids[0]]={'id':ids[0],'state':'ready','attempts':[]};queue.checkpoint(ws,batch)
    ws.store.lockfile.close();calls=[]
    def process(self,selected,server,**kw):
        calls.extend(selected)
        return {'episodes':[{'id':selected[0],'state':'ready'}]}
    monkeypatch.setattr(Workspace,'process',process)
    server=Server(('127.0.0.1',0),roots,output,doubao_key='test')
    try:
        server.pool.shutdown(wait=True)
        assert calls==ids[1:]
        assert queue.active(server.workspace)['state']=='completed'
        assert server.process_job is not None
    finally:server.server_close()


def test_parallel_workers_finish_first_pass_before_retry_and_resume_all_inflight(tmp_path,monkeypatch):
    import threading
    ws,ids=workspace(tmp_path)
    barrier=threading.Barrier(3,timeout=5)
    lock=threading.Lock();calls=[];snapshots=[]
    original_checkpoint=queue.checkpoint
    def checkpoint(ws,batch):
        original_checkpoint(ws,batch)
        snapshots.append(json.loads(json.dumps(batch)))
    monkeypatch.setattr(queue,'checkpoint',checkpoint)
    def process(selected,server,**kw):
        id_=selected[0]
        with lock:calls.append((id_,bool(kw['retry_namespace'])))
        if not kw['retry_namespace']:barrier.wait()
        return {'episodes':[{'id':id_,'state':'failed' if id_==ids[0] and not kw['retry_namespace'] else 'ready'}]}
    monkeypatch.setattr(ws,'process',process)
    try:
        batch=queue.create(ws,ids,'coarse')
        result=queue.run(ws,SimpleNamespace(processing_workers=3),batch['id'])
        assert set(i for i,retry in calls[:3])==set(ids)
        assert calls[3:]==[(ids[0],True)]
        assert all(r['state']=='ready' for r in result['episodes'])
        assert any(len(s.get('current_ids',[]))==3 for s in snapshots)
        assert queue.summary(ws)['workers']==3
        assert queue.active(ws)['current_ids']==[]
        # Restart a checkpoint with two in-flight IDs; neither may be lost.
        batch=queue.active(ws)
        batch.update(state='running',initial_done=[ids[0]],results={ids[0]:batch['results'][ids[0]]},
                     current_ids=ids[1:],current_id=ids[1],retry_order=None,retry_done=[])
        queue.checkpoint(ws,batch)
        resumed=[]
        monkeypatch.setattr(ws,'process',lambda selected,server,**kw:(resumed.extend(selected) or {'episodes':[{'id':selected[0],'state':'ready'}]}))
        queue.run(ws,SimpleNamespace(processing_workers=3),batch['id'])
        assert sorted(resumed)==sorted(ids[1:])
    finally:ws.store.lockfile.close()


def test_selected_workers_are_persisted_and_override_server_default(tmp_path,monkeypatch):
    import threading
    ws,ids=workspace(tmp_path);lock=threading.Lock();barrier=threading.Barrier(2,timeout=5)
    started=[];counts={'active':0,'max':0}
    def process(selected,server,**kw):
        with lock:
            started.append(selected[0]);position=len(started)
            counts['active']+=1;counts['max']=max(counts['max'],counts['active'])
        if position<=2:barrier.wait()
        with lock:counts['active']-=1
        return {'episodes':[{'id':selected[0],'state':'ready'}]}
    monkeypatch.setattr(ws,'process',process)
    try:
        batch=queue.create(ws,ids,'coarse',workers=2)
        assert queue.active(ws)['workers']==2
        queue.run(ws,SimpleNamespace(processing_workers=1),batch['id'])
        assert counts['max']==2 and len(started)==len(ids)
        assert queue.active(ws)['workers']==2
        batch=queue.active(ws);batch.update(state='running',initial_done=[],retry_order=None,retry_done=[])
        queue.checkpoint(ws,batch);started.clear();counts.update(active=0,max=0)
        queue.run(ws,SimpleNamespace(processing_workers=8),batch['id'])
        assert counts['max']==2 and queue.active(ws)['workers']==2
    finally:ws.store.lockfile.close()


@pytest.mark.parametrize('workers',[0,9,True,'2',2.5])
def test_invalid_worker_selection_does_not_create_batch(tmp_path,workers):
    ws,ids=workspace(tmp_path)
    try:
        with pytest.raises(ValueError,match='同时处理数量'):queue.create(ws,ids,'coarse',workers=workers)
        assert queue.active(ws) is None
    finally:ws.store.lockfile.close()


def test_continuous_retry_unique_requests_until_success_skips_successes(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path);calls=[];counts={}
    monkeypatch.setattr(queue.time,'sleep',lambda *a:None)
    clock=[0]
    monkeypatch.setattr(queue.time,'monotonic',lambda:(clock.__setitem__(0,clock[0]+100) or clock[0]))
    def process(selected,server,**kw):
        id_=selected[0];counts[id_]=counts.get(id_,0)+1;calls.append((id_,kw['retry_namespace']))
        return {'episodes':[{'id':id_,'state':'ready' if id_!=ids[0] or counts[id_]>=4 else 'failed','error':'bad format'}]}
    monkeypatch.setattr(ws,'process',process)
    try:
        batch=queue.create(ws,ids,'fine',retry_policy='until_success')
        result=queue.run(ws,None,batch['id'])
        assert result['state']=='completed' and counts[ids[0]]==4
        assert counts[ids[1]]==counts[ids[2]]==1
        namespaces=[ns for i,ns in calls if i==ids[0] and ns]
        assert len(namespaces)==len(set(namespaces))==3
        assert queue.active(ws)['retry_round']==3
    finally:ws.store.lockfile.close()


def test_continuous_retry_can_stop_and_does_not_repeat_credential_failures(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path);calls=[]
    def stop(selected,server,**kw):
        calls.append(selected[0]);queue.request_stop(ws,queue.active(ws)['id'])
        return {'episodes':[{'id':selected[0],'state':'failed','error':'bad format'}]}
    monkeypatch.setattr(ws,'process',stop)
    try:
        batch=queue.create(ws,ids,'fine',retry_policy='until_success');r=queue.run(ws,None,batch['id'])
        assert r['state']=='stopped' and len(calls)==1
        calls.clear()
        monkeypatch.setattr(ws,'process',lambda selected,server,**kw:(calls.append(1) or {'episodes':[{'id':selected[0],'state':'failed','error':'Qwen HTTP 401'}]}))
        batch=queue.create(ws,[ids[0]],'fine',retry_policy='until_success');r=queue.run(ws,None,batch['id'])
        assert r['state']=='needs_attention' and len(calls)==2
    finally:ws.store.lockfile.close()


@pytest.mark.parametrize('error',['本地学习模型不可用：文件缺失','机器人类型与本地模型不一致'])
def test_model_configuration_errors_do_not_retry_forever(tmp_path,monkeypatch,error):
    ws,ids=workspace(tmp_path);calls=[]
    monkeypatch.setattr(ws,'process',lambda selected,server,**kw:(calls.append(selected[0]) or {'episodes':[{'id':selected[0],'state':'failed','error':error}]}))
    try:
        batch=queue.create(ws,[ids[0]],'fine',retry_policy='until_success')
        result=queue.run(ws,None,batch['id'])
        assert result['state']=='needs_attention' and len(calls)==2
        assert queue.active(ws)['attention_reason']==error
    finally:ws.store.lockfile.close()


def test_fine_strategy_is_durable_and_legacy_batches_keep_calibrated_default(tmp_path,monkeypatch):
    ws,ids=workspace(tmp_path);strategies=[]
    def one(selected,server,**kw):
        strategies.append(kw['fine_strategy']);return {'episodes':[{'id':selected[0],'state':'ready'}]}
    monkeypatch.setattr(ws,'process',one)
    try:
        b=queue.create(ws,[ids[0]],'fine',provider='qwen',fine_strategy='reference')
        assert queue.summary(ws)['fine_strategy']=='reference'
        queue.run(ws,None,b['id']);assert strategies==['reference']
        b=queue.create(ws,[ids[1]],'fine',provider='qwen');b.pop('fine_strategy');queue.checkpoint(ws,b)
        queue.run(ws,None,b['id']);assert strategies==['reference','calibrated']
        with pytest.raises(ValueError,match='用途'):queue.create(ws,[ids[2]],'fine',fine_strategy='invalid')
    finally:ws.store.lockfile.close()
