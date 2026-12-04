"""Prospective dated directories; immutable legacy specs retain their old paths."""
from datetime import datetime
import fcntl
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from convest.config import digest
from .common import write_json

DATED = 'date-range-v1'
LEGACY = 'legacy-v1'


def dated(cfg):
    return cfg.get('directory_layout', LEGACY) == DATED


def recording(info, episode):
    stamp = info.get('start_time_ns')
    if type(stamp) is not int or stamp <= 0:
        raise ValueError('缺少有效录制开始时间 start_time_ns，不能确定采集日期')
    match = re.fullmatch(r'episode(\d+)', episode)
    if not match:
        raise ValueError('原始录制目录须为 episode加序号，不能猜测来源编号：' + episode)
    day = datetime.fromtimestamp(stamp // 1_000_000_000, ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    return dict(recording_date=day, episode_number=int(match[1]))


def source_fields(item):
    if 'recording_date' not in item or 'episode_number' not in item:
        info = json.loads((Path(item['source']) / 'episode.json').read_text())
        item.update(recording(info, item['episode']))
    return item


def reserve(engine, namespace, proposed, members):
    """Reserve stable names across task versions before publishing or retrying."""
    root = engine.root.parent
    registry = root / '.directory-names.json'
    owner = digest([str(engine.root), members])
    with (root / '.directory-names.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = json.loads(registry.read_text()) if registry.exists() else {}
        names = records.setdefault(str(namespace), {})
        for name, binding in names.items():
            if binding == owner:
                return name
        name = proposed
        count = 2
        while name in names:
            name = f'{proposed}_{count:02d}'
            count += 1
        names[name] = owner
        write_json(registry, records)
        return name


def range_name(engine, members, namespace):
    days = {m['recording_date'] for m in members}
    if len(days) != 1:
        raise ValueError('不同采集日期不能封入同一个数据包')
    day = next(iter(days))
    numbers = [m['episode_number'] for m in members]
    return reserve(engine, namespace, f'{day}_{min(numbers)}_{max(numbers)}',
                   sorted(m.get('key', m.get('id')) for m in members))


def raw_destination(engine, item):
    base = Path(engine.cfg['raw_root'])
    if dated(engine.cfg):
        source_fields(item)
        base /= item['recording_date']
    return base / item['group'] / item['episode']


def raw_spec(engine, item):
    root = Path(engine.cfg['raw_root'])
    if dated(engine.cfg):
        root /= source_fields(item)['recording_date']
    return dict(task={'raw_root':str(root)}, data_server=engine.cfg['data_server'], root=str(engine.root))


def training_destination(cfg, batch, variant, group):
    base = Path(cfg[{'normal':'normal_root', 'BC':'bc_root', 'RECAP':'recap_root'}[variant]])
    if dated(cfg):
        base /= batch['recording_date']
    return base / group / batch.get('package_names', {}).get(group, batch['id'])


def bc_destination(cfg, batch):
    base = Path(cfg['bc_root'])
    if dated(cfg):
        base /= batch['recording_date']
    return base / batch['reason'] / batch['id']
