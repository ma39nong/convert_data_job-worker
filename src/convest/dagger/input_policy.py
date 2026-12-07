"""DAgger-only admission. Raw labels/reports remain unchanged, never certified by waiver."""
import json
from copy import deepcopy
from pathlib import Path

from convest.config import digest as object_digest
from convest.mcap_input import integrity as check_integrity
from .common import digest

from .verification_cache import verified,source_dependencies,manifest,remember_file_digest

POLICY = 'dagger-folder-v1'
OUTCOME_FIELDS = {'task_result', 'end_reason'}
REQUIRED_FIELDS = ('schema_version', 'episode_id', 'episode_uid', 'session_id',
                   'recording_id', 'task_id', 'task_description', 'source_type',
                   'source_id', 'start_time_ns', 'end_time_ns')
STRICT_PROFILE = 'recorder_complete_v1'
RGB_JOINT_PROFILE = 'historical_rgb_joint_v1'
RGB_TRAINING_PROFILE = 'rgb_joint_v1'
OPTIONAL_DEPTH_CHECKS = frozenset(('DP-001', 'DP-002', 'DP-003'))


def optional_empty_topic(topic):
    """Only absent historical auxiliary streams; RGB/joints/ownership never optional."""
    return (topic in ('/recording/dispatch','/devices/rig/state/dispatch_joints')
            or topic.startswith('/recording/tactile/')
            or '/tactile/' in topic and topic.startswith('/devices/sharpa_')
            or topic.startswith('/devices/cam') and ('/cameras/depth/depth/' in topic
                or topic.endswith('/cameras/color/color/camera_info')))


HISTORICAL_DEBUG_TOPICS=frozenset(('/dagger/frame','/teleop/arm_commands','/teleop/validated_arm_commands'))


def folder_group(source):
    group = Path(source).parent.name
    if group not in ('A', 'B', 'C', 'D'):
        raise ValueError('DAgger 原包必须位于实际 A/B/C/D 文件夹中')
    return group


def lifecycle(source):
    """Use the actual window, retaining historical completion/failure labels as evidence."""
    source = Path(source)
    folder_group(source)
    info = json.loads((source/'episode.json').read_text())
    start, end = info.get('start_time_ns'), info.get('end_time_ns')
    if not info.get('episode_uid') or type(start) is not int or type(end) is not int or not 0 < start < end:
        raise ValueError('DAgger 原包缺少 UID 或有效采集起止时间')
    manifest = json.loads((source/'manifest.json').read_text())
    state_file = source/'collection_state.json'
    original = json.loads(state_file.read_text()) if state_file.exists() else None
    return dict(admission_policy=POLICY, source_recording_id=info['episode_uid'],
                original_manifest_status=manifest.get('status'), original_collection_state=original,
                validation_report=dict(source_effective_start_time_ns=start, source_effective_end_time_ns=end))


@verified('dagger-input-v1',dependencies=source_dependencies,bind_path=True)
def integrity(source, progress=None):
    from convest.mcap_input import assets
    from .common import digest
    return check_integrity(source, progress, lifecycle_reader=lifecycle,hash_reader=digest,
        asset_reader=lambda path:assets(path,hash_reader=digest,manifest_reader=manifest),
        single_pass=True,hash_writer=remember_file_digest)


def required_training_streams(source):
    """Historical auxiliary omissions never waive any model input or ownership."""
    from convest.mcap_input import metadata
    from .source import camera_topics
    from .protocol import GROUPS, output_topic
    meta,_=metadata(source)
    counts={r['topic_metadata']['name']:r['message_count'] for r in meta['topics_with_message_count']}
    cameras,_=camera_topics(source)
    required=set(cameras.values())|{'/devices/rig/action/ownership'}
    for group in GROUPS:
        topic=output_topic(group);required.update((topic,topic.replace('/action/command','/state/joints')))
    missing=sorted(t for t in required if not counts.get(t))
    if missing:raise ValueError('缺少RGB/58维状态动作/控制归属必需数据流：'+', '.join(missing))
    if not counts.get('/recording/control_context') and not (Path(source)/'events.jsonl').is_file():
        raise ValueError('缺少控制模式记录，不能仅凭归属猜测接管')


