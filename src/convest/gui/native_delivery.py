"""One immutable native archive on 202, selected-rate training variants on 28."""
from pathlib import Path
import json
import fcntl
from convest.config import digest
from convest.native.common import write_json,recipe
from convest.native.verification import manifest,verify_files as verify_tree,transfer,verify_backup
from convest.native import workflow
from . import transport,oss_transfer


def pair_path(spec,batch):
    return Path(spec['root'])/'native/training'/(str(spec['task']['training_fps'])+'hz')/batch['group']/batch['id']


def variant_destination(spec,batch,variant):
    from convest.native.training import training_root
    task=spec['task']
    if task.get('training_path_format')!='configured-root-v1':task={**task,'training_path_format':'tier-v1'}
    return training_root(task,variant)/batch['group']/batch['id']


def archive_key(spec,state,batch):
    members=[]
    for key in batch['members']:
        r=state['recordings'][key]
        raw=next(f['sha256'] for f in r['files'] if f['path']=='manifest.json')
        members.append([r['uid'],raw])
    options={k:spec['task'].get(k,True) for k in ('convert_head_depth','convert_wrist_depth','convert_hand_tactile')}
    return digest([sorted(members),options,recipe(),'ordinary-native-archive-v1'])


def archive(spec,state,batch,save):
    """Re-selecting a rate reuses the first verified native archive, never overwrites it."""
    key=archive_key(spec,state,batch);dest=Path(spec['task']['lerobot_root'])/'native-indexed-v2'/batch['group']/('archive-'+key[:24])
    identity=digest(['native-archive-v1',key,str(dest),spec['data_server']])
    directory=Path(spec['root']).parents[2]/'native-archives';directory.mkdir(parents=True,exist_ok=True)
    registry=directory/(identity+'.json')
    with registry.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if registry.exists():
            proof=json.loads(registry.read_text())
            if proof['key']!=key or proof['destination']!=str(dest) or proof['identity']!=identity:raise ValueError('Native archive registry mismatch')
            receipt=verify_backup(spec['data_server'],dest,proof['files'],identity)
        else:
            receipt=transfer(spec['data_server'],batch['path'],dest,batch['files'],identity,guard=lambda:verify_tree(Path(batch['path']),batch['files']))
            proof=dict(key=key,destination=str(dest),identity=identity,files=batch['files'],receipt=receipt)
            write_json(registry,proof)
        batch['archive']=proof;batch['deliveries']['202']=receipt;save()


def deliver(spec,state,batch,save):
    archive(spec,state,batch,save)
    path=pair_path(spec,batch);fps=spec['task']['training_fps'];log=Path(spec['root'])/('training-'+batch['id']+'.log')
    code=workflow.run(['-m','convest.native.training',batch['path'],'--out',path,'--fps',str(fps)],log)
    if code:raise ValueError('训练对齐失败，原生成品保留；日志：'+str(log))
    from convest.native.training import verify
    result=verify(path,decode=False);files=manifest(path)
    batch['training_pair']=dict(path=str(path),fps=fps,files=files,validation=result);save()
    batch.setdefault('training_receipts',{})
    for variant in ('normal','speedup'):
        if variant in batch['training_receipts']:continue
        source=path/variant;rows=manifest(source);dest=variant_destination(spec,batch,variant)
        identity=digest([state['owner'],batch['id'],'aligned',fps,variant])
        fn=transfer if spec['training_delivery']['mode']=='direct' else lambda *a,**kw:oss_transfer.transfer(*a,**kw,delivery=spec['training_delivery'],reuse_verified=True)
        receipt=fn(spec['training_server'],source,dest,rows,identity,guard=lambda:verify_tree(source,rows))
        batch['training_receipts'][variant]=dict(receipt=receipt,identity=identity,files=rows);save()
    # Pair manifest/provenance travels beside both variants, without their video payloads.
    audit=path.with_name(path.name+'-delivery-audit');audit.mkdir(exist_ok=True)
    for name in ('pair.json','adatempo.json'):
        (audit/name).write_bytes((path/name).read_bytes())
    write_json(audit/'source-native-202.json',{k:batch['archive'][k] for k in ('key','destination','identity')})
    receipts=batch.setdefault('training_audit_receipts',{})
    for variant in ('normal','speedup'):
        if variant in receipts:continue
        dest=variant_destination(spec,batch,variant).parent/'.alignment-audits'/batch['id']
        identity=digest([state['owner'],batch['id'],'alignment-audit',fps,variant]);rows=manifest(audit)
        fn=transfer if spec['training_delivery']['mode']=='direct' else lambda *a,**kw:oss_transfer.transfer(*a,**kw,delivery=spec['training_delivery'],reuse_verified=True)
        receipt=fn(spec['training_server'],audit,dest,rows,identity)
        receipts[variant]=dict(receipt=receipt,identity=identity,files=rows);save()
    batch['deliveries']['28']=dict(status='completed',fps=fps,variants=batch['training_receipts'],audits=receipts);save()


def verify_remotes(spec,state,batch):
    proof=batch['archive'];expected=Path(spec['task']['lerobot_root'])/'native-indexed-v2'/batch['group']/('archive-'+archive_key(spec,state,batch)[:24])
    if proof['destination']!=str(expected) or proof['key']!=archive_key(spec,state,batch):raise ValueError('Native archive destination mismatch')
    verify_backup(spec['data_server'],expected,proof['files'],proof['identity'])
    pair=batch['training_pair'];path=pair_path(spec,batch)
    if pair['path']!=str(path) or pair['fps']!=spec['task']['training_fps']:raise ValueError('Aligned pair ownership mismatch')
    if batch['deliveries'].get('28',{}).get('status')!='completed':raise ValueError('Both training variants are not delivered')
    for variant in ('normal','speedup'):
        for field,dest in [('training_receipts',variant_destination(spec,batch,variant)),('training_audit_receipts',variant_destination(spec,batch,variant).parent/'.alignment-audits'/batch['id'])]:
            record=batch[field][variant]
            if record['receipt'].get('status')!='completed' or record['receipt']['destination']!=str(dest):raise ValueError('Aligned delivery receipt mismatch')
            verify_backup(spec['training_server'],dest,record['files'],record['identity'])
