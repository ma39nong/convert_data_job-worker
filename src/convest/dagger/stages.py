"""Compatible with the subtask branch's coarse-stage training publication."""
import numpy as np

PROMPTS={
 'pickup':'Right hand grasps and lifts the truss to the center',
 'harvest':'Left hand picks tomatoes into left basket while right hand holds truss',
 'adjust':'Right hand adjusts tomato truss position and orientation at the center',
 'return':'Right hand returns the held object to the right plate'}
GOAL='Harvest all tomatoes into the left basket and return stem to right plate'
MAPPING={'pickup':'pickup','pickup_1':'pickup','pickup_2':'pickup','harvest':'harvest',
 'harvest_1':'harvest','harvest_2':'harvest','adjust':'adjust','adjust_in_hand':'adjust',
 'return':'return','return_truss':'return','return_stem':'return'}


def templates(value=None):
    if value is None:return {**PROMPTS,'goal':GOAL}
    if not isinstance(value,dict) or set(value)!=set(PROMPTS)|{'goal'} or any(not isinstance(v,str) or not v.strip() for v in value.values()):
        raise ValueError('训练指令须包含整任务及四个粗阶段的非空文本')
    return {k:v.strip() for k,v in value.items()}


def label_frames(timeline,contexts,info,*,prompt_mode='stage',prompt_templates=None,reason_stage_map=None):
    from .annotation_policy import reason_mapping,STAGE_IDS
    from .purpose_rules import annotations
    custom=templates(prompt_templates);mapping=reason_mapping(reason_stage_map);registry=annotations(info)
    if prompt_mode not in ('stage','reason','goal','recorded'):raise ValueError('未知 Prompt 模式')
    ci=0;context={};rows=[];indices=[];raw_stages=[];raw_prompts=[];task_ids=[];tasks=[];stage_ids=[];known=[];sources=[]
    for i,stamp in enumerate(timeline):
        while ci<len(contexts) and contexts[ci][0]<=stamp:context=contexts[ci][1];ci+=1
        recorded_stage=context.get('stage');original=context.get('prompt');raw_label=MAPPING.get(recorded_stage)
        reason=registry.get(context.get('intervention_id'),{}).get('code')
        label=None
        if prompt_mode=='stage': # Historical sampling plans retain their original contract.
            if not raw_label:raise ValueError('缺少可识别的实际生效粗阶段；不能用分类器建议或目录名猜阶段')
            if not isinstance(original,str) or not original.strip():raise ValueError('粗阶段缺少实际生效 Prompt')
            label=raw_label;prompt=custom[label];source='recorded_stage_unreviewed';source_id=3
        elif prompt_mode=='recorded':
            if not isinstance(original,str) or not original.strip():raise ValueError('缺少采集时的指令；可选择整任务指令')
            prompt=original;source='recorded_prompt_unreviewed';source_id=0
        elif prompt_mode=='reason' and mapping.get(reason) is not None:
            label=mapping[reason];prompt=custom[label];source='operator_reason_mapping';source_id=1
        else:
            prompt=custom['goal'];source='task_goal';source_id=2
        signature=(recorded_stage,original,reason if prompt_mode=='reason' else None,label,source,prompt)
        if not rows or rows[-1]['_signature']!=signature:
            rows.append(dict(start_frame=i,end_frame=i+1,start_seconds=i/30,end_seconds=(i+1)/30,
                label=raw_label if prompt_mode=='recorded' else label,text=prompt,reviewed=False,segment_index=len(rows)+1,
                recorded_stage=recorded_stage,recorded_prompt=original,reason_code=reason,
                annotation_source=source,training_stage_known=source=='operator_reason_mapping',_signature=signature))
        else:rows[-1].update(end_frame=i+1,end_seconds=(i+1)/30)
        indices.append(len(rows) if label or prompt_mode=='recorded' and raw_label else 0);raw_stages.append(recorded_stage);raw_prompts.append(original)
        stage_ids.append(STAGE_IDS[label]);known.append(source=='operator_reason_mapping');sources.append(source_id)
        if prompt not in tasks:tasks.append(prompt)
        task_ids.append(tasks.index(prompt))
    for row in rows:row.pop('_signature')
    source=dict(episode_index=0,source_recording_id=info['episode_uid'],episode_uid=info['episode_uid'],
        source_start_ns=int(timeline[0]) if len(timeline) else None,
        source_end_ns=int(timeline[-1]) if len(timeline) else None)
    document=dict(schema_version=1,stage='coarse',revision=1,source=source,language='und',
        prompt_profile='operator-reason-v1' if prompt_mode=='reason' else 'recorded-or-goal-v1' if prompt_mode!='stage' else 'tomato-plate-seven-phases-v1' if any(s in ('pickup_1','pickup_2','return_truss') for s in raw_stages) else 'tomato-in-hand-five-phases-v3',
        task_prompt=custom['goal'],annotation_source='processing_prompt_policy',segments=rows)
    return dict(coarse_stage_index=np.asarray(indices,dtype=np.int64),recorded_stage=np.asarray(raw_stages),
        recorded_prompt=np.asarray(raw_prompts),task_index=np.asarray(task_ids,dtype=np.int64),tasks=tasks,
        training_stage_id=np.asarray(stage_ids,np.int8),training_stage_known=np.asarray(known,bool),prompt_source=np.asarray(sources,np.int8),
        document=document,prompts=dict(profile=document['prompt_profile'],prompt_mode=prompt_mode,task_prompt=custom['goal'],
          reason_stage_map=mapping,recorded_labels_verified=False,
          original_task_prompts=list(dict.fromkeys(raw_prompts)),training_task_field='task_index -> meta/tasks.jsonl',
          stage='coarse',stages=[dict(label=r['label'],task_en=r['text']) for r in rows]))
