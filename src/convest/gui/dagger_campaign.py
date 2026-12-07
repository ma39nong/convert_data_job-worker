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
    progress = {}; current = state.get('current')
    for run in sorted((root/'runs').glob('*/state.json')):
        queue = read(run, {})
        for item in queue.get('items', {}).values():
            if item['uid'] not in selected or item['state'] == 'superseded':
                continue
            items[item['uid']] = item
            if item['uid'] == current:
                progress = read(run.parent/'progress.json', {})
            if item['state'] == 'converted' and not item.get('batch_id'):
                pending[run.parent.name] += 1
        for batch in queue.get('batches', []):
            members = [queue['items'][key] for key in batch['members']]
            if not any(item['uid'] in selected for item in members):
                continue
            batches.append(dict(id=batch['id'], count=len(members), state=batch['state'],
                                error=batch.get('error'), date=batch.get('recording_date')))
        for clip in queue.get('bc_queue', {}).get('clips', {}).values():
            if clip.get('source_episode_uid') in selected:
                bc[(clip.get('recording_date', ''), clip['reason'])][clip['state']] += 1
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
    return dict(available=True, running=bool(pid), pid=pid, status=state.get('status'),
        error=state.get('error'), current=current, progress=progress,
        current_recording=inventory.get(current, {}).get('relative', current),
        download_status=downloads.get('status'),
        total=len(selected), downloaded=sum(downloads.get('records', {}).get(uid, {}).get('status') == 'DOWNLOADED' for uid in selected),
        native_ready=sum(i.get('state') in ('converted', 'completed') for i in items.values()),
        delivered=sum(state.get('records', {}).get(uid, {}).get('status') == 'COMPLETED' for uid in selected),
        pending_full=sum(pending.values()), batch_size=state.get('batch_size', settings.get('batch_size')),
        bc_batch_size=state.get('bc_batch_size', settings.get('bc_batch_size')),
        upload_202=state.get('upload_202', False),
        bc=[dict(date=day, reason=reason, **counts) for (day, reason), counts in sorted(bc.items())],
        batches=batches, records=rows, download_root=str(download_root/'data'),
        output_root=str(root/'datasets'),
        destinations={key: settings.get(key) for key in ('normal_root', 'bc_root', 'recap_root')})
