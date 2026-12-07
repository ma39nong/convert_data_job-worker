import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from convest.dagger import download_consumer as consumer
from convest.dagger.common import digest, write_json


def local_source(tmp_path):
    root = tmp_path/'downloads'; path = root/'data/dagger-history/early/A/episode1'
    path.mkdir(parents=True)
    write_json(path/'episode.json', {'episode_uid': 'uid1'})
    (path/'data.mcap').write_bytes(b'raw recording')
    write_json(path/'manifest.json', {'files': [dict(path='data.mcap', size=13, sha256=digest(path/'data.mcap'))]})
    row = dict(uid='uid1', source='/remote/dagger-history/early/A/episode1',
               date='20261201', group='A', episode='episode1',
               episode_sha256=digest(path/'episode.json'), manifest_sha256=digest(path/'manifest.json'))
    state = dict(records={'uid1': dict(status='DOWNLOADED', verified_manifest=True, path=str(path))})
    return root, path, row, state


def test_only_completed_frozen_download_is_admitted(tmp_path):
    root, source, row, state = local_source(tmp_path)
    assert consumer.downloaded_source(root, row, state) == source
    state['records']['uid1']['status'] = 'VERIFYING'
    assert consumer.downloaded_source(root, row, state) is None
    state['records']['uid1']['status'] = 'DOWNLOADED'
    write_json(source/'episode.json', {'episode_uid': 'other'})
    with pytest.raises(ValueError, match='metadata differs'):
        consumer.downloaded_source(root, row, state)


def test_download_path_cannot_escape_registered_root(tmp_path):
    root, source, row, state = local_source(tmp_path)
    state['records']['uid1']['path'] = str(tmp_path)
    with pytest.raises(ValueError, match='outside'):
        consumer.downloaded_source(root, row, state)


def test_existing_mother_needs_no_download_or_conversion(tmp_path, monkeypatch):
    root, source, row, downloads = local_source(tmp_path)
    row.update(reuse_accepted=False, target='/remote/formal/20261201/A/episode1')
    write_json(root/'selection.json', {'uids': ['uid1']})
    # Even when the new downloader has not reached it, reuse the old queue's mother.
    write_json(root/'status.json', {'status': 'DOWNLOADING', 'records': {}})
    campaign = tmp_path/'campaign'; campaign.mkdir()
    write_json(campaign/'status.json', {'records': {'old-done': {'status': 'COMPLETED'}}})
    plan = tmp_path/'plan.json'; write_json(plan, {'records': [row]})
    settings = tmp_path/'settings.json'; write_json(settings, {'roi': {}, 'batch_size': 20, 'bc_batch_size': 50})
    item = dict(uid='uid1', state='converted', outputs={'NATIVE': str(tmp_path/'mother')},
                source=str(source), episode='episode1')
    engine = SimpleNamespace(state={'items': {'item': item}})
    monkeypatch.setattr(consumer.config, 'validate', lambda cfg: cfg)
    monkeypatch.setattr(consumer, 'engine_for', lambda *args: engine)
    monkeypatch.setattr(consumer, 'load_delivery', lambda *args: {})
    monkeypatch.setattr(consumer, 'load_relay', lambda *args: None)
    monkeypatch.setattr(consumer.native_workflow, 'verify', lambda *args: {'status': 'PASSED'})
    def forbidden(*args):
        raise AssertionError('Re-download or re-conversion was attempted')
    monkeypatch.setattr(consumer, 'downloaded_source', forbidden)
    monkeypatch.setattr(consumer, 'local_archive', forbidden)
    monkeypatch.setattr(consumer, 'release_mcaps', lambda *args: None)
    forces = []
    def service(engines, root, state, verify, force=False):
        forces.append(force)
        if force:
            state['records']['uid1']['status'] = 'COMPLETED'
    monkeypatch.setattr(consumer, 'service', service)
    consumer.run(plan, settings, campaign, root, None)
    state = json.loads((campaign/'status.json').read_text())
    assert state['status'] == 'TRAINING28_COMPLETED_202_DEFERRED'
    assert state['upload_202'] is False
    assert state['batch_size'] == 20 and state['bc_batch_size'] == 50
    assert state['records']['uid1']['action'] == 'convert'
    assert state['records']['old-done']['status'] == 'COMPLETED'
    assert forces == [False, True]


def test_enough_disk_does_not_delete_mcap(tmp_path, monkeypatch):
    root, source, row, state = local_source(tmp_path)
    monkeypatch.setattr(consumer.shutil, 'disk_usage', lambda p: SimpleNamespace(free=200*1024**3))
    consumer.release_mcaps(row, None, tmp_path, root, state, 80)
    assert (source/'data.mcap').exists()


def test_pressure_releases_only_mcap_after_verified_mother(tmp_path, monkeypatch):
    downloads, source, row, download_state = local_source(tmp_path)
    campaign = tmp_path/'campaign'; campaign.mkdir()
    mother = campaign/'datasets/mother'; (mother/'dataset/meta').mkdir(parents=True)
    write_json(mother/'native_bundle.json', {'source_uids': ['uid1']})
    write_json(mother/'dataset/meta/platform_manifest.json', {'dataset_fingerprint': 'fingerprint'})
    (mother/'keep.mp4').write_bytes(b'needed for deferred 202 upload')
    engine = SimpleNamespace(state={'items': {'item': dict(uid='uid1', state='converted',
        source=str(source), outputs={'NATIVE': str(mother)})}})
    monkeypatch.setattr(consumer.shutil, 'disk_usage', lambda p: SimpleNamespace(free=0))
    verified = []
    monkeypatch.setattr(consumer.native_workflow, 'verify', lambda p: verified.append(p))
    consumer.release_mcaps(row, engine, campaign, downloads, download_state, 80)
    assert verified == [mother]
    assert not (source/'data.mcap').exists()
    assert (source/'episode.json').exists() and (mother/'keep.mp4').exists()
    report = json.loads((campaign/'reports/uid1/local-mcap-release.json').read_text())
    assert report['status'] == 'RELEASED' and report['remote_raw_untouched']


