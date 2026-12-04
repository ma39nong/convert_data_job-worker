"""GUI settings and immutable per-task runtime configurations, separate from legacy queues."""
from copy import deepcopy
import json
from pathlib import Path
import re
import uuid
import yaml
from convest.config import WORKSPACE, digest
from convest.ingest.batches import durable_json
from convest.capture.config import load as load_capture
from .transport import endpoint
from .oss_transfer import DEFAULT_DELIVERY
from convest.group_policies import defaults as default_group_policies,policies,source_groups
from convest.archive_policy import require_active_path

ROOT = WORKSPACE / 'outputs/gui'
from convest.sources.robot_rosbag2 import MISSING_POLICIES,missing_policies

CONVERSION_OPTIONS = ('convert_head_depth', 'convert_wrist_depth', 'convert_hand_tactile')


def component(value):
    if not isinstance(value,str):raise ValueError('名称无效')
    value=value.strip()
    if not value or value in ('.', '..') or any(x in value for x in '/\\\n\r\x00') or len(value) > 100:
        raise ValueError('项目和场景名称必须是单层目录名称')
    return value.strip()


def path(value):
    if not isinstance(value, str) or any(x in value for x in '\n\r\x00'):
        raise ValueError('目录路径无效')
    p = Path(value).expanduser()
    if not p.is_absolute() or '..' in p.parts or str(p) == '/':
        raise ValueError('请选择绝对目录，不能选择文件系统根目录或包含 .. 的路径')
    return str(p)


def default_upload_paths(task):
    project, robot, scene = task['project'], task['robot'], task['scene']
    base = f'/data/data-demo/real/{project}/data'
    train = f'/mnt/data/train_platform/datasets/{project}_{robot}'
    return {'raw_root': f'{base}/{task.get("input_format","rosbag")}/{robot}/{scene}',
            'lerobot_root': f'{base}/lerobot/{robot}/{scene}',
            'normal_root': f'{train}/normal/{scene}',
            'speedup_root': f'{train}/speedup/{scene}',
            'native_root': f'{train}/native-indexed-v2/{scene}'}


def new_task(index=1):
    tid = 'task-' + uuid.uuid4().hex[:12]
    return {'id': tid, 'name': f'任务 {index}', 'robot': 'sharpa',
            'input_format': 'mcap', 'output_profile':'native_indexed_v2', 'training_fps':30,'materialize_training':True, 'project': 'tomato', 'scene': 'full-block-more', 'enabled': True,
            'source': str(ROOT / 'demo-input' / tid),
            'raw_root': '/data/data-demo/real/tomato/data/mcap/sharpa/full-block-more',
            'lerobot_root': '/data/data-demo/real/tomato/data/lerobot/sharpa/full-block-more',
            'normal_root': '/mnt/data/train_platform/datasets/tomato_sharpa/normal/full-block-more',
            'speedup_root': '/mnt/data/train_platform/datasets/tomato_sharpa/speedup/full-block-more',
            'native_root': '/mnt/data/train_platform/datasets/tomato_sharpa/native-indexed-v2/full-block-more',
            'batch_group_size': 100, 'include_existing': True, 'delete_raw': True, 'group_policies':default_group_policies(), 'auto_upload_paths': True, 'delete_lerobot': False,
            **{key: True for key in CONVERSION_OPTIONS}, **missing_policies()}


def defaults():
    return {'schema_version': 1, 'data_server': {'host': '192.168.10.202', 'port': 22, 'user': 'user'},
            'training_server': {'host': '47.116.73.163', 'port': 28, 'user': 'mengxiang'},
            'training_delivery': deepcopy(DEFAULT_DELIVERY), 'tasks': [new_task()]}


