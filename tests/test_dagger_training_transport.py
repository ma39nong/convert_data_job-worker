from types import SimpleNamespace
from pathlib import Path
import json
import pytest

from convest.dagger import training_transport as module


@pytest.mark.parametrize('purpose', ['full', 'BC', 'RECAP'])
def test_training_routes_to_existing_oss_and_preserves_receipt(tmp_path, monkeypatch, purpose):
    target = {'host': '28', 'port': 28, 'user': 'user'}
    calls = []
    receipt = {'status': 'completed', 'transit_cleaned': True}
    def oss(*args, **kwargs):
        calls.append((args, kwargs))
        kwargs['guard']()
        return receipt
    monkeypatch.setattr(module.oss_transfer, 'transfer', oss)
    engine = SimpleNamespace(cfg={'training_server': target}, progress=lambda **kw: None,
                             transfer=lambda *a, **kw: pytest.fail('Direct training transfer'))
    policy = module.load_delivery(tmp_path/'absent.json')
    module.configure(engine, policy)
    files = [{'path': '_SUCCESS', 'size': 1, 'sha256': 'a'*64}]
    guards = []
    result = engine.transfer(target, tmp_path, '/mnt/data/train_platform/datasets/'+purpose,
                             files, 'identity', guard=lambda: guards.append(True))
    assert result is receipt and guards == [True]
    assert calls[0][0][3] is files and calls[0][0][4] == 'identity'
    assert calls[0][1]['delivery'] == policy
    assert callable(calls[0][1]['progress'])


def test_data_server_stays_direct_and_saved_policy_is_reused(tmp_path, monkeypatch):
    path = tmp_path/'settings.json'
    saved = {'mode': 'oss', 'transit_root': '/mnt/oss', 'final_root': '/mnt/final'}
    path.write_text(json.dumps({'training_delivery': saved}))
    policy = module.load_delivery(path)
    assert policy == saved
    calls = []
    engine = SimpleNamespace(cfg={'training_server': {'host': '28'}}, progress=None,
                             transfer=lambda *a, **kw: calls.append((a, kw)) or 'direct receipt')
    monkeypatch.setattr(module.oss_transfer, 'transfer', lambda *a, **kw: pytest.fail('202 routed to OSS'))
    module.configure(engine, policy)
    assert engine.transfer({'host': '202'}, tmp_path, '/data/archive', [], 'raw') == 'direct receipt'
    assert calls[0][0][-1] == 'raw'


@pytest.mark.parametrize('policy', [{'mode': 'invalid'}, {'final_root': '/mnt/../data'},
                                  {'transit_root': '/mnt/data', 'final_root': '/mnt/data/train'}])
def test_invalid_delivery_fails_without_fallback(tmp_path, policy):
    path = tmp_path/'settings.json'
    path.write_text(json.dumps({'training_delivery': policy}))
    with pytest.raises(ValueError):
        module.load_delivery(path)


def test_disconnected_mount_falls_back_before_upload_and_records_reason(tmp_path, monkeypatch):
    policy = module.load_delivery(tmp_path/'absent.json')
    calls = []
    target = {'host': '28'}
    engine = SimpleNamespace(cfg={'training_server': target}, state={}, save=lambda: None,
                             progress=lambda **kw: None,
                             transfer=lambda *a, **kw: calls.append(a) or 'verified direct')
    def unavailable(*args, **kwargs):
        kwargs['progress'](phase='oss_prepare')
        raise OSError('Transport endpoint is not connected: '+policy['transit_root'])
    monkeypatch.setattr(module.oss_transfer, 'transfer', unavailable)
    module.configure(engine, policy)
    assert engine.transfer(target, tmp_path, '/mnt/final', [], 'id') == 'verified direct'
    assert len(calls) == 1 and engine.state['transfer_fallbacks'][0]['actual'] == 'direct'


@pytest.mark.parametrize('phase', ['oss_upload', 'oss_verify'])
def test_inflight_or_integrity_errors_never_fall_back(tmp_path, monkeypatch, phase):
    policy = module.load_delivery(tmp_path/'absent.json')
    target = {'host': '28'}
    engine = SimpleNamespace(cfg={'training_server': target}, progress=lambda **kw: None,
                             transfer=lambda *a, **kw: pytest.fail('Unsafe fallback'))
    def failed(*args, **kwargs):
        kwargs['progress'](phase=phase)
        raise OSError('Transport endpoint is not connected: '+policy['transit_root'])
    monkeypatch.setattr(module.oss_transfer, 'transfer', failed)
    module.configure(engine, policy)
    with pytest.raises(OSError):
        engine.transfer(target, tmp_path, '/mnt/final', [], 'id')


