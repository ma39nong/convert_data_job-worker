"""Immutable file identity and durable reports shared by DAgger modules."""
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
        from .verification_cache import file_digest
        return file_digest(path)
    h=hashlib.sha256()
    for item in sorted(path.rglob('*')):
        if item.is_file():
            h.update(item.relative_to(path).as_posix().encode());h.update(b'\0');h.update(digest(item).encode());h.update(b'\n')
    return h.hexdigest()


def recipe():
    """Fingerprint exporter and ROI code so a changed recipe cannot reuse outputs."""
    root=Path(__file__).parent;h=hashlib.sha256()
    for path in sorted(root.rglob('*.py')):
        h.update(path.relative_to(root).as_posix().encode());h.update(b'\0');h.update(path.read_bytes())
    h.update((root.parent/'recorder_audit.py').read_bytes())
    # Shared ordinary cleaning changes must invalidate DAgger output caches too.
    from bag_worker import idle_detection,time_mapping,idle_audit
    for module in (idle_detection,time_mapping,idle_audit):
        path=Path(module.__file__)
        h.update(module.__name__.encode());h.update(b'\0');h.update(path.read_bytes())
    return h.hexdigest()
