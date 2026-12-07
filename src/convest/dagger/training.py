"""Materialized normal base, then physically sliced BC/RECAP datasets.

Native certification belongs to the immutable upstream bundle. These derivatives
have their own alignment, selection and source-mapping verification.
"""
from .task_outcome import resolve as resolve_task_outcome
from pathlib import Path
from fractions import Fraction
import argparse
import json
import uuid
import shutil
from types import SimpleNamespace
import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from .verification_cache import verified
from .common import digest,write_json
from .native_workflow import checksums,verify_tree
from .native_loader import NativeLoader,rgb_array,ImageDecoderPool
from .export import stored_statistics
from .batch import aggregate_stats

RATES=(10,20,30)
MASK_KEYS=('dagger.action_mask','dagger.action_weight','dagger.max_horizon','dagger.excluded')
IMAGE_STORAGE_POLICY='native-rgb-interaction224-v1'


def ranges(columns,valid,fps):
    """Never concatenate across a hole, physical child, stage or intervention."""
    valid=np.asarray(valid,bool);start=None
    stamps=columns['source_timestamp_ns'];tokens=columns['dagger.boundary']
    for i in range(len(valid)+1):
        boundary=i==len(valid) or not valid[i]
        if i and i<len(valid):
            boundary |= (stamps[i]-stamps[i-1]>1_500_000_000/fps or tokens[i]!=tokens[i-1])
            if 'dagger.normal_segment_id' in columns:
                boundary |= columns['dagger.normal_segment_id'][i]!=columns['dagger.normal_segment_id'][i-1]
        if start is not None and boundary:
            yield start,i;start=None
        if i<len(valid) and valid[i] and start is None:start=i


class VideoWriter:
    def __init__(self,path,fps):
        path.parent.mkdir(parents=True,exist_ok=True);self.out=av.open(str(path),'w');self.stream=None;self.fps=fps;self.count=0;self.shape=None
    def add(self,pixels):
        if pixels is None:raise ValueError('Training RGB frame unavailable')
        if self.stream is None:
            self.shape=list(pixels.shape);self.stream=self.out.add_stream('libx264',rate=self.fps)
            self.stream.width,self.stream.height=pixels.shape[1],pixels.shape[0];self.stream.pix_fmt='yuv420p';self.stream.thread_count=2
            self.stream.options={'preset':'veryfast','crf':'18','bf':'0','g':'30','x264-params':'scenecut=0:open-gop=0'}
            self.stream.codec_context.color_range=1;self.stream.codec_context.colorspace=1
            self.stream.codec_context.color_primaries=1;self.stream.codec_context.color_trc=13
        if list(pixels.shape)!=self.shape:raise ValueError('Training image dimensions changed')
        frame=av.VideoFrame.from_ndarray(pixels,format='rgb24').reformat(format='yuv420p',src_colorspace='ITU709',dst_colorspace='ITU709',src_color_range='JPEG',dst_color_range='MPEG')
        frame.pts=self.count;frame.time_base=Fraction(1,self.fps)
        for packet in self.stream.encode(frame):self.out.mux(packet)
        self.count+=1
    def close(self):
        if self.stream:
            for packet in self.stream.encode():self.out.mux(packet)
        self.out.close()


def lines(path,rows):
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text(''.join(json.dumps(x,ensure_ascii=False,allow_nan=False)+'\n' for x in rows))


