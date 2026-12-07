"""Consume completed local downloads; deliver training to 28 and defer 202.

Uses the existing campaign lock, input tree, daily Engine states and BC queue.
Never fetches data or mutates any remote raw/history directory.
"""
import argparse
from copy import deepcopy
import fcntl
import json
from pathlib import Path
import shutil
import signal
import time

from . import campaign, config, history_migration, native_workflow
from .bc_queue import tick as bc_tick, release_for_batch
from .common import digest, write_json, recipe
from .cleanup_policy import load as load_policy, same_processing
from .local_campaign import proofs_for, strip_payload
from .verification_cache import verify_backup
from .training_transport import load_delivery, load_relay, configure, verifier
from .worker import Engine
from .input_policy import RGB_JOINT_PROFILE, RGB_TRAINING_PROFILE

STOP = False
TERMINAL_DOWNLOAD = {'COMPLETED', 'NEEDS_ATTENTION'}


def read(path, default=None):
    return json.loads(Path(path).read_text()) if Path(path).exists() else default


def downloaded_source(download_root, row, download_state):
    entry = download_state.get('records', {}).get(row['uid'], {})
    if entry.get('status') != 'DOWNLOADED' or not entry.get('verified_manifest'):
        return None
    source = Path(entry['path']).resolve()
    if not source.is_relative_to((download_root/'data').resolve()):
        raise ValueError('Downloaded source outside registered data root')
    if (read(source/'episode.json', {}).get('episode_uid') != row['uid']
            or digest(source/'episode.json') != row['episode_sha256']
            or digest(source/'manifest.json') != row['manifest_sha256']):
        raise ValueError('Downloaded metadata differs from admitted plan: '+row['uid'])
    return source


def local_archive(download_root, row, source, root):
    target = root/'input'/row['date']/row['group']/row['episode']
    # Preserve the shared-asset references and original daily queue layout.
    # Inventory path includes dagger-history/<old-root>/<class>/<episode>.
    history = source.parents[2]
    history_migration.archive(source, target, history, root/'input', row['uid'],
                              row['episode_sha256'], row['manifest_sha256'])
    return target


def engine_for(row, cfg, root, delivery, relay):
    effective = deepcopy(cfg)
    effective.update(source=str(root/'input'/row['date']),
                     local_output=str(root/'datasets'/row['date']))
    effective = config.validate(effective)
    compatible = []
    def queue_settings(value):
        value={k:v for k,v in value.items()if k not in ('batch_size','bc_batch_size')}
        # Keep the frozen old specification and accepted mothers intact. Only
        # future admissions use the explicit RGB-only input contract.
        if value.get('admission_profile') in (RGB_JOINT_PROFILE,RGB_TRAINING_PROFILE):
            value['admission_profile']=RGB_TRAINING_PROFILE
        return value
    for spec in (root/'runs').glob('*/spec.json'):
        policy = load_policy(spec.parent)
        if policy and policy.get('resume_current_queue') and same_processing(queue_settings(read(spec)),queue_settings(effective)):
            compatible.append(spec.parent)
    if len(compatible) > 1:
        raise ValueError('Multiple matching original daily queues')
    runroot = compatible[0] if compatible else root/'runs'/config.identity(effective)
    if not compatible:
        write_json(runroot/'spec.json', effective)
        write_json(runroot/'cleanup-policy.json', dict(schema='dagger.cleanup.v1',
            spec_sha256=digest(runroot/'spec.json'), delete_downloaded_inputs=False,
            resume_current_queue=True, defer_cleanup=True))
    engine = Engine(runroot, effective)
    configure(engine, delivery, relay)
    engine.verify_backup = verifier(engine.verify_backup, delivery, relay)
    return engine


def pending_202(engine, root):
    file = root/'deferred-202.json'
    ledger = read(file, dict(status='DEFERRED', uploads_enabled=False, packages={}))
    campaign = read(root/'status.json', {'records': {}})
    selected = set(read(Path(campaign['download_root'])/'selection.json')['uids'])
    for item in engine.state['items'].values():
        if item['uid'] in selected and item['state'] in ('converted', 'completed') and 'NATIVE' in item['outputs']:
            ledger.setdefault('records', {})[item['uid']] = dict(local=item['outputs']['NATIVE'],
                state='RETAINED_FOR_202', run=str(engine.root))
    for batch in engine.state['batches']:
        if not any(engine.state['items'][key]['uid'] in selected for key in batch['members']):
            continue
        for relative, local in batch['outputs'].items():
            ledger['packages'][str(Path(engine.cfg['lerobot_root'])/relative)] = dict(
                local=local, server=engine.cfg['data_server'], state='PENDING_UPLOAD',
                batch_id=batch['id'], run=str(engine.root),
                source_uids=[engine.state['items'][key]['uid'] for key in batch['members']
                             if engine.state['items'][key]['group'] == Path(relative).parts[-2]])
    write_json(file, ledger)


