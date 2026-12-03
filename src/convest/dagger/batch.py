"""Immutable multi-episode LeRobot batches. Reindex only, never cut or speed up time."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import uuid

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .common import digest,write_json


def verify_package(root):
    root=Path(root)
    if (root/'processing/lineage.json').is_file() and (root/'meta/info.json').is_file():
        if json.loads((root/'meta/info.json').read_text()).get('output_profile')=='dagger_aligned_v1':
            from .training import verify
            return verify(root)
    if (root/'native_bundle.json').is_file() or (root/'native_collection.json').is_file():
        from .native_workflow import verify
        return verify(root)
    for line in (root/'checksums.sha256').read_text().splitlines():
        checksum,name=line.split('  ',1);path=(root/name).resolve()
        if not path.is_relative_to(root.resolve()) or digest(path)!=checksum:raise ValueError('成品校验和不匹配：'+name)
    actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p.name!='checksums.sha256'}
    listed=[line.split('  ',1)[1] for line in (root/'checksums.sha256').read_text().splitlines()]
    if len(listed)!=len(set(listed)) or set(listed)!=actual:raise ValueError('成品文件清单不完整')
    info=json.loads((root/'meta/info.json').read_text())
    entries=[json.loads(line) for line in (root/'meta/episodes.jsonl').read_text().splitlines()]
    offset=0
    for ep in entries:
        index=ep['episode_index'];args=dict(episode_chunk=index//1000,episode_index=index)
        table=pq.read_table(root/info['data_path'].format(**args));n=len(table)
        if table.schema.field('timestamp').type != pa.float32():raise ValueError('timestamp物理类型必须为float32，不能只在info声明')
        if n!=ep['length'] or not np.array_equal(table['frame_index'].to_numpy(),np.arange(n)):raise ValueError('数据帧号不连续')
        if not np.array_equal(table['index'].to_numpy(),np.arange(offset,offset+n)):raise ValueError('全局帧号不连续')
        if not np.all(table['episode_index'].to_numpy()==index):raise ValueError('轨迹编号不一致')
        if not np.allclose(table['timestamp'].to_numpy(),np.arange(n)/30,atol=1e-5):raise ValueError('输出时间轴不是连续30Hz')
        if not {'coarse_stage_index','dagger.action_mask','dagger.max_horizon'}.issubset(table.column_names):raise ValueError('缺少粗阶段或动作窗口监督约定')
        for key,feature in info['features'].items():
            if feature['dtype']!='video':continue
            with av.open(str(root/info['video_path'].format(**args,video_key=key))) as video:
                if sum(1 for _ in video.decode(video=0))!=n:raise ValueError('视频帧数与数值未对齐')
        offset+=n
    if offset!=info['total_frames'] or len(entries)!=info['total_episodes']:raise ValueError('批次总数不一致')
    return dict(status='PASSED',episodes=len(entries),frames=offset)


def checksum_tree(root):
    files=[p for p in sorted(Path(root).rglob('*')) if p.is_file() and p.name!='checksums.sha256']
    (Path(root)/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(root).as_posix()+'\n' for p in files))


def merge(packages,output,*,batch_id,purpose,group,image_mode):
    output=Path(output)
    if output.exists():
        verify_package(output)
        previous=json.loads((output/'meta/dagger_batch.json').read_text())
        if previous['sources']!=[str(Path(p).resolve()) for p in packages]:raise ValueError('已有批次来源不同，不能覆盖')
        return output
    temporary=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');temporary.mkdir(parents=True)
    infos=[];episodes=[];all_stats=[];all_masked_stats=[];tasks=[];offset=0;references=[]
    for index,package in enumerate(packages):
        package=Path(package);verify_package(package)
        info=json.loads((package/'meta/info.json').read_text());infos.append(info)
        if index and info['features']!=infos[0]['features']:raise ValueError('不同图像路数/分辨率或特征不能混入同批')
        source_tasks={r['task_index']:r['task'] for r in map(json.loads,(package/'meta/tasks.jsonl').read_text().splitlines())}
        for text in source_tasks.values():
            if text not in tasks:tasks.append(text)
        table=pq.read_table(package/'data/chunk-000/episode_000000.parquet');n=len(table)
        for key,value in {'episode_index':np.full(n,index,dtype=np.int64),'index':np.arange(offset,offset+n),
                          'task_index':np.asarray([tasks.index(source_tasks[t]) for t in table['task_index'].to_pylist()],dtype=np.int64)}.items():
            table=table.set_column(table.schema.get_field_index(key),key,pa.array(value))
        args=dict(episode_chunk=index//1000,episode_index=index)
        dest=temporary/info['data_path'].format(**args);dest.parent.mkdir(parents=True,exist_ok=True)
        pq.write_table(table,dest,compression='zstd')
        for key,feature in info['features'].items():
            if feature['dtype']!='video':continue
            dest=temporary/info['video_path'].format(**args,video_key=key);dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(package/f'videos/chunk-000/{key}/episode_000000.mp4',dest)
        entry=json.loads((package/'meta/episodes.jsonl').read_text());entry.update(episode_index=index)
        # Every source preserves its source timestamp mapping, masks,
        # coarse segment numbers and excluded ranges across reindexing.
        entry['source_recording_id']=entry['source_episode_uid'];episodes.append(entry)
        from .export import stored_statistics
        stat=dict(episode_index=index,stats=stored_statistics({key:np.asarray(table[key].to_pylist()) for key in table.column_names}))
        all_stats.append(stat)
        masked_file=package/'meta/dagger_episodes_stats.jsonl'
        if not masked_file.is_file():masked_file=package/'meta/episodes_stats.jsonl'
        masked=json.loads(masked_file.read_text());masked['episode_index']=index
        for key in ('episode_index','index','task_index'):
            masked['stats'][key]=deepcopy(stat['stats'][key])
        all_masked_stats.append(masked)
        annotations=json.loads((package/'stage_annotations.json').read_text())
        annotations['source']['episode_index']=index
        relative=f'annotations/subtasks/coarse/episode_{index:06d}.json'
        write_json(temporary/relative,annotations)
        for name in ('platform_protocol.json','subtask_prompts.json','task_card.yaml','dagger_validation.json','annotation_enrichment.json','trim_report.json'):
            file=package/'meta'/name
            if file.exists():
                dest=temporary/f'processing/episode_{index:06d}'/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(file,dest)
        if (package/'processing').exists():shutil.copytree(package/'processing',temporary/f'processing/episode_{index:06d}/source_processing')
        references.append(dict(episode_index=index,annotations=relative,source_manifest_sha256=digest(package/'checksums.sha256')))
        offset+=n
    if not infos:raise ValueError('不能封装空批次')
    info=deepcopy(infos[0]);info.update(total_episodes=len(episodes),total_frames=offset,total_tasks=len(tasks),
       total_videos=sum(f['dtype']=='video' for f in info['features'].values())*len(episodes),
       total_chunks=(len(episodes)+999)//1000,splits={'train':f'0:{len(episodes)}'})
    write_json(temporary/'meta/info.json',info)
    for name,rows in [('episodes',episodes),('episodes_stats',all_stats),('dagger_episodes_stats',all_masked_stats),('tasks',[dict(task_index=i,task=t) for i,t in enumerate(tasks)])]:
        (temporary/f'meta/{name}.jsonl').write_text(''.join(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n' for row in rows))
    write_json(temporary/'meta/stats.json',aggregate_stats(all_stats))
    write_json(temporary/'meta/dagger_masked_stats.json',aggregate_stats(all_masked_stats))
    write_json(temporary/'stage_annotations.json',dict(schema_version=1,stage='coarse',episodes=references,
               annotation_source='executed_control_context'))
    write_json(temporary/'meta/subtask_prompts.json',dict(stage='coarse',training_task_field='task_index -> meta/tasks.jsonl',episodes=references))
    write_json(temporary/'meta/platform_protocol.json',dict(schema='dagger-batch-v1',purpose=purpose,image_mode=image_mode,
      output_profile='dagger_masked_30hz_v1',native_indexed_v2_compliant=False,
      normalization_stats='meta/dagger_masked_stats.json',storage_statistics='all_stored_rows',
      publication_conformance=dict(status='NOT_APPLICABLE',reason='DAgger masked 30Hz contract; not native_indexed_v2'),
      source_time_preserved=False,source_time_mapping_preserved=True,ordinary_idle_cleaning=True,speedup=False,
      training_adapter_required=True,mask_fields=['dagger.action_mask','dagger.action_weight','dagger.max_horizon'],episodes=references))
    write_json(temporary/'meta/dagger_batch.json',dict(batch_id=batch_id,purpose=purpose,group=group,image_mode=image_mode,
      sources=[str(Path(p).resolve()) for p in packages],source_count=len(packages)))
    checksum_tree(temporary);verify_package(temporary)
    output.parent.mkdir(parents=True,exist_ok=True);temporary.rename(output)
    return output


def aggregate_stats(entries):
    """Pool masked moments by dimension; never learn normalization from holds."""
    result={}
    for key in entries[0]['stats']:
        records=[e['stats'][key] for e in entries]
        counts=np.asarray([r.get('dimension_count',r['count']) for r in records],dtype=float)
        means=np.asarray([r['mean'] for r in records]);stds=np.asarray([r['std'] for r in records])
        total=counts.sum(axis=0);safe=np.maximum(total,1)
        mean=(means*counts).sum(axis=0)/safe
        variance=((stds**2+means**2)*counts).sum(axis=0)/safe-mean**2
        low=np.asarray([r['min'] for r in records]);high=np.asarray([r['max'] for r in records])
        low=np.where(counts>0,low,np.inf).min(axis=0);high=np.where(counts>0,high,-np.inf).max(axis=0)
        valid=np.broadcast_to(total>0,mean.shape)
        result[key]=dict(min=np.where(valid,low,0).tolist(),max=np.where(valid,high,0).tolist(),
            mean=np.where(valid,mean,0).tolist(),std=np.where(valid,np.sqrt(np.maximum(variance,0)),1).tolist(),
            count=[sum(r['count'][0] for r in records)])
        if 'dimension_count' in records[0]:result[key]['dimension_count']=total.astype(int).tolist()
    return result
