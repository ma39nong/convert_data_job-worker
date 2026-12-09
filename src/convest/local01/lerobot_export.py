"""Materialize Local RECAP as standard LeRobot v2.1, linking source videos."""
import json
import os
from pathlib import Path
import shutil
import uuid
import hashlib
import inspect
import sys
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from .export import Published,digest,write_json
from .feedback import global_feedback

FORMAT='local-recap-lerobot-v1'
SIZES=(7,22,7,22)


def lines(p,rows):
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))


def stats(values):
    out={}
    for k,v in values.items():
        # LeRobot v2 treats any stats key containing "image" as RGB pixel
        # statistics. Availability masks are categorical, not image statistics.
        if 'image' in k:continue
        a=np.asarray(v)
        if a.dtype.kind not in 'biuf':continue
        a=a.astype(np.float64)
        if k=='quality_label':a=a[np.isfinite(a)]
        if not len(a):
            out[k]=dict(min=[0.0],max=[1.0],mean=[0.0],std=[1.0],count=[0]);continue
        out[k]={name:fn(a,axis=0).reshape(-1).tolist() for name,fn in [('min',np.min),('max',np.max),('mean',np.mean),('std',np.std)]}
        out[k]['count']=[len(a)]
    return out


def materialize(view,output):
    view,output=Path(view).resolve(),Path(output).absolute()
    if output.exists():raise ValueError('LeRobot output must be new')
    mapping=json.loads((view/'lineage/source_mapping.json').read_text())['episodes']
    oldinfo=json.loads((view/'meta/info.json').read_text())
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True)
    # Sidecars are frozen audit evidence, not a second training reader.
    for name in ('events','samples','value','lineage'):
        if (view/name).exists():shutil.copytree(view/name,stage/name)
    for p in (view/'meta').glob('*.json'):
        if p.name!='info.json':write_json(stage/'meta'/p.name,json.loads(p.read_text()))
    write_json(stage/'processing/local01_view_info.json',oldinfo)
    labels=pq.ParquetFile(view/'samples/local01_labels.parquet')
    if labels.num_row_groups!=len(mapping):raise ValueError('Expected one label group per Episode')
    episodes=[];episodes_stats=[];tasks=[];offset=0;features=None;video_links={};sources={};aggregate={}
    for ei,(uid,s) in enumerate(mapping.items()):
        pub=Published(s['dataset'])
        if pub.manifest_digest!=s['source_manifest_sha256']:raise ValueError('Source publication changed')
        info=pub.json('meta/info.json');table=pub.table(s['parquet']);c=table.to_pydict();n=len(table)
        # Legacy Full reward fields are not uniformly published. Do not invent
        # their missing values; keep source references and the frozen value audit.
        optional_task_fields=('recap.result_known','recap.value_mask')
        for key in optional_task_fields:c.pop(key,None)
        lab=labels.read_row_group(ei).to_pydict()
        if set(lab['episode_uid'])!={uid} or lab['source_timestamp']!=c['source_timestamp_ns']:raise ValueError('Local/source clock mismatch')
        known=np.asarray(lab['local01_known'],bool);condition=np.where(known,np.asarray(lab['local01_condition'],object),-1).astype(np.int8)
        quality_label,quality_known,quality_conflict=global_feedback(lab['local01_condition'],known)
        audit=pub.json(s['provenance']).get('image_audit',[])
        # Persist the recorded per-camera availability, including generated ROI.
        image_available=np.asarray([[bool(row.get(k,{}).get('available',row.get(k,{}).get('image_available',False)))
                                     for k in ('head','wrist_left','wrist_right','interaction')] for row in audit],bool)
        if image_available.shape!=(n,4):raise ValueError('Missing per-frame camera provenance')
        horizon=np.asarray(lab['valid_horizon'],np.int64)
        if np.any(horizon[~known]) or np.any(horizon<0) or np.any(horizon>oldinfo['horizon']):raise ValueError('Invalid Local horizon')
        old_tasks=[json.loads(l)['task'] for l in pub.bytes('meta/tasks.jsonl').decode().splitlines()]
        taskmap=[]
        for t in old_tasks:
            if t not in tasks:tasks.append(t)
            taskmap.append(tasks.index(t))
        extras={
            'source_episode_index':np.full(n,s['episode_index'],np.int64),'source_frame_index':np.asarray(c['frame_index'],np.int64),
            'source_task_index':np.asarray(c['task_index'],np.int64),
            'observation.image_available':image_available,
            'recap.local01_condition':condition,'recap.local01_known':known,
            'quality_label':quality_label,'quality_known':quality_known,'quality_conflict':quality_conflict,
            'recap.intervention_id_by_part':np.asarray(lab['intervention_id_by_part'],np.int64),
            'source_recap.action_mask':np.asarray(c['recap.action_mask'],bool),
            'source_recap.max_horizon':np.asarray(c['recap.max_horizon'],np.int64),
            'recap.action_mask':np.repeat(known,SIZES,axis=1),
            'recap.action_weight':np.repeat(known,SIZES,axis=1).astype(np.float32),
            'recap.max_horizon':horizon,'recap.excluded':~known.any(axis=1),
            'episode_index':np.full(n,ei,np.int64),'index':np.arange(offset,offset+n,dtype=np.int64),
            'task_index':np.asarray([taskmap[int(i)] for i in c['task_index']],np.int64)}
        arrays={k:table[k] for k in c}
        for k,v in extras.items():arrays[k]=pa.array(v.tolist(),type=pa.from_numpy_dtype(v.dtype) if v.ndim==1 else pa.list_(pa.from_numpy_dtype(v.dtype)))
        dest=stage/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet';dest.parent.mkdir(parents=True,exist_ok=True)
        pq.write_table(pa.table(arrays),dest,compression='zstd')
        f={k:dict(v) for k,v in info['features'].items() if k not in optional_task_fields}
        for k,v in f.items():
            if v['dtype']=='video':v['info']=dict(v.get('info',{}),**{'video.height':v['shape'][0],'video.width':v['shape'][1]})
        for k,v in extras.items():f[k]=dict(dtype=str(v.dtype),shape=list(v.shape[1:]) or [1])
        if features is not None and f!=features:raise ValueError('Mixed LeRobot feature contracts')
        features=f
        for key,relative in s['video_references'].items():
            source=pub.path(relative)
            if not source.is_file() or relative not in pub.hashes:raise ValueError('Missing certified source video')
            link=stage/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4';link.parent.mkdir(parents=True,exist_ok=True)
            link.symlink_to(source)
            video_links[str(link.relative_to(stage))]=dict(target=str(source),sha256=pub.hashes[relative],size=source.stat().st_size,
                source_manifest=str(pub.root/'checksums.sha256'),source_manifest_sha256=pub.manifest_digest,source_relative=relative)
        provenance=dict(source_episode_uid=uid,source_dataset=s['dataset'],source_episode_index=s['episode_index'],
            source_parquet=s['parquet'],source_manifest_sha256=pub.manifest_digest,local01_source=str(view),source_timestamps_unchanged=True)
        write_json(stage/f'processing/episode_{ei:06d}.json',provenance);sources[str(ei)]=provenance
        episodes.append(dict(episode_index=ei,length=n,source_episode_uid=uid,tasks=sorted({tasks[taskmap[int(i)]] for i in c['task_index']})))
        values={k:np.asarray(v) for k,v in c.items()};values.update(extras);st=stats(values)
        episodes_stats.append(dict(episode_index=ei,stats=st))
        for k,r in st.items():
            mn,mx,mean,std=[np.asarray(r[x],float) for x in ('min','max','mean','std')]
            count=r['count'][0]
            if k not in aggregate:aggregate[k]=[mn,mx,mean*count,(std**2+mean**2)*count,count]
            else:
                a=aggregate[k];a[0]=np.minimum(a[0],mn);a[1]=np.maximum(a[1],mx);a[2]+=mean*count;a[3]+=(std**2+mean**2)*count;a[4]+=count
        offset+=n
        print('LEROBOT',uid,n,flush=True)
    info=dict(schema=oldinfo.get('schema','local01-evidence-v1'),codebase_version='v2.1',robot_type='sharpa_dagger',output_profile='dagger_aligned_v1',variant='RECAP',
        selection_profile=FORMAT,local_recap_format=FORMAT,fps=30,total_frames=offset,total_episodes=len(episodes),
        total_tasks=len(tasks),total_videos=len(video_links),total_chunks=(len(episodes)+999)//1000,chunks_size=1000,
        splits={'train':f'0:{len(episodes)}'},features=features,data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',
        video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4',summary=oldinfo['summary'],
        horizon=oldinfo['horizon'],source_root=oldinfo['source_root'])
    write_json(stage/'meta/info.json',info);lines(stage/'meta/episodes.jsonl',episodes);lines(stage/'meta/tasks.jsonl',[dict(task_index=i,task=t) for i,t in enumerate(tasks)])
    lines(stage/'meta/episodes_stats.jsonl',episodes_stats)
    totals={}
    for k,(mn,mx,su,sq,count) in aggregate.items():
        mean=su/max(1,count);totals[k]=dict(min=mn.tolist(),max=mx.tolist(),mean=mean.tolist(),std=np.sqrt(np.maximum(sq/max(1,count)-mean**2,0)).tolist(),count=[count])
    write_json(stage/'meta/stats.json',totals)
    write_json(stage/'meta/platform_protocol.json',dict(profile='dagger_aligned_v1',variant='RECAP',selection_profile=FORMAT,
        fps=30,action_basis='absolute_joint_position',body_parts=list(SIZES),
        local01_condition={'-1':'Unknown; never negative','0':'Negative','1':'Positive'},known='recap.local01_known',
        quality=dict(label='quality_label',known='quality_known',conflict='quality_conflict',
                     unknown='NaN, known=false; not negative',aggregation='openpi.training.recap.global_feedback; agreeing known slots collapse once; mixed signs masked',
                     heads='one global scalar quality head; body parts are provenance only'),
        action_mask='recap.action_mask; per dimension',horizon='recap.max_horizon; 4 body parts',
        video_storage='symlink to unchanged normal/full video; source publication required',training_loader='standard LeRobotDataset'))
    write_json(stage/'processing/lineage.json',dict(variant='RECAP',selection_profile=FORMAT,episodes=sources,
        parent_local01_manifest_sha256=digest(view/'manifest.json'),labels_unchanged=True,no_resampling=True))
    write_json(stage/'processing/video_links.json',video_links)
    write_json(stage/'processing/format_conversion.json',dict(format=FORMAT,source_local01=str(view),
        source_manifest_sha256=digest(view/'manifest.json'),
        converter_source_sha256=hashlib.sha256(inspect.getsource(sys.modules[__name__]).encode()).hexdigest(),
        scalar_rule='openpi.training.recap.global_feedback',
        scalar_rule_sha256=hashlib.sha256(inspect.getsource(global_feedback).encode()).hexdigest(),
        storage='numeric columns augmented; source video symlinks; no cleaning/resampling/reencoding',
        value_head='one global scalar; part feedback retained only for provenance and action masking'))
    files=[]
    for p in sorted(stage.rglob('*')):
        if not p.is_file():continue
        name=str(p.relative_to(stage));r=dict(path=name,size=p.stat().st_size)
        if p.is_symlink():r.update(video_links[name])
        else:r['sha256']=digest(p)
        files.append(r)
    (stage/'checksums.sha256').write_text(''.join(r['sha256']+'  '+r['path']+'\n' for r in files))
    files.append(dict(path='checksums.sha256',size=(stage/'checksums.sha256').stat().st_size,sha256=digest(stage/'checksums.sha256')))
    write_json(stage/'manifest.json',dict(files=files,format=FORMAT,generation=json.loads((view/'manifest.json').read_text()).get('generation')))
    write_json(stage/'_SUCCESS',dict(manifest_sha256=digest(stage/'manifest.json'),lineage_sha256=digest(stage/'processing/lineage.json')))
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output)
    return verify(output)


