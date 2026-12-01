"""Match real dual-arm state frames and trim recordings with the shared detector."""
from contextlib import ExitStack
from pathlib import Path
import numpy as np
from .bag import Bag,connect,decode_joint
from .idle_detection import ALGORITHM_VERSION,IdleConfig,detect_runs,default_config,inspect_streams


def read_arm(bag, topic, expected_joints=7):
    if topic not in bag.topics or bag.topics[topic]['type'] != 'sensor_msgs/msg/JointState':
        raise ValueError(f'缺少双臂实测 JointState 话题：{topic}')
    rows = []
    names = None
    with ExitStack() as stack:
        dbs = [stack.enter_context(connect(p)) for p in bag.files]
        for stamp, fi, ident in bag.refs[topic]:
            msg = decode_joint(dbs[fi].execute('SELECT data FROM messages WHERE id=?', (ident,)).fetchone()[0])
            current = msg['names']
            if len(current) != expected_joints or len(set(current)) != expected_joints or len(msg['position']) != expected_joints:
                raise ValueError(f'{topic} 需要恰好 {expected_joints} 个有名称的机械臂关节')
            names = sorted(current) if names is None else names
            if set(current) != set(names):
                raise ValueError(f'{topic} 关节名称发生变化')
            values = np.array([msg['position'][current.index(n)] for n in names])
            # Non-finite samples become barriers, rather than being skipped.
            rows.append((stamp, values))
    if len(rows) < 2:
        raise ValueError(f'{topic} 至少需要两帧状态')
    # Equal record timestamps retain the last received message.
    unique = dict(rows)
    ts = np.array(list(unique), dtype=np.int64)
    q = np.array(list(unique.values()))
    if len(ts) < 2:
        raise ValueError(f'{topic} 至少需要两个不同时间戳')
    return ts, q, names


def inspect_bag(bag: Bag, config=None):
    config=default_config() if config is None else config
    arms=[read_arm(bag,t) for t in (config.left_topic,config.right_topic)]
    report=inspect_streams(arms,bag.start,config)
    bag.check_unchanged()
    return report


def trim_bag(source, output, config=None, custom_dir=None, progress=lambda **kw: None, *, image_time_basis='capture', mcap_contract=None, mcap_schema_dir=None, mcap_conversion_config=None):
    from convest.mcap_input import is_mcap,processing_view,assets,check_assets
    if is_mcap(source):
        if mcap_contract is None or mcap_schema_dir is None:
            raise ValueError('MCAP清洗需要明确机型转换配置，请从工作流UI启动')
        shared=assets(source)
        with processing_view(source,mcap_contract,mcap_schema_dir,mcap_conversion_config) as view:
            report=trim_bag(view,output,config,custom_dir,progress,image_time_basis=image_time_basis)
        check_assets(shared)
        import json
        target=Path(output)/'trim_report.json'
        saved=json.loads(target.read_text());saved.update(source=str(Path(source).resolve()),input_storage='mcap',processing_view='decoded_sqlite_compatibility_v1')
        from convest.ingest.batches import durable_json
        durable_json(target,saved)
        return saved
    bag = Bag(source, custom_dir)
    if (bag.root/'trim_report.json').exists():
        raise ValueError('输入已经裁剪；请使用原始 bag，避免重复压缩及来源映射歧义')
    report = inspect_bag(bag, config)
    return bag.export(report['ranges_seconds'], Path(output), progress=progress, detection=report,
                      image_time_basis=image_time_basis)