def validate(settings):
    if not isinstance(settings, dict) or settings.get('schema_version') != 1:
        raise ValueError('配置格式无效')
    result = {'schema_version': 1, 'data_server': endpoint(settings.get('data_server')),
              'training_server': endpoint(settings.get('training_server')), 'tasks': []}
    delivery = deepcopy(settings.get('training_delivery', DEFAULT_DELIVERY))
    if not isinstance(delivery, dict) or delivery.get('mode') not in ('oss', 'direct'):
        raise ValueError('训练交付方式无效')
    result['training_delivery'] = {'mode': delivery['mode'],
        'transit_root': path(delivery.get('transit_root')), 'final_root': path(delivery.get('final_root'))}
    a, b = (Path(result['training_delivery'][k]) for k in ('transit_root', 'final_root'))
    if a.is_relative_to(b) or b.is_relative_to(a): raise ValueError('中转目录和最终目录不能重叠')
    ids = set(); sources = []; targets = []
    tasks = settings.get('tasks')
    if not isinstance(tasks, list) or len(tasks) > 12: raise ValueError('最多配置 12 个任务')
    for raw in tasks:
        t = deepcopy(raw)
        if not re.fullmatch(r'task-[a-f0-9]{12}', str(t.get('id', ''))) or t['id'] in ids:
            raise ValueError('任务 ID 无效或重复')
        ids.add(t['id'])
        t['name'] = component(t.get('name')); t['project'] = component(t.get('project')); t['scene'] = component(t.get('scene'))
        if t.get('robot') not in ('sharpa', 'wuji'): raise ValueError('当前仅支持 Sharpa 和 Wuji')
        t.setdefault('input_format','rosbag')  # Historical tasks keep their queues and targets.
        if t['input_format'] not in ('rosbag','mcap'):raise ValueError('原包格式须为ROSbag或MCAP')
        t.setdefault('output_profile','legacy_30hz_v1')
        if t['output_profile'] not in ('legacy_30hz_v1','native_indexed_v2'):raise ValueError('输出格式无效')
        if t['output_profile']=='native_indexed_v2' and t['input_format']!='mcap':raise ValueError('新版原生格式需要MCAP输入；历史ROSbag请选择旧30Hz输出')
        t.setdefault('training_fps',30);t.setdefault('materialize_training',True)
        if type(t['training_fps']) is not int or t['training_fps'] not in (30,20,10):raise ValueError('训练采样率须为30、20或10Hz')
        if type(t['materialize_training']) is not bool:raise ValueError('训练落盘开关无效')
        if t['output_profile']=='legacy_30hz_v1' and t['training_fps']!=30:raise ValueError('旧格式固定30Hz；20/10Hz请使用新版原生母本')
        generated = default_upload_paths(t)
        t.setdefault('native_root',generated['native_root'])
        # Older custom destinations remain manual; never silently redirect old data.
        t.setdefault('auto_upload_paths', all(t.get(k) == v for k, v in generated.items()))
        t.setdefault('delete_raw',True)  # Kept only for historical settings migration.
        t['group_policies']=policies(t)
        t.setdefault('delete_lerobot', False)
        t.setdefault('batch_group_size', 100)
        t.update(missing_policies(t))
        for key in CONVERSION_OPTIONS:
            t.setdefault(key, True)
            if type(t[key]) is not bool: raise ValueError('高级LeRobot转换选项须为勾选开关')
        if type(t['batch_group_size']) is not int or not 1 <= t['batch_group_size'] <= 1000000:
            raise ValueError('累计上传条数必须是 1 到 1000000 之间的整数')
        for key in ('enabled', 'include_existing', 'delete_raw', 'auto_upload_paths', 'delete_lerobot'):
            if type(t.get(key)) is not bool: raise ValueError('任务开关无效')
        if t['auto_upload_paths']: t.update(generated)
        for key in ('source', 'raw_root', 'lerobot_root', 'normal_root', 'speedup_root','native_root'): t[key] = path(t.get(key))
        for key in ('source','raw_root','lerobot_root','normal_root','speedup_root','native_root'):
            require_active_path(t[key])
        source = Path(t['source']).resolve()
        if source == WORKSPACE or WORKSPACE.is_relative_to(source) or source.is_relative_to(ROOT / 'runs'):
            raise ValueError('本机输入不能包含工程目录或运行输出')
        if t['enabled']:
            for other in sources:
                if source.is_relative_to(other) or other.is_relative_to(source):
                    raise ValueError('启用任务的本机输入目录不能重叠')
            sources.append(source)
            for server, keys in [('data_server', ('raw_root','lerobot_root')), ('training_server', ('native_root',) if t['output_profile']=='native_indexed_v2' and not t['materialize_training'] else ('normal_root','speedup_root'))]:
                for key in keys:
                    p = Path(t[key]); host = tuple(result[server].values())
                    for old_host, old in targets:
                        if host == old_host and (p.is_relative_to(old) or old.is_relative_to(p)):
                            raise ValueError('启用任务的远端存储目录不能重叠')
                    targets.append((host, p))
        result['tasks'].append({k: t[k] for k in new_task().keys()})
    return result


def load_settings():
    p = ROOT / 'settings.json'
    if p.exists(): return validate(json.loads(p.read_text()))
    cfg = defaults()
    for group in ('A', 'B'):
        (Path(cfg['tasks'][0]['source']) / group).mkdir(parents=True, exist_ok=True)
    durable_json(p, cfg)
    return cfg