def release_mcaps(row, engine, root, download_root, download_state, below_gib):
    if shutil.disk_usage(root).free >= below_gib*1024**3:
        return
    item = next((i for i in engine.state['items'].values()
                 if i['uid'] == row['uid'] and i['state'] in ('converted', 'completed')), None)
    if not item or 'NATIVE' not in item['outputs']:
        return
    mother = Path(item['outputs']['NATIVE'])
    native_workflow.verify(mother)
    envelope = read(mother/'native_bundle.json')
    if envelope['source_uids'] != [row['uid']]:
        raise ValueError('MCAP release mother UID mismatch')
    entry = download_state.get('records', {}).get(row['uid'], {})
    paths = [Path(item['source'])]
    if entry.get('path'):
        paths.append(Path(entry['path']))
    # Old queue download hardlinks can otherwise keep all original blocks alive.
    old = root/'download'/Path(row['source']).relative_to(Path(row['source']).parents[2])
    paths.append(old)
    report_file = root/'reports'/row['uid']/'local-mcap-release.json'
    report = read(report_file, dict(status='RELEASING', source_uid=row['uid'],
        verified_mother=str(mother), mother_manifest_sha256=digest(mother/'dataset/meta/platform_manifest.json'),
        remote_raw_untouched=True, pending_202=True, files=[]))
    for path in dict.fromkeys(paths):
        if not path.exists():
            continue
        if not any(path.resolve().is_relative_to(p.resolve()) for p in (root/'input', root/'download', download_root/'data')):
            raise ValueError('MCAP cleanup outside consumer-owned roots')
        if read(path/'episode.json', {}).get('episode_uid') != row['uid']:
            raise ValueError('MCAP cleanup source UID mismatch')
        manifest = read(path/'manifest.json')
        for file in manifest['files']:
            if not file['path'].endswith('.mcap'):
                continue
            media = path/file['path']
            if media.is_symlink() or not media.resolve().is_relative_to(path.resolve()):
                raise ValueError('Unsafe MCAP cleanup path')
            if not media.exists():
                continue
            if media.stat().st_size != file['size'] or digest(media) != file['sha256']:
                raise ValueError('MCAP changed before local cleanup')
            report['files'].append(dict(path=str(media), size=file['size'], sha256=file['sha256']))
            write_json(report_file, report)
            media.unlink()
    report['status'] = 'RELEASED'; write_json(report_file, report)


def service(engines, root, state, verify_delivery, force=False):
    for engine in engines.values():
        for batch in engine.state['batches']:
            if batch['state'] != 'completed':
                engine.finish_batch(batch)
        engine.seal(manual=force); bc_tick(engine, force=force); engine.save()
        pending_202(engine, root)
        errors = [b['error'] for b in [*engine.state['batches'], *engine.state.get('bc_queue', {}).get('batches', [])] if b.get('error')]
        if errors:
            raise ValueError('Pack/upload incomplete; inputs retained: '+str(errors))
        for item in engine.state['items'].values():
            record = state['records'].get(item['uid'])
            if record is None or record.get('status') == 'COMPLETED':
                continue
            try:
                proofs = proofs_for(engine, item['uid'])
            except ValueError:
                continue
            # Transfer/remote receipt validation is cached for unchanged targets.
            for proof in proofs:
                verify_delivery(proof['server'], Path(proof['destination']), proof['files'], proof['identity'])
            record.update(status='COMPLETED', proofs=proofs, pending_202=True)
            write_json(root/'status.json', state)
        for batch in engine.state['batches']:
            # The original campaign already journaled and released these
            # payloads. Do not revalidate deleted BC files on consumer adoption.
            if batch.get('training_payload_released') or batch.get('payload_released') or batch['state'] != 'completed':
                continue
            members = [engine.state['items'][key] for key in batch['members']]
            if any(state['records'].get(i['uid'], {}).get('status') != 'COMPLETED' for i in members):
                continue
            # Keep native mother collections and per-record mothers for 202.
            paths = [Path(p) for p in batch.get('training_outputs', {}).values()]
            if any(not p.is_relative_to(Path(engine.cfg['local_output'])/'training'/engine.root.name) for p in paths):
                raise ValueError('Training cleanup outside original queue')
            removed = [entry for path in paths for entry in strip_payload(path)]
            release_for_batch(engine, batch.get('bc_clip_keys', []))
            write_json(engine.root/(batch['id']+'-training-release.json'),
                       dict(status='RELEASED', pending_202=True, files=removed))
            batch['training_payload_released'] = True; engine.save()


