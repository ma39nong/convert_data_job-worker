"""One measured native audit, followed only by attestation metadata checks."""
import argparse
import copy
import json
from pathlib import Path
import sys

from .common import digest, write_json
from .native_codec_evidence import record
from .verification_cache import tree_snapshot, _settle


CHANGED = {'processing/codec_compliance.json', 'meta/platform_protocol.json',
           'meta/platform_manifest.json'}


def stable_payload(root):
    snapshot, settled = _settle(lambda: tree_snapshot(root),
        lambda rows: [row[1][4] for row in (rows or []) if row[1] != 'directory'])
    if snapshot is None or not settled:
        raise ValueError('Audit requires a stable regular-file package')
    return [entry for entry in snapshot if entry[0] not in CHANGED
            and entry[1] != 'directory']


def refresh(checker, audit, codec_report, binding):
    """Attest measured codecs without re-running media, mapping or source checks."""
    root = audit.root
    protocol = checker.json_file(root/'meta/platform_protocol.json')
    pending = audit.rules.get('protocol.evidence', {})
    if protocol['config_compliance']['status'] != 'not_evaluated':
        raise ValueError('Expected freshly exported pending codec evidence')
    if pending.get('counts') != {'unverified': 1}:
        raise ValueError('Unexpected protocol evidence result')
    # A real failed/unverified rule must never disappear through attestation.
    for name, rule in audit.rules.items():
        if name != 'protocol.evidence' and any(
                count for status, count in rule['counts'].items() if status != 'pass'):
            raise ValueError('Native audit not fully verified: '+name)
    before = stable_payload(root)
    record(root, codec_report, binding)
    expected = copy.deepcopy(protocol)
    expected['config_compliance'].update(status='passed', evidence_ref='processing/codec_compliance.json')
    expected['integrity']['codec_report'] = 'processing/codec_compliance.json'
    for video in expected['video'].values():
        video['publication']['color_validation'] = 'passed'
    current = checker.json_file(root/'meta/platform_protocol.json')
    if current != expected or stable_payload(root) != before:
        raise ValueError('Codec attestation changed audited content')
    for name in list(audit.rules):
        if name in ('protocol.evidence', 'protocol.evidence_ref', 'protocol.semantics') or name.startswith('manifest.'):
            del audit.rules[name]
    audit.snapshot = checker.take_snapshot(root)
    info = checker.json_file(root/'meta/info.json')
    with audit.section('protocol.evidence', 'meta/platform_protocol.json'):
        checker.evidence_refs(audit, current)
    with audit.section('protocol.semantics', 'platform_protocol.json'):
        checker.semantics(audit, current, info['features'], True)
    with audit.section('manifest.present', 'meta/platform_manifest.json'):
        checker.manifest(audit, audit.snapshot, info, True, False)
    if audit.snapshot != checker.take_snapshot(root):
        raise ValueError('Package changed during metadata refresh')


def run(scripts, package, archives, report, codec_report, binding):
    sys.path.insert(0, str(scripts))
    import package as package_checks
    # Same SHA-256 check, reused only while the complete file identity is stable.
    package_checks.sha = digest
    import check_lerobot as checker
    audit = checker.Audit(package)
    original_manifest = digest(audit.root/'meta/platform_manifest.json')
    try:
        with audit.section('package.read', audit.root):
            checker.audit_package(audit, 'native_indexed_v2', 'staging', archives)
    except Exception as exc:
        audit.record('tool.runtime', 'unverified', audit.root, f'{type(exc).__name__}: {exc}')
    # Finalize independent remux checks before codec evidence is evaluated.
    post_conversion = audit.remux.finish(audit)
    write_json(codec_report, {**audit.report(), 'validator_variant': 'convest_native_compat_v1',
                              'unmodified_upstream': False})
    try:
        refresh(checker, audit, codec_report, binding)
    except Exception as exc:
        audit.record('codec.attestation', 'fail', audit.root, f'{type(exc).__name__}: {exc}')
    result = audit.report()
    result.update(post_conversion=post_conversion, phase='staging', split_evaluated=False,
        quality_thresholds='not_evaluated',
        scope='LeRobot 发布包静态检查及所传母版、划分计划的交叉核验',
        external_checks=['生产加载器及 GUI 的实际行为', '录制器设备语义与标定、外部审批',
                         '发布顺序、训练 norm 及跨包划分计划的外部完整性'],
        audited_input_manifest_sha256=original_manifest, full_audits=1,
        metadata_refreshes=int('codec.attestation' not in audit.rules))
    write_json(report, result)
    return {'pass': 0, 'fail': 1, 'unverified': 2}[result['result']]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('scripts', 'package', 'report', 'codec-report', 'codec-binding'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--archive', type=Path, action='append', default=[])
    args = parser.parse_args()
    raise SystemExit(run(args.scripts, args.package, args.archive, args.report,
                         args.codec_report, args.codec_binding))
