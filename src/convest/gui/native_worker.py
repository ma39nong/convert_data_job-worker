"""Journalled ordinary native GUI orchestration. Never uses legacy/Dagger conversion."""
from pathlib import Path
import json
import time
import uuid
import shutil
import re
from convest.config import digest
from convest.ingest.batches import durable_json
from convest.ingest.inputs import snapshot,require_same
from convest.capture.transfer import ensure_real_path
from convest.native.verification import manifest,verify_files as verify_tree,transfer,verify_backup
from convest.capture.retention import check_remaining
from convest.group_policies import source_groups,policy
from convest.recordings import EPISODE,number
from convest.native import workflow
from . import raw_archive,transport,oss_transfer


def load(spec):
    path=Path(spec['root'])/'native.json'
    if path.exists():
        state=json.loads(path.read_text());validate_state(spec,state);return state
    return dict(schema_version=1,owner=digest([spec['root'],'ordinary-native-v1']),recordings={},batches=[],observations={},initialized=False)

def validate_state(spec,state):
    root=Path(spec['root']);groups=source_groups(spec['task'])
    if state.get('owner')!=digest([spec['root'],'ordinary-native-v1']):raise ValueError('原生状态归属错误')
    for key,r in state['recordings'].items():
        g=r['group'];source=Path(r['source'])
        if g not in groups or not EPISODE.fullmatch(source.name) or source!=groups[g]/source.name or key!=g+'/'+source.name:raise ValueError('原生录制归属错误')
        if r.get('package') and Path(r['package'])!=root/'native/episodes'/g/(source.name+'-'+digest(r['snapshot'])[:12]):raise ValueError('原生成品归属错误')
    for batch in state['batches']:
        if not re.fullmatch(r'batch-[a-f0-9]{16}-[ABD]',batch['id']) or batch['id'][-1]!=batch['group'] or Path(batch['path'])!=root/'native/batches'/batch['group']/batch['id']:raise ValueError('原生批次归属错误')
        if any(k not in state['recordings'] or state['recordings'][k]['group']!=batch['group'] for k in batch['members']):raise ValueError('原生批次成员不匹配')


def save(spec,state):durable_json(Path(spec['root'])/'native.json',state)

def progress(spec,episode,group,phase,**kw):
    durable_json(Path(spec['capture']['state_root'])/'progress.json',dict(episode=episode,route=spec['task']['robot']+'-'+group,phase=phase,updated_ns=time.time_ns(),**kw))


def ready_for_release(spec,proof):
    state=load(spec);record=state['recordings'].get(proof['group']+'/'+Path(proof['source']).name)
    if not record or record.get('error') or record['state']!='converted' or record['snapshot']!=proof['snapshot'] or record['files']!=proof['files'] or not record.get('batch'):return False
    batch=next(b for b in state['batches'] if b['id']==record['batch'])
    if batch.get('released'):return True  # Only after separately verified remote delivery.
    workflow.verify(Path(batch['path']))
    return True


def seal(spec,state,force=False):
    now=time.time_ns();task=spec['task'];waiting=[(k,r) for k,r in state['recordings'].items() if r['state']=='converted' and not r.get('batch')]
    size=task['batch_group_size'];oldest=min((r['completed_ns'] for _,r in waiting),default=now)
    if not waiting or not(force or len(waiting)>=size or now-oldest>=24*3600*10**9):return
    waiting=[(k,r) for k,r in waiting if not r.get('error')]
    if not waiting:return
    chosen=waiting[:size] if not force else waiting
    # Persist membership/name before copy: interruption reuses the exact same batch.
    batch_id='batch-'+uuid.uuid4().hex[:16]
    for group in ('A','B','D'):
        members=[(k,r) for k,r in chosen if r['group']==group]
        if not members:continue
        bid=batch_id+'-'+group;dest=Path(spec['root'])/'native/batches'/group/bid
        state['batches'].append(dict(id=bid,group=group,members=[k for k,_ in members],path=str(dest),state='sealing',deliveries={},frames=0,sources=len(members)))
        for _,r in members:r['batch']=bid
    save(spec,state)


