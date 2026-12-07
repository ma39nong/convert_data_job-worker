"""Separate observed task outcomes from recording/execution failures.

The source episode remains immutable. Only an explicit operator review can
supply a task outcome when acquisition/execution ended abnormally.
"""
POLICY = 'reviewed-task-outcome-v1'
KNOWN = ('success', 'failure')


def resolve(episode):
    quality = episode.get('quality') or {}
    execution = quality.get('execution') or {}
    review = quality.get('operator_review') or {}
    raw = episode.get('task_result')
    reason = str(episode.get('end_reason') or '')
    incident = (execution.get('outcome') == 'FAILED'
                or execution.get('recorder_closed') is False
                or reason.startswith(('MCAP录制未完整收尾', '录制器异常退出', '执行/清理失败')))
    reviewed = review.get('outcome')
    if reviewed in KNOWN:
        result, source = reviewed, 'quality.operator_review.outcome'
    elif incident:
        result, source = 'unknown', 'recording_or_execution_incident_without_task_review'
    elif raw in KNOWN:
        result, source = raw, 'task_result'
    else:
        result, source = 'unknown', 'missing_task_outcome'
    return dict(policy=POLICY, task_result=result, result_known=result in KNOWN,
                recorded_task_result=raw, recording_incident=incident, source=source)