def test_bad_mother_retains_mcap(tmp_path, monkeypatch):
    downloads, source, row, state = local_source(tmp_path)
    engine = SimpleNamespace(state={'items': {'item': dict(uid='uid1', state='converted',
        source=str(source), outputs={'NATIVE': str(tmp_path/'bad')})}})
    monkeypatch.setattr(consumer.shutil, 'disk_usage', lambda p: SimpleNamespace(free=0))
    def invalid(*args):
        raise ValueError('Invalid mother')
    monkeypatch.setattr(consumer.native_workflow, 'verify', invalid)
    with pytest.raises(ValueError, match='Invalid mother'):
        consumer.release_mcaps(row, engine, tmp_path, downloads, state, 80)
    assert (source/'data.mcap').exists()


@pytest.mark.parametrize('legacy_released', [False, True])
def test_service_delivers_only_28_and_retains_deferred_native(tmp_path, monkeypatch, legacy_released):
    root = tmp_path/'campaign'; root.mkdir()
    downloads = tmp_path/'downloads'; downloads.mkdir()
    write_json(downloads/'selection.json', {'uids': ['uid1']})
    write_json(root/'status.json', {'download_root': str(downloads), 'records': {}})
    runroot = root/'runs/original'; runroot.mkdir(parents=True)
    local_output = root/'datasets/day'
    native = local_output/'batches/native'; native.mkdir(parents=True)
    (native/'keep.mp4').write_bytes(b'keep 202 mother')
    normal = local_output/'training/original/A/batch/normal'; normal.mkdir(parents=True)
    (normal/'remove.mp4').write_bytes(b'verified training')
    proofs = [dict(server={'host': '28'}, destination='/training/'+name, files=[], identity=name)
              for name in ('full', 'RECAP')]
    batch = dict(id='batch', state='completed', members=['item'], error=None, payload_released=legacy_released,
                 outputs={'20261201/A/batch': str(native)},
                 training_outputs={'normal/A/batch': str(normal)}, deliveries={},
                 delivery_proofs=dict(zip(['28:normal/A/batch', '28:RECAP/A/batch'], proofs)))
    item = dict(uid='uid1', state='completed', batch_id='batch', group='A', outputs={'NATIVE': str(native)})
    engine = SimpleNamespace(root=runroot, cfg=dict(local_output=str(local_output),
        lerobot_root='/202/lerobot/dagger', data_server={'host': '202'}),
        state=dict(items={'item': item}, batches=[batch]), seal=lambda **kw: None, save=lambda: None)
    monkeypatch.setattr(consumer, 'bc_tick', lambda *a, **kw: None)
    cleanup_calls = []
    monkeypatch.setattr(consumer, 'release_for_batch', lambda *a: cleanup_calls.append(a))
    calls = []
    state = {'records': {'uid1': {'status': 'CONVERTED_OR_PENDING'}}}
    consumer.service({'day': engine}, root, state, lambda server, *args: calls.append(server))
    assert calls == [{'host': '28'}, {'host': '28'}]
    assert state['records']['uid1']['status'] == 'COMPLETED'
    assert (native/'keep.mp4').exists()
    assert (normal/'remove.mp4').exists() == legacy_released
    assert len(cleanup_calls) == (0 if legacy_released else 1)
    ledger = json.loads((root/'deferred-202.json').read_text())
    assert ledger['uploads_enabled'] is False
    assert ledger['records']['uid1']['local'] == str(native)
    assert ledger['packages']['/202/lerobot/dagger/20261201/A/batch']['state'] == 'PENDING_UPLOAD'


@pytest.mark.parametrize('profile', ['historical_rgb_joint_v1','rgb_joint_v1'])
def test_pack_size_change_reuses_original_daily_queue(tmp_path, monkeypatch, profile):
    root = tmp_path/'campaign'; runroot = root/'runs/original'; runroot.mkdir(parents=True)
    old = dict(source=str(root/'input/20261201'), local_output=str(root/'datasets/20261201'),
               batch_size=5, bc_batch_size=20, processing='unchanged',admission_profile='historical_rgb_joint_v1')
    write_json(runroot/'spec.json', old)
    write_json(runroot/'cleanup-policy.json', dict(schema='dagger.cleanup.v1',
        spec_sha256=digest(runroot/'spec.json'), delete_downloaded_inputs=False,
        resume_current_queue=True, defer_cleanup=True))
    monkeypatch.setattr(consumer.config, 'validate', lambda value: value)
    monkeypatch.setattr(consumer, 'configure', lambda *args: None)
    def engine(path, cfg):
        return SimpleNamespace(root=path, cfg=cfg, verify_backup=lambda *args: None)
    monkeypatch.setattr(consumer, 'Engine', engine)
    result = consumer.engine_for({'date': '20261201'}, {**old, 'batch_size': 20, 'bc_batch_size': 50,'admission_profile':profile}, root, {}, None)
    assert result.root == runroot
    assert result.cfg['batch_size'] == 20 and result.cfg['bc_batch_size'] == 50
    assert result.cfg['admission_profile']==profile
    assert json.loads((runroot/'spec.json').read_text()) == old
