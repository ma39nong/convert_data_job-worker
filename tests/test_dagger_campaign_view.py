from pathlib import Path
from convest.gui import dagger_campaign as view
from convest.dagger.common import write_json


def test_current_view_excludes_old_queue_and_superseded_records(tmp_path, monkeypatch):
    root=tmp_path/'campaign'; downloads=tmp_path/'downloads'; pointer=tmp_path/'campaign-current.json'
    write_json(pointer, {'root': str(root)})
    write_json(root/'status.json', dict(status='RUNNING', current='current', download_root=str(downloads),
        batch_size=20, bc_batch_size=50, upload_202=False,
        records={'current': {'status': 'CONVERTED_OR_PENDING'}, 'old': {'status': 'COMPLETED'}}))
    write_json(downloads/'selection.json', {'uids': ['current', 'next']})
    write_json(downloads/'status.json', {'status': 'DOWNLOADING', 'records': {'current': {'status': 'DOWNLOADED'}}})
    write_json(downloads/'inventory.json', [{'uid': 'current', 'relative': 'early/A/episode1'}])
    write_json(root/'runs/day/state.json', dict(items={
        'a': dict(uid='current', state='converted'), 'b': dict(uid='next', state='superseded'),
        'c': dict(uid='old', state='completed')}, batches=[], bc_queue={'clips': {
            'current-clip': dict(source_episode_uid='current', recording_date='20261204', reason='F01_early', state='pending'),
            'old-clip': dict(source_episode_uid='old', recording_date='20261204', reason='F01_early', state='pending')}}))
    write_json(root/'runs/day/progress.json', dict(episode='episode1', phase='native_audit'))
    # A stale RUNNING journal must not claim that an exited worker is live.
    monkeypatch.setattr(view, 'live_consumer', lambda root: None)
    result=view.snapshot(pointer)
    assert not result['running']
    assert result['total']==2 and result['native_ready']==1 and result['delivered']==0
    assert result['bc']==[dict(date='20261204', reason='F01_early', pending=1)]
    assert result['progress']['phase']=='native_audit'
    assert result['batch_size']==20 and result['bc_batch_size']==50
    assert {r['uid'] for r in result['records']}=={'current','next'}


def test_unbound_dashboard_does_not_discover_or_start_jobs(tmp_path, monkeypatch):
    def forbidden(*args): raise AssertionError('No campaign was bound')
    monkeypatch.setattr(view, 'live_consumer', forbidden)
    assert view.snapshot(tmp_path/'missing.json')=={'available': False}
