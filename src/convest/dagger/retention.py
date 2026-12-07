"""Verified, journalled release of DAgger payloads; metadata and shared assets stay."""
from pathlib import Path
import os
import shutil
import time

from convest.capture.transfer import ensure_real_path
from .verification_cache import manifest,verify_files as verify_tree
from convest.config import digest as object_digest
from convest.gui.retention import check_tree
from convest.ingest.inputs import snapshot, require_same
from .batch import verify_package
from .group_policies import policy,archive_converted
from . import directory_layout as layout
from .cleanup_policy import load as cleanup_policy


def effective_policy(engine,group):
    p=dict(policy(engine.cfg,group));cleanup=cleanup_policy(engine.root)
    if cleanup and cleanup['delete_downloaded_inputs']:p['delete_raw']=p['upload']
    if cleanup and cleanup.get('defer_cleanup'):p['delete_raw']=False
    return p


def flush(path):
    fd=os.open(path,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def plan(paths):
    trees=[]
    for path in paths:
        ensure_real_path(path)
        if not path.is_dir():raise ValueError("清理目标缺失："+str(path))
        trees.append(dict(path=str(path),snapshot=snapshot(path),files=manifest(path),
                          quarantine=str(path.parent/(".dagger-release-"+path.name))))
    return trees


def release_trees(engine,record,paths,trees=None):
    """Persist exact file identities before any rename; resume partial deletion."""
    journal=record.get('release')
    if journal and journal['status']=='released':return
    if journal is None:
        trees=plan(paths) if trees is None else trees
        journal=dict(status='releasing',trees=trees)
        record['release']=journal;engine.save()
    if [t['path'] for t in journal['trees']]!=[str(p) for p in paths]:
        raise ValueError('清理路径与持久化记录不一致')
    if not shutil.rmtree.avoids_symlink_attacks:raise ValueError('系统不支持安全目录清理')
    for tree in journal['trees']:
        path=Path(tree['path']);quarantine=Path(tree['quarantine'])
        if quarantine!=path.parent/('.dagger-release-'+path.name):raise ValueError('清理隔离路径无效')
        ensure_real_path(path);ensure_real_path(quarantine)
        if tree.get('done'):
            if path.exists() or quarantine.exists():raise ValueError('已释放目录重新出现，拒绝删除')
            continue
        if not tree.get('renaming'):
            check_tree(path,tree)
            if quarantine.exists():raise ValueError('隔离目录已存在，拒绝覆盖')
            tree['renaming']=True;engine.save()
        if path.exists():
            if quarantine.exists():raise ValueError('源目录与隔离目录同时存在')
            check_tree(path,tree)
            path.rename(quarantine);flush(path.parent)
        if quarantine.exists():
            check_tree(quarantine,tree,partial=True)
            shutil.rmtree(quarantine);flush(path.parent)
        tree['done']=True;engine.save()
    journal.update(status='released',released_ns=time.time_ns())
    record.pop('cleanup_error',None);engine.save()


def verify_raw(engine,item):
    cfg=engine.cfg
    destination=layout.raw_destination(engine,item)
    # Existing upload receipts keep their original destination; new archives do not add suffixes.
    legacy=destination.with_name(item['episode']+'_'+item['id'][:10])
    if item.get('raw_destination')==str(legacy):destination=legacy
    if (item.get('raw_state')!='uploaded' or not item.get('raw_receipt')
        or item.get('raw_server')!=cfg['data_server'] or item.get('raw_destination')!=str(destination)
        or not item.get('raw_files') or 'raw_assets' not in item):
        raise ValueError('缺少当前原包及共享资产的完整备份凭据，保留本机数据')
    engine.verify_backup(cfg['data_server'],destination,item['raw_files'],object_digest(['dagger-raw',item['id']]))
    spec=layout.raw_spec(engine,item)
    engine.deliver_assets(spec,Path(item['source']),destination,item['raw_assets'],verify_only=True)


def release_raw(engine,item):
    if item.get('release',{}).get('status')=='released':return
    p=effective_policy(engine,item['group'])
    if not p['upload'] or not p['delete_raw'] or item.get('raw_state')!='uploaded':return
    if p['convert']:
        if item['state'] not in ('converted','completed','excluded'):return
        # Native opt-in may release after its independent envelope verifies below;
        # other tasks retain the original requirement for a safely sealed batch.
        cleanup=cleanup_policy(engine.root)
        independent_native=(engine.cfg.get('output_profile')=='native_indexed_v2' and cleanup and cleanup['delete_downloaded_inputs'])
        if engine.cfg.get('group_policies') is not None and item['state']!='excluded' and not independent_native:
            batch=next((b for b in engine.state['batches'] if b['id']==item.get('batch_id')),None)
            if not batch or batch['state']=='sealing' or batch.get('error'):return
            for path in batch['outputs'].values():verify_package(Path(path))
        # Each enabled purpose must be committed or explicitly excluded.
        for purpose in (('NATIVE',) if engine.cfg.get('output_profile')=='native_indexed_v2' else engine.cfg['purposes']):
            if purpose in item['outputs']:
                path=Path(item['outputs'][purpose])
                expected=Path(engine.cfg['local_output'])/'.episodes'/engine.root.name/item['id']/purpose
                if path!=expected:raise ValueError('单条成品路径不属于当前任务')
                proof=verify_package(path)
                if independent_native and proof.get('output_profile')!='native_indexed_v2':
                    raise ValueError('独立原生转换包未通过核验，保留下载副本')
                files=item.get('output_files',{}).get(purpose)
                if not files:raise ValueError('缺少单条转换落盘凭据，保留原包')
                verify_tree(path,files)
            elif purpose not in item['excluded']:raise ValueError('转换尚未完成，保留原包')
    elif item['state']!='archive_only':return
    path=Path(item['source']);root=Path(engine.cfg['source'])
    parent=root if root.name==item['group'] else root/item['group']
    if path!=parent/item['episode'] or path.name.startswith('.'):
        raise ValueError('原包路径不在配置的分类目录内')
    ensure_real_path(path)
    if not item.get('release'):
        require_same(path,item['snapshot']);verify_tree(path,item['raw_files'])
    trees=None if item.get('release') else plan([path])
    if trees is not None and trees[0]['files']!=item['raw_files']:
        raise ValueError('原包内容已变化，保留本机数据')
    verify_raw(engine,item)
    release_trees(engine,item,[path],trees)


def release_batch(engine,batch):
    if batch.get('release',{}).get('status')=='released' or batch['state']!='completed':return
    cleanup=cleanup_policy(engine.root)
    if cleanup and cleanup.get('defer_cleanup'):return
    cfg=engine.cfg
    # A local-only run must remain inspectable. Both destinations are required.
    if not (archive_converted(cfg) and cfg['upload_28']):return
    if any(not policy(cfg,engine.state['items'][k].get('group','A'))['upload'] for k in batch['members']):return
    if not batch['outputs']:return
    if cfg.get('output_profile')=='native_indexed_v2' and cfg.get('materialize_training'):
        return release_layered_batch(engine,batch)
    paths=[];checks=[];packages=[];local_checks=[]
    for relative,local in batch['outputs'].items():
        path=Path(local);expected=Path(cfg['local_output'])/'batches'/engine.root.name/relative
        if path!=expected or '..' in Path(relative).parts:raise ValueError('批次路径不属于当前任务')
        ensure_real_path(path);packages.append(path)
        if not batch.get('release'):verify_package(path)
        for role,server,base in [('202',cfg['data_server'],cfg['lerobot_root']),('28',cfg['training_server'],cfg['normal_root'])]:
            key=role+':'+relative;proof=batch.get('delivery_proofs',{}).get(key)
            if not proof or key not in batch['deliveries']:raise ValueError('缺少批次交付凭据，保留本机成品')
            if proof['server']!=server or proof['destination']!=str(Path(base)/relative):raise ValueError('批次交付目标已改变')
            identity=object_digest(['dagger-batch',batch['id'],key,proof['files']])
            if proof['identity']!=identity:raise ValueError('批次凭据身份不一致')
            local_checks.append((path,proof['files']))
            checks.append((server,Path(proof['destination']),proof['files'],identity))
        paths.extend(path/name for name in ('data','videos'))
    for key in batch['members']:
        item=engine.state['items'][key]
        # Do not remove the only remaining converted copy while raw release needs it.
        if effective_policy(engine,item.get('group','A'))['delete_raw'] and item.get('release',{}).get('status')!='released':raise ValueError('等待原包安全释放完成')
        for purpose,local in item['outputs'].items():
            path=Path(local)
            if path!=Path(cfg['local_output'])/'.episodes'/engine.root.name/item['id']/purpose:
                raise ValueError('单条成品路径不属于当前任务')
            if not batch.get('release'):
                files=item.get('output_files',{}).get(purpose)
                if not files:raise ValueError('缺少单条成品凭据')
                local_checks.append((path,files))
            packages.append(path)
            paths.extend(path/name for name in ('data','videos'))
    trees=None if batch.get('release') else plan(paths)
    if trees is not None:
        for path in packages:verify_package(path)
        for args in local_checks:verify_tree(*args)
    for key in batch['members']:verify_raw(engine,engine.state['items'][key])
    for args in checks:engine.verify_backup(*args)
    release_trees(engine,batch,paths,trees)


def release_layered_batch(engine,batch):
    """Release native and derived payloads only after their respective deliveries."""
    import json
    cfg=engine.cfg;checks=[];packages=[];paths=[]
    def delivery(key,path,server,destination):
        proof=batch.get('delivery_proofs',{}).get(key)
        if not proof or key not in batch['deliveries']:raise ValueError('缺少交付凭据，保留本机数据')
        identity=object_digest(['dagger-batch',batch['id'],key,proof['files']])
        if proof['server']!=server or proof['destination']!=str(destination) or proof['identity']!=identity:raise ValueError('交付凭据与当前目标不一致')
        if not batch.get('release'):verify_package(path);verify_tree(path,proof['files'])
        checks.append((server,destination,proof['files'],identity));packages.append(path)
    if cfg.get('purpose_layout')=='reason-recap-v2':
        queue=engine.state.get('bc_queue',{})
        keys=batch.get('bc_clip_keys',[])
        if any(queue.get('clips',{}).get(k,{}).get('state')!='delivered' for k in keys):return
        for b in queue.get('batches',[]):
            if not set(b['clips']).intersection(keys):continue
            proof=b.get('proof')
            if not proof:raise ValueError('BC独立封包缺少上传凭据，保留本机数据')
            engine.verify_backup(proof['server'],Path(proof['destination']),proof['files'],proof['identity'])
    for relative,local in batch['outputs'].items():
        path=Path(local)
        if path!=Path(cfg['local_output'])/'batches'/engine.root.name/relative or '..' in Path(relative).parts:raise ValueError('原生批次路径不属于当前任务')
        delivery('202:'+relative,path,cfg['data_server'],Path(cfg['lerobot_root'])/relative)
        collection=json.loads((path/'native_collection.json').read_text())
        for member in collection['members']:
            base=(path/member['path']).resolve()
            if not base.is_relative_to(path.resolve()):raise ValueError('原生成员路径越界')
            paths.extend(base/'dataset'/name for name in ('data','videos','streams'))
        group=Path(relative).parts[-2]
        for variant in ['normal',*[v for v in cfg['purposes'] if v!='BC' or cfg.get('purpose_layout')!='reason-recap-v2']]:
            key=str(Path(variant)/group/batch['id']);local=batch.get('training_outputs',{}).get(key)
            expected=Path(cfg['local_output'])/'training'/engine.root.name/group/batch['id']/('RECAP-v2/RECAP' if variant=='RECAP' and cfg.get('purpose_layout')=='reason-recap-v2' else variant)
            if not local or Path(local)!=expected:raise ValueError('缺少对应训练成品或路径不符')
            delivery('28:'+key,expected,cfg['training_server'],layout.training_destination(cfg,batch,variant,group))
            # Empty selected-purpose packages contain metadata only.
            paths.extend(expected/name for name in ('data','videos') if (expected/name).exists() or batch.get('release') and any(t['path']==str(expected/name) for t in batch['release']['trees']))
    for key in batch['members']:
        item=engine.state['items'][key]
        if effective_policy(engine,item.get('group','A'))['delete_raw'] and item.get('release',{}).get('status')!='released':raise ValueError('等待原包安全释放完成')
        for purpose,local in item['outputs'].items():
            path=Path(local)
            if purpose!='NATIVE' or path!=Path(cfg['local_output'])/'.episodes'/engine.root.name/item['id']/'NATIVE':raise ValueError('单条原生包路径不符')
            if not batch.get('release'):
                verify_package(path);files=item.get('output_files',{}).get('NATIVE')
                if not files:raise ValueError('缺少原生落盘凭据')
                verify_tree(path,files)
            paths.extend(path/'dataset'/name for name in ('data','videos','streams'))
        verify_raw(engine,item)
    trees=None if batch.get('release') else plan(paths)
    for args in checks:engine.verify_backup(*args)
    if cfg.get('purpose_layout')=='reason-recap-v2':
        from .bc_queue import release_for_batch
        release_for_batch(engine,batch.get('bc_clip_keys',[]))
    release_trees(engine,batch,paths,trees)
