from pathlib import Path
import json
from convest.ingest.inputs import snapshot
from convest.config import digest as object_digest
from .common import digest
TOOLS=Path(__file__).resolve().parents[3]/'tools/conformance'
def signature(source):
    snap=snapshot(source)
    return object_digest(snap),snap

def recording_context(episode):
    """Narrow shared roots for content-addressed archival units, from real refs."""
    episode=Path(episode).resolve();info=json.loads((episode/'episode.json').read_text())
    ref=(info.get('assets') or {}).get('devices_ref')
    if not isinstance(ref,dict) or not ref.get('path'):
        return {}
    if Path(ref['path']).is_absolute():
        raise ValueError('devices_ref必须为归档内相对路径')
    devices=(episode/ref['path']).resolve(strict=True)
    if not devices.is_file() or not ref.get('sha256') or digest(devices)!=ref['sha256']:
        raise ValueError('devices_ref缺少有效SHA或实际内容不匹配')
    if devices.is_relative_to(episode):
        return {}
    shared=next((p for p in devices.parents if p.name=='_shared'),None)
    if shared is None:
        raise ValueError('共享设备配置必须位于声明的_shared归档中')
    return dict(shared_dir=str(devices.parent),assets_root=str(shared))
