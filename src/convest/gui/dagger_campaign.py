"""Read-only view of the local-download campaign; never starts a worker."""
from collections import Counter, defaultdict
import json
from pathlib import Path

_PIDS = {}


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def live_consumer(root):
    def matches(pid):
        try:
            args = (Path('/proc')/str(pid)/'cmdline').read_bytes().split(b'\0')
            if b'convest.dagger.download_consumer' not in args or b'--root' not in args:
                return False
            value = Path(args[args.index(b'--root')+1].decode())
            cwd = (Path('/proc')/str(pid)/'cwd').resolve()
            return (cwd/value).resolve() == root.resolve()
        except (OSError, ValueError, IndexError):
            return False
    old = _PIDS.get(str(root))
    if old and matches(old):
        return old
    for proc in Path('/proc').iterdir():
        if proc.name.isdigit() and matches(int(proc.name)):
            _PIDS[str(root)] = int(proc.name)
            return int(proc.name)
    return None


def snapshot(pointer):
    target = read(pointer, {})
    if not target.get('root'):
        return dict(available=False)
    root = Path(target['root'])
    state = read(root/'status.json', {})
    if not state.get('download_root'):
        return dict(available=False)
    download_root = Path(state['download_root'])
    selection = read(download_root/'selection.json', {})
    selected = set(selection.get('uids', []))
    downloads = read(download_root/'status.json', {})
    inventory = {r['uid']: r for r in read(download_root/'inventory.json', [])}
    items = {}; batches = []; bc = defaultdict(Counter); pending = Counter()
    gui_items = []; gui_batches = []; gui_clips = {}; gui_bc_batches = []
    progress = {}; current = state.get('current')
    for run in sorted((root/'runs').glob('*/state.json')):
        queue = read(run, {})
        for item in queue.get('items', {}).values():
            if item['uid'] not in selected or item['state'] == 'superseded':
                continue
            items[item['uid']] = item
            gui_items.append({**item, 'id': 'campaign-'+run.parent.name+'-'+item['id'], 'raw_state': 'disabled'} if 'id' in item else item)
            if item['uid'] == current:
                progress = read(run.parent/'progress.json', {})
            if item['state'] == 'converted' and not item.get('batch_id'):
                pending[run.parent.name] += 1
        for batch in queue.get('batches', []):
            members = [queue['items'][key] for key in batch['members']]
            if not any(item['uid'] in selected for item in members):
                continue
            gui_batches.append(batch)
            batches.append(dict(id=batch['id'], count=len(members), state=batch['state'],
                                error=batch.get('error'), date=batch.get('recording_date')))
        for key, clip in queue.get('bc_queue', {}).get('clips', {}).items():
            if clip.get('source_episode_uid') in selected:
                gui_clips[run.parent.name+':'+key] = clip
                bc[(clip.get('recording_date', ''), clip['reason'])][clip['state']] += 1
        gui_bc_batches.extend(queue.get('bc_queue', {}).get('batches', []))
    rows = []
    for uid in selection.get('uids', []):
        item = items.get(uid, {}); downloaded = downloads.get('records', {}).get(uid, {})
        record = state.get('records', {}).get(uid, {})
        local = record.get('status')
        status = ('delivered' if local == 'COMPLETED' else
                  item.get('state') or ('downloaded' if downloaded.get('status') == 'DOWNLOADED' else 'waiting_download'))
        rows.append(dict(uid=uid, recording=inventory.get(uid, {}).get('relative', uid),
                         state=status, current=uid == current, error=item.get('error') or downloaded.get('error')))
    pid = live_consumer(root)
    settings = read(Path(pointer).parent/'settings.json', {})
    from .progress_observer import processing, download
    observed = dict(processing=processing(root,pid,current,progress), download=download(download_root,downloads,inventory))
    native_202=read(root/'native-202-status.json', {})
    if native_202 and state.get('all_archives_completed'):
        native_202['local_cleanup_pending']=False
    return dict(available=True, running=bool(pid), pid=pid, status=state.get('status'), telemetry=observed,
        error=state.get('error'), current=current, progress=progress,
        current_recording=inventory.get(current, {}).get('relative', current),
        download_status=downloads.get('status'),
        total=len(selected), downloaded=sum(downloads.get('records', {}).get(uid, {}).get('status') == 'DOWNLOADED' for uid in selected),
        native_ready=sum(i.get('state') in ('converted', 'completed') for i in items.values()),
        delivered=sum(state.get('records', {}).get(uid, {}).get('status') == 'COMPLETED' for uid in selected),
        pending_full=sum(pending.values()), batch_size=state.get('batch_size', settings.get('batch_size')),
        bc_batch_size=state.get('bc_batch_size', settings.get('bc_batch_size')),
        upload_202=state.get('upload_202', False),
        native_202=native_202,
        bc=[dict(date=day, reason=reason, **counts) for (day, reason), counts in sorted(bc.items())],
        gui_items=gui_items, gui_batches=gui_batches, gui_bc_queue=dict(clips=gui_clips,batches=gui_bc_batches),
        batches=batches, records=rows, download_root=str(download_root/'data'),
        output_root=str(root/'datasets'),
        destinations={key: settings.get(key) for key in ('normal_root', 'bc_root', 'recap_root')})


