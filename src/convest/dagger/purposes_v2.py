"""BC intervention/reason shards, and complete RECAP from stored normal."""
import json
from contextlib import ExitStack
from .task_outcome import resolve as resolve_task_outcome
from pathlib import Path
import uuid
import av
import numpy as np
import pyarrow.parquet as pq
from .training import DatasetWriter,verify,ranges,MASK_KEYS
from .native_loader import rgb_array
from .native_workflow import verify_tree
from .common import digest,write_json
from .purpose_rules import signals,annotations,REASONS,OTHER
from .stages import templates
from .bc_intervention import combine
from .annotation_policy import reason_mapping,reason_id,STAGE_IDS

PROFILE='reason-recap-v2'


def rows(root,ei,info):
    return {k:np.asarray(v,dtype=info['features'][k]['dtype']) for k,v in pq.read_table(root/f'data/chunk-{ei//1000:03d}/episode_{ei:06d}.parquet').to_pydict().items()}


def videos(root,ei,info):
    return {k:(root/f'videos/chunk-{ei//1000:03d}/{k}/episode_{ei:06d}.mp4',f['shape']) for k,f in info['features'].items() if f['dtype']=='video'}


def cut_images(root,ei,info,start,end,audits):
    readers={k:av.open(str(path)) for k,(path,_) in videos(root,ei,info).items()}
    try:
        streams={k:iter(v.decode(video=0)) for k,v in readers.items()}
        for row in range(end):
            frames={k:next(v) for k,v in streams.items()}
            if row>=start:yield {k.removeprefix('observation.images.'):rgb_array(v,{'matrix':'bt709','range':'limited'}) for k,v in frames.items()},audits[row]
    finally:
        for v in readers.values():v.close()


class ImageCursor:
    """Reuse sequential decoding; restart on backward/overlapping requests."""
    def __init__(self, root, ei, info):
        self.paths=videos(root,ei,info);self.readers={};self.streams={};self.position=0

    def close(self):
        for reader in self.readers.values():reader.close()
        self.readers={};self.streams={};self.position=0

    def cut(self,start,end,audits):
        if start<self.position:self.close()
        if not self.readers:
            try:
                for key,(path,_) in self.paths.items():
                    reader=av.open(str(path));self.readers[key]=reader
                    self.streams[key]=iter(reader.decode(video=0))
            except BaseException:
                self.close();raise
        while self.position<end:
            row=self.position
            frames={key:next(stream) for key,stream in self.streams.items()}
            self.position+=1
            if row>=start:
                yield {key.removeprefix('observation.images.'):rgb_array(frame,{'matrix':'bt709','range':'limited'}) for key,frame in frames.items()},audits[row]


def context(normal,provenance):
    if provenance.get('context_ref'):
        return json.loads((normal/provenance['context_ref']).read_text())
    if 'control' in provenance:return provenance
    # Read-only bridge for already published pre-v2 normals while mother exists.
    binding=json.loads((normal/'processing/lineage.json').read_text());source=Path(binding['source'])
    if (source/'native_collection.json').exists():members=[source/m['path'] for m in json.loads((source/'native_collection.json').read_text())['members']]
    else:members=[source]
    uid=provenance['source_episode_uid']
    if digest(source/'checksums.sha256')!=binding['parent_checksums_sha256']:raise ValueError('旧normal绑定的原生母本已变化')
    for member in members:
        verify_tree(member)
        root=member/'dataset'
        if not (root/'processing/source_lineage.json').exists():continue
        record=next((r for r in json.loads((root/'processing/source_lineage.json').read_text()) if r['source_episode_uid']==uid),None)
        if record:return dict(episode=record['episode'],control=json.loads((root/f'processing/{uid}/dagger_control.json').read_text()))
    raise ValueError('该旧normal缺少接管原因与控制上下文；请从原生母本生成新版normal，不能猜测标签')


def base_columns(c):
    return {k:v for k,v in c.items() if not k.startswith(('bc.','recap.')) and k not in ('index','episode_index','frame_index','timestamp')}