def run(plan_file, settings, root, download_root, relay_file, release_below_gib=80):
    root, download_root = Path(root).resolve(), Path(download_root).resolve()
    with (root/'campaign.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selected = set(read(download_root/'selection.json')['uids'])
        plan = read(plan_file)
        accepted = {r['uid'] for r in plan['records'] if r['reuse_accepted']}
        rows = [r for r in campaign.prepare(plan['records'], accepted)
                if r['uid'] in selected and r['uid'] not in accepted]
        if len(rows) != len(selected) or any(r['group'] not in ('A', 'B') for r in rows):
            raise ValueError('Local download selection differs from admitted A/B plan')
        cfg = config.validate(read(settings))
        cfg.update(upload_raw=False, upload_202=False, upload_28=True, group_policies=None,
                   stable_seconds=0, admission_profile=RGB_TRAINING_PROFILE)
        cfg['roi']['device'] = 'cuda'
        from convest.gui.config import ROOT as GUI_ROOT
        delivery = load_delivery(GUI_ROOT/'settings.json'); relay = load_relay(relay_file, delivery)
        verify_delivery = verifier(verify_backup, delivery, relay)
        state = read(root/'status.json', dict(records={}))
        state.update(status='RUNNING', mode='local-download', error=None, recipe=recipe(),
                     download_root=str(download_root), upload_202=False, release_below_gib=release_below_gib,
                     batch_size=cfg['batch_size'], bc_batch_size=cfg['bc_batch_size'])
        write_json(root/'status.json', state)
        engines = {}; prepared = set()
        try:
            while not STOP:
                downloads = read(download_root/'status.json', {})
                progress = False
                for row in rows:
                    uid = row['uid']
                    if uid in prepared or state['records'].get(uid, {}).get('status') == 'COMPLETED':
                        continue
                    if STOP:
                        break
                    day = row['date']
                    if day not in engines:
                        engines[day] = engine_for(row, cfg, root, delivery, relay)
                    engine = engines[day]
                    item = next((i for i in engine.state['items'].values()
                                 if i['uid'] == uid and i['state'] != 'superseded'), None)
                    if not item or item['state'] not in ('converted', 'completed'):
                        source = downloaded_source(download_root, row, downloads)
                        if source is None:
                            continue
                        state['current'] = uid; write_json(root/'status.json', state)
                        local_archive(download_root, row, source, root)
                        engine.scan()
                        item = next(i for i in engine.state['items'].values()
                                    if i['uid'] == uid and i['state'] != 'superseded')
                        if item['state'] == 'ready':
                            engine.convert(item)
                        if item['state'] not in ('converted', 'completed'):
                            raise ValueError(row['episode']+': '+str(item.get('error') or item['state']))
                    native_workflow.verify(item['outputs']['NATIVE'])
                    state['records'].setdefault(uid, dict(source=row['source'], target=row['target'], action=row['action']))
                    state['records'][uid].update(status='CONVERTED_OR_PENDING', input=item['source'],
                        pending_202=True, download=downloads.get('records', {}).get(uid, {}).get('path'))
                    prepared.add(uid); progress = True
                    write_json(root/'status.json', state)
                    print('LOCAL_CONVERTED', uid, item['episode'], flush=True)
                    service(engines, root, state, verify_delivery)
                    release_mcaps(row, engine, root, download_root, downloads, release_below_gib)
                finished = all(r['uid'] in prepared or state['records'].get(r['uid'], {}).get('status') == 'COMPLETED' for r in rows)
                if finished:
                    service(engines, root, state, verify_delivery, force=True)
                    if any(state['records'][r['uid']]['status'] != 'COMPLETED' for r in rows):
                        raise ValueError('Not all local source derivatives delivered')
                    state.update(status='TRAINING28_COMPLETED_202_DEFERRED', completed_ns=time.time_ns())
                    break
                if downloads.get('status') in TERMINAL_DOWNLOAD and not progress:
                    missing = [r['uid'] for r in rows if r['uid'] not in prepared and state['records'].get(r['uid'], {}).get('status') != 'COMPLETED']
                    raise ValueError('Download queue finished with unavailable local sources: '+str(missing))
                state['waiting_for_download'] = not progress; write_json(root/'status.json', state)
                if not progress:
                    time.sleep(5)
            if STOP:
                state.update(status='STOPPED', error='Requested graceful stop; local inputs and queue retained')
            write_json(root/'status.json', state)
        except BaseException as exc:
            state.update(status='NEEDS_ATTENTION', error=str(exc)); write_json(root/'status.json', state)
            raise


def main():
    def stop(*args):
        global STOP
        STOP = True
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('plan', 'settings', 'root', 'download-root', 'oss-relay-config'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--release-below-gib', type=int, default=80)
    args = parser.parse_args()
    run(args.plan, args.settings, args.root, args.download_root, args.oss_relay_config, args.release_below_gib)


if __name__ == '__main__':
    main()
