"""Immutable file identity and durable reports for ordinary publication."""
import hashlib
from pathlib import Path
import os
from convest.config import atomic_json


def write_json(path,data):
    # Keep the detector subprocess independent of rosbags/Arrow/worker imports.
    path=Path(path);atomic_json(path,data)
    with path.open('rb') as stream:os.fsync(stream.fileno())
    fd=os.open(path.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def digest(path):
    path=Path(path)
    if path.is_file():
        from .verification import file_digest
        return file_digest(path)
    h=hashlib.sha256()
    for item in sorted(path.rglob('*')):
        if item.is_file():
            h.update(item.relative_to(path).as_posix().encode());h.update(b'\0');h.update(digest(item).encode());h.update(b'\n')
    return h.hexdigest()


def recipe():
    """Fingerprint native publication and loading code so a changed recipe cannot reuse outputs."""
    root=Path(__file__).parent;h=hashlib.sha256()
    for path in sorted(root.rglob('*.py')):
        h.update(path.relative_to(root).as_posix().encode());h.update(b'\0');h.update(path.read_bytes())
    tools=root.parents[2]/'tools/conformance'
    for file in sorted(tools.rglob('*.py')):
        h.update(file.relative_to(tools).as_posix().encode());h.update(file.read_bytes())
    for name in ('native_worker.py','config.py'):
        h.update((root.parent/'gui'/name).read_bytes())
    for name in ('recorder_audit.py','mcap_input.py','verification_cache.py','gui/native_delivery.py','gui/mcap_assets.py','gui/raw_archive.py','jobs.py','capture/transfer.py','gui/transport.py','gui/oss_transfer.py','training/adatempo/lerobot_video.py','training/adatempo/lerobot_io.py'):
        h.update((root.parent/name).read_bytes())
    from bag_worker import idle, idle_detection, timestamps, idle_audit
    for module in (idle,idle_detection,timestamps,idle_audit):
        h.update(Path(module.__file__).read_bytes())
    return h.hexdigest()
