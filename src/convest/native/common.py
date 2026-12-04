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
        with path.open('rb') as stream:
            if hasattr(hashlib,'file_digest'):return hashlib.file_digest(stream,'sha256').hexdigest()
            checksum=hashlib.sha256()
            for block in iter(lambda:stream.read(8*1024*1024),b''):checksum.update(block)
            return checksum.hexdigest()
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
    from bag_worker import idle, idle_detection, timestamps, idle_audit
    for module in (idle,idle_detection,timestamps,idle_audit):
        h.update(Path(module.__file__).read_bytes())
    return h.hexdigest()