class DatasetWriter:
    def __init__(self,root,fps,variant,tasks):
        self.root=root;self.fps=fps;self.variant=variant;self.tasks=tasks;self.episodes=[];self.stats=[];self.masked_stats=[];self.features={};self.offset=0
    def add(self,columns,images,provenance,video_sources=None):
        n=len(columns['action']);ei=len(self.episodes);columns=dict(columns)
        for key,value in dict(index=np.arange(self.offset,self.offset+n,dtype=np.int64),episode_index=np.full(n,ei,np.int64),frame_index=np.arange(n,dtype=np.int64),timestamp=(np.arange(n)/self.fps).astype(np.float32)).items():columns[key]=value
        for key in list(columns):
            if key.endswith('max_horizon'):columns[key]=np.minimum(columns[key],(n-np.arange(n))[:,None])
        dest=self.root/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet';dest.parent.mkdir(parents=True,exist_ok=True)
        arrays={k:(pa.array(v) if v.ndim==1 else pa.array(v.tolist(),type=pa.list_(pa.field('element',pa.from_numpy_dtype(v.dtype))))) for k,v in columns.items()}
        # Match the original post-Parquet schema without writing/reading it twice.
        arrays['timestamp']=pa.array(columns['timestamp'],type=pa.float32())
        pq.write_table(pa.table(arrays),dest,compression='zstd')
        writers={};image_audit=[]
        try:
            if video_sources:
                for key,(source,shape) in video_sources.items():
                    target=self.root/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4';target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
                    writers[key]=SimpleNamespace(shape=shape,count=n,close=lambda:None)
            for item in images:
                pixels,audit=item;image_audit.append(audit)
                for camera,rgb in pixels.items():
                    key='observation.images.'+camera
                    if key not in writers:writers[key]=VideoWriter(self.root/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4',self.fps)
                    writers[key].add(rgb)
        finally:
            for w in writers.values():w.close()
        if not writers or any(w.count!=n for w in writers.values()):raise ValueError('Video and numeric row counts differ')
        features={k:dict(dtype=str(v.dtype),shape=list(v.shape[1:]) or [1]) for k,v in columns.items()}
        from .protocol import GROUPS
        names=[n for _,ns in GROUPS.values() for n in ns]
        for key in ('action','observation.state'):features[key]['names']=names
        for k,w in writers.items():features[k]=dict(dtype='video',shape=w.shape,names=['height','width','channel'],info={'video.fps':self.fps,'video.codec':'h264','video.pix_fmt':'yuv420p','has_audio':False})
        if self.features and self.features!=features:raise ValueError('Mixed training feature contracts')
        self.features=features
        self.episodes.append(dict(episode_index=ei,length=n,source_episode_uid=provenance['source_episode_uid'],tasks=sorted({self.tasks[int(i)] for i in columns['task_index']})))
        self.stats.append(dict(episode_index=ei,stats=stored_statistics(columns)))
        if self.variant!='normal':
            selected=columns['dagger.action_mask'];values=columns['action'].astype(np.float64)
            per_dimension=[values[selected[:,g],g] for g in range(58)]
            action_stats={name:[float(fn(v)) if len(v) else default for v in per_dimension] for name,fn,default in [('min',np.min,0.),('max',np.max,0.),('mean',np.mean,0.),('std',np.std,1.)]}
            eligible=selected.any(axis=1)
            action_stats.update(dimension_count=[len(v) for v in per_dimension],count=[int(eligible.sum())])
            state_stats=stored_statistics({'observation.state':columns['observation.state'][eligible]})['observation.state'] if eligible.any() else dict(min=[0.]*58,max=[0.]*58,mean=[0.]*58,std=[1.]*58,count=[0])
            self.masked_stats.append(dict(episode_index=ei,stats={'action':action_stats,'observation.state':state_stats}))
        write_json(self.root/f'processing/episode_{ei:06d}.json',{**provenance,'source_timestamp_ns':columns['source_timestamp_ns'].tolist(),'image_audit':image_audit})
        self.offset+=n
    def finish(self,binding,**extra):
        info=dict(codebase_version='v2.1',robot_type='sharpa_dagger',output_profile='dagger_aligned_v1',variant=self.variant,fps=self.fps,total_frames=self.offset,total_episodes=len(self.episodes),total_tasks=len(self.tasks),total_videos=len(self.episodes)*sum(f['dtype']=='video' for f in self.features.values()),total_chunks=(len(self.episodes)+999)//1000,chunks_size=1000,features=self.features,splits={'train':f'0:{len(self.episodes)}'},data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4')
        if getattr(self,'selection_profile',None):info['selection_profile']=self.selection_profile
        write_json(self.root/'meta/info.json',info);lines(self.root/'meta/episodes.jsonl',self.episodes);lines(self.root/'meta/tasks.jsonl',[dict(task_index=i,task=t) for i,t in enumerate(self.tasks)])
        lines(self.root/'meta/episodes_stats.jsonl',self.stats);write_json(self.root/'meta/stats.json',aggregate_stats(self.stats) if self.stats else {})
        write_json(self.root/'meta/platform_protocol.json',dict(profile='dagger_aligned_v1',variant=self.variant,action_basis='absolute_joint_position',body_parts=[7,22,7,22],action_mask='per_dimension; required for BC/RECAP',action_horizon='clamp to dagger.max_horizon per body part and physical episode end',normalization_stats='meta/dagger_masked_stats.json' if self.variant!='normal' else 'meta/stats.json',source_timestamps='original capture nanoseconds; normal row mapping in processing/episode_*.json',training_stage_id={0:'unknown',1:'harvest',2:'pickup',3:'adjust',4:'return'},training_stage_known='configured operator-reason target exists; not independent physical-stage verification',prompt_source={0:'recorded_unreviewed',1:'operator_reason_mapping',2:'task_goal',3:'legacy_recorded_stage_unreviewed'}))
        if getattr(self,'selection_profile',None)=='reason-recap-v2':
            protocol=json.loads((self.root/'meta/platform_protocol.json').read_text())
            protocol.update(selection_profile='reason-recap-v2',reason_codes=getattr(self,'reason_codes',['F01_early','F02_retry','F03_roll','F04_other']),correction_subtask={0:'none',1:'harvest',2:'pickup',3:'adjust',4:'return'},training_stage_id={0:'unknown',1:'harvest',2:'pickup',3:'adjust',4:'return'},prompt_source={0:'recorded_unreviewed',1:'operator_reason_mapping',2:'task_goal',3:'legacy_recorded_stage_unreviewed'},feedback={'values':{'-1':'operator annotated pre-takeover negative','0':'unknown/unlabelled, not negative','1':'accepted human correction'},'known_mask':'dagger.feedback_known','shape':'N x 4 body parts','advantage':'not provided; critic required'},F04='labels retained; not used for actor or critic training',recap_reward_type={0:'step cost -1',1:'terminal success 0',2:'terminal failure, explicit C_fail required',3:'unknown outcome'},recap_clock='complete cleaned normal; one terminal per source recording, not per physical piece')
            write_json(self.root/'meta/platform_protocol.json',protocol)
        if self.variant!='normal':
            write_json(self.root/'meta/dagger_masked_stats.json',aggregate_stats(self.masked_stats) if self.masked_stats else {})
            lines(self.root/'meta/dagger_episodes_stats.jsonl',self.masked_stats)
        write_json(self.root/'processing/lineage.json',dict(variant=self.variant,fps=self.fps,parent_checksums_sha256=binding,native_certification_applies_to_source_only=True,**extra))
        write_json(self.root/'_SUCCESS',dict(lineage_sha256=digest(self.root/'processing/lineage.json')));checksums(self.root)
        return verify(self.root)


@verified('dagger-aligned-v1')
def verify(root):
    root=Path(root);verify_tree(root);info=json.loads((root/'meta/info.json').read_text());fps=info['fps']
    if info.get('output_profile')!='dagger_aligned_v1' or fps not in RATES:raise ValueError('Unknown aligned DAgger profile/rate')
    proof=json.loads((root/'_SUCCESS').read_text())
    if proof['lineage_sha256']!=digest(root/'processing/lineage.json'):raise ValueError('Derivative completion proof changed')
    entries=[json.loads(s) for s in (root/'meta/episodes.jsonl').read_text().splitlines()];offset=0
    for ei,e in enumerate(entries):
        table=pq.read_table(root/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet');c=table.to_pydict();n=e['length']
        if table.schema.field('timestamp').type!=pa.float32() or any(table.schema.field(k).type.value_type!=pa.float32() for k in ('action','observation.state')):raise ValueError('Training numeric storage must be float32')
        if len(c['action'])!=n or c['index']!=list(range(offset,offset+n)) or c['frame_index']!=list(range(n)) or c['episode_index']!=[ei]*n:raise ValueError('Aligned row identity mismatch')
        if not np.array_equal(np.asarray(c['timestamp'],np.float32),(np.arange(n)/fps).astype(np.float32)):raise ValueError('Aligned training clock mismatch')
        p=json.loads((root/f'processing/episode_{ei:06d}.json').read_text())
        if p['source_timestamp_ns']!=c['source_timestamp_ns'] or len(p['parent_rows'])!=n:raise ValueError('Missing source row mapping')
        if info['variant']=='normal' and p.get('normal_episode_unit')=='source_recording_v1':
            from .recording import verify_recording
            verify_recording(c,p,n)
        for key in ('action','observation.state'):
            v=np.asarray(c[key]);assert v.shape==(n,58) and np.isfinite(v).all()
        for prefix in ('bc.','recap.') if info['variant']=='normal' else ('dagger.',):
            mask=np.asarray(c[prefix+'action_mask'],bool);weight=np.asarray(c[prefix+'action_weight']);h=np.asarray(c[prefix+'max_horizon'])
            if mask.shape!=(n,58) or not np.array_equal(weight>0,mask) or np.any(h>(n-np.arange(n))[:,None]):raise ValueError('Invalid training mask/horizon')
            if info['variant']=='BC' and p.get('bc_episode_unit')=='complete_intervention_v1':
                from .bc_intervention import verify_segments
                verify_segments(c,p,n,fps)
            elif (info['variant']=='BC' or (info['variant']!='normal' and info.get('selection_profile')!='reason-recap-v2')) and (not np.array_equal(np.diff(p['parent_rows']),np.ones(n-1,dtype=int)) or len(set(c['dagger.boundary']))!=1):raise ValueError('Purpose segment crosses a gap or boundary')
            if (info['variant']=='BC' or (info['variant']!='normal' and info.get('selection_profile')!='reason-recap-v2')) and not mask.any(axis=1).all():raise ValueError('Unselected rows in purpose dataset')
        for key,f in info['features'].items():
            if f['dtype']!='video':continue
            with av.open(str(root/f'videos/chunk-{ei//1000:03d}/{key}/episode_{ei:06d}.mp4')) as movie:
                count=0
                for frame in movie.decode(video=0):
                    if Fraction(frame.pts)*frame.time_base!=Fraction(count,fps) or [frame.height,frame.width,3]!=f['shape']:raise ValueError('Training video clock/shape mismatch')
                    count+=1
                if count!=n:raise ValueError('Video/table length mismatch')
        offset+=n
    if len(entries)!=info['total_episodes'] or offset!=info['total_frames']:raise ValueError('Training totals mismatch')
    return dict(status='PASSED',variant=info['variant'],fps=fps,episodes=len(entries),frames=offset)


def build_normal(source,output,fps,*,clean_recording_edges=False):
    from .native_workflow import verify as native_verify
    source=Path(source);output=Path(output);native_verify(source);binding=digest(source/'checksums.sha256')
    if output.exists():
        result=verify(output);p=json.loads((output/'processing/lineage.json').read_text())
        if p['parent_checksums_sha256']!=binding or result['fps']!=fps or p.get('clean_recording_edges',False)!=clean_recording_edges:raise ValueError('Existing normal source/rate differs')
        if p.get('image_storage_policy')!=IMAGE_STORAGE_POLICY:raise ValueError('Existing normal uses a different image storage policy; regenerate from native images')
        return result
    if fps not in RATES:raise ValueError('Training rate must be 10, 20 or 30Hz')
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True)
    members=json.loads((source/'native_collection.json').read_text())['members'] if (source/'native_collection.json').exists() else [dict(path='.')]
    tasks=[];writer=DatasetWriter(stage,fps,'normal',tasks)
    written_uids=set();empty_children=[]
    for member in members:
        recordings={}
        loader=NativeLoader(source/member['path']);loader.load_plan['purposes']=['BC','RECAP']
        if loader.load_plan.get('image_mode')=='four':
            import torch
            torch.set_num_threads(4)
        for ei,child in enumerate(loader.index['training_episodes']):
            bc=loader.sample_episode(ei,purpose='bc',fps=fps,clean_recording_edges=clean_recording_edges);recap=loader.sample_episode(ei,purpose='recap',fps=fps,clean_recording_edges=clean_recording_edges)
            if not resolve_task_outcome(loader.lineage[child['source_episode_uid']]['episode'], loader.load_plan.get('effective_group'))['result_known']:
                recap['dagger.action_mask'][:]=False;recap['dagger.action_weight'][:]=0
                recap['dagger.max_horizon'][:]=0;recap['dagger.excluded'][:]=True
            if not np.array_equal(bc['source_timestamp_ns'],recap['source_timestamp_ns']):raise ValueError('Purpose clocks differ')
            cols={k:v for k,v in recap.items() if k not in MASK_KEYS and not k.startswith('dagger.steps')}
            for purpose,c in [('bc',bc),('recap',recap)]:
                for key in MASK_KEYS:cols[purpose+'.'+key.removeprefix('dagger.')]=c[key]
            from .stages import label_frames
            uid=child['source_episode_uid']
            recordings.setdefault(uid,[])
            if not len(cols['source_timestamp_ns']):
                empty_children.append(dict(source_episode_uid=uid,native_child=ei,reason='no_grid_samples_after_existing_cleaning'))
                continue
            control=json.loads((loader.root/f'processing/{uid}/dagger_control.json').read_text())
            labels=label_frames(cols['source_timestamp_ns'],control['contexts'],loader.lineage[uid]['episode'],prompt_mode=loader.load_plan['prompt_mode'],prompt_templates=loader.load_plan.get('prompt_templates'),reason_stage_map=loader.load_plan.get('reason_stage_map'))
            for k in ('training_stage_id','training_stage_known','prompt_source'):cols['dagger.'+k]=labels[k]
            local_tasks=labels['tasks']
            for t in local_tasks:
                if t not in tasks:tasks.append(t)
            cols['task_index']=np.asarray([tasks.index(local_tasks[int(i)]) for i in labels['task_index']],np.int64)
            # Stable tokens prevent cuts/chunks from crossing actual stage or takeover changes.
            stamps=np.asarray([t for t,_ in control['contexts']],np.int64);indices=np.searchsorted(stamps,cols['source_timestamp_ns'],side='right')-1
            tokens=[json.dumps([c.get('stage'),c.get('generation'),c.get('intervention_id')],sort_keys=True) for _,c in control['contexts']]
            registry=list(dict.fromkeys(tokens));cols['dagger.boundary']=np.asarray([registry.index(tokens[i]) for i in indices],np.int64)
            from .purpose_rules import signals
            sig=signals(cols['source_timestamp_ns'],control,loader.lineage[uid]['episode'],loader.load_plan.get('pre_takeover_s',1.),loader.load_plan.get('reason_stage_map'))
            for key,value in sig.items():cols['dagger.'+key]=value
            context_ref=f'processing/sources/{uid}.json'
            write_json(stage/context_ref,dict(episode=loader.lineage[uid]['episode'],effective_group=loader.load_plan.get('effective_group',source.name if source.name in ('A','B','C','D') else None),control=control,prompt_mode=loader.load_plan['prompt_mode'],prompt_templates=loader.load_plan.get('prompt_templates'),reason_stage_map=loader.load_plan.get('reason_stage_map')))
            valid=cols.pop('dagger.normal_available')
            for start,end in ranges(cols,valid,fps):
                sub={k:v[start:end] for k,v in cols.items()};rows=list(range(start,end))
                def images(loader=loader,ei=ei,recap=recap,rows=rows):
                    if hasattr(loader,'observations'):
                        for obs in loader.observations(ei,recap,rows,preprocess=False,decoder_pool=decoder_pool):yield obs['images'],obs['image_audit']
                    else:
                        for row in rows:
                            obs=loader.observation(ei,recap,row,preprocess=False);yield obs['images'],obs['image_audit']
                provenance=dict(source_episode_uid=uid,native_dataset_fingerprint=json.loads((loader.root/'meta/platform_manifest.json').read_text())['dataset_fingerprint'],native_child=ei,parent_rows=rows,context_ref=context_ref,task_result=resolve_task_outcome(loader.lineage[uid]['episode'], loader.load_plan.get('effective_group'))['task_result'],task_outcome=resolve_task_outcome(loader.lineage[uid]['episode'], loader.load_plan.get('effective_group')),pre_takeover_s=loader.load_plan.get('pre_takeover_s',1.))
                recordings.setdefault(uid,[]).append((sub,provenance,images))
        from .recording import assemble
        for uid,parts in recordings.items():
            if not parts:raise ValueError('No aligned normal frames for source recording: '+uid)
            if uid in written_uids:raise ValueError('Duplicate source recording across native members')
            columns,provenance,images=assemble(parts)
            with ImageDecoderPool() as decoder_pool:
                writer.add(columns,images,provenance)
            written_uids.add(uid)
    if not writer.offset:raise ValueError('No aligned normal frames')
    result=writer.finish(binding,source=str(source.resolve()),clean_recording_edges=clean_recording_edges,normal_episode_unit='source_recording_v1',image_storage_policy=IMAGE_STORAGE_POLICY,
        **({'empty_native_children':empty_children} if empty_children else {}))
    native_verify(source)
    if digest(source/'checksums.sha256')!=binding:raise ValueError('Native source changed')
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output);return result


def derive(normal,output,purpose):
    normal=Path(normal);output=Path(output);parent=verify(normal);binding=digest(normal/'checksums.sha256');purpose=purpose.upper()
    if parent['variant']!='normal' or purpose not in ('BC','RECAP'):raise ValueError('Purpose datasets require normal parent')
    if output.exists():
        result=verify(output);p=json.loads((output/'processing/lineage.json').read_text())
        if p['parent_checksums_sha256']!=binding or result['variant']!=purpose:raise ValueError('Existing purpose source differs')
        return result
    info=json.loads((normal/'meta/info.json').read_text());tasks=[json.loads(s)['task'] for s in (normal/'meta/tasks.jsonl').read_text().splitlines()]
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True);writer=DatasetWriter(stage,parent['fps'],purpose,tasks)
    plans=[];totals={}
    for e in map(json.loads,(normal/'meta/episodes.jsonl').read_text().splitlines()):
        ei=e['episode_index'];c={k:np.asarray(v,dtype=info['features'][k]['dtype']) for k,v in pq.read_table(normal/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet').to_pydict().items()};p=json.loads((normal/f'processing/episode_{ei:06d}.json').read_text());prefix=purpose.lower()+'.'
        for start,end in ranges(c,~c[prefix+'excluded'].astype(bool),parent['fps']):
            plans.append((ei,c,p,start,end));totals[p['source_episode_uid']]=totals.get(p['source_episode_uid'],0)+end-start
    remaining=dict(totals)
    for ei,c,p,start,end in plans:
        cols={k:v[start:end] for k,v in c.items() if not k.startswith(('bc.','recap.')) and k not in ('index','episode_index','frame_index','timestamp')}
        for key in MASK_KEYS:cols[key]=c[purpose.lower()+'.'+key.removeprefix('dagger.')][start:end]
        uid=p['source_episode_uid'];n=end-start
        if purpose=='RECAP':
            cols['dagger.steps_to_end']=np.arange(remaining[uid]-1,remaining[uid]-n-1,-1,dtype=np.int64);remaining[uid]-=n
        def images():
            readers={k:av.open(str(normal/f'videos/chunk-{ei//1000:03d}/{k}/episode_{ei:06d}.mp4')) for k,f in info['features'].items() if f['dtype']=='video'}
            try:
                streams={k:iter(v.decode(video=0)) for k,v in readers.items()}
                for row in range(end):
                    frames={k:next(v) for k,v in streams.items()}
                    if row>=start:yield {k.removeprefix('observation.images.'):rgb_array(f,{'matrix':'bt709','range':'limited'}) for k,f in frames.items()},p['image_audit'][row]
            finally:
                for v in readers.values():v.close()
        writer.add(cols,images(),dict(source_episode_uid=uid,parent_episode_index=ei,parent_rows=list(range(start,end))))
    result=writer.finish(binding,source=str(normal.resolve()),selection='only rows with at least one supervised body part')
    verify_tree(normal)
    if digest(normal/'checksums.sha256')!=binding:raise ValueError('Normal parent changed')
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output);return result


def build(source,output,fps,purposes,layout='legacy-v1',reuse_normal=None):
    output=Path(output)
    if reuse_normal is not None:
        from .native_images import restore
        result={'normal':restore(source,reuse_normal,output/'normal',fps=fps)}
    else:
        result={'normal':build_normal(source,output/'normal',fps,clean_recording_edges=layout=='reason-recap-v2')}
    for purpose in purposes:
        if layout=='reason-recap-v2':
            from .purposes_v2 import derive_v2
            result[purpose]=derive_v2(output/'normal',output/(purpose+'-v2'),purpose)
        else:result[purpose]=derive(output/'normal',output/purpose,purpose)
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('--out',type=Path,required=True)
    p.add_argument('--fps',type=int,choices=RATES);p.add_argument('--purposes',nargs='*',choices=['BC','RECAP'],default=[])
    p.add_argument('--layout',choices=['legacy-v1','reason-recap-v2'],default='legacy-v1')
    p.add_argument('--from-normal',action='store_true',help='Extract selected purposes from an existing normal, without native/MCAP access')
    p.add_argument('--reuse-normal',type=Path,help='Reuse verified normal tables and interaction videos; restore three original-size cameras from native')
    a=p.parse_args()
    if a.from_normal and a.reuse_normal:p.error('--reuse-normal cannot be combined with --from-normal')
    if a.from_normal:
        if a.layout=='reason-recap-v2':
            from .purposes_v2 import derive_v2
            result={v:derive_v2(a.source,a.out/(v+'-v2'),v) for v in a.purposes}
        else:result={v:derive(a.source,a.out/v,v) for v in a.purposes}
    else:
        if a.fps is None:p.error('--fps is required when building normal')
        result=build(a.source,a.out,a.fps,a.purposes,a.layout,reuse_normal=a.reuse_normal)
    print(json.dumps(result))