def recap_columns(c,ctx,sig,mapping):
    """Build RECAP supervision from normal rows without reading images."""
    source=ctx['episode'];n=len(c['action'])
    accepted_codes={k for k,v in mapping.items() if v is not None}
    # Every normal row stays. Only action supervision is masked.
    out=base_columns(c)
    for key in MASK_KEYS:out[key]=c['recap.'+key.removeprefix('dagger.')].copy()
    # Operator mistakes and unknown-reason human actions are not expert positives.
    human=sig['ownership']==2
    accepted=np.isin(sig['reason_id'],[reason_id(code) for code in accepted_codes])
    expanded=np.repeat(human&~accepted[:,None],[7,22,7,22],axis=1)
    out['dagger.action_mask'][expanded]=False;out['dagger.action_weight'][expanded]=0
    out['dagger.action_mask'][sig['reason_id']==4,:]=False;out['dagger.action_weight'][sig['reason_id']==4,:]=0
    out['dagger.excluded']=~out['dagger.action_mask'].any(axis=1)
    for g,(a,b) in enumerate(((0,7),(7,29),(29,36),(36,58))):out['dagger.max_horizon'][~out['dagger.action_mask'][:,a:b].any(axis=1),g]=0
    outcome=resolve_task_outcome(source,ctx.get('effective_group'))
    known=outcome['result_known']
    if not known:
        out['dagger.action_mask'][:]=False;out['dagger.action_weight'][:]=0
        out['dagger.max_horizon'][:]=0;out['dagger.excluded'][:]=True
    out['dagger.task_success']=np.full(n,outcome['task_result']=='success',bool)
    out['recap.result_known']=np.full(n,known,bool)
    out['recap.value_mask']=np.full(n,known,bool)&~np.isin(sig['reason_id'],[reason_id(code) for code,v in mapping.items() if v is None])
    out['recap.advantage_ready']=np.zeros(n,bool)
    out['recap.is_terminal']=np.zeros(n,bool)
    out['recap.trajectory_index']=np.zeros(n,np.int64)
    out['recap.reward_type']=np.zeros(n,np.int8) # step cost; terminal assigned below
    return out


