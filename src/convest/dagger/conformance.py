"""Run the supplied validators without confusing integrity with certification.

Recorder evidence is bound to the exact episode snapshot. Missing evidence is
explicitly unverified; a supplied rejection/incomplete report cannot be ignored.
The current masked DAgger export is not a native_indexed_v2 publication.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

import yaml

from .common import digest, write_json
from .source import signature, read_info

OUTPUT_PROFILE = 'dagger_masked_30hz_v1'
TOOLS = Path(__file__).resolve().parents[3] / 'tools/conformance'


def integrity_evidence(episode, checked):
    info, _ = read_info(episode)
    return dict(schema='sharpa.dagger.source_integrity.v1', status='PASSED',
                episode_uid=info['episode_uid'], manifest_sha256=digest(Path(episode)/'manifest.json'),
                snapshot_sha256=signature(episode)[0], messages=checked['messages'],
                volumes=checked['volumes'], metadata_sha256=checked['metadata_sha256'])


def recorder_evidence(episode, root):
    key = digest(Path(episode)/'manifest.json')
    file = Path(root)/'conformance/episodes'/key/'binding.json'
    if not file.is_file():
        return dict(status='NOT_CHECKED', scope='recorder_conformance',
                    reason='未提供绑定当前原包的新版录制器核验报告；完整性通过不代表格式认证通过')
    binding = json.loads(file.read_text())
    report_file = file.parent/'report.json'
    if not report_file.is_file():
        raise ValueError('录制器核验报告不存在，请重新核验')
    if (binding.get('schema') != 'sharpa.dagger.recorder_evidence.v1'
            or binding.get('snapshot_sha256') != signature(episode)[0]
            or binding.get('report_sha256') != digest(report_file)):
        raise ValueError('录制器核验证据与当前原包不匹配，请重新核验')
    report = json.loads(report_file.read_text())
    result = report.get('verdict', {}).get('result')
    status = {'certified':'PASSED', 'rejected':'FAILED', 'incomplete':'INCOMPLETE'}.get(result)
    if status is None or binding.get('result') != result:
        raise ValueError('录制器核验报告结论无效')
    runs = [r for r in report.get('runs', []) if Path(r['episode_dir']).resolve() == Path(episode).resolve()]
    if not runs or not report.get('results') or report.get('partial_run'):
        raise ValueError('录制器核验报告缺少当前录制的完整运行证据')
    counted = [r for r in report['results'] if r.get('counts_toward_verdict')]
    if status == 'PASSED' and (not counted or any(r['status'] != 'pass' for r in counted)):
        raise ValueError('录制器核验报告结论与检查项冲突')
    return dict(status=status, scope='recorder_conformance', result=result,
                report_sha256=binding['report_sha256'], report=str(report_file),
                reasons=report['verdict'].get('reasons', []),
                approval='NOT_ASSERTED', output_profile=OUTPUT_PROFILE)


def recording_context(episode):
    """Narrow shared roots for content-addressed archival units, from real refs."""
    episode=Path(episode).resolve();info,_=read_info(episode)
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


def run_recorder(target, runs, root, out):
    """Use operator-supplied target/scenarios; never synthesize approval fields."""
    target, runs, out = Path(target).resolve(), Path(runs).resolve(), Path(out).resolve()
    if out.exists():
        raise ValueError('核验输出目录必须为新目录，避免读取旧报告')
    entries = yaml.safe_load(runs.read_text())['runs']
    sources = [Path(r['episode_dir']).resolve() for r in entries]
    if any(out == p or out.is_relative_to(p) or Path(root).resolve().is_relative_to(p) for p in sources):
        raise ValueError('核验报告必须写在原包目录外')
    before = {str(p):signature(p)[0] for p in sources}
    target_sha, runs_sha = digest(target), digest(runs)
    effective=[]
    for entry in entries:
        entry=dict(entry)
        for key,value in recording_context(entry['episode_dir']).items():
            entry.setdefault(key,value)
        effective.append(entry)
    out.mkdir(parents=True)
    effective_runs=out/'effective-runs.json'
    write_json(effective_runs,dict(runs=effective))
    command = [sys.executable, '-B', '-m', 'convest.recorder_audit', '--cache-profile', 'dagger',
               'check', '--target', str(target), '--runs', str(effective_runs), '--out', str(out)]
    result = subprocess.run(command, check=False)
    if result.returncode not in (0, 1, 2):
        raise ValueError('录制器核验未完成，请查看输入和依赖错误')
    report_file = out/'report.json'
    report = json.loads(report_file.read_text())
    verdict = report.get('verdict', {}).get('result')
    if verdict != {0:'certified', 1:'rejected', 2:'incomplete'}[result.returncode]:
        raise ValueError('核验退出码与报告结论冲突')
    if digest(target) != target_sha or digest(runs) != runs_sha or any(signature(p)[0] != before[str(p)] for p in sources):
        raise ValueError('核验期间原包或输入设置变化；不登记核验结果')
    for p in sources:
        dest = Path(root)/'conformance/episodes'/digest(p/'manifest.json')
        write_json(dest/'report.json', report)
        write_json(dest/'binding.json', dict(schema='sharpa.dagger.recorder_evidence.v1',
            snapshot_sha256=before[str(p)], report_sha256=digest(dest/'report.json'),
            target_sha256=target_sha, runs_sha256=runs_sha,
            effective_runs_sha256=digest(effective_runs),result=verdict))
    return result.returncode


def main():
    from .config import ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='kind', required=True)
    recorder = sub.add_parser('recorder')
    recorder.add_argument('--target', type=Path, required=True)
    recorder.add_argument('--runs', type=Path, required=True)
    recorder.add_argument('--out', type=Path, required=True)
    recorder.add_argument('--root', type=Path, default=ROOT)
    package = sub.add_parser('lerobot')
    package.add_argument('package', type=Path)
    package.add_argument('--profile', choices=('legacy','native_indexed_v2'), required=True)
    package.add_argument('--report', type=Path, required=True)
    package.add_argument('--archive', type=Path, action='append', default=[])
    args = parser.parse_args()
    if not TOOLS.is_dir():
        parser.error('缺少随仓库提供的tools/conformance，请从完整工程checkout运行核验入口')
    if args.kind == 'recorder':
        return run_recorder(args.target, args.runs, args.root, args.out)
    if (args.report.exists() or args.report.resolve().is_relative_to(args.package.resolve())
            or any(args.report.resolve().is_relative_to(p.resolve()) for p in args.archive)):
        parser.error('报告须使用原包及成品目录外的新路径')
    protocol_file = args.package/'meta/platform_protocol.json'
    protocol = json.loads(protocol_file.read_text()) if protocol_file.is_file() else {}
    if (str(protocol.get('schema','')).startswith('sharpa.dagger.')
            or protocol.get('schema') == 'dagger-batch-v1'
            or protocol.get('output_profile') == OUTPUT_PROFILE):
        write_json(args.report, dict(result='UNSUPPORTED_PROFILE', output_profile=OUTPUT_PROFILE,
            requested_profile=args.profile, reason='当前为30Hz带动作掩码的DAgger专用输出，不能宣称通过通用发布包认证'))
        return 2
    cmd = [sys.executable, '-B', str(TOOLS/'lerobot-conformance/scripts/check_lerobot.py'),
           str(args.package), '--profile', args.profile, '--report', str(args.report)]
    for archive in args.archive:
        cmd += ['--archive', str(archive)]
    package_root=args.package.resolve()
    if args.report.resolve().is_relative_to(package_root) or any(args.report.resolve().is_relative_to(p.resolve()) for p in args.archive):
        parser.error('核验报告必须写在成品和母版目录外')
    if args.report.exists():
        parser.error('核验报告已存在，请使用新路径，避免混淆旧结果')
    return subprocess.run(cmd, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
