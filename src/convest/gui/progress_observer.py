"""Lightweight read-only process/log observations for the running campaign."""
from pathlib import Path
import re
import threading
import time

_LOCK = threading.Lock()
_SAMPLES = {}
_TRANSFER = re.compile(r'([\d,]+)\s+(\d+)%\s+([\d.]+[kKMGT]?B/s)\s+([\d:]+)')


def process_tree(pid):
    parents = {}; identities = {}
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            fields = (proc/'stat').read_text().rsplit(') ', 1)[1].split()
            number = int(proc.name)
            parents[number] = int(fields[1]); identities[number] = fields[19]
        except (OSError, ValueError, IndexError):
            continue
    result = {pid}; previous = set()
    while previous != result:
        previous = set(result)
        result.update(child for child, parent in parents.items() if parent in result)
    return {number: identities.get(number) for number in result}


def read_io(pid):
    try:
        return {k: int(v) for line in (Path('/proc')/str(pid)/'io').read_text().splitlines()
                for k, v in [line.split(':', 1)]}.get('rchar')
    except (OSError, ValueError):
        return None


def open_media(pid, root):
    paths = []
    try:
        descriptors = list((Path('/proc')/str(pid)/'fd').iterdir())
    except OSError:
        return paths
    for fd in descriptors:
        try:
            path = fd.resolve(strict=True)
            if path.suffix in ('.mcap', '.mp4', '.parquet', '.h264') and path.is_relative_to(root):
                # Include the camera directory to distinguish the three native tracks.
                paths.append('/'.join(path.parts[-2:]))
        except OSError:
            continue
    return sorted(set(paths))


def processing(root, pid, current, progress):
    root = Path(root).resolve()
    now = time.monotonic()
    key = (str(root), pid, current, progress.get('phase'), progress.get('updated_ns'))
    started = progress.get('updated_ns')
    elapsed = max(0, (time.time_ns()-started)/1e9) if isinstance(started, int) else None
    if not pid:
        return dict(active=False, phase_elapsed_s=elapsed, read_bytes_s=None, files=[])
    with _LOCK:
        old = _SAMPLES.get(key)
        if old and now-old['time'] < 1:
            return {**old['result'], 'phase_elapsed_s': elapsed}
        counters = {}; files = []; deltas = []
        tree = process_tree(pid)
        for number, identity in tree.items():
            value = read_io(number)
            if value is None:
                continue
            token = (number, identity); counters[token] = value
            before = old['counters'].get(token) if old else None
            if before is not None and value >= before:
                deltas.append(value-before)
            files.extend(open_media(number, root))
        rate = sum(deltas)/(now-old['time']) if old and deltas else None
        result = dict(active=True, phase_elapsed_s=elapsed, read_bytes_s=rate,
                      files=sorted(set(files))[:4], speed_scope='logical_read_io')
        if len(_SAMPLES) > 16:
            _SAMPLES.clear()
        _SAMPLES[key] = dict(time=now, counters=counters, result=result)
        return result


def download(root, state, inventory):
    result = dict(state=state.get('status'), recording=inventory.get(state.get('current'), {}).get('relative'),
                  rate=None, percent=None, transferred_bytes=None, eta=None)
    if state.get('status') != 'DOWNLOADING':
        return result
    log = Path(root)/'download.log'
    try:
        # Never reuse the previous recording's speed when a new rsync starts.
        if log.stat().st_mtime < state.get('updated', 0) or time.time()-log.stat().st_mtime > 15:
            return result
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size-65536))
            tail = stream.read().decode('utf8', errors='replace')
        if 'DOWNLOADED ' in tail:
            tail = tail.rsplit('DOWNLOADED ', 1)[1].partition('\n')[2]
        matches = list(_TRANSFER.finditer(tail))
        if matches:
            match = matches[-1]
            result.update(transferred_bytes=int(match[1].replace(',', '')), percent=int(match[2]),
                          rate=match[3], eta=match[4])
    except (OSError, ValueError, TypeError):
        pass
    return result