def verify(root):
    root=Path(root);info=json.loads((root/'meta/info.json').read_text());proof=json.loads((root/'_SUCCESS').read_text())
    if info.get('local_recap_format')!=FORMAT or proof['manifest_sha256']!=digest(root/'manifest.json'):raise ValueError('Invalid Local LeRobot proof')
    manifests={}
    for r in json.loads((root/'manifest.json').read_text())['files']:
        p=root/r['path']
        if not p.absolute().is_relative_to(root.absolute()) or p.stat().st_size!=r['size']:raise ValueError('Invalid output file')
        if 'target' in r:
            if not p.is_symlink() or str(p.resolve())!=r['target']:raise ValueError('Video link changed')
            mf=r['source_manifest']
            if mf not in manifests:
                if digest(mf)!=r['source_manifest_sha256']:raise ValueError('Video source publication changed')
                manifests[mf]={name:sha for sha,name in (l.split('  ',1) for l in Path(mf).read_text().splitlines())}
            if manifests[mf][r['source_relative']]!=r['sha256']:raise ValueError('Video source identity changed')
        elif p.is_symlink() or digest(p)!=r['sha256']:raise ValueError('Local LeRobot SHA mismatch')
    frames=sum(pq.ParquetFile(p).metadata.num_rows for p in (root/'data').rglob('*.parquet'))
    if frames!=info['total_frames']:raise ValueError('LeRobot frame coverage mismatch')
    return dict(status='PASSED',output=str(root),format=FORMAT,**info['summary'],video_links=info['total_videos'])
