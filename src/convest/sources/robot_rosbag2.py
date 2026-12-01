"""Wuji/Sharpa named streams, actual teleop status and lossless sensor arrays."""
import numpy as np
from .gello_rosbag2 import (
    Bag as BaseBag, Series, discover, joint_values, snapshot, timestamp_policy,
    STATUS_MESSAGE_TYPES,
)

FINGERS = ('thumb', 'index', 'middle', 'ring', 'pinky')


CONVERSION_DEFAULTS = {'convert_head_depth': True, 'convert_wrist_depth': False, 'convert_hand_tactile': True}


MISSING_POLICIES = ('head_depth_missing_policy', 'wrist_depth_missing_policy', 'hand_tactile_missing_policy')


def missing_policies(config=None):
    result={key:(config or {}).get(key,'error') for key in MISSING_POLICIES}
    if any(v not in ('skip','error') for v in result.values()):
        raise ValueError('Missing modality policy must be skip or error')
    return result


def policy_key(spec):
    return ('hand_tactile' if spec['kind']!='depth' else
            'head_depth' if spec['topic'].startswith('/cam0/') else 'wrist_depth')+'_missing_policy'


def availability_enabled(config):
    return 'skip' in missing_policies(config).values()


def missing_modality(topic,config=None,spec=None):
    from convest.quality import RecordingRejected
    if spec is not None and policy_key(spec) not in (config or {}):
        return ValueError('Missing required modality: '+topic)  # Legacy CLI readiness keeps its retry contract.
    return RecordingRejected('Missing required modality / 缺少已勾选模态，整条 episode 不转换: '+topic,
                             {'policy':'missing_modality','missing_topics':[topic]})


def zero_shape(bag,key,spec,config):
    # Explicit configured/device geometry wins. Never derive depth size from RGB.
    import yaml
    meta=yaml.safe_load((bag.path/'metadata.yaml').read_text())['rosbag2_bagfile_information']
    shape=(config or {}).get('zero_fill_shapes',{}).get(key) or meta.get('convest_sensor_shapes',{}).get(spec['topic'])
    if shape is None and spec['kind']=='wrench':shape=[6]  # WrenchStamped contract.
    if shape is None and spec['kind']=='deformation':shape=[240,240]  # Sharpa DEFORM export profile.
    if shape is None and spec['kind']=='depth':
        topic=spec['topic'].replace('image_raw','camera_info')
        sizes={(int(m.height),int(m.width)) for _,m in bag.records(topic)} if topic in bag.topics else set()
        if len(sizes)==1:shape=list(sizes.pop())
    rank=1 if spec['kind']=='wrench' else 2
    if not isinstance(shape,(list,tuple)) or len(shape)!=rank or any(type(n) is not int or n<=0 or n>8192 for n in shape):
        from convest.quality import RecordingRejected
        raise RecordingRejected('缺失模态无法确定补零尺寸: '+key,
                                {'policy':'missing_modality','failure':'unknown_zero_shape','missing_topics':[spec['topic']]})
    if spec['kind']=='wrench' and list(shape)!=[6]:raise ValueError('Invalid wrench zero shape')
    return tuple(shape)


def conversion_options(config=None):
    config=config or {}
    missing_policies(config)
    result={key:config.get(key,default) for key,default in CONVERSION_DEFAULTS.items()}
    if any(type(v) is not bool for v in result.values()):raise ValueError('Conversion modality switches must be booleans')
    return result


def modalities(robot,config=None):
    options=conversion_options(config);result={}
    cameras=(['cam0'] if options['convert_head_depth'] else [])+(['cam1','cam2'] if options['convert_wrist_depth'] else [])
    for camera in cameras:
        result['observation.depths.'+camera] = {
            'topic': '/'+camera+'/depth/image_raw', 'kind': 'depth', 'dtype': 'uint16',
            'units': 'raw recorded units; no scale inferred'}
    if robot == 'sharpa' and options['convert_hand_tactile']:
        for side in ('left', 'right'):
            for finger in FINGERS:
                for kind, dtype in [('deformation', 'uint8'), ('wrench', 'float64')]:
                    result[f'observation.tactile.{side}.{finger}.{kind}'] = {
                        'topic': f'/sharpa/{side}/tactile/{finger}/{kind}',
                        'kind': kind, 'dtype': dtype,
                        'units': ('raw mono8 sensor values' if kind == 'deformation' else
                                  'recorded force xyz, torque xyz; calibration not inferred')}
    return result


