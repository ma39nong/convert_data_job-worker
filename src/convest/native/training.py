"""Materialize ordinary aligned LeRobot normal/speedup at a selected training rate."""
from pathlib import Path
from fractions import Fraction
import argparse
import json
import uuid
import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from .loader import NativeLoader,NativeCollectionLoader
from .common import write_json,digest
from . import workflow
from convest.training.adatempo.lerobot_io import numeric_stats,aggregate_stats
from convest.training.adatempo.lerobot_video import inspect_video

RATES=(30,20,10)
ALIASES={'head':'cam0','wrist_right':'cam1','wrist_left':'cam2'}


def training_root(task,variant):
    if variant not in ('normal','speedup'):raise ValueError('Invalid variant')
    parent=Path(task[variant+'_root']);fps=task.get('training_fps',30)
    # Old immutable run specs retain their original delivery destinations.
    if task.get('training_path_format')=='tier-v1':
        return parent.parent/(str(fps)+'hz')/parent.name
    return parent


def _lines(path,rows):
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text(''.join(json.dumps(r,ensure_ascii=False,allow_nan=False)+'\n' for r in rows))


def _write_video(source,selected,destination,fps,color):
    selected=np.asarray(selected,np.int64)
    if not len(selected) or selected[0]<0 or np.any(np.diff(selected)<0):raise ValueError('Invalid source frame mapping')
    destination.parent.mkdir(parents=True,exist_ok=True);cursor=0
    with av.open(str(source)) as reader,av.open(str(destination),'w') as writer:
        original=reader.streams.video[0];original.thread_count=2
        stream=writer.add_stream('libx264',rate=fps);stream.width=original.width;stream.height=original.height
        stream.pix_fmt='yuv420p';stream.thread_count=2;stream.time_base=Fraction(1,fps)
        stream.options={'crf':'18','preset':'veryfast','bf':'0','g':'30','x264-params':'scenecut=0:open-gop=0'}
        stream.codec_context.color_range=1;stream.codec_context.colorspace=1;stream.codec_context.color_primaries=1;stream.codec_context.color_trc=13
        matrix={'bt709':'ITU709','bt601':'ITU601'}[color['matrix']]
        converter=av.video.reformatter.VideoReformatter()
        for index,frame in enumerate(reader.decode(video=0)):
            if cursor==len(selected):break
            if selected[cursor]!=index:continue
            rgb=converter.reformat(frame,format='rgb24',src_colorspace=matrix,dst_colorspace=matrix,src_color_range='MPEG' if color['range']=='limited' else 'JPEG',dst_color_range='JPEG').to_ndarray()
            while cursor<len(selected) and selected[cursor]==index:
                output=converter.reformat(av.VideoFrame.from_ndarray(rgb,format='rgb24'),format='yuv420p',src_colorspace='ITU709',dst_colorspace='ITU709',src_color_range='JPEG',dst_color_range='MPEG');output.colorspace=1;output.color_range=1;output.pts=cursor;output.time_base=Fraction(1,fps)
                for packet in stream.encode(output):writer.mux(packet)
                cursor+=1
        for packet in stream.encode():writer.mux(packet)
    if cursor!=len(selected):raise ValueError('Source RGB frame missing')
    return [original.height,original.width,3]