def recorder_admission(report, info, *, self_contained, profile=STRICT_PROFILE):
    """Evaluate the original report against the explicitly selected input contract.

    ST-002 short-circuits on missing labels, so explicitly check its remaining
    requirements too. Partial runs and mandatory indeterminate checks still block.
    Only rgb_joint_v1 separates dedicated depth checks from RGB training admission.
    """
    if profile not in (STRICT_PROFILE,RGB_JOINT_PROFILE,RGB_TRAINING_PROFILE):raise ValueError('未知DAgger准入配置')
    results=('certified','rejected','incomplete') if profile==RGB_TRAINING_PROFILE else ('certified','rejected')
    if report.get('partial_run') or report.get('verdict', {}).get('result') not in results:
        raise ValueError('录制端完整核验尚未完成')
    if any(report['verdict'].get(k) for k in ('missing_scenarios', 'unchecked_runs', 'unwaived_scenarios')):
        raise ValueError('录制端报告缺少完整场景证据')
    counted = [r for r in report.get('results', []) if r.get('counts_toward_verdict')]
    if not {'ST-002', 'ST-003'} <= {r['check_id'] for r in counted}:
        raise ValueError('录制端报告缺少完整检查项')
    ignored = []
    for row in counted:
        if row['status'] == 'pass':
            continue
        code, evidence = row['check_id'], row.get('evidence', {})
        allowed = row['status'] == 'fail' and code == 'ST-003' and evidence.get('expected') == 'complete'
        if row['status'] == 'fail' and code == 'ST-002':
            fields = set(evidence.get('missing', [])) | set(evidence.get('empty', []))
            allowed = (bool(fields) and fields <= OUTCOME_FIELDS or
                       row.get('message') == 'task_result 取值非法')
            recorder = info.get('recorder')
            allowed = allowed and all(info.get(k) not in (None, '') for k in REQUIRED_FIELDS)
            allowed = allowed and isinstance(recorder, dict) and all(
                isinstance(recorder.get(k), str) and recorder[k].strip() for k in ('name', 'version', 'commit'))
            if not self_contained:
                refs = info.get('assets') or {}
                allowed = allowed and all(refs.get(k) for k in ('model_ref', 'calibration_ref', 'devices_ref', 'config_ref'))
        if profile==RGB_TRAINING_PROFILE and code in OPTIONAL_DEPTH_CHECKS and row['status'] in ('fail','indeterminate'):
            # The original recorder result is retained. Depth is not an input
            # to this training contract, so its dedicated checks cannot certify
            # or reject RGB/joint training. All shared/required checks still run.
            allowed=True
        elif profile in (RGB_JOINT_PROFILE,RGB_TRAINING_PROFILE) and row['status']=='fail':
            if code=='DP-001':
                problems=evidence.get('problems',{})
                coverage=evidence.get('coverage',{})
                healthy=isinstance(coverage,dict) and all(
                    optional_empty_topic(topic) and isinstance(counts,dict)
                    and set(counts)=={'frames','decoded'}
                    and type(counts['frames'])is int and counts['frames']>0
                    and type(counts['decoded'])is int and counts['decoded']==counts['frames']
                    for topic,counts in coverage.items())
                allowed=bool(problems) and healthy and all(
                    optional_empty_topic(topic) and problem=={'issue':'启用的整数深度通道没有消息'}
                    for topic,problem in problems.items())
            elif code=='MD-001':
                topics=evidence.get('empty_topics',[])
                extras=evidence.get('undeclared_topics',[])
                allowed=bool(topics or extras) and all(t in HISTORICAL_DEBUG_TOPICS for t in extras) and all(optional_empty_topic(t)for t in topics)
        if not allowed:
            raise ValueError('DAgger 录制端实质检查未通过：'+code)
        ignored.append(code)
    if (report['verdict']['result'] == 'certified') != (not ignored):
        raise ValueError('录制端报告结论与检查项不一致')
    result=dict(policy=POLICY, status='PASSED', original_result=report['verdict']['result'],
                ignored_label_checks=ignored, source_metadata_digest=object_digest(info),
                self_contained=self_contained, format_certification='NOT_ASSERTED')
    if profile!=STRICT_PROFILE:result['admission_profile']=profile
    if profile==RGB_TRAINING_PROFILE:
        depth=[{k:deepcopy(row[k])for k in ('check_id','status','message','evidence')if k in row}
               for row in report.get('results',[])if row['check_id'] in OPTIONAL_DEPTH_CHECKS]
        missing={topic:None for row in depth for topic,problem in row.get('evidence',{}).get('problems',{}).items()
                 if problem=={'issue':'启用的整数深度通道没有消息'}}
        result['training_input_contract']=dict(required=['rgb','joint_state','joint_action','control'],depth=False)
        result['optional_modalities']=dict(depth=dict(used_for_training=False,missing_streams=missing,checks=depth))
    return result


def admission_file(report_file, source, *, profile=STRICT_PROFILE):
    source = Path(source)
    report = json.loads(Path(report_file).read_text())
    runs = report.get('runs', [])
    if len(runs) != 1 or Path(runs[0]['episode_dir']).resolve() != source.resolve():
        raise ValueError('DAgger 准入必须绑定当前单条原包')
    result = recorder_admission(report, json.loads((source/'episode.json').read_text()),
        self_contained=(source/'devices.yaml').is_file() and (source/'configs').is_dir(),profile=profile)
    return dict(result, report_sha256=digest(report_file), effective_group=folder_group(source))


def verify_admission(accepted, report_file, info, group):
    """Re-evaluate acceptance without requiring the original server to be mounted."""
    report = json.loads(Path(report_file).read_text())
    runs = report.get('runs', [])
    if len(runs) != 1 or group != folder_group(runs[0]['episode_dir']):
        raise ValueError('DAgger 准入报告分类与来源不一致')
    expected = recorder_admission(report, info, self_contained=accepted['self_contained'],
                                 profile=accepted.get('admission_profile',STRICT_PROFILE))
    if (any(accepted.get(k) != v for k, v in expected.items())
            or accepted.get('report_sha256') != digest(report_file)
            or accepted.get('effective_group') != group):
        raise ValueError('DAgger 准入证据与原始报告不一致')
