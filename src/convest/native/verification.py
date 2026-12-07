"""Ordinary native checks using the shared, version-bound file evidence cache."""
from copy import deepcopy
from functools import wraps
import hashlib
import inspect
from pathlib import Path
import sys

from convest import verification_cache as cache

file_digest = cache.file_digest
remember_file_digest = cache.remember_file_digest
manifest = cache.manifest
verify_files = cache.verify_files
transfer = cache.transfer
verify_backup = cache.verify_backup
source_dependencies = cache.source_dependencies
_CODE = {}


def scope(media_runtime=True):
    global _CODE
    from .common import recipe
    from bag_worker import idle, idle_detection, timestamps, idle_audit
    root = Path(__file__).parent
    paths = [*root.rglob('*.py'), *(Path(m.__file__) for m in (idle,idle_detection,timestamps,idle_audit)),
             root.parent/'recorder_audit.py',root.parent/'mcap_input.py',root.parent/'jobs.py', Path(cache.__file__),
             *(root.parent/'gui'/name for name in ('native_worker.py','native_delivery.py','mcap_assets.py','raw_archive.py','config.py','transport.py','oss_transfer.py')),
             root.parent/'capture/transfer.py', root.parent/'training/adatempo/lerobot_video.py',
             root.parent/'training/adatempo/lerobot_io.py',
             *(root.parents[2]/'tools/conformance').rglob('*.py')]
    stamp = [(str(p), cache._stamp(p.stat())) for p in sorted(paths)]
    version = str(getattr(sys.modules.get('av'), '__version__', '')).split('.')[0] if media_runtime else 'raw-cdr-only'
    signature = cache._key([stamp,version])
    if signature not in _CODE:
        if len(_CODE)>8:_CODE.clear()
        _CODE[signature]=cache._key(['ordinary-native-v1',recipe(),version])
    return _CODE[signature]


def verified(policy, *, dependencies=None, bind_path=False, media_runtime=True):
    def decorate(function):
        signature = inspect.signature(function)
        implementation = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
        @wraps(function)
        def wrapper(root,*args,**kwargs):
            bound = signature.bind(root,*args,**kwargs);bound.apply_defaults()
            options = {k:v for k,v in bound.arguments.items() if k not in (next(iter(signature.parameters)),'progress')}
            before,stable = cache._settle(lambda:cache.tree_snapshot(root),
                lambda rows:[row[1][4] for row in (rows or []) if row[1]!='directory'])
            deps = cache._dependencies(root,dependencies);rules = scope(media_runtime)
            key = cache._key(['ordinary',policy,implementation,rules,options,before,deps,
                str(Path(root).resolve()) if bind_path else None]) if before is not None and deps is not None and stable else None
            saved = cache._read('packages',key) if key else None
            if isinstance(saved,dict) and 'result' in saved and cache.tree_snapshot(root)==before and cache._dependencies(root,dependencies)==deps:
                cache._METRICS['verification_hits'] += 1
                return deepcopy(saved['result'])
            cache._METRICS['full_verifications'] += 1
            result = function(root,*args,**kwargs)
            if before is not None:
                if cache.tree_snapshot(root)!=before or cache._dependencies(root,dependencies)!=deps:
                    raise ValueError('Verification input changed')
                if scope(media_runtime)!=rules:
                    raise ValueError('Verification rules changed')
                if key:cache._write('packages',key,{'result':result})
            return result
        return wrapper
    return decorate


@verified('ordinary-mcap-integrity-v1',dependencies=source_dependencies,bind_path=True,media_runtime=False)
def integrity(source,progress=None):
    from convest.mcap_input import integrity as check,assets
    return check(source,progress,hash_reader=file_digest,
        asset_reader=lambda path:assets(path,hash_reader=file_digest,manifest_reader=manifest),
        single_pass=True,hash_writer=remember_file_digest)


def assets(path):
    from convest.mcap_input import assets as resolve
    return resolve(path,hash_reader=file_digest,manifest_reader=manifest)


def check_assets(entries):
    from convest.capture.transfer import ensure_real_path
    for entry in entries:
        path=Path(entry['source']);ensure_real_path(path)
        actual=manifest(path) if entry['directory'] else [dict(path=path.name,size=path.stat().st_size,sha256=file_digest(path))]
        if actual!=entry['files']:raise ValueError('MCAP shared assets changed; original retained')