def _dataset(samples,root,fps,names,variant):
    tasks=[];episodes=[];statistics=[];offset=0;features=None
    for ei,sample in enumerate(samples):
        count=len(sample['action']);task=sample['task_description']
        if task not in tasks:tasks.append(task)
        columns={k:pa.array(v) for k,v in dict(index=np.arange(offset,offset+count,dtype=np.int64),episode_index=np.full(count,ei,np.int64),frame_index=np.arange(count,dtype=np.int64),task_index=np.full(count,tasks.index(task),np.int64),timestamp=(np.arange(count)/fps).astype(np.float32),source_timestamp_ns=sample['source_timestamp_ns']).items()}
        for key in ('observation.state','action'):
            values=np.asarray(sample[key],np.float32)
            if values.shape!=(count,len(names)) or not np.isfinite(values).all():raise ValueError('Invalid aligned numeric values')
            columns[key]=pa.FixedSizeListArray.from_arrays(pa.array(values.ravel()),len(names))
        table=pa.table(columns);path=root/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet';path.parent.mkdir(parents=True,exist_ok=True);pq.write_table(table,path,compression='zstd')
        current={k:dict(dtype={'float':'float32','double':'float64'}.get(str(f.type),str(f.type)),shape=[1],names=None) for k,f in [(field.name,field) for field in table.schema] if k not in ('observation.state','action')}
        for key in ('observation.state','action'):current[key]=dict(dtype='float32',shape=[len(names)],names=names)
        stats=numeric_stats(table);mapping={}
        for key,media in sample['images'].items():
            role=key.removeprefix('observation.images.');key='observation.images.'+ALIASES.get(role,role)
            video=root/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4'
            shape=_write_video(media['video'],media['frame_indices'],video,fps,media['color'])
            current[key]=dict(dtype='video',shape=shape,names=['height','width','channel'],info={'video.height':shape[0],'video.width':shape[1],'has_audio':False,'video.fps':fps,'video.codec':'h264','video.pix_fmt':'yuv420p','video.channels':3,'video.is_depth_map':False})
            stats[key]=inspect_video(video,count,fps,shape)
            mapping[key]=dict(source_frame_indices=media['frame_indices'].tolist(),source_pts=media['pts'].tolist())
        if features is not None and features!=current:raise ValueError('Aligned episode camera/features changed; split the batch')
        features=current;episodes.append(dict(episode_index=ei,length=count,tasks=[task],source_episode_uid=sample['source_episode_uid']))
        statistics.append(dict(episode_index=ei,stats=stats));offset+=count
        write_json(root/f'processing/episode_{ei:06d}.json',dict(source_episode_uid=sample['source_episode_uid'],native_episode_index=sample['native_episode_index'],native_dataset_fingerprint=sample['native_dataset_fingerprint'],fps=fps,variant=variant,source_timestamp_ns=sample['source_timestamp_ns'].tolist(),source_index=sample.get('source_index',np.arange(count)).tolist(),action_source_index=sample.get('action_source_index',np.arange(count)).tolist(),images=mapping))
    if not episodes:raise ValueError('No valid aligned training segments')
    info=dict(codebase_version='v2.1',fps=fps,robot_type='ordinary_native_derived',total_episodes=len(episodes),total_frames=offset,total_tasks=len(tasks),total_chunks=(len(episodes)+999)//1000,splits={'train':f'0:{len(episodes)}'},total_videos=sum(f['dtype']=='video' for f in features.values())*len(episodes),chunks_size=1000,features=features,data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4',output_profile='aligned_lerobot_v21',variant=variant)
    write_json(root/'meta/info.json',info);_lines(root/'meta/episodes.jsonl',episodes);_lines(root/'meta/tasks.jsonl',[dict(task_index=i,task=t) for i,t in enumerate(tasks)]);_lines(root/'meta/episodes_stats.jsonl',statistics);write_json(root/'meta/stats.json',aggregate_stats([r['stats'] for r in statistics]))
    return dict(episodes=len(episodes),frames=offset)


def verify(root,decode=True):
    root=Path(root);workflow.verify_tree(root);proof=json.loads((root/'pair.json').read_text());fps=proof['fps']
    if fps not in RATES:raise ValueError('Invalid training tier')
    success=json.loads((root/'_SUCCESS').read_text())
    if success['pair_sha256']!=digest(root/'pair.json'):raise ValueError('Training completion marker mismatch')
    for variant in ('normal','speedup'):
        base=root/variant;info=json.loads((base/'meta/info.json').read_text());offset=0
        episodes=[json.loads(line) for line in (base/'meta/episodes.jsonl').read_text().splitlines()]
        if info['fps']!=fps or info['output_profile']!='aligned_lerobot_v21' or len(episodes)!=info['total_episodes']:raise ValueError('Aligned metadata mismatch')
        for ei,ep in enumerate(episodes):
            t=pq.read_table(base/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet');n=len(t)
            if n!=ep['length'] or not np.array_equal(t['index'].to_numpy(),np.arange(offset,offset+n)) or not np.array_equal(t['timestamp'].to_numpy(),(np.arange(n)/fps).astype(np.float32)):raise ValueError('Aligned table length/clock mismatch')
            mapping=json.loads((base/f'processing/episode_{ei:06d}.json').read_text())
            for key in ('action','observation.state'):
                values=np.asarray(t[key].to_pylist());expected=info['features'][key]['shape'][0]
                if values.shape!=(n,expected) or not np.isfinite(values).all():raise ValueError('Aligned dimension/nonfinite mismatch')
            for key,desc in info['features'].items():
                if desc['dtype']!='video':continue
                if len(mapping['images'][key]['source_frame_indices'])!=n:raise ValueError('Image mapping length mismatch')
                if decode:inspect_video(base/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4',n,fps,desc['shape'])
            offset+=n
        if offset!=info['total_frames'] or offset!=proof['variants'][variant]['frames']:raise ValueError('Aligned total frames mismatch')
    return dict(status='PASSED',fps=fps,variants=proof['variants'],profile='aligned_lerobot_v21')


def build_pair(source,output,fps):
    if type(fps) is not int or fps not in RATES:raise ValueError('训练采样率须为30、20或10Hz')
    source=Path(source);output=Path(output);workflow.verify(source)
    binding=digest(source/'checksums.sha256')
    if output.exists():
        result=verify(output);old=json.loads((output/'pair.json').read_text())
        if old['source_checksums_sha256']!=binding or old['fps']!=fps:raise ValueError('Existing aligned pair has different source/rate')
        return result
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True)
    if (source/'native_collection.json').exists():samples=list(NativeCollectionLoader(source).episodes(fps=fps))
    else:
        # Use the same boundary-aware collection iterator for one verified bundle.
        collection=NativeCollectionLoader.__new__(NativeCollectionLoader);collection.root=source.parent;collection.index={'members':[{'path':source.name}]};samples=list(collection.episodes(fps=fps))
    if not samples:raise ValueError('No valid aligned training segments')
    loader=NativeLoader(source/json.loads((source/'native_collection.json').read_text())['members'][0]['path'] if (source/'native_collection.json').exists() else source)
    names=[n for _,ns in loader.groups.values() for n in ns]
    sped,traces=NativeLoader.speedup(samples,cmax=3.,fps=fps)
    results={}
    for variant,items in [('normal',samples),('speedup',sped)]:results[variant]=_dataset(items,stage/variant,fps,names,variant)
    write_json(stage/'pair.json',dict(schema_version=1,fps=fps,profile='aligned_lerobot_v21',source_checksums_sha256=binding,source_dataset_fingerprints=sorted({s['native_dataset_fingerprint'] for s in samples}),source_uids=sorted({s['source_episode_uid'] for s in samples}),variants=results,algorithm='ordinary_v3_cleaning_and_existing_adatempo',storage='materialized_uniform_training_clock',native_certification_applies_to_source_only=True))
    write_json(stage/'adatempo.json',traces);write_json(stage/'_SUCCESS',dict(pair_sha256=digest(stage/'pair.json')));workflow.checksums(stage);result=verify(stage)
    if digest(source/'checksums.sha256')!=binding:raise ValueError('Native source changed during alignment')
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output);return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('--out',type=Path,required=True);p.add_argument('--fps',type=int,choices=RATES,required=True);a=p.parse_args();print(json.dumps(build_pair(a.source,a.out,a.fps)))
