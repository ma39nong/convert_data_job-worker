"""Use the ordinary workflow's delivery policy without changing queue identity."""
from copy import deepcopy
import json
from pathlib import Path

from convest.gui import oss_transfer
from .verification_cache import _forced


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


def configure(engine, delivery):
    """Route full/BC/RECAP to OSS; keep 202 archives on their original path."""
    direct = engine.transfer
    policy = deepcopy(delivery)
    training_server = deepcopy(engine.cfg['training_server'])

    def transfer(server, source, destination, files, identity, progress=None,
                 guard=lambda: None):
        if server == training_server and policy['mode'] == 'oss':
            phase = None
            emit = progress or engine.progress
            def report(**kw):
                nonlocal phase
                phase = kw.get('phase', phase)
                emit(**kw)
            try:
                return oss_transfer.transfer(
                    server, source, destination, files, identity,
                    progress=report, guard=guard, delivery=policy, reuse_verified=not _forced(), dagger_layout=True)
            except OSError as error:
                message = str(error)
                unavailable = ('OSS 中转挂载未就绪' in message or
                               ('Transport endpoint is not connected' in message and
                                policy['transit_root'] in message))
                # Only an unavailable mount before any upload may fall back.
                # Hash failures, partial uploads and publication errors still fail.
                if phase != 'oss_prepare' or not unavailable:
                    raise
                engine.state.setdefault('transfer_fallbacks', []).append(dict(
                    destination=str(destination), requested='oss', actual='direct', reason=message))
                engine.save()
                emit(phase='oss_unavailable_direct', reason=message)
                return direct(server, source, destination, files, identity,
                              progress=emit, guard=guard)
        return direct(server, source, destination, files, identity,
                      progress=progress or (lambda **kw: None), guard=guard)

    engine.transfer = transfer