def cleanup(spec,state,batch,archive):
    if batch.get('released'):return
    validate_state(spec,state)
    task=spec['task']
    allowed={Path(batch['path'])/'episodes'/f'{i:06d}'/'dataset'/name for i,_ in enumerate(batch['members']) for name in ('data','videos','streams','indices')}
    allowed.update(Path(state['recordings'][k]['package'])/'dataset'/name for k in batch['members'] for name in ('data','videos','streams','indices'))
    # Current remote byte verification is required before *any* local large payload is removed.
    if task.get('materialize_training'):
        from .native_delivery import verify_remotes
        verify_remotes(spec,state,batch)
    else:
        for role,target,base in [('202',spec['data_server'],Path(task['lerobot_root'])/'native-indexed-v2'),('28',spec['training_server'],Path(task['native_root']))]:
            r=batch['deliveries'].get(role)
            dest=str(base/batch['group']/batch['id']);identity=digest([state['owner'],batch['id'],role])
            if not r or r.get('status')!='completed' or r['destination']!=dest:raise ValueError('原生交付凭据不完整')
            verify_backup(target,dest,batch['files'],identity)
    for key in batch['members']:
        r=state['recordings'][key]
        if policy(task,r['group'])['upload']:
            row=archive.get(task['robot']+'-'+r['group'],Path(r['source']).name)
            if not row or row['state'] not in ('uploaded','deleted','deleting'):return
            proof=json.loads(row['proof'])
            if proof['files']!=r['files'] or proof['snapshot']!=r['snapshot']:raise ValueError('原包凭据与原生成品不匹配')
            rawid=digest([raw_archive.settings(spec)['fingerprint'],row['route'],row['episode'],row['identity']])
            verify_backup(spec['data_server'],proof['destination'],proof['files'],rawid)
            if proof.get('mcap_assets'):
                from .mcap_assets import deliver
                deliver(spec,r['source'],proof['destination'],proof['mcap_assets'],verify_only=True,reuse_verified=True)
    if task.get('materialize_training'):
        from .native_delivery import pair_path
        pair=pair_path(spec,batch)
        allowed.update(pair/variant/name for variant in ('normal','speedup') for name in ('data','videos'))
    if not batch.get('release_trees'):
        trees=[]
        roots=[Path(batch['path'])/'episodes'/f'{i:06d}'/'dataset' for i,_ in enumerate(batch['members'])]
        roots += [Path(state['recordings'][k]['package'])/'dataset' for k in batch['members']]
        if task.get('materialize_training'):
            roots += [pair/variant for variant in ('normal','speedup')]
        for root in roots:
            for name in ('data','videos','streams','indices'):
                folder=root/name
                if folder.exists():
                    ensure_real_path(folder)
                    trees.append(dict(path=str(folder),snapshot=snapshot(folder),files=manifest(folder),quarantine=str(folder.with_name('.release-'+name))))
        batch['release_trees']=trees;save(spec,state)
    if not shutil.rmtree.avoids_symlink_attacks:raise ValueError('Safe deletion unavailable')
    for tree in batch['release_trees']:
        folder=Path(tree['path']);q=Path(tree['quarantine'])
        if folder not in allowed or '..' in folder.parts or not folder.resolve().is_relative_to((Path(spec['root'])/'native').resolve()) or q!=folder.with_name('.release-'+folder.name):raise ValueError('原生清理路径无效')
        ensure_real_path(folder);ensure_real_path(q)
        if folder.exists():
            if q.exists():raise ValueError('清理目录冲突')
            require_same(folder,tree['snapshot']);verify_tree(folder,tree['files']);folder.rename(q)
        if q.exists():check_remaining(q,tree['snapshot']);shutil.rmtree(q)
    batch['released']=True;batch['released_ns']=time.time_ns();save(spec,state)


