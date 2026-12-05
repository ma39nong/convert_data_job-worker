from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from convest.dagger import config
from convest.dagger.common import digest,write_json
from convest.dagger.manager import Manager
from convest.dagger import cleanup_policy


def enable(root,cfg):
    write_json(root/'spec.json',cfg)
    write_json(root/'cleanup-policy.json',dict(schema='dagger.cleanup.v1',spec_sha256=digest(root/'spec.json'),
                                             delete_downloaded_inputs=True,resume_current_queue=True))


def test_cleanup_policy_is_opt_in_and_bound_to_original_spec(tmp_path):
    assert cleanup_policy.load(tmp_path)is None
    cfg=config.defaults();enable(tmp_path,cfg)
    assert cleanup_policy.load(tmp_path)['delete_downloaded_inputs']
    cfg['training_fps']=20;write_json(tmp_path/'spec.json',cfg)
    with pytest.raises(ValueError,match='清理策略'):cleanup_policy.load(tmp_path)


def test_only_input_deletion_is_a_retention_change():
    old=config.defaults();old['group_policies']={g:dict(upload=True,convert=g in 'AB',delete_raw=False)for g in 'ABCD'}
    new=deepcopy(old);new['group_policies']['A']['delete_raw']=True
    assert cleanup_policy.same_processing(old,new)
    new['training_fps']=20
    assert not cleanup_policy.same_processing(old,new)


def test_explicit_hold_keeps_completed_raw_and_products_until_released(tmp_path):
    from test_dagger_retention import setup
    from convest.dagger.retention import effective_policy
    policies={g:dict(upload=True,convert=g in 'AB',delete_raw=True)for g in 'ABCD'}
    e,raw,_,_=setup(tmp_path,batch_size=1,group_policies=policies)
    enable(e.root,e.cfg)
    hold=cleanup_policy.load(e.root);hold['defer_cleanup']=True
    write_json(e.root/'cleanup-policy.json',hold)
    before=deepcopy(e.cfg)
    e.tick();e.tick()
    item=next(iter(e.state['items'].values()));batch=e.state['batches'][0]
    assert batch['state']=='completed' and raw.exists()
    assert not effective_policy(e,'A')['delete_raw']
    assert not item.get('release') and not batch.get('release')
    assert all((Path(p)/'data').is_dir()for p in batch['outputs'].values())
    hold['defer_cleanup']=False;write_json(e.root/'cleanup-policy.json',hold)
    e.tick()
    assert not raw.exists() and item['release']['status']=='released'
    assert batch['release']['status']=='released' and e.cfg==before


def test_invalid_hold_cannot_enable_cleanup(tmp_path):
    enable(tmp_path,config.defaults())
    value=cleanup_policy.load(tmp_path);value['defer_cleanup']='false'
    write_json(tmp_path/'cleanup-policy.json',value)
    with pytest.raises(ValueError,match='清理策略'):cleanup_policy.load(tmp_path)


@pytest.mark.parametrize('corrupt_backup',[False,True])
def test_opt_in_retains_queue_and_releases_only_after_verification(tmp_path,corrupt_backup):
    from test_dagger_retention import setup
    from convest.dagger.retention import effective_policy
    policies={g:dict(upload=True,convert=g in 'AB',delete_raw=False)for g in 'ABCD'}
    e,raw,remotes,assets=setup(tmp_path,batch_size=1,group_policies=policies)
    enable(e.root,e.cfg);before=deepcopy(e.cfg)
    assert effective_policy(e,'A')['delete_raw'] and e.cfg==before
    e.tick()
    assert raw.exists() # The current tick seals first, the next tick can release.
    if corrupt_backup:
        def reject(*args):raise OSError('remote verification failed')
        e.verify_backup=reject
    e.tick();item=next(iter(e.state['items'].values()));batch=e.state['batches'][0]
    if corrupt_backup:
        assert raw.exists()and 'verification failed'in item['cleanup_error']
        assert not batch.get('release')
    else:
        assert not raw.exists()and item['release']['status']=='released'
        assert batch['release']['status']=='released'
        assert all((Path(p)/'meta/info.json').exists()for p in batch['outputs'].values())
    assert len(e.state['items'])==1 and len(e.state['batches'])==1 and e.cfg==before


@pytest.mark.parametrize('change_fps',[False,True])
def test_manager_resumes_same_queue_for_cleanup_without_rewriting_spec(tmp_path,monkeypatch,change_fps):
    from convest.dagger import manager as module
    m=Manager(tmp_path/'ui');source=tmp_path/'input';source.mkdir()
    old=config.defaults();old.update(source=str(source),local_output=str(tmp_path/'out'))
    old['group_policies']={g:dict(upload=True,convert=g in 'AB',delete_raw=False)for g in 'ABCD'}
    old=config.validate(old);root=m.root/'runs'/('a'*20);enable(root,old)
    original=(root/'spec.json').read_bytes();write_json(m.root/'current.json',dict(version=root.name))
    m.settings=deepcopy(old);m.settings['group_policies']['A']['delete_raw']=True
    if change_fps:m.settings['training_fps']=20
    monkeypatch.setattr(m,'snapshot',lambda:{})
    calls=[]
    monkeypatch.setattr(module.subprocess,'Popen',lambda command,**kw:(calls.append(command)or SimpleNamespace(pid=99999999)))
    m.start();actual=Path(calls[0][-1])
    assert(actual==root/'spec.json')is(not change_fps)
    assert(root/'spec.json').read_bytes()==original


@pytest.mark.parametrize('corrupt_export',[False,True])
def test_native_input_can_release_before_batch_but_never_with_changed_export(tmp_path,monkeypatch,corrupt_export):
    import shutil
    from test_dagger_retention import setup
    from convest.dagger import retention
    from convest.capture.transfer import manifest
    policies={g:dict(upload=True,convert=g in 'AB',delete_raw=False)for g in 'ABCD'}
    e,raw,_,_=setup(tmp_path,batch_size=20,group_policies=policies)
    e.tick();item=next(iter(e.state['items'].values()));assert not e.state['batches']
    native=Path(e.cfg['local_output'])/'.episodes'/e.root.name/item['id']/'NATIVE'
    shutil.copytree(Path(item['outputs']['BC']),native)
    # Only simulate the already verified native envelope, not backup/payload checks.
    monkeypatch.setattr(retention,'verify_package',lambda p:dict(status='PASSED',output_profile='native_indexed_v2'))
    item['outputs']={'NATIVE':str(native)};item['output_files']={'NATIVE':manifest(native)}
    e.cfg['output_profile']=config.NATIVE;enable(e.root,e.cfg)
    if corrupt_export:
        (native/'meta/info.json').write_text('{}')
        with pytest.raises(ValueError):retention.release_raw(e,item)
        assert raw.exists()
    else:
        retention.release_raw(e,item)
        assert not raw.exists()and item['release']['status']=='released'
        assert(native/'data').is_dir()and(native/'videos').is_dir()