@pytest.mark.parametrize('relay_failure', [None, 'mount', 'hash'])
def test_healthy_relay_publishes_same_identity_and_only_mount_errors_fall_back(tmp_path, monkeypatch, relay_failure):
    policy = module.load_delivery(tmp_path/'absent.json')
    primary = {'host': '28', 'port': 28, 'user': 'user'}
    relay = {'host': '26', 'port': 26, 'user': 'user'}
    calls, direct, guards = [], [], []
    engine = SimpleNamespace(cfg={'training_server': primary}, state={}, save=lambda: None,
                             progress=lambda **kw: None,
                             transfer=lambda *a, **kw: direct.append(a) or 'direct')
    receipt = {'status': 'completed', 'transit_cleaned': True}
    def oss(server, source, destination, files, identity, **kw):
        calls.append((server, destination, files, identity))
        kw['progress'](phase='oss_prepare')
        if server == primary or relay_failure == 'mount':
            raise OSError('OSS 中转挂载未就绪')
        kw['guard']()
        if relay_failure == 'hash':
            kw['progress'](phase='oss_verify')
            raise OSError('sha256 differs')
        return receipt
    monkeypatch.setattr(module.oss_transfer, 'transfer', oss)
    module.configure(engine, policy, relay)
    files = [{'path': 'x', 'size': 1, 'sha256': 'a'*64}]
    if relay_failure == 'hash':
        with pytest.raises(OSError, match='sha256 differs'):
            engine.transfer(primary, tmp_path, '/mnt/final', files, 'unchanged')
        assert not direct and not engine.state
    else:
        result = engine.transfer(primary, tmp_path, '/mnt/final', files, 'unchanged',
                                 guard=lambda: guards.append(True))
        assert result == ('direct' if relay_failure == 'mount' else receipt)
        if relay_failure is None:
            assert not direct and guards == [True]
            assert engine.state['transfer_relays'][0]['relay'] == relay
        else:
            assert len(direct) == 1 and 'relay:' in engine.state['transfer_fallbacks'][0]['reason']
    assert calls == ([(relay, '/mnt/final', files, 'unchanged')]*2 if relay_failure == 'mount' else
                     [(relay, '/mnt/final', files, 'unchanged')])


def test_relay_config_requires_same_final_root(tmp_path):
    policy = module.load_delivery(tmp_path/'absent.json')
    assert module.load_relay(None, policy) is None
    path = tmp_path/'relay.json'
    server = {'host': '26', 'port': 26, 'user': 'user'}
    path.write_text(json.dumps({'server': server, 'final_root': policy['final_root']}))
    assert module.load_relay(path, policy) == server
    path.write_text(json.dumps({'server': server, 'final_root': '/wrong'}))
    with pytest.raises(ValueError, match='same final root'):
        module.load_relay(path, policy)


@pytest.mark.parametrize('message', ['Connection closed by host port 28', 'Connection refused',
                                   'Connection timed out'])
def test_prepare_connection_failure_uses_healthy_relay(tmp_path, monkeypatch, message):
    policy = module.load_delivery(tmp_path/'absent.json')
    primary = {'host': '28', 'port': 28, 'user': 'user'}
    relay = {'host': '26', 'port': 26, 'user': 'user'}
    engine = SimpleNamespace(cfg={'training_server': primary}, state={}, save=lambda: None,
                             progress=lambda **kw: None,
                             transfer=lambda *a, **kw: pytest.fail('Unneeded direct fallback'))
    calls = []
    def oss(server, *args, **kw):
        calls.append(server)
        kw['progress'](phase='oss_prepare')
        if server == primary:
            raise OSError(message)
        return {'status': 'completed'}
    monkeypatch.setattr(module.oss_transfer, 'transfer', oss)
    module.configure(engine, policy, relay)
    assert engine.transfer(primary, tmp_path, '/mnt/final', [], 'same')['status'] == 'completed'
    assert calls == [relay]


def test_shared_storage_verifier_uses_relay_without_redirecting_raw_archives(tmp_path):
    policy = module.load_delivery(tmp_path/'absent.json')
    primary, relay, raw = {'host': '28'}, {'host': '26'}, {'host': '202'}
    calls = []
    verify = module.verifier(lambda *a: calls.append(a) or 'verified', policy, relay)
    destination = Path(policy['final_root'])/'tomato_sharpa/normal/dagger/full/example'
    files = [{'path': 'x'}]
    assert verify(primary, destination, files, 'same') == 'verified'
    assert calls[-1] == (relay, destination, files, 'same')
    verify(raw, Path('/data/raw'), files, 'raw')
    assert calls[-1][0] == raw
