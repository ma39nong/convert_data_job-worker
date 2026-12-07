"""Offline MCAP → LeRobot v2.1 BC/RECAP datasets with an explicit mask contract.

Images are decoded from original MCAP, never from deployment preview videos.
The generated dataset must be consumed by a mask-aware training adapter; see
load_action_chunk(). It is deliberately not a generic unmasked BC dataset.
"""
from .task_outcome import resolve as resolve_task_outcome
import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import uuid

import numpy as np

from .validation import control_records, inspect
from .segments import classify, excluded_ranges, horizon_lengths, PART_SIZES
from .protocol import GROUPS, output_topic
from .common import recipe,digest
from .common import write_json
from .mcap_io import messages, numeric_streams


def align(rows, timeline, max_age_s):
    stamps=np.asarray([r[0] for r in rows],dtype=np.int64)
    values=np.asarray([r[1] for r in rows],dtype=np.float32)
    indices=np.searchsorted(stamps,timeline,side='right')-1
    valid=(indices>=0)&(timeline-stamps[np.maximum(indices,0)]<=round(max_age_s*1e9))
    return values[np.maximum(indices,0)],valid


def video_frames(episode, topic):
    import av
    codec=av.CodecContext.create('h264','r')
    previous=-1
    for _,stamp,value in messages(episode,[topic]):
        if value.format.lower() not in ('h264','avc'):raise ValueError('Expected H.264 access units')
        if stamp<=previous:raise ValueError('Video topic duplicated across files or nonmonotonic')
        previous=stamp
        frames=codec.decode(av.Packet(bytes(value.data)))
        if len(frames)!=1:raise ValueError('Expected one decoded frame per low-latency access unit')
        yield stamp,frames[0]


def write_video(episode, topic, timeline, path, *, max_age_s=.25):
    import av
    path.parent.mkdir(parents=True,exist_ok=True)
    samples=iter(video_frames(episode,topic));upcoming=next(samples,None);current=None
    shape=None
    with av.open(str(path),'w') as output:
        stream=output.add_stream('libx264',rate=30);stream.pix_fmt='yuv420p'
        stream.options={'crf':'18','preset':'fast','color_range':'tv','colorspace':'bt709',
                        'color_primaries':'bt709','color_trc':'iec61966-2-1'}
        stream.codec_context.thread_count=1
        for index,stamp in enumerate(timeline):
            while upcoming is not None and upcoming[0]<=stamp:
                current=upcoming;upcoming=next(samples,None)
            if current is None or stamp-current[0]>round(max_age_s*1e9):
                raise ValueError('Missing/stale causal RGB frame: '+topic)
            frame=current[1]
            if shape is None:
                shape=[frame.height,frame.width,3];stream.height,stream.width=shape[:2]
            if shape[:2]!=[frame.height,frame.width]:raise ValueError('Video resolution changed')
            # A fresh frame avoids mutating a repeated decoder frame's timestamp.
            copy=av.VideoFrame.from_ndarray(frame.to_ndarray(format='rgb24'),format='rgb24')
            copy=copy.reformat(format='yuv420p',src_colorspace='ITU709',dst_colorspace='ITU709',
                               src_color_range='JPEG',dst_color_range='MPEG')
            copy.pts=index;copy.time_base=Fraction(1,30)
            for packet in stream.encode(copy):output.mux(packet)
        for packet in stream.encode():output.mux(packet)
    with av.open(str(path)) as check:
        if sum(1 for _ in check.decode(video=0))!=len(timeline):raise ValueError('Video readback frame count mismatch')
    return dict(dtype='video',shape=shape,names=['height','width','channel'],info={
        'video.fps':30,'video.height':shape[0],'video.width':shape[1],'video.channels':3,
        'video.codec':'h264','video.pix_fmt':'yuv420p','video.is_depth_map':False,'has_audio':False})