def attached_snapshot(base, pointer):
    """Adapt the active task to the original GUI's existing snapshot contract."""
    campaign = snapshot(pointer)
    if not campaign['available']:
        return base
    settings = {**base['settings'], **read(Path(pointer).parent/'settings.json', {})}
    settings.update(source=campaign['download_root'], local_output=campaign['output_root'],
        batch_size=campaign['batch_size'], bc_batch_size=campaign['bc_batch_size'],
        upload_raw=False, upload_202=False, upload_28=True, group_policies=None)
    live = campaign['running']
    runtime = dict(state='running' if live else 'error' if campaign['error'] else 'stopped',
                   pid=campaign['pid'], error=campaign['error'], attached=True, can_flush=False)
    stop = read(Path(read(pointer)['root'])/'gui-stop-request.json', {})
    if live and stop.get('pid') == campaign['pid']:
        runtime['state'] = 'stopping'
    progress = {**campaign['progress'], 'episode': str(campaign['current_recording'] or '')+
        f" · full/RECAP {campaign['batch_size']} 条 · BC {campaign['bc_batch_size']} 条 · 202 暂缓上传"}
    return {**base, 'settings': settings, 'runtime': runtime, 'progress': progress,
        'trial_report': None, 'items': campaign['gui_items'], 'batches': campaign['gui_batches'],
        'bc_queue': campaign['gui_bc_queue'], 'pending': campaign['pending_full']}


def package(pointer, item_id):
    """Resolve a current-queue preview without touching the legacy queue pointer."""
    parts = item_id.split('-')
    if len(parts) != 3 or parts[0] != 'campaign' or any(not p or any(c not in '0123456789abcdef' for c in p) for p in parts[1:]):
        raise ValueError('Invalid attached item ID')
    root = Path(read(pointer)['root']).resolve()
    item = read(root/'runs'/parts[1]/'state.json', {}).get('items', {}).get(parts[2], {})
    value = item.get('outputs', {}).get('NATIVE')
    if not value:
        raise ValueError('母本尚未完成')
    path = Path(value).resolve(strict=True)
    if not path.is_relative_to(root/'datasets'):
        raise ValueError('成品目录不属于当前任务')
    return path


def stop_current(pointer):
    import os
    import signal
    import time
    from convest.dagger.common import write_json
    root = Path(read(pointer)['root'])
    pid = live_consumer(root)
    if pid:
        write_json(root/'gui-stop-request.json', dict(pid=pid, requested_ns=time.time_ns()))
        os.kill(pid, signal.SIGTERM)


def logs(pointer):
    root = Path(read(pointer)['root']).resolve()
    pid = live_consumer(root)
    file = None
    if pid:
        try:
            candidate = (Path('/proc')/str(pid)/'fd/1').resolve(strict=True)
            if candidate.is_relative_to(root) and candidate.is_file():
                file = candidate
        except OSError:
            pass
    if file is None:
        files = list(root.glob('resume-local*.log'))
        file = max(files, key=lambda p: p.stat().st_mtime_ns) if files else None
    if file is None:
        return ''
    with file.open('rb') as stream:
        stream.seek(max(0, file.stat().st_size-24000))
        return stream.read().decode('utf8', errors='replace')
