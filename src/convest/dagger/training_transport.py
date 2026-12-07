"""Use the ordinary workflow's delivery policy without changing queue identity."""
from copy import deepcopy
import json
from pathlib import Path

from convest.gui import oss_transfer
from .verification_cache import _forced
from convest.gui.transport import endpoint


def _unavailable(message, policy):
    return ('OSS 中转挂载未就绪' in message or
            ('Transport endpoint is not connected' in message and policy['transit_root'] in message) or
            any(text in message for text in ('Connection closed by', 'Connection refused',
                                             'Connection timed out', 'Connection reset by peer',
                                             'No route to host', 'Could not resolve hostname')))


def load_delivery(settings):
    settings = Path(settings)
    saved = json.loads(settings.read_text()) if settings.exists() else {}
    policy = {**oss_transfer.DEFAULT_DELIVERY, **saved.get('training_delivery', {})}
    if policy['mode'] not in ('oss', 'direct'):
        raise ValueError('Unknown training delivery mode')
    roots = []
    for name in ('transit_root', 'final_root'):
        value = policy[name]
        if not isinstance(value, str) or not Path(value).is_absolute() or '..' in Path(value).parts:
            raise ValueError('Training delivery roots must be absolute safe paths')
        roots.append(Path(value))
    if roots[0].is_relative_to(roots[1]) or roots[1].is_relative_to(roots[0]):
        raise ValueError('Training delivery roots must not overlap')
    return {k: policy[k] for k in ('mode', 'transit_root', 'final_root')}


def load_relay(settings, delivery):
    if settings is None:
        return None
    saved = json.loads(Path(settings).read_text())
    if saved.get('final_root') != delivery['final_root']:
        raise ValueError('OSS relay must publish to the same final root')
    return endpoint(saved['server'])


def verifier(default, delivery, relay):
    def verify(server, destination, files, identity):
        target = relay if relay is not None and Path(destination).is_relative_to(delivery['final_root']) else server
        return default(target, destination, files, identity)
    return verify


def configure(engine, delivery, relay=None):
    """Route full/BC/RECAP to OSS; keep 202 archives on their original path."""
    direct = engine.transfer
    policy = deepcopy(delivery)
    training_server = deepcopy(engine.cfg['training_server'])
    relay = endpoint(relay) if relay is not None else None

    def transfer(server, source, destination, files, identity, progress=None,
                 guard=lambda: None):
        if server == training_server and policy['mode'] == 'oss':
            target = relay or server
            phase = None
            emit = progress or engine.progress
            def report(**kw):
                nonlocal phase
                phase = kw.get('phase', phase)
                emit(**kw)
            try:
                receipt = oss_transfer.transfer(
                    target, source, destination, files, identity,
                    progress=report, guard=guard, delivery=policy, reuse_verified=not _forced(), dagger_layout=True)
                if relay is not None:
                    engine.state.setdefault('transfer_relays', []).append(dict(
                        destination=str(destination), actual='oss', relay=relay,
                        original_server=training_server, reason='configured healthy OSS relay'))
                    engine.save()
                return receipt
            except OSError as error:
                message = str(error)
                unavailable = _unavailable(message, policy)
                # Only an unavailable mount before any upload may fall back.
                # Hash failures, partial uploads and publication errors still fail.
                if phase != 'oss_prepare' or not unavailable:
                    raise
                if relay is not None and relay != training_server:
                    emit(phase='oss_relay', server=relay['host'], port=relay['port'])
                    phase = None
                    try:
                        receipt = oss_transfer.transfer(
                            relay, source, destination, files, identity,
                            progress=report, guard=guard, delivery=policy, reuse_verified=not _forced(), dagger_layout=True)
                    except OSError as relay_error:
                        relay_message = str(relay_error)
                        relay_unavailable = _unavailable(relay_message, policy)
                        if phase != 'oss_prepare' or not relay_unavailable:
                            raise
                        message += '; relay: ' + relay_message
                    else:
                        engine.state.setdefault('transfer_relays', []).append(dict(
                            destination=str(destination), actual='oss', relay=relay,
                            original_server=training_server, reason=message))
                        engine.save()
                        return receipt
                engine.state.setdefault('transfer_fallbacks', []).append(dict(
                    destination=str(destination), requested='oss', actual='direct', reason=message))
                engine.save()
                emit(phase='oss_unavailable_direct', reason=message)
                return direct(target, source, destination, files, identity,
                              progress=emit, guard=guard)
        return direct(server, source, destination, files, identity,
                      progress=progress or (lambda **kw: None), guard=guard)

    engine.transfer = transfer
