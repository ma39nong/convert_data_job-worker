"""Measured audit equivalence and attestation isolation."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from convest.dagger.common import digest, write_json
from convest.dagger.conformance import TOOLS
from convest.dagger.native import export
from convest.dagger.native_audit import run
from convest.dagger.native_codec_evidence import record


def mother(tmp_path):
    import av
    import yaml
    if int(av.__version__.split('.')[0]) < 17:
        pytest.skip('native audit requires audited PyAV17 runtime')
    from dagger_fixture import episode, seal
    raw = episode(tmp_path/'raw', interventions=1, record_labels=False, compliant_codec=True)
    color = dict(matrix='bt709', range='limited', primaries='bt709', transfer='bt709')
    channels = [dict(type='foxglove_msgs/msg/CompressedVideo', recording='enabled',
        topic=f'/devices/cam{i}/cameras/color/color/image_h264', role=role,
        serial_number=f'fixture-camera-{i}', sensor_id=f'fixture-camera-{i}',
        width=64, height=48, fps=10, crf=18 if i == 0 else 16, color=color)
        for i, role in enumerate(['head', 'wrist_left', 'wrist_right'])]
    devices = raw/'devices.yaml'
    devices.write_text(yaml.safe_dump({'devices': [{'device_id': 'rig', 'channels': channels}]}))
    calibration = raw/'calibration.yaml'; calibration.write_text('fixture: true\n')
    info = json.loads((raw/'episode.json').read_text())
    for key, path in [('devices_ref', devices), ('calibration_ref', calibration)]:
        info['assets'][key] = dict(path=path.name, sha256=digest(path))
    info['task_description'] = 'Complete a task with no stage annotations'
    info['dagger']['segments'][0]['failure_code'] = 'F01_early'
    write_json(raw/'episode.json', info); seal(raw)
    package = tmp_path/'old'; export([raw], package, dagger_policy=True)
    return raw, package


def binding(package, path):
    write_json(path, dict(package=str(package.resolve()),
                         manifest_sha256=digest(package/'meta/platform_manifest.json')))


def test_once_matches_two_full_audits(tmp_path):
    raw, old = mother(tmp_path)
    new = tmp_path/'new'; shutil.copytree(old, new)
    # Audit before attestation, then audit all payloads again: previous production flow.
    baseline = tmp_path/'baseline.json'
    subprocess.run([sys.executable, '-B', str(TOOLS/'lerobot-conformance/scripts/check_lerobot.py'),
                    str(old), '--profile', 'native_indexed_v2', '--phase', 'staging',
                    '--archive', str(raw), '--report', str(baseline)], check=False)
    old_binding = tmp_path/'old-binding.json'; binding(old, old_binding)
    record(old, baseline, old_binding)
    old_report = tmp_path/'old-report.json'; assert run(old, [raw], old_report) == 0
    new_binding = tmp_path/'new-binding.json'; binding(new, new_binding)
    before = {str(p.relative_to(new)): digest(p) for p in new.rglob('*') if p.is_file()
              and p.relative_to(new).as_posix() not in {'meta/platform_manifest.json', 'meta/platform_protocol.json'}}
    new_report = tmp_path/'new-report.json'
    assert run(new, [raw], new_report, merged=True,
               codec_report=tmp_path/'codec.json', codec_binding=new_binding) == 0
    a, b = [json.loads(p.read_text()) for p in (old_report, new_report)]
    assert {k: v['counts'] for k, v in a['rules'].items()} == {k: v['counts'] for k, v in b['rules'].items()}
    assert a['metrics'] == b['metrics']
    assert b['full_audits'] == b['metadata_refreshes'] == 1
    assert all(digest(new/p) == value for p, value in before.items())
    proof = json.loads(new_report.with_suffix('.provenance.json').read_text())
    assert proof['input_manifest_sha256'] == digest(new/'meta/platform_manifest.json')


@pytest.mark.parametrize('failure', ['mapping.rows', 'video.rgb_independent', 'source.rgb'])
def test_real_failed_rules_cannot_be_refreshed(tmp_path, failure):
    from types import SimpleNamespace
    from convest.dagger.native_audit_session import refresh
    root = tmp_path/'package'; root.mkdir()
    audit = SimpleNamespace(root=root, rules={'protocol.evidence': {'counts': {'unverified': 1}},
                                           failure: {'counts': {'fail': 1}}})
    checker = SimpleNamespace(json_file=lambda p: {'config_compliance': {'status': 'not_evaluated'}})
    with pytest.raises(ValueError, match=failure):
        refresh(checker, audit, tmp_path/'no-report', tmp_path/'no-binding')
    assert not (root/'processing').exists()


@pytest.mark.parametrize('change', ['payload', 'protocol'])
def test_attestation_cannot_modify_other_audited_content(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from convest.dagger import native_audit_session as session
    root = tmp_path/'package'; (root/'meta').mkdir(parents=True)
    protocol = dict(config_compliance={'status': 'not_evaluated'}, integrity={}, video={}, fps=30)
    write_json(root/'meta/platform_protocol.json', protocol)
    (root/'data').write_bytes(b'audited')
    audit = SimpleNamespace(root=root, rules={'protocol.evidence': {'counts': {'unverified': 1}}})
    checker = SimpleNamespace(json_file=lambda p: json.loads(p.read_text()))
    def corrupt(*args):
        protocol['config_compliance'].update(status='passed', evidence_ref='processing/codec_compliance.json')
        protocol['integrity']['codec_report'] = 'processing/codec_compliance.json'
        if change == 'payload':
            (root/'data').write_bytes(b'changed')
        else:
            protocol['fps'] = 25
        write_json(root/'meta/platform_protocol.json', protocol)
    monkeypatch.setattr(session, 'record', corrupt)
    with pytest.raises(ValueError, match='changed audited content'):
        session.refresh(checker, audit, tmp_path/'report', tmp_path/'binding')
