"""Explicit compatibility corrections for the supplied native-format checker.

The user's ZIP and its extracted scripts remain unchanged. A temporary checker
copy fixes only recorded serial aliases and nearest-frame search at child edges.
Both changes, source hashes, and the original specification hash are recorded
beside the result. This is NOT an unmodified upstream certification result.
"""
import argparse
import difflib
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from .common import digest, write_json
from .conformance import TOOLS
from .source import signature


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError('Upstream checker changed: review compatibility correction again')
    return text.replace(before, after, 1)


def corrected_sources():
    root = TOOLS / 'lerobot-conformance' / 'scripts'
    originals = {name: (root / name).read_text() for name in ('archive.py', 'indexed.py')}
    archive = replace_once(originals['archive.py'],
        '        camera_id = ch.get("sensor_id") or ch.get("camera_id")',
        '        from convest.dagger.native_identity import camera_identity\n'
        '        identity = camera_identity(ch)\n'
        '        camera_id = identity["camera_id"]')
    archive = replace_once(archive,
        '            if expected and ch.get(field) is not None:\n'
        '                require(ch[field] == expected, f"来源相机 {field} 不符")',
        '            actual = identity["serial"] if field == "serial" else ch.get(field)\n'
        '            if expected and actual is not None:\n'
        '                require(actual == expected, f"来源相机 {field} 不符")')
    indexed = replace_once(originals['indexed.py'],
        '    left, right = bisect_left(times, lo), bisect_left(times, hi)\n'
        '    require(left < right and lo <= captures[0] <= captures[-1] < hi, "子段有效时间范围错误")',
        '    # Child bounds constrain reference rows, not full source media.\n'
        '    # Keep the original nearest/tie/half-period and source identity checks.\n'
        '    left, right = 0, len(times)\n'
        '    require(left < right and lo <= captures[0] <= captures[-1] < hi, "子段有效时间范围错误")')
    changed = {'archive.py': archive, 'indexed.py': indexed}
    return originals, changed


def provenance():
    originals, changed = corrected_sources()
    return dict(
        variant='convest_native_compat_v1', unmodified_upstream=False,
        packaged_contract_sha256=digest(TOOLS/'lerobot-conformance/references/published-contract.md'),
        changes=[dict(path=name,
                      upstream_sha256=hashlib.sha256(originals[name].encode()).hexdigest(),
                      corrected_sha256=hashlib.sha256(value.encode()).hexdigest(),
                      diff=''.join(difflib.unified_diff(originals[name].splitlines(True),
                          value.splitlines(True), fromfile='upstream/'+name,
                          tofile='convest-compat/'+name))) for name, value in changed.items()],
        identity_helper_sha256=digest(Path(__file__).with_name('native_identity.py')),
        unchanged_rules='same source UID/camera/media segment, timestamps, tie-to-earlier, half-period tolerance, PTS/IDR, hashes, CDR payloads and statistics')


def run(package, archives, report, *, phase='staging', merged=False, codec_report=None, codec_binding=None):
    package, report = Path(package).resolve(), Path(report).resolve()
    archives = [Path(p).resolve() for p in archives]
    if (report.exists() or report.is_relative_to(package)
            or any(report.is_relative_to(p) for p in archives)):
        raise ValueError('Use a new report outside the dataset and raw archives')
    if merged:
        if phase != 'staging' or not codec_report or not codec_binding:
            raise ValueError('Merged audit requires staging codec report and binding')
        target = Path(codec_report).resolve()
        if target.exists() or target == report or any(target.is_relative_to(p) for p in [package, *archives]):
            raise ValueError('Use a new codec report outside datasets and archives')
    details = provenance()
    details['bundle_provenance'] = json.loads((TOOLS/'provenance.json').read_text())
    details['archives'] = [dict(path=str(p), manifest_sha256=digest(p/'manifest.json'),
                                snapshot_sha256=signature(p)[0]) for p in archives]
    import av
    details['runtime'] = dict(python=sys.version, pyav=av.__version__)
    manifest = package/'meta/platform_manifest.json'
    details['input_manifest_sha256'] = digest(manifest)
    details['dataset_fingerprint'] = json.loads(manifest.read_text())['dataset_fingerprint']
    _, changes = corrected_sources()
    with tempfile.TemporaryDirectory(prefix='native-checker-compat-') as scratch:
        scripts = Path(scratch)/'scripts'
        shutil.copytree(TOOLS/'lerobot-conformance/scripts', scripts,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        for name, value in changes.items():
            (scripts/name).write_text(value)
        command = [sys.executable, '-B', str(scripts/'check_lerobot.py'), str(package),
                   '--profile', 'native_indexed_v2', '--phase', phase, '--report', str(report)]
        if merged:
            command = [sys.executable, '-B', '-m', 'convest.dagger.native_audit_session',
                       '--scripts', str(scripts), '--package', str(package), '--report', str(report),
                       '--codec-report', str(codec_report), '--codec-binding', str(codec_binding)]
        for archive in archives:
            command += ['--archive', str(archive)]
        result = subprocess.run(command, check=False)
    if merged and report.is_file():
        measured = json.loads(report.read_text())
        if measured.get('audited_input_manifest_sha256') != details['input_manifest_sha256']:
            raise ValueError('Merged audit input binding mismatch')
        details['audited_input_manifest_sha256'] = details['input_manifest_sha256']
        details['input_manifest_sha256'] = digest(manifest)
        details['dataset_fingerprint'] = json.loads(manifest.read_text())['dataset_fingerprint']
        details['full_audits'] = measured['full_audits']
        details['metadata_refreshes'] = measured['metadata_refreshes']
        details['session_helper_sha256'] = digest(Path(__file__).with_name('native_audit_session.py'))
    if digest(manifest) != details['input_manifest_sha256']:
        raise ValueError('Dataset changed during verification')
    for entry in details['archives']:
        path = Path(entry['path'])
        if (digest(path/'manifest.json') != entry['manifest_sha256']
                or signature(path)[0] != entry['snapshot_sha256']):
            raise ValueError('Raw archive changed during verification')
    details['exit_code'] = result.returncode
    if report.is_file():
        findings = json.loads(report.read_text())
        details['upstream_declared_spec_sha256'] = findings.get('spec_sha256')
        findings['validator_variant'] = details['variant']
        findings['unmodified_upstream'] = False
        findings['compatibility_provenance'] = report.with_suffix('.provenance.json').name
        write_json(report, findings)
        details['report_sha256'] = digest(report)
    write_json(report.with_suffix('.provenance.json'), details)
    return result.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    parser.add_argument('--archive', type=Path, action='append', required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--merged', action='store_true')
    parser.add_argument('--codec-report', type=Path,
                        help='Record measured codec results from a completed baseline audit')
    parser.add_argument('--codec-binding', type=Path,
                        help='Unchanged input manifest binding for --codec-report')
    args = parser.parse_args()
    if bool(args.codec_report) != bool(args.codec_binding):
        parser.error('--codec-report and --codec-binding must be supplied together')
    if (args.report.exists() or args.report.resolve().is_relative_to(args.package.resolve())
            or any(args.report.resolve().is_relative_to(p.resolve()) for p in args.archive)):
        parser.error('Use a new report outside the dataset and raw archives')
    if args.codec_report and not args.merged:
        from .native_codec_evidence import record
        record(args.package, args.codec_report, args.codec_binding)
    raise SystemExit(run(args.package, args.archive, args.report, merged=args.merged,
                         codec_report=args.codec_report, codec_binding=args.codec_binding))
