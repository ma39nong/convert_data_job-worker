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


def label_frames(timeline,contexts,info,*,prompt_mode='stage',prompt_templates=None):
    custom=templates(prompt_templates);stage_prompts={k:custom[k] for k in PROMPTS};goal=custom['goal']
    if prompt_mode not in ('stage','goal','recorded'):raise ValueError('未知 Prompt 模式')
    ci=0;context={};rows=[];indices=[];raw_stages=[];raw_prompts=[];task_ids=[];tasks=[]
    for i,stamp in enumerate(timeline):
        while ci<len(contexts) and contexts[ci][0]<=stamp:context=contexts[ci][1];ci+=1
        stage=context.get('stage');label=MAPPING.get(stage)
        if not label:raise ValueError('缺少可识别的实际生效粗阶段；不能用分类器建议或目录名猜阶段')
        original=context.get('prompt')
        if not isinstance(original,str) or not original.strip():raise ValueError('粗阶段缺少实际生效 Prompt')
        # Different progress IDs remain different chronological segments even
        # when their four-category coarse label happens to be identical.
        if not rows or (rows[-1]['recorded_stage'],rows[-1]['recorded_prompt'])!=(stage,original):
            rows.append(dict(start_frame=i,end_frame=i+1,start_seconds=i/30,end_seconds=(i+1)/30,
                label=label,text=stage_prompts[label],reviewed=False,segment_index=len(rows)+1,
                recorded_stage=stage,recorded_prompt=original,
                annotation_source='executed_control_context'))
        else:rows[-1].update(end_frame=i+1,end_seconds=(i+1)/30)
        indices.append(len(rows));raw_stages.append(stage);raw_prompts.append(original)
        prompt=(stage_prompts[label] if prompt_mode=='stage' else goal if prompt_mode=='goal' else original)
        if prompt not in tasks:tasks.append(prompt)
        task_ids.append(tasks.index(prompt))
    source=dict(episode_index=0,source_recording_id=info['episode_uid'],episode_uid=info['episode_uid'],
        source_start_ns=int(timeline[0]),source_end_ns=int(timeline[-1]))
    document=dict(schema_version=1,stage='coarse',revision=1,source=source,language='und' if prompt_templates is not None else 'en',
        prompt_profile=('tomato-plate-seven-phases-v1' if any(s in ('pickup_1','pickup_2','return_truss') for s in raw_stages) else 'tomato-in-hand-five-phases-v3'),task_prompt=goal,
        annotation_source='executed_control_context',segments=rows)
    return dict(coarse_stage_index=np.asarray(indices,dtype=np.int64),recorded_stage=np.asarray(raw_stages),
        recorded_prompt=np.asarray(raw_prompts),task_index=np.asarray(task_ids,dtype=np.int64),tasks=tasks,
        document=document,prompts=dict(profile=document['prompt_profile'],prompt_mode=prompt_mode,task_prompt=goal,
          original_task_prompts=list(dict.fromkeys(raw_prompts)),training_task_field='task_index -> meta/tasks.jsonl',
          stage='coarse',stages=[dict(label=r['label'],task_en=stage_prompts[r['label']]) for r in rows]))