def tick(spec,capture,archive,should_stop=lambda:False):
    task=spec['task'];state=load(spec);now=time.time_ns();cfg=spec['capture']
    if state['owner']!=digest([spec['root'],'ordinary-native-v1']):raise ValueError('原生状态归属错误')
    retry=Path(spec['root'])/'native-retry.json'
    if retry.exists():
        request=json.loads(retry.read_text())
        for r in state['batches']:r['next_ns']=0
        if request.get('scope','all')=='all':
            for r in state['recordings'].values():
                r['next_ns']=0;r['attempts']=0
                if r['state']=='failed':r['state']='retry'
        retry.unlink();save(spec,state)
    discovered=[]
    for group,parent in source_groups(task).items():
        if not policy(task,group)['convert'] or not parent.is_dir():continue
        for source in sorted(parent.iterdir(),key=lambda p:p.name):
            if EPISODE.fullmatch(source.name) and source.is_dir() and not source.is_symlink():discovered.append((group,source))
    if not state['initialized']:
        if not task['include_existing']:
            for g,p in discovered:state['recordings'][g+'/'+p.name]=dict(state='skipped_history',group=g,source=str(p))
        state['initialized']=True;save(spec,state)
    for group,source in discovered:
        key=group+'/'+source.name;record=state['recordings'].get(key)
        if record and record['state']=='skipped_history':continue
        if record and record['state']=='converted':
            if snapshot(source)!=record['snapshot']:
                record['error']='已转换的原包发生变化，停止复用及删除，请检查来源';save(spec,state)
            continue
        snap=snapshot(source)
        if record and record['state']=='failed':
            if record.get('snapshot')==snap:continue
            record.update(state='pending',attempts=0,next_ns=0)
        sig=digest(snap);obs=state['observations'].get(key,{})
        if obs.get('signature')!=sig:obs=dict(signature=sig,since=now,count=0)
        if now-obs.get('last',0)>=cfg['poll_seconds']*10**9:obs['count']+=1;obs['last']=now
        state['observations'][key]=obs;save(spec,state)
        if obs['count']<cfg['stable_scans'] or now-obs['since']<cfg['stable_seconds']*10**9:continue
        if record and record.get('next_ns',0)>now:continue
        if should_stop():return
        r=record or dict(group=group,source=str(source),state='pending')
        state['recordings'][key]=r
        try:
            from convest.native.verification import integrity
            r['snapshot']=snap;save(spec,state)
            checked=integrity(source);guard=lambda:require_same(source,snap)
            r.update(state='processing',snapshot=snap,files=manifest(source),integrity='PASSED');save(spec,state)
            dest=Path(spec['root'])/'native/episodes'/group/(source.name+'-'+digest(snap)[:12])
            def phase_changed(phase):
                r['last_phase']=phase
                if phase=='native_export':r['recorder']='PASSED'
                if phase in ('native_codec_audit','native_audit'):r['publication']='RUNNING'
                save(spec,state);progress(spec,source.name,group,phase)
            workflow.build(source,dest,task,guard,phase_changed)
            uid=json.loads((source/'episode.json').read_text())['episode_uid']
            if any(other.get('uid')==uid for k,other in state['recordings'].items() if k!=key):raise ValueError('原生录制UID重复，保留原包')
            r.update(state='converted',package=str(dest),uid=uid,completed_ns=now,error=None,recorder='PASSED',publication='PASSED_COMPATIBILITY_VARIANT',audit_root=str(dest/'audit'));save(spec,state)
            progress(spec,source.name,group,'local_ready')
        except Exception as e:
            if r.get('last_phase')=='recorder_check':r['recorder']='FAILED'
            elif r.get('last_phase'):r['publication']='FAILED'
            attempts=r.get('attempts',0)+1
            r.update(state='failed' if attempts>=cfg.get('max_attempts',3) else 'retry',attempts=attempts,error=str(e),next_ns=time.time_ns()+cfg['retry_seconds']*10**9);save(spec,state);progress(spec,source.name,group,'retry',error=str(e))
        break
    force=Path(spec['root'])/'native-flush.json';seal(spec,state,force.exists());force.unlink(missing_ok=True)
    for batch in state['batches']:
        if should_stop():break
        if batch.get('next_ns',0)>now:continue
        try:
            if batch['state']=='sealing':
                workflow.collect([state['recordings'][k]['package'] for k in batch['members']],batch['path'],batch_id=batch['id'],group=batch['group'])
                result=workflow.verify(batch['path']);batch.update(state='sealed',frames=result['frames'],files=manifest(batch['path']));save(spec,state)
            if not batch.get('released'):
                if not batch.get('release_trees'):workflow.verify(batch['path'])
                if task.get('materialize_training'):
                    from .native_delivery import deliver
                    if not batch.get('release_trees'):
                        progress(spec,batch['id'],batch['group'],'training_alignment',fps=task['training_fps'])
                        deliver(spec,state,batch,lambda:save(spec,state))
                else:
                    for role,target,base in [('202',spec['data_server'],Path(task['lerobot_root'])/'native-indexed-v2'),('28',spec['training_server'],Path(task['native_root']))]:
                        if role in batch['deliveries']:continue
                        identity=digest([state['owner'],batch['id'],role]);dest=base/batch['group']/batch['id']
                        fn=transfer if role=='202' or spec['training_delivery']['mode']=='direct' else lambda *a,**kw:oss_transfer.transfer(*a,**kw,delivery=spec['training_delivery'],reuse_verified=True)
                        receipt=fn(target,batch['path'],dest,batch['files'],identity,guard=lambda:verify_tree(Path(batch['path']),batch['files']))
                        batch['deliveries'][role]=receipt;save(spec,state)
                batch['state']='uploaded';save(spec,state)
                cleanup(spec,state,batch,archive)
            batch['error']=None;save(spec,state)
        except Exception as e:
            batch.update(error=str(e),next_ns=time.time_ns()+cfg['retry_seconds']*10**9);save(spec,state)
    if not should_stop():raw_archive.scan(spec,archive,capture,should_stop=should_stop)