def stored_statistics(columns):
    """Standard LeRobot storage statistics; independent of training supervision."""
    result={}
    for key,value in columns.items():
        value=np.asarray(value)
        if value.dtype.kind not in 'bifu':continue
        values=value.astype(np.float64)
        result[key]={name:np.atleast_1d(fn(values,axis=0)).tolist()
                     for name,fn in [('min',np.min),('max',np.max),('mean',np.mean),('std',np.std)]}
        result[key]['count']=[len(values)]
    return result


def write_package(episode, output, task_card, *, purpose, cameras, follow_trim_s=.3,
                  pre_takeover_s=1., latest_round=None, auto_weight=.3, numeric_only=False, integrity_report=None, conformance_report=None, effective_annotation=None,
                  prompt_mode="stage", prompt_templates=None, reason_stage_map=None, image_mode="three", roi=None, clean_idle=True, allowed_grades=('A','B')):
    """One input episode per immutable output package; never modifies raw MCAP."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    episode=Path(episode).resolve();output=Path(output).absolute()
    if purpose not in ('bc','recap') or not all(math.isfinite(v) and v>=0 for v in (follow_trim_s,pre_takeover_s)) or not 0<auto_weight<1:
        raise ValueError('Invalid purpose, split durations or auto weight')
    if output.exists() or output.resolve().is_relative_to(episode):
        raise ValueError('Output must be new and outside the original episode')
    if not numeric_only and not cameras:raise ValueError('RGB export requires explicit --camera key=topic mapping')
    report=inspect(episode,task_card,effective_annotation=effective_annotation,allowed_grades=allowed_grades,require_stage=prompt_mode=='stage')
    if report['status']!='PASSED':raise ValueError('DAgger gates failed: '+'; '.join(report['failures']))
    info=json.loads((episode/'episode.json').read_text())
    if effective_annotation is not None:info['dagger']=effective_annotation['dagger']
    from .conformance import integrity_evidence, OUTPUT_PROFILE
    if not numeric_only:
        from .input_policy import integrity
        from .source import signature
        if integrity_report is None:
            integrity_report = integrity_evidence(episode, integrity(episode))
        if (integrity_report.get('schema') != 'sharpa.dagger.source_integrity.v1'
                or integrity_report.get('status') != 'PASSED'
                or integrity_report.get('episode_uid') != info['episode_uid']
                or integrity_report.get('manifest_sha256') != digest(episode/'manifest.json')
                or integrity_report.get('snapshot_sha256') != signature(episode)[0]):
            raise ValueError('RGB export requires current episode-bound source integrity evidence')
    if conformance_report is None:
        conformance_report = dict(status='NOT_CHECKED', scope='recorder_conformance')
    if conformance_report['status'] in ('FAILED', 'INCOMPLETE'):
        from .input_policy import admission_file
        accepted=conformance_report.get('dagger_admission')
        if not accepted or accepted!=admission_file(conformance_report['report'],episode,
                profile=accepted.get('admission_profile','recorder_complete_v1')):
            raise ValueError('录制器核验未通过：'+conformance_report['status'])
    if info['source_type'] in ('eval','deployment'):raise ValueError('Evaluation data is excluded to prevent training leakage')
    if (purpose=='bc' and not info.get('dagger',{}).get('segments') and
            info['source_type']!='initial_demo' and not (latest_round is not None and
            info.get('dagger',{}).get('round')==latest_round and info.get('task_result')=='success')):
        raise ValueError('BC has no eligible intervention/demo or explicitly selected latest-round success')
    events,contexts,ownership=control_records(episode)
    native_stamps=np.asarray([t for t,_ in ownership],dtype=np.int64)
    native=classify(native_stamps,[v for _,v in ownership],contexts,events,info,purpose=purpose,
                    follow_trim_s=follow_trim_s,pre_takeover_s=pre_takeover_s,
                    latest_round=latest_round,auto_weight=auto_weight)
    bounds=horizon_lengths(native_stamps,native['group_mask'],native['segment_id'],native['stage_tokens'])
    streams=numeric_streams(episode)
    lower=max([native_stamps[0]]+[rows[0][0] for rows in streams.values()])
    if not numeric_only:
        for topic in cameras.values():
            first=next(video_frames(episode,topic),None)
            if first is None:raise ValueError('Empty camera topic: '+topic)
            lower=max(lower,first[0])
    origin=int(native_stamps[0])
    from .cleaning import inspect as inspect_idle
    from bag_worker.time_mapping import TimeMap
    arms=[]
    for group in ('left_arm','right_arm'):
        rows=streams[output_topic(group).replace('/action/command','/state/joints')]
        arms.append((np.asarray([t for t,_ in rows],dtype=np.int64),np.asarray([v for _,v in rows]),list(GROUPS[group][1])))
    trim_report=inspect_idle(arms,origin) if clean_idle else {'runs':[],'deleted_seconds':0.,'disabled':True}
    cuts=[(int(r['start_ns'])-origin,int(r['end_ns'])-origin) for r in trim_report['runs']]
    mapping=TimeMap(origin,cuts)
    start=math.ceil((mapping(int(lower))-origin)*30/1e9)
    indices=np.arange(start,(mapping(int(native_stamps[-1]))-origin)*30//1_000_000_000+1,dtype=np.int64)
    compact_timeline=origin+indices*1_000_000_000//30
    timeline=np.asarray([mapping.inverse(int(t)) for t in compact_timeline],dtype=np.int64)
    boundaries=np.asarray([a-mapping.totals[i] for i,(a,b) in enumerate(mapping.ranges)],dtype=np.int64)
    clean_segments=np.searchsorted(boundaries,compact_timeline,side='right').astype(np.int64)
    if not len(timeline):raise ValueError('Episode has no complete policy-clock sample')
    native_indices=np.searchsorted(native_stamps,timeline,side='right')-1
    weights=native['group_weight'][native_indices].copy()
    mask=native['group_mask'][native_indices].copy()
    mask&=(timeline-native_stamps[native_indices]<=50_000_000)[:,None]
    actions=[];states=[]
    for g,group in enumerate(GROUPS):
        action,valid_action=align(streams[output_topic(group)],timeline,.05)
        state,valid_state=align(streams[output_topic(group).replace('/action/command','/state/joints')],timeline,.25)
        actions.append(action);states.append(state)
        mask[:,g]&=valid_action
        # Every observation uses all four body parts, so stale state excludes all.
        mask[~valid_state,:]=False
    weights*=mask
    safe_horizon=bounds[native_indices].copy()
    for g in range(4):
        remaining=0
        for i in range(len(timeline)-1,-1,-1):
            if i+1<len(timeline) and clean_segments[i]!=clean_segments[i+1]:remaining=0
            remaining=remaining+1 if mask[i,g] else 0
            safe_horizon[i,g]=min(safe_horizon[i,g],remaining)
    expanded_mask=np.repeat(mask,PART_SIZES,axis=1)
    expanded_weight=np.repeat(weights,PART_SIZES,axis=1)
    eligible=np.any(mask,axis=1)
    if not eligible.any():raise ValueError('No eligible frames after split and freshness checks')
    segment=native['segment_id'][native_indices]
    mode=native['control_state'][native_indices]
    count=len(timeline)
    # Preserve per-stage prompts; a single episode may contain five/seven tasks.
    from .stages import label_frames
    coarse=label_frames(timeline,contexts,info,prompt_mode=prompt_mode,prompt_templates=prompt_templates,reason_stage_map=reason_stage_map)
    task_names=coarse['tasks'];task_ids=coarse['task_index']
    columns={'observation.state':np.concatenate(states,axis=1),'action':np.concatenate(actions,axis=1),
        'timestamp':(np.arange(count)/30).astype(np.float32),'frame_index':np.arange(count,dtype=np.int64),
        'episode_index':np.zeros(count,dtype=np.int64),'index':np.arange(count,dtype=np.int64),
        'task_index':np.asarray(task_ids,dtype=np.int64),'source_timestamp_ns':timeline,
        'dagger.clean_segment_id':clean_segments,'dagger.is_intervention':segment>=0,'dagger.segment_id':segment,'dagger.control_state':mode,
        'dagger.action_mask':expanded_mask,'dagger.action_weight':expanded_weight,
        'dagger.max_horizon':safe_horizon.astype(np.int64),'dagger.excluded':~eligible}
    columns.update(coarse_stage_index=coarse['coarse_stage_index'],recorded_stage=coarse['recorded_stage'])
    for key in ('training_stage_id','training_stage_known','prompt_source'):columns['dagger.'+key]=coarse[key]
    if purpose=='recap':
        columns['dagger.steps_to_end']=(np.cumsum(eligible[::-1])[::-1]-eligible).astype(np.int64)
        outcome=resolve_task_outcome(info)
        known=outcome['result_known']
        columns['dagger.task_success']=np.full(count,outcome['task_result']=='success')
        columns['recap.result_known']=np.full(count,known)
        columns['recap.value_mask']=np.full(count,known)
    temporary=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial')
    temporary.mkdir(parents=True)
    try:
        features={}
        data={}
        names=[n for _,ns in GROUPS.values() for n in ns]
        for key,value in columns.items():
            data[key]=(pa.FixedSizeListArray.from_arrays(pa.array(value.ravel()),value.shape[1])
                       if value.ndim==2 else pa.array(value))
            features[key]=dict(dtype='string' if value.dtype.kind in ('U','O') else str(value.dtype),
                shape=[value.shape[1] if value.ndim==2 else 1],
                names=names if key in ('action','observation.state') else None)
        data_path=temporary/'data/chunk-000/episode_000000.parquet';data_path.parent.mkdir(parents=True)
        pq.write_table(pa.table(data),data_path,compression='zstd')
        if pq.read_table(data_path).num_rows!=count:raise ValueError('Parquet readback count mismatch')
        for key,topic in ({} if numeric_only else cameras).items():
            video_key='observation.images.'+key
            features[video_key]=write_video(episode,topic,timeline,temporary/f'videos/chunk-000/{video_key}/episode_000000.mp4')
        if image_mode=='four':
            from .roi import generate
            features['observation.images.interaction']=generate(temporary,timeline,columns['observation.state'],roi)
        elif image_mode!='three':raise ValueError('输出图像必须选择三路或四路')
        meta=temporary/'meta';meta.mkdir()
        write_json(temporary/'stage_annotations.json',coarse['document'])
        write_json(meta/'subtask_prompts.json',coarse['prompts'])
        write_json(meta/'trim_report.json',trim_report)
        if effective_annotation is not None:write_json(meta/'annotation_enrichment.json',effective_annotation)

        excluded=excluded_ranges(timeline,mask)
        write_json(meta/'info.json',dict(codebase_version='v2.1',robot_type='franka-sharpa',fps=30,
            total_episodes=1,total_frames=count,total_tasks=len(task_names),total_chunks=1,chunks_size=1000,
            total_videos=0 if numeric_only else len(cameras)+(image_mode=='four'),splits={'train':'0:1'},features=features,
            data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',
            video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4'))
        record=dict(episode_index=0,tasks=task_names,length=count,source_episode_uid=info['episode_uid'],
            task_result=resolve_task_outcome(info)['task_result'],task_outcome=resolve_task_outcome(info),end_reason=info.get('end_reason'),excluded=excluded,
            source_id=info['source_id'],dagger=info.get('dagger'))
        (meta/'episodes.jsonl').write_text(json.dumps(record,ensure_ascii=False)+'\n')
        (meta/'tasks.jsonl').write_text(''.join(json.dumps(dict(task_index=i,task=t),ensure_ascii=False)+'\n' for i,t in enumerate(task_names)))
        stats={}
        for key,value in columns.items():
            if value.dtype.kind not in 'bifu':continue
            values=value.astype(np.float64)
            if key=='action':
                # Excluded drift/holds must not contaminate action normalization.
                per_dimension=[values[expanded_mask[:,g],g] for g in range(58)]
                stats[key]={name:[float(fn(v)) if len(v) else default for v in per_dimension]
                    for name,fn,default in [('min',np.min,0.),('max',np.max,0.),('mean',np.mean,0.),('std',np.std,1.)]}
                stats[key]['dimension_count']=[len(v) for v in per_dimension]
            else:
                if key=='observation.state':values=values[eligible]
                stats[key]={name:np.atleast_1d(v).tolist() for name,v in dict(min=values.min(axis=0),
                    max=values.max(axis=0),mean=values.mean(axis=0),std=values.std(axis=0)).items()}
            stats[key]['count']=[int(eligible.sum()) if key in ('action','observation.state') else count]
        write_json(meta/'dagger_masked_stats.json',stats)
        (meta/'dagger_episodes_stats.jsonl').write_text(json.dumps(dict(episode_index=0,stats=stats))+'\n')
        standard_stats=stored_statistics(columns)
        write_json(meta/'stats.json',standard_stats)
        (meta/'episodes_stats.jsonl').write_text(json.dumps(dict(episode_index=0,stats=standard_stats))+'\n')
        protocol=dict(recipe_sha256=recipe(),schema='sharpa.dagger.export.v1',specification='DAgger v0.5',purpose=purpose,
            idle_cleaning=bool(clean_idle),time_compaction='ordinary_dual_arm_idle',source_time_mapping_preserved=True,
            deleted_idle_seconds=trim_report['deleted_seconds'],fps=30,follow_trim_s=follow_trim_s,pre_takeover_s=pre_takeover_s,latest_round=latest_round,
            optional_auto_weight=auto_weight,source_type_mapping={'dagger':'hg_dagger','deployment':'eval'},
            group_order=list(GROUPS),group_dimensions=PART_SIZES,action_basis=info.get('action_semantics'),
            cameras=cameras,image_mode=image_mode,prompt_mode=prompt_mode,prompt_templates=prompt_templates,reason_stage_map=reason_stage_map,numeric_only=numeric_only,source_episode=str(episode),
            source_manifest_sha256=digest(episode/'manifest.json'),
            source_episode_sha256=digest(episode/'episode.json'),excluded=excluded,
            required_training_adapter='load_action_chunk; MUST use action_mask, action_weight and max_horizon',
            output_profile=OUTPUT_PROFILE, native_indexed_v2_compliant=False,
            normalization_stats='meta/dagger_masked_stats.json',storage_statistics='all_stored_rows',
            source_integrity=integrity_report,
            format_certification=dict(status='NOT_APPLICABLE_NUMERIC_FIXTURE') if numeric_only else conformance_report,
            publication_conformance=dict(status='NOT_APPLICABLE', reason='DAgger masked 30Hz contract; not native_indexed_v2'),
            advantage='computed_by_training_side',
            roi='causal_current_rgb_and_measured_state' if image_mode=='four' else 'not_requested')
        write_json(meta/'platform_protocol.json',protocol)
        report.update(source_integrity=integrity_report, format_certification=conformance_report,
                      output_profile=OUTPUT_PROFILE)
        write_json(meta/'dagger_validation.json',report)
        (meta/'task_card.yaml').write_text(__import__('yaml').safe_dump(task_card,allow_unicode=True,sort_keys=True))
        files=[p for p in sorted(temporary.rglob('*')) if p.is_file()]
        (temporary/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(temporary).as_posix()+'\n' for p in files))
        output.parent.mkdir(parents=True,exist_ok=True);temporary.rename(output)
    except BaseException:
        # Keep failed output for diagnostics; never publish it as a final dataset.
        write_json(temporary/'export_failure.json',{'status':'FAILED'})
        raise
    return dict(status='COMPLETE',purpose=purpose,frames=count,eligible_frames=int(eligible.sum()),
        output=str(output),training_adapter_required=True,numeric_only=numeric_only)


def load_action_chunk(package, frame_index, horizon=50, *, episode_index=0):
    """Mask-safe adapter primitive: no padding/cross-boundary copying of labels."""
    import pyarrow.parquet as pq
    from convest.archive_policy import require_active_path
    package=require_active_path(package)
    if type(frame_index) is not int or type(horizon) is not int or horizon<1:
        raise ValueError('Frame index and positive horizon must be integers')
    if type(episode_index) is not int or episode_index<0:raise ValueError('Episode index must be a nonnegative integer')
    info=json.loads((Path(package)/'meta/info.json').read_text())
    table=pq.read_table(Path(package)/info['data_path'].format(episode_chunk=episode_index//1000,episode_index=episode_index))
    if not 0<=frame_index<table.num_rows:raise IndexError(frame_index)
    rows=table.slice(frame_index,min(horizon,table.num_rows-frame_index)).to_pydict()
    count=len(rows['action']);mask=np.asarray(rows['dagger.action_mask'],dtype=bool)
    weights=np.asarray(rows['dagger.action_weight'],dtype=np.float32)
    lengths=np.repeat(np.asarray(rows['dagger.max_horizon'][0]),PART_SIZES)
    boundary_mask=np.arange(count)[:,None]<lengths[None,:]
    mask&=boundary_mask;weights*=mask
    return dict(action=np.asarray(rows['action'],dtype=np.float32),action_mask=mask,action_weight=weights)


def main():
    import yaml
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('episode',type=Path)
    p.add_argument('--out',type=Path,required=True);p.add_argument('--task-card',type=Path,required=True)
    p.add_argument('--purpose',choices=('bc','recap'),required=True)
    p.add_argument('--integrity-report',type=Path,help='当前原包完整性凭据；不提供则现场检查，不代表格式认证')
    p.add_argument('--camera',action='append',default=[],help='dataset_key=/MCAP/video/topic; repeat for each RGB view')
    p.add_argument('--numeric-only',action='store_true',help='Validation artifact only; no RGB training input')
    p.add_argument('--follow-trim-s',type=float,default=.3);p.add_argument('--pre-takeover-s',type=float,default=1.)
    p.add_argument('--latest-round',type=int);p.add_argument('--auto-weight',type=float,default=.3)
    a=p.parse_args();cameras={}
    for mapping in a.camera:
        key,topic=mapping.split('=',1)
        if not re.fullmatch(r'[A-Za-z0-9_]+',key) or key in cameras or not topic.startswith('/'):
            p.error('Camera mapping requires a unique safe key and absolute topic')
        cameras[key]=topic
    if not math.isfinite(a.auto_weight) or not 0<a.auto_weight<1:p.error('Auto weight must be between zero and one')
    print(json.dumps(write_package(a.episode,a.out,yaml.safe_load(a.task_card.read_text()),purpose=a.purpose,
        cameras=cameras,follow_trim_s=a.follow_trim_s,pre_takeover_s=a.pre_takeover_s,
        latest_round=a.latest_round,auto_weight=a.auto_weight,numeric_only=a.numeric_only,
        integrity_report=json.loads(a.integrity_report.read_text()) if a.integrity_report else None),ensure_ascii=False))


if __name__=='__main__':main()


def load_training_stats(package):
    """Authoritative masked moments; stock LeRobot pooling ignores dimension_count."""
    from convest.archive_policy import require_active_path
    package=require_active_path(package)
    file=Path(package)/'meta/dagger_masked_stats.json'
    if not file.is_file():file=Path(package)/'meta/stats.json'  # historical masked packages
    stats=json.loads(file.read_text())
    return {key:{name:np.asarray(value) for name,value in item.items()} for key,item in stats.items()}
