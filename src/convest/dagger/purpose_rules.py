"""Task-specific reason extraction and explicit RECAP annotation (not a critic).

RECAP IV-B permits positive human-correction indicators; negative pre-takeover
windows below are our operator-defined annotation, not estimated advantages.
"""
import numpy as np

REASONS=('F01_early','F02_retry','F03_roll')
OTHER='F04_other'


def reason_code(value):
    return OTHER if value=='FO4_other' else value


def annotations(info):
    dagger=info.get('dagger') or ((info.get('quality') or {}).get('annotation') or {}).get('dagger') or {}
    return {int(r['intervention_id']):dict(raw=r.get('failure_code'),code=reason_code(r.get('failure_code'))) for r in dagger.get('segments',[]) if isinstance(r,dict) and type(r.get('intervention_id')) is int}


def signals(timeline,control,info,pre_takeover_s,reason_stage_map=None):
    """Keep unknown separate from negative; never promote operator mistakes."""
    from .annotation_policy import reason_mapping,reason_id
    mapping=reason_mapping(reason_stage_map);accepted={k for k,v in mapping.items() if v is not None}
    times=np.asarray(timeline,np.int64);owners=control['ownership'];contexts=control['contexts'];events=control['events']
    oi=np.searchsorted([t for t,_ in owners],times,side='right')-1
    ci=np.searchsorted([t for t,_ in contexts],times,side='right')-1
    ownership=np.asarray([v for _,v in owners],np.int8)[np.maximum(oi,0)]
    context=[contexts[max(i,0)][1] for i in ci]
    ids=np.asarray([c.get('intervention_id') if type(c.get('intervention_id')) is int else -1 for c in context],np.int64)
    human=ownership==2;policy=ownership==1
    registry=annotations(info);code_ids={c:reason_id(c) for c in set(mapping)|{r.get('code') for r in registry.values()}}
    reasons=np.asarray([code_ids.get(registry.get(int(i),{}).get('code'),0) for i in ids],np.int8)
    feedback=np.zeros((len(times),4),np.int8);known=np.zeros_like(feedback,bool)
    for identifier,r in registry.items():
        if r['code'] not in accepted:continue
        positive=(ids==identifier)[:,None]&human
        feedback[positive]=1;known[positive]=True
    for stamp,event in events:
        if event.get('event_type',event.get('event'))!='human_start':continue
        r=registry.get(event.get('intervention_id'),{})
        if r.get('code') not in accepted:continue
        window=(times>=stamp-round(pre_takeover_s*1e9))&(times<stamp)
        # The error was observed on the side actually taken over.
        sides=event.get('sides',[]);parts=np.asarray([s in sides for s in ('left','left','right','right')])
        negative=window[:,None]&policy&parts[None,:]&~known
        feedback[negative]=-1;known[negative]=True
    state=np.asarray([3 if c.get('mode')=='RESUMING' else 2 if h.any() else 0 if c.get('mode')=='POLICY' else 1 for c,h in zip(context,human)],np.int8)
    return dict(intervention_id=ids,reason_id=reasons,is_intervention=human.any(axis=1),control_state=state,
                feedback=feedback,feedback_known=known,ownership=ownership)


def monte_carlo_targets(success,steps_to_end,*,failure_cost,maximum_steps=None):
    """Paper Eq.5 targets with an explicitly supplied failure penalty/scale.

No invented task deadline/default penalty. No claim these returns are advantages.
"""
    steps=np.asarray(steps_to_end,np.int64)
    if success not in (True,False) or np.any(steps<0) or failure_cost<=0:raise ValueError('Known outcome and positive explicit failure_cost required')
    returns=-steps.astype(np.float64)-(0 if success else failure_cost)
    rewards=np.where(steps==0,0 if success else -failure_cost,-1.).astype(float)
    if maximum_steps is not None:
        if maximum_steps<=0:raise ValueError('maximum_steps must be positive')
        returns/=maximum_steps;rewards/=maximum_steps
    return rewards,returns


def n_step_advantage(rewards,values,episode_ids,n):
    """Training hook: actual critic values required; never cross a recording."""
    r=np.asarray(rewards,float);v=np.asarray(values,float);ids=np.asarray(episode_ids)
    if r.shape!=v.shape or r.ndim!=1 or len(ids)!=len(r) or n<1 or not np.isfinite(r).all():raise ValueError('Invalid reward/critic inputs')
    result=np.zeros(len(r),float);ready=np.zeros(len(r),bool)
    for i in range(len(r)):
        j=i
        while j<len(r) and j-i<n and ids[j]==ids[i]:j+=1
        terminal=j==len(r) or ids[j]!=ids[i]
        if not np.isfinite(v[i]) or not terminal and not np.isfinite(v[j]):continue
        result[i]=r[i:j].sum()+(0 if terminal else v[j])-v[i];ready[i]=True
    return result,ready
