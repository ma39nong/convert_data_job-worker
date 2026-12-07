"""Deliver original shared assets before allowing MCAP original deletion."""
import os
from pathlib import Path
import posixpath
import re
from convest.config import digest
from convest.ingest.batches import durable_json
from convest.capture.transfer import manifest,ensure_real_path
from convest.mcap_input import assets,check_assets
from .transport import transfer,verify_backup


def archive_assets(source,reuse_verified=False):
    source=Path(source).resolve();roots={}
    if reuse_verified:
        from convest.native.verification import assets as resolve,manifest as listing
    else:resolve,listing=assets,manifest
    for entry in resolve(source):
        target=Path(entry['source'])
        if target.is_relative_to(source):continue  # already part of the episode's exact manifest
        if '_shared' in target.parts:
            index=target.parts.index('_shared')+1
            # Versioned dependencies are immutable units. Do not back up the
            # entire growing _shared tree or conflict when a new version appears.
            if len(target.parts)>index and re.fullmatch('[0-9a-f]{64}',target.parts[index]):index+=1
            target=Path(*target.parts[:index])
        elif not entry['directory']:target=target.parent
        ensure_real_path(target)
        roots[str(target)]={'source':str(target),'relative':os.path.relpath(target,source),
                            'directory':True,'files':listing(target)}
    return list(roots.values())


def deliver(spec,source,destination,entries=None,verify_only=False,*,reuse_verified=False):
    if reuse_verified:
        from functools import partial
        from convest.native.verification import check_assets as check
        send=partial(transfer,reuse_verified=True);verify=partial(verify_backup,reuse_verified=True)
    else:check,send,verify=check_assets,transfer,verify_backup
    entries=archive_assets(source,reuse_verified) if entries is None else entries
    if not verify_only:check(entries)
    root=Path(spec['task']['raw_root'])
    # Standard mcap tree is the allowed shared/model namespace. Custom targets
    # may only resolve shared references within their explicitly configured root.
    boundary=next((p for p in [root,*root.parents] if p.name=='mcap'),root)
    for entry in entries:
        target=Path(posixpath.normpath(str(Path(destination)/entry['relative'])))
        if target==boundary or not target.is_relative_to(boundary):raise ValueError('共享资产远端引用超出MCAP根目录，请选择保留原层级的输入目录')
        identity=digest(['mcap-assets-v1',str(target),entry['files']])
        if verify_only:
            verify(spec['data_server'],target,entry['files'],identity)
        else:
            receipt=send(spec['data_server'],entry['source'],target,entry['files'],identity,
                             guard=lambda:check(entries))
            durable_json(Path(spec['root'])/'mcap-assets'/f'{identity}.json',
                         {'destination':str(target),'files':entry['files'],'receipt':receipt})
    return entries