class Bag(BaseBag):
    def raw_image(self, reference, kind):
        if isinstance(reference,np.ndarray):return reference
        db, row = reference
        payload = db.execute('SELECT data FROM messages WHERE id=?', (row,)).fetchone()[0]
        msg = self.store.deserialize_cdr(payload, 'sensor_msgs/msg/Image')
        encoding, dtype = ('16uc1', np.dtype('u2')) if kind == 'depth' else ('mono8', np.dtype('u1'))
        if msg.encoding.lower() != encoding:
            raise ValueError(f'Expected {encoding}, received {msg.encoding}')
        width_bytes = msg.width * dtype.itemsize
        if msg.step < width_bytes or len(msg.data) != msg.height * msg.step:
            raise ValueError('Invalid image stride/data size')
        rows = np.asarray(msg.data, dtype=np.uint8).reshape(msg.height, msg.step)
        wire_dtype = dtype.newbyteorder('>' if msg.is_bigendian else '<')
        return np.frombuffer(rows[:, :width_bytes].copy(), dtype=wire_dtype).reshape(
            msg.height, msg.width).astype(dtype, copy=False)


def read_streams(bag, contract,config=None):
    topics, names = contract['topics'], contract['source_joint_names']
    robot = 'sharpa' if 'measured_left_hand' in names else 'wuji'
    streams = {}
    def records(key, image=False):
        spec = topics[key]
        if spec['topic'] not in bag.topics:
            raise ValueError(f'Missing required {robot} topic: {spec["topic"]}')
        if any(kind != spec['type'] for _, _, kind in bag.topics[spec['topic']]):
            raise ValueError(f'Unexpected message type: {spec["topic"]}')
        return bag.records(spec['topic'], image=image, include_receive=True)
    for side in ('left', 'right'):
        for part in ('arm', 'hand'):
            key = (f'measured_{side}_{part}' if part == 'arm' or robot == 'sharpa' else f'{side}_hand')
            streams[f'state.{side}_{part}'] = Series.build([
                (t, joint_values(m, names[key], ['position', 'velocity']), received)
                for t, m, received in records(f'{side}_{part}_state')])
        key = f'command_{side}_hand' if robot == 'sharpa' else f'{side}_hand'
        streams[f'action.{side}_hand'] = Series.build([
            (t, joint_values(m, names[key], ['position']), received)
            for t, m, received in records(f'{side}_hand_action')])
    actions = {s: [] for s in ('left', 'right')}
    statuses = {s: [] for s in actions}
    for t, msg, received in records('validated_arm_action'):
        for side in actions:
            value = joint_values(msg, names[f'validated_{side}_arm'], ['position'], allow_absent=True)
            if value is not None:
                actions[side].append((t, value, received))
    for t, msg, received in records('arm_command_status'):
        for side in statuses:
            statuses[side].append((t, (side in msg.accepted_sides, not bool(msg.faults)), received))
    for side in actions:
        streams[f'action.{side}_arm'] = Series.build(actions[side])
        streams[f'status.{side}_arm'] = Series.build(statuses[side])
    if robot == 'wuji':
        hands = {s: [] for s in actions}
        for t, msg, received in records('hand_telemetry_status'):
            if msg.side not in hands:
                raise ValueError(f'Unknown telemetry side: {msg.side}')
            good = msg.state_valid and (not msg.engaged or msg.command_valid)
            hands[msg.side].append((t, (bool(msg.engaged), bool(good)), received))
        for side in hands:
            streams[f'status.{side}_hand'] = Series.build(hands[side])
    for camera in ('cam0', 'cam1', 'cam2'):
        streams[camera] = Series.build(list(records(camera, image=True)))
    for key, spec in modalities(robot,config).items():
        expected = 'geometry_msgs/msg/WrenchStamped' if spec['kind'] == 'wrench' else 'sensor_msgs/msg/Image'
        if spec['topic'] in bag.topics and any(t != expected for _, _, t in bag.topics[spec['topic']]):
            raise ValueError(f'Incorrect modality type: {spec["topic"]}')
        # An absent/zero-message stream is different from an existing stream with gaps.
        present=spec['topic'] in bag.topics and next(iter(bag.records(spec['topic'],image=spec['kind']!='wrench')),None) is not None
        if not present:
            if bag.compact_time_map and spec['topic'] in bag.topics:
                import yaml
                meta=yaml.safe_load((bag.path/'metadata.yaml').read_text())['rosbag2_bagfile_information']
                if meta.get('convest_original_message_counts',{}).get(spec['topic'],1)>0:
                    raise ValueError('Recorded modality has no retained samples after cleaning: '+spec['topic'])
            if missing_policies(config)[policy_key(spec)]=='error':raise missing_modality(spec['topic'],config,spec)
            zero=np.zeros(zero_shape(bag,key,spec,config),dtype=spec['dtype'])
            series=Series.build([(0,zero,0)]);series.not_collected=True
            streams[key]=series
            continue
        if spec['kind'] == 'wrench':
            samples = []
            for t, msg, received in bag.records(spec['topic'], include_receive=True):
                w = msg.wrench
                values = np.array([w.force.x, w.force.y, w.force.z, w.torque.x, w.torque.y, w.torque.z], dtype=np.float64)
                if not np.isfinite(values).all():
                    raise ValueError(f'Nonfinite wrench: {spec["topic"]}')
                samples.append((t, values, received))
        else:
            samples = list(bag.records(spec['topic'], image=True, include_receive=True))
        streams[key] = Series.build(samples)
    return streams
