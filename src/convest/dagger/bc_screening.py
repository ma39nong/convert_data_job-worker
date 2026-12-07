"""Read-only C/D correction screening, independent of full-trajectory admission.

Candidates are not exported training samples. Full source/container integrity is
required here; damaged recordings remain archived pending explicit salvage.
"""
import json
from pathlib import Path

from .input_policy import integrity, folder_group
from .validation import control_records

REASONS = frozenset(('F01_early', 'F02_retry', 'F03_roll'))


def select(info, contexts, ownership, *, follow_trim_s=.3):
    quality = info.get('quality') or {}
    if '测试' in str(quality.get('note') or ''):
        return dict(status='EXCLUDED_TEST_RECORDING', candidates=[], rejected=[])
    annotations = (info.get('dagger') or {}).get('segments') or []
    ids = [r.get('intervention_id') for r in annotations]
    if any(type(v) is not int or v < 1 for v in ids) or len(set(ids)) != len(ids):
        raise ValueError('接管原因编号无效或重复，不能筛选BC')
    contexts = sorted(contexts, key=lambda v: v[0])
    if any(b[0] <= a[0] for a,b in zip(ownership, ownership[1:])):
        raise ValueError('控制归属时钟重复或倒退')
    candidates, rejected = [], []
    for annotation in annotations:
        identifier, reason = annotation['intervention_id'], annotation.get('failure_code')
        if reason not in REASONS:
            rejected.append(dict(intervention_id=identifier, reason=reason, status='UNSUPPORTED_OR_F04_REASON'))
            continue
        samples=[];ci=0;context={}
        for stamp, owners in ownership:
            while ci < len(contexts) and contexts[ci][0] <= stamp:
                context=contexts[ci][1];ci+=1
            if context.get('intervention_id') == identifier and str(context.get('mode','')).startswith('HUMAN') and 2 in owners:
                samples.append((stamp,owners))
        if not samples:
            rejected.append(dict(intervention_id=identifier,reason=reason,status='NO_OBSERVED_HUMAN_ACTION'))
            continue
        # Only observed spans with subsequent evidence of handback are candidates.
        # An unfinished tail is not silently turned into a completed correction.
        end=samples[-1][0]
        handed_back=any(t>end and context.get('intervention_id')!=identifier
                        and not str(context.get('mode','')).startswith('HUMAN') for t,context in contexts)
        start=samples[0][0]+round(follow_trim_s*1e9)
        if not handed_back or start>=end:
            rejected.append(dict(intervention_id=identifier,reason=reason,status='OPEN_OR_TOO_SHORT'))
            continue
        candidates.append(dict(intervention_id=identifier,reason=reason,start_ns=start,end_ns=end,
            samples=sum(start<=t<=end for t,_ in samples),source_grade=quality.get('grade'),
            requires=['video_decode','joint_state_and_command_validity','boundary_safe_export','output_verification']))
    return dict(status='SCREENED_NOT_TRAINING_ACCEPTED',candidates=candidates,rejected=rejected)


def screen(source, *, follow_trim_s=.3):
    source=Path(source);group=folder_group(source)
    if group not in ('C','D'):
        raise ValueError('独立BC筛选仅用于C/D归档，不更改完整轨迹分类')
    info=json.loads((source/'episode.json').read_text())
    result=dict(episode_uid=info.get('episode_uid'),group=group,full=False,RECAP=False,
                source=str(source),training_exported=False)
    if '测试' in str((info.get('quality') or {}).get('note') or ''):
        return dict(result,status='EXCLUDED_TEST_RECORDING',candidates=[],rejected=[])
    if not any(r.get('failure_code') in REASONS for r in (info.get('dagger') or {}).get('segments',[])):
        return dict(result,status='NO_REGISTERED_BC_REASON',candidates=[],rejected=[])
    try:
        integrity(source)
        _,contexts,ownership=control_records(source)
        selected=select(info,contexts,ownership,follow_trim_s=follow_trim_s)
        for candidate in selected['candidates']:
            candidate['original_metadata_grade']=candidate['source_grade'];candidate['source_grade']=group
        return dict(result,**selected)
    except Exception as error:
        return dict(result,status='NEEDS_REVIEW',error=str(error),candidates=[],rejected=[])
