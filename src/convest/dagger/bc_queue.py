"""Independent persistent per-reason BC queues; count interventions, not pieces."""
import json
from pathlib import Path
import uuid
import time
import numpy as np
from convest.config import digest as identity
from .verification_cache import manifest
from .common import write_json,digest
from .training import DatasetWriter,verify
from .purposes_v2 import rows,videos,PROFILE
from . import directory_layout as layout
from .bc_intervention import combine


def enqueue(engine,shard,group,source_batch):
    shard=Path(shard);verify(shard);info=json.loads((shard/'meta/info.json').read_text())
    lineage=json.loads((shard/'processing/lineage.json').read_text());reason=lineage['reason_code']
    queue=engine.state.setdefault('bc_queue',dict(clips={},batches=[]));keys=[]
    for e in map(json.loads,(shard/'meta/episodes.jsonl').read_text().splitlines()):
        ei=e['episode_index'];p=json.loads((shard/f'processing/episode_{ei:06d}.json').read_text())
        key=reason+':'+p['correction_uid'];keys.append(key)
        fields={}
        if layout.dated(engine.cfg):
            item=next((i for i in engine.state['items'].values() if i['uid']==p['source_episode_uid']),None)
            if item is None:raise ValueError('BC缺少原始录制日期与编号，不能猜测包名')
            layout.source_fields(item)
            fields=dict(recording_date=item['recording_date'],episode_number=item['episode_number'],source_episode_uid=item['uid'])
        clip=queue['clips'].setdefault(key,dict(key=key,reason=reason,group=group,correction_uid=p['correction_uid'],state='pending',pieces=[],source_batches=[]))
        clip.update(fields)
        piece=dict(path=str(shard),episode_index=ei,checksums_sha256=digest(shard/'checksums.sha256'))
        if piece not in clip['pieces']:
            if clip['state']!='pending':raise ValueError('已封包接管内容变化，不覆盖旧BC包')
            clip['pieces'].append(piece)
        if source_batch not in clip['source_batches']:clip['source_batches'].append(source_batch)
    engine.save();return sorted(set(keys))


def payload_snapshot(root):
    """Cheap change guard between full input SHA checks within one pack call."""
    return {p.relative_to(root).as_posix():(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
            for p in root.rglob('*') if p.is_file() for st in [p.stat()]}


def pack(clips,output):
    output=Path(output);binding=identity(clips)
    if output.exists():
        result=verify(output)
        if json.loads((output/'processing/lineage.json').read_text())['parent_checksums_sha256']!=binding:raise ValueError('BC pack membership differs')
        return result
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True);tasks=[];writer=None;verified={}
    for clip in clips:
        parts=[]
        for piece in clip['pieces']:
            root=Path(piece['path']);key=root.resolve()
            if key not in verified:
                before=payload_snapshot(root);verify(root)
                if payload_snapshot(root)!=before:raise ValueError('BC staging clip changed during verification')
                verified[key]=(root,before)
            elif payload_snapshot(root)!=verified[key][1]:raise ValueError('BC staging clip changed')
            if digest(root/'checksums.sha256')!=piece['checksums_sha256']:raise ValueError('BC staging clip changed')
            info=json.loads((root/'meta/info.json').read_text());local=[json.loads(x)['task'] for x in (root/'meta/tasks.jsonl').read_text().splitlines()]
            for task in local:
                if task not in tasks:tasks.append(task)
            if writer is None:writer=DatasetWriter(stage,info['fps'],'BC',tasks);writer.selection_profile=PROFILE
            writer.reason_codes=sorted(set(getattr(writer,'reason_codes',[]))|set(json.loads((root/'meta/platform_protocol.json').read_text()).get('reason_codes',[])))
            if writer.fps!=info['fps']:raise ValueError('BC pack cannot mix rates')
            ei=piece['episode_index'];c=rows(root,ei,info);p=json.loads((root/f'processing/episode_{ei:06d}.json').read_text());c['task_index']=np.asarray([tasks.index(local[int(i)]) for i in c['task_index']],np.int64)
            proof={**p,**{k:clip[k] for k in ('recording_date','episode_number') if k in clip},'quality_grade':clip['group'],'staging_parent':str(root),'staging_episode_index':ei}
            from .purposes_v2 import cut_images
            images=lambda root=root,ei=ei,info=info,p=p:cut_images(root,ei,info,0,len(p['image_audit']),p['image_audit'])
            parts.append((c,proof,images))
        parts.sort(key=lambda part:int(part[0]['source_timestamp_ns'][0]))
        c,proof,images=combine(parts)
        if len(parts)==1:
            root=Path(clip['pieces'][0]['path']);ei=clip['pieces'][0]['episode_index']
            writer.add(c,iter([(dict(),a) for a in parts[0][1]['image_audit']]),proof,video_sources=videos(root,ei,info))
        else:
            writer.add(c,images,proof)
    for root,before in verified.values():
        if payload_snapshot(root)!=before:raise ValueError('BC staging clip changed during packing')
        verify(root)
        if payload_snapshot(root)!=before:raise ValueError('BC staging clip changed during verification')
    if writer is None:raise ValueError('Empty BC pack')
    result=writer.finish(binding,reason_code=clips[0]['reason'],correction_count=len(clips),correction_uids=[c['correction_uid'] for c in clips],selection='independent reason pack')
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output);return result


