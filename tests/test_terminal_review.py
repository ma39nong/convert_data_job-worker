from convest.local01.terminal_review import review_terminal
import pytest


def evidence(*, closed=True, recording=None, execution='FINISHED'):
    e=dict(episode_uid='a',episode_id='episode1',start_time_ns=10,end_time_ns=100,
           end_reason='operator stop',quality=dict(grade='A',execution=dict(outcome=execution,recorder_closed=closed)),
           run_summary={'recording.json':recording or {}})
    raw=dict(episode=e,raw_root='/raw/a',episode_sha256='raw',events_sha256='events')
    full=dict(episode=e,first_export_ns=20,last_export_ns=90,owner_last_ns=99,last_contexts=[],events=[],context_sha256='full')
    return raw,full


def test_reviewed_success_normal_stop_has_endpoint_without_exact_success_time():
    r=review_terminal(*evidence(),(10,100),user_success_confirmed=True)
    assert r['is_terminal'] is True and r['is_truncated'] is False
    assert r['terminal_row_is_proxy'] and r['terminal_source_timestamp']==100
    assert not r['exact_task_completion_timestamp_known'] and not r['missing_evidence']


def test_execution_failure_is_not_capture_failure_when_recording_completed():
    r=review_terminal(*evidence(execution='FAILED',recording=dict(status='COMPLETE')),(10,100),user_success_confirmed=True)
    assert r['is_terminal'] is True and r['execution_incident']


def test_capture_failure_and_legacy_missing_closure_keep_missing_evidence():
    r=review_terminal(*evidence(recording=dict(status='FAILED',error='queue overflow')),(10,100),user_success_confirmed=True)
    assert r['episode_outcome']=='success' and r['is_terminal'] is None and r['is_truncated'] is True
    assert r['missing_evidence'] and r['bootstrap_required'] is None
    r=review_terminal(*evidence(closed=None),(10,100),user_success_confirmed=True)
    assert r['is_terminal'] is None and r['is_truncated'] is None


def test_review_rejects_mismatched_uid_clock_or_unconfirmed_success():
    raw,full=evidence();full['episode']=dict(full['episode'],episode_uid='b')
    with pytest.raises(ValueError):review_terminal(raw,full,(10,100),user_success_confirmed=True)
    raw,full=evidence();full['last_export_ns']=101
    with pytest.raises(ValueError):review_terminal(raw,full,(10,100),user_success_confirmed=True)
    with pytest.raises(ValueError):review_terminal(*evidence(),(10,100),user_success_confirmed=False)
