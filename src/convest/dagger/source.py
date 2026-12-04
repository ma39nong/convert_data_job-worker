"""Read-only MCAP discovery, shared-asset archival and optional explicit annotation enrichment."""
from copy import deepcopy
import json
from pathlib import Path
import re
import yaml
from convest.mcap_input import assets
from convest.capture.transfer import manifest
from convest.config import digest as object_digest
from .common import digest
from convest.archive_policy import require_active_path


def read_info(source):
    source=Path(source);info=json.loads((source/'episode.json').read_text())
    quality=info.get('quality')
    if (source/'data_quality.json').is_file():quality=json.loads((source/'data_quality.json').read_text())
    return info,quality or {}


def candidates(root):
    require_active_path(root)
    root=Path(root)
    groups={root.name:root} if root.name in ('A','B','C','D','pending') else {g:root/g for g in ('A','B','C','D','pending')}
    for group,parent in groups.items():
        if not parent.is_dir() or parent.is_symlink():continue
        for source in sorted(parent.iterdir()):
            if not source.name.startswith('.') and source.is_dir() and not source.is_symlink() and (source/'episode.json').is_file() and any(source.glob('*.mcap')):
                yield group,source


def signature(source):
    # Stable source identity, independent of source move A↔B and timestamps.
    from convest.ingest.inputs import snapshot
    snap=snapshot(source)
    return object_digest(snap),snap


def archive_units(source):
    source=Path(source).resolve();units={}
    info=json.loads((source/'episode.json').read_text())
    for name,ref in info.get('assets',{}).items():
        target=(source/ref['path']).resolve(strict=True)
        if ref.get('sha256') and digest(target)!=ref['sha256']:raise ValueError('共享资产内容变化：'+name)
    for entry in assets(source):
        target=Path(entry['source'])
        if target.is_relative_to(source):continue
        # Pick the immutable content-addressed unit, including nested task-cards.
        unit=next((p for p in [target,*target.parents] if re.fullmatch('[0-9a-f]{64}',p.name)),None)
        unit=unit or (target if target.is_dir() else target.parent)
        units[str(unit)]={'source':str(unit),'relative':__import__('os').path.relpath(unit,source),
                          'directory':True,'files':manifest(unit)}
    return list(units.values())


def annotation(source,cfg):
    info,_=read_info(source);ref=(info.get('assets') or {}).get('task_card_ref')
    if not ref:raise ValueError('缺少原因登记表，请先在部署界面完成评价')
    path=(Path(source)/ref['path']).resolve();card=yaml.safe_load(path.read_text())
    if digest(path)!=ref['sha256']:raise ValueError('原因登记表校验和不匹配')
    dagger=deepcopy(info.get('dagger'))
    if not isinstance(dagger,dict):raise ValueError('缺少结构化评价，请先在部署界面评价')
    enrichment=None
    if cfg['enrich_missing']:
        changed=[]
        for key in ('round','scenario_tag'):
            if dagger.get(key) in (None,''):
                dagger[key]=cfg[key];changed.append(key)
        if card.get('max_duration_s') is None or card.get('definition_status')=='review_taxonomy_only':
            card=deepcopy(card);card['max_duration_s']=cfg['max_duration_s'];card['success_criteria']=cfg['success_criteria']
            card['definition_status']='operator_confirmed_batch_definition'
            card['task_card_ref']='dagger_batch_'+object_digest(card)[:16]+'@1'
            dagger['task_card_ref']=card['task_card_ref'];changed.append('task_definition')
        if changed:enrichment={'dagger':dagger,'origin':'operator_confirmed_batch_settings',
           'filled_fields':changed,'raw_episode_sha256':digest(Path(source)/'episode.json')}
    return card,enrichment


def camera_topics(source):
    from mcap.reader import make_reader
    topics={}
    for file in sorted(Path(source).glob('*.mcap')):
        with file.open('rb') as stream:
            summary=make_reader(stream).get_summary()
            if summary:
                for ch in summary.channels.values():
                    schema=summary.schemas[ch.schema_id]
                    if schema.name=='foxglove_msgs/msg/CompressedVideo':topics[ch.topic]=schema.name
    roles={}
    for entry in assets(source):
        if entry['key']!='devices_ref':continue
        devices=yaml.safe_load(Path(entry['source']).read_text())
        for device in devices.get('devices',[]):
            for channel in device.get('channels',[]):
                if channel.get('topic') not in topics:continue
                key={'/cam0/color/image_raw':'cam0','/cam1/color/image_raw':'cam1','/cam2/color/image_raw':'cam2'}.get(channel.get('source_topic'))
                if key:roles[key]=channel['topic']
    for index in range(3):
        key='cam'+str(index)
        exact=f'/devices/{key}/cameras/color/color/image_h264'
        if key not in roles and exact in topics:roles[key]=exact
    if set(roles)!=set(('cam0','cam1','cam2')):raise ValueError('未找到明确的头部/cam0、cam1、cam2三路图像映射')
    return roles,dict(recorded_rgb_count=len(topics),recorded_topics=sorted(topics),output_base_views=3,
                      fourth_view='generated_causal_roi_not_a_fourth_camera')