def tick(engine,force=False):
    q=engine.state.get('bc_queue')
    if not q:return
    groups={}
    for clip in q['clips'].values():
        if clip['state']=='pending':groups.setdefault((clip.get('recording_date',''),clip['reason']),[]).append(clip)
    limit=engine.cfg['bc_batch_size']
    newest=max((day for day,_ in groups),default='')
    for (day,reason),clips in sorted(groups.items()):
        if layout.dated(engine.cfg):clips.sort(key=lambda c:(c['episode_number'],c['key']))
        while len(clips)>=limit or clips and (force or day<newest):
            selected=clips[:limit];clips=clips[len(selected):]
            identifier=(layout.range_name(engine,selected,Path(engine.cfg['bc_root'])/day/reason)
                        if layout.dated(engine.cfg) else 'bc-'+identity([c['key'] for c in selected])[:20])
            output=Path(engine.cfg['local_output'])/'bc-sealed'/engine.root.name/reason/identifier
            record=dict(id=identifier,reason=reason,groups=sorted({c['group'] for c in selected}),clips=[c['key'] for c in selected],path=str(output),state='sealing',deliveries={},error=None)
            if layout.dated(engine.cfg):record['recording_date']=day
            q['batches'].append(record)
            for c in selected:c.update(state='sealed',batch_id=identifier)
            engine.save()
    for b in q['batches']:
        if not force and b.get('retry_after',0)>time.time():continue
        try:
            if b['state']=='sealing':
                b['validation']=pack([q['clips'][k] for k in b['clips']],b['path']);b['state']='uploading';engine.save()
            if b['state']=='uploading':
                path=Path(b['path']);verify(path)
                if engine.cfg['upload_28']:
                    target=layout.bc_destination(engine.cfg,b);files=manifest(path);token=identity(['dagger-bc',b['id'],files])
                    receipt=engine.transfer(engine.cfg['training_server'],path,target,files,token)
                    engine.verify_backup(engine.cfg['training_server'],target,files,token)
                    b.update(receipt=receipt,proof=dict(server=engine.cfg['training_server'],destination=str(target),files=files,identity=token))
                    for k in b['clips']:q['clips'][k]['state']='delivered'
                b['state']='completed';b['error']=None;engine.save()
            # A previously local-only complete pack may be explicitly delivered
            # only by its original immutable task with upload_28 enabled.
        except Exception as error:b['error']=str(error);b['retry_after']=time.time()+30;engine.save()


def release_for_batch(engine,keys):
    """Called only after the mother's own 202/normal/RECAP receipts reverify."""
    from .retention import release_trees
    from .verification_cache import verify_files as verify_tree
    q=engine.state.get('bc_queue',{});related=[]
    for b in q.get('batches',[]):
        if not set(b['clips']).intersection(keys):continue
        path=Path(b['path']);expected=Path(engine.cfg['local_output'])/'bc-sealed'/engine.root.name/b['reason']/b['id']
        proof=b.get('proof');destination=layout.bc_destination(engine.cfg,b)
        if path!=expected or not proof or proof['destination']!=str(destination) or proof['server']!=engine.cfg['training_server']:raise ValueError('BC封包清理凭据不匹配')
        if proof['identity']!=identity(['dagger-bc',b['id'],proof['files']]):raise ValueError('BC封包清理身份不匹配')
        engine.verify_backup(proof['server'],destination,proof['files'],proof['identity'])
        if not b.get('release'):verify(path);verify_tree(path,proof['files'])
        related.append(b)
    for b in related:release_trees(engine,b,[Path(b['path'])/d for d in ('data','videos')])
    shards={piece['path'] for key in keys for piece in q.get('clips',{}).get(key,{}).get('pieces',[])}
    for shard in shards:
        entries=[c for c in q['clips'].values() if any(p['path']==shard for p in c['pieces'])]
        if not entries or any(c['state']!='delivered' for c in entries):continue
        path=Path(shard)
        if not path.is_relative_to(Path(engine.cfg['local_output'])/'training'/engine.root.name) or path.parent.name!='BC-v2':raise ValueError('BC暂存清理路径不属于任务')
        journal=q.setdefault('released_shards',{}).setdefault(shard,{})
        if not journal.get('release'):verify(path)
        release_trees(engine,journal,[path/d for d in ('data','videos')])