def runtime(settings, task):
    delivery = deepcopy(settings.get('training_delivery', DEFAULT_DELIVERY))
    if delivery['mode'] == 'oss':
        keys=('native_root',) if task.get('output_profile')=='native_indexed_v2' and not task.get('materialize_training') else ('normal_root','speedup_root')
        for key in keys:
            if not Path(task[key]).is_relative_to(delivery['final_root']):
                raise ValueError('OSS 中转模式下训练目录须位于 ' + delivery['final_root'])
    semantic = {k: v for k, v in task.items() if k not in ('name', 'enabled', 'auto_upload_paths', 'delete_lerobot', 'batch_group_size', 'delete_raw')}
    if semantic.get('output_profile','legacy_30hz_v1')=='legacy_30hz_v1':
        semantic.pop('output_profile',None);semantic.pop('native_root',None);semantic.pop('training_fps',None);semantic.pop('materialize_training',None)  # Exact historical version identity.
    if semantic.get('input_format')=='rosbag':semantic.pop('input_format')  # Preserve old version identities.
    if task.get('output_profile')=='native_indexed_v2':
        from convest.native.common import recipe
        semantic['native_recipe']=recipe()
    version = digest({'task': semantic, 'data_server': settings['data_server'], 'training_server': settings['training_server'],
                      'protocol': 'gui-workflow-v1'})[:20]
    root = ROOT / 'runs' / task['id'] / version
    root.mkdir(parents=True, exist_ok=True)
    source = Path(task['source'])
    selected=policies(task)
    if not source.is_dir() or source.is_symlink():raise ValueError('输入目录不存在或为软链接')
    scoped=source_groups(task)
    groups=[g for g in scoped if selected[g]['convert']]
    routes = [{'robot': task['robot'], 'group': g, 'source': str(scoped[g]),
               'upload_raw':selected[g]['upload'],'delete_raw_after_upload':selected[g]['delete_raw']} for g in groups]
    for route in routes:
        if Path(route['source']).is_symlink(): raise ValueError('输入目录不可为软链接')
    cfg = {'schema_version': 1, 'state_root': str(root/'capture/state'), 'work_root': str(root/'capture/work'),
           'local_batch_root': str(root/'capture/batches'), 'remote_raw_root': task['raw_root'],
           'remote_dataset_root': task['lerobot_root'], 'delivery_mode': 'daily', 'batch_hours': 24,
           'delete_raw_after_upload': False, 'cleanup_intermediates': True,
           'group_policies':selected,'allow_archive_only':True,
           'poll_seconds': 5, 'stable_scans': 3, 'stable_seconds': 60, 'retry_seconds': 30,
           'max_attempts': 3, 'max_jobs_per_scan': 1, 'initial_history': {'mode': 'all' if task['include_existing'] else 'none'},
           'routes': routes,
           'route_targets': {f'{task["robot"]}-{g}': {'raw': str(Path(task['raw_root'])/g),
                           'dataset': str(Path(task['lerobot_root'])/g)} for g in groups}}
    if task.get('input_format','rosbag')=='mcap':cfg['input_format']='mcap'
    cfg['conversion_options']={**{key:task.get(key,True) for key in CONVERSION_OPTIONS}, **missing_policies(task)}
    file = root/'capture.yaml'
    if not file.exists(): file.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
    capture = load_capture(file)
    # Selection is runtime admission metadata for old ROSbag queues.
    for route in capture['routes']:route['input_format']=task.get('input_format','rosbag')
    # Naming is prospective metadata, not a new input/transfer queue. Existing
    # catalogued batches keep their own format; only newly opened batches opt in.
    # Prospective boundary upgrade: retain queue/store identities and existing sealed batches.
    capture['batch_group_size']=task.get('batch_group_size',100)
    for route in capture['routes']:
        route.update(batch_name_format='seal-mmdd-v1',batch_group_size=capture['batch_group_size'])
    training = {'group_policies':selected,'capture': capture, 'state_root': str(root/'training/state'), 'output_root': str(root/'training/datasets'),
                'poll_seconds': 5, 'retry_seconds': 30, 'workers': 2, 'cmax': 3.0, 'min_free_gib': 8,
                'training_target': settings['training_server'], 'destination_name_format': 'variant-short-v1'}
    training['fingerprint'] = digest({'capture': capture['fingerprint'], 'task': semantic,
                                      'training_target': settings['training_server'], 'protocol': 'gui-native-training-v1'})
    spec = {'root': str(root), 'capture_file': str(file), 'capture': capture, 'training': training,
            'training_delivery': delivery, 'task': task, 'data_server': settings['data_server'], 'training_server': settings['training_server']}
    if task.get('output_profile')=='native_indexed_v2':
        # No legacy converter or AdaTempo materializer may consume this queue.
        spec['task']={**task,'training_path_format':'configured-root-v1'}
        if delivery['mode']=='oss' and not task.get('materialize_training') and not Path(spec['task']['native_root']).is_relative_to(delivery['final_root']):raise ValueError('原生训练目录须位于OSS最终根目录')
    durable_json(root/'spec.json', spec)
    return root, spec