def derive_v2(normal,output,purpose):
    normal=Path(normal);output=Path(output);parent=verify(normal);binding=digest(normal/'checksums.sha256')
    if parent['variant']!='normal' or purpose not in ('BC','RECAP'):raise ValueError('normal parent required')
    if output.exists():
        index=json.loads((output/'purpose-index.json').read_text())
        if index['parent_checksums_sha256']!=binding or index['purpose']!=purpose:raise ValueError('Existing reason/RECAP output differs')
        for item in index['outputs'].values():verify(output/item['path'])
        return index
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');stage.mkdir(parents=True)
    info=json.loads((normal/'meta/info.json').read_text());tasks=[json.loads(x)['task'] for x in (normal/'meta/tasks.jsonl').read_text().splitlines()]
    writers={};records=[];totals={};ignored={};reason_codes=set()
    for e in map(json.loads,(normal/'meta/episodes.jsonl').read_text().splitlines()):
        ei=e['episode_index'];c=rows(normal,ei,info);p=json.loads((normal/f'processing/episode_{ei:06d}.json').read_text());ctx=context(normal,p);source=ctx['episode']
        mapping=reason_mapping(ctx.get('reason_stage_map'));accepted_codes={k for k,v in mapping.items() if v is not None}
        uid=p['source_episode_uid'];n=len(c['action'])
        sig=signals(c['source_timestamp_ns'],ctx['control'],source,p.get('pre_takeover_s',1.),ctx.get('reason_stage_map'))
        for key,v in sig.items():c['dagger.'+key]=v
        registry=annotations(source);reason_codes.update(mapping);reason_codes.update(r['code'] for r in registry.values() if r.get('code'))
        if purpose=='RECAP':
            out=recap_columns(c,ctx,sig,mapping)
            records.append((ei,c,p,out,uid,ctx));totals[uid]=totals.get(uid,0)+n
        else:
            for identifier,r in registry.items():
                keep=(sig['intervention_id']==identifier)&~c['bc.excluded'].astype(bool)
                if r['code'] not in accepted_codes:
                    if keep.any():ignored[r.get('raw') or 'unlabeled']=ignored.get(r.get('raw') or 'unlabeled',0)+int(keep.sum())
                    continue
                stage_name=None if ctx.get('prompt_mode')=='goal' else mapping[r['code']]
                correction_prompt=templates(ctx.get('prompt_templates'))[stage_name or 'goal']
                if correction_prompt not in tasks:tasks.append(correction_prompt)
                for start,end in ranges(c,keep,parent['fps']):records.append((ei,c,p,start,end,uid,identifier,{**r,'training_stage':stage_name,'training_prompt':correction_prompt,'reason_stage_map':mapping,'quality_grade':ctx.get('effective_group') or (source.get('quality') or {}).get('grade')}))
    if purpose=='RECAP':
        writer=DatasetWriter(stage/'RECAP',parent['fps'],'RECAP',tasks);writer.selection_profile=PROFILE;writer.reason_codes=sorted(reason_codes);positions={uid:0 for uid in totals}
        for _,_,_,_,uid,ctx in records:
            destination=stage/'RECAP'/f'processing/sources/{uid}.json'
            if not destination.exists():write_json(destination,ctx)
        for ei,c,p,out,uid,ctx in records:
            n=len(out['action']);position=positions[uid];out['recap.trajectory_index']=np.arange(position,position+n,dtype=np.int64)
            # A physical chunk end is not an episode terminal.
            out['dagger.steps_to_end']=totals[uid]-1-out['recap.trajectory_index'];terminal=position+n==totals[uid]
            if terminal:
                out['recap.is_terminal'][-1]=True
                out['recap.reward_type'][-1]={'success':1,'failure':2}.get(resolve_task_outcome(ctx['episode'],ctx.get('effective_group'))['task_result'],3)
            positions[uid]+=n
            lineage=dict(source_episode_uid=uid,context_ref=f'processing/sources/{uid}.json',parent_episode_index=ei,parent_rows=list(range(n)),task_result=resolve_task_outcome(ctx['episode'],ctx.get('effective_group'))['task_result'],task_outcome=resolve_task_outcome(ctx['episode'],ctx.get('effective_group')),reason_annotations=annotations(ctx['episode']),task_description=ctx['episode'].get('task_description',''),task_id=ctx['episode'].get('task_id'),end_reason=ctx['episode'].get('end_reason'),feedback_definition='human positive; annotated pre-takeover policy negative; F04/other untrusted; not learned advantage')
            writer.add(out,iter([(dict(),a) for a in p['image_audit']]),lineage,video_sources=videos(normal,ei,info))
        result=writer.finish(binding,source=str(normal.resolve()),selection='complete normal; no row removal',paper='https://arxiv.org/abs/2511.14759',reward_definition='Eq.5; failure penalty and per-task scale configured at training; no fabricated critic')
        outputs={'RECAP':dict(path='RECAP',**result)}
    else:
        corrections={};interventions={};cursors={}
        for ei,c,p,start,end,uid,identifier,r in records:
            reason=r['code'];writer=writers.get(reason)
            if writer is None:writer=writers[reason]=DatasetWriter(stage/reason,parent['fps'],'BC',tasks);writer.selection_profile=PROFILE;writer.reason_codes=sorted(reason_codes)
            out={k:v[start:end] for k,v in base_columns(c).items()}
            for key in MASK_KEYS:out[key]=c['bc.'+key.removeprefix('dagger.')][start:end]
            # This is the processing-side correction target, never a raw rewrite.
            out['task_index']=np.full(end-start,tasks.index(r['training_prompt']),np.int64)
            out['dagger.correction_subtask']=np.full(end-start,STAGE_IDS[r['training_stage']],np.int8)
            out['dagger.training_stage_id']=out['dagger.correction_subtask'].copy()
            out['dagger.training_stage_known']=np.full(end-start,r['training_stage'] is not None,bool)
            out['dagger.prompt_source']=np.full(end-start,1 if r['training_stage'] is not None else 2,np.int8)
            out['coarse_stage_index']=np.full(end-start,1 if r['training_stage'] is not None else 0,np.int64)
            correction=uid+':'+str(identifier);corrections.setdefault(reason,set()).add(correction)
            provenance=dict(source_episode_uid=uid,parent_episode_index=ei,parent_rows=list(range(start,end)),intervention_id=identifier,correction_uid=correction,reason_code=reason,raw_reason_code=r['raw'],quality_grade=r.get('quality_grade'),correction_subtask=r['training_stage'],correction_prompt=r['training_prompt'],reason_stage_map=r['reason_stage_map'],annotation_source='operator_reason_mapping' if r['training_stage'] else 'task_goal',original_coarse_stage_indices=c['coarse_stage_index'][start:end].tolist(),original_task_indices=c['task_index'][start:end].tolist())
            if ei not in cursors:cursors[ei]=ImageCursor(normal,ei,info)
            images=lambda ei=ei,start=start,end=end,p=p:cursors[ei].cut(start,end,p['image_audit'])
            interventions.setdefault((reason,correction),[]).append((out,provenance,images))
        with ExitStack() as stack:
            for cursor in cursors.values():stack.callback(cursor.close)
            for (reason,_),parts in interventions.items():
                parts.sort(key=lambda part:int(part[0]['source_timestamp_ns'][0]))
                out,proof,images=combine(parts)
                writers[reason].add(out,images,proof)
        outputs={reason:dict(path=reason,correction_count=len(corrections[reason]),**w.finish(binding,source=str(normal.resolve()),reason_code=reason,correction_count=len(corrections[reason]),selection='human correction only; configurable reason target assigned by processing')) for reason,w in writers.items()}
    verify_tree(normal)
    index=dict(profile=PROFILE,purpose=purpose,parent_checksums_sha256=binding,outputs=outputs,ignored_reason_rows=ignored)
    write_json(stage/'purpose-index.json',index);output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output);return index
