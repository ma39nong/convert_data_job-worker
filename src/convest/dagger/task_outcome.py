"""Separate observed task outcomes from recording/execution failures.

The source episode remains immutable. Reviewed A/B grades mean task success;
C/D mean failure. Acquisition incidents remain separate diagnostic evidence.
"""
POLICY = 'reviewed-grade-outcome-v2'
KNOWN = ('success', 'failure')


def resolve(episode, effective_group=None):
    quality = episode.get('quality') or {}
    execution = quality.get('execution') or {}
    review = quality.get('operator_review') or {}
    raw = episode.get('task_result')
    reason = str(episode.get('end_reason') or '')
    incident = (execution.get('outcome') == 'FAILED'
                or execution.get('recorder_closed') is False
                or reason.startswith(('MCAP录制未完整收尾', '录制器异常退出', '执行/清理失败')))
    reviewed = review.get('outcome')
    grade = effective_group if effective_group is not None else quality.get('grade')
    if grade in ('A', 'B', 'C', 'D'):
        result = 'success' if grade in ('A', 'B') else 'failure'
        source = 'effective_group' if effective_group is not None else 'quality.grade'
    elif reviewed in KNOWN:
        result, source = reviewed, 'quality.operator_review.outcome'
    elif incident:
        result, source = 'unknown', 'recording_or_execution_incident_without_task_review'
    elif raw in KNOWN:
        result, source = raw, 'task_result'
    else:
        result, source = 'unknown', 'missing_task_outcome'
    return dict(policy=POLICY, task_result=result, result_known=result in KNOWN,
                recorded_task_result=raw, quality_grade=grade, recording_incident=incident, source=source)
