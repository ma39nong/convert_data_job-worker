"""Release real tiny MCAP/LeRobot fixtures using isolated verified remote copies."""
from pathlib import Path
import shutil
import pytest

from dagger_fixture import episode
from test_dagger_workflow import config,engine
from convest.capture.transfer import verify_tree
from convest.dagger import retention
from convest.dagger.common import write_json


def transport(e,tmp_path):
    remotes={};assets=[]
    def send(server,source,destination,files,identity,progress=lambda **kw:None,guard=lambda:None):
        guard();target=tmp_path/'remote'/str(len(remotes));shutil.copytree(source,target)
        verify_tree(target,files);remotes[(str(destination),identity)]=target
        return dict(status='committed',token=identity)
    def verify(server,destination,files,identity):
        verify_tree(remotes[(str(destination),identity)],files)
    def deliver(*args,**kw):assets.append(kw.get('verify_only',False))
    e.transfer=send;e.verify_backup=verify;e.deliver_assets=deliver
    return remotes,assets


def setup(tmp_path,grade='A',**settings):
    raw=episode(tmp_path/'raw',grade=grade,interventions=1)
    cfg=config(tmp_path,tmp_path/'raw');cfg.update(upload_raw=True,upload_202=True,upload_28=True);cfg.update(settings)
    e=engine(tmp_path,cfg);remotes,assets=transport(e,tmp_path)
    return e,raw,remotes,assets


def test_release_raw_before_batch_and_payloads_after_two_verified_deliveries(tmp_path):
    e,raw,remotes,assets=setup(tmp_path,batch_size=20);e.tick()
    item=next(iter(e.state['items'].values()))
    assert not raw.exists() and item['release']['status']=='released'
    assert item['state']=='converted' and not e.state['batches']
    assert all((Path(p)/'videos').exists() for p in item['outputs'].values())
    write_json(e.root/'flush-request.json',{});e.tick()
    batch=e.state['batches'][0]
    assert batch['release']['status']=='released' and len(batch['deliveries'])==4
    for output in [*item['outputs'].values(),*batch['outputs'].values()]:
        p=Path(output);assert not (p/'data').exists() and not (p/'videos').exists()
        assert (p/'meta/info.json').is_file() and (p/'checksums.sha256').is_file()
    assert any(assets) and (tmp_path/'raw/_shared').is_dir()
    again=engine(tmp_path,e.cfg);transport(again,tmp_path);again.tick()
    assert len(again.state['batches'])==1


@pytest.mark.parametrize('grade',['C','D'])
def test_archive_only_grades_release_without_conversion(tmp_path,grade):
    e,raw,_,_=setup(tmp_path,grade);e.tick();item=next(iter(e.state['items'].values()))
    assert not raw.exists() and item['state']=='archive_only' and item['release']['status']=='released'
    assert not item['outputs'] and not e.state['batches']


def test_remote_corruption_retains_raw_and_conversion_failure_retains_raw(tmp_path):
    e,raw,remotes,_=setup(tmp_path)
    def bad(*args):raise OSError('remote checksum mismatch')
    e.verify_backup=bad;e.tick();item=next(iter(e.state['items'].values()))
    assert raw.exists() and 'checksum' in item['cleanup_error']
    item['state']='needs_fix';e.verify_backup=lambda *args:None;e.release_raw(item)
    assert raw.exists()


def test_batch_upload_failure_keeps_all_local_products_then_retry_releases(tmp_path):
    e,raw,remotes,_=setup(tmp_path,batch_size=1);send=e.transfer
    def failed(server,*args,**kw):
        if server==e.cfg['training_server']:raise OSError('28 offline')
        return send(server,*args,**kw)
    e.transfer=failed;e.tick();batch=e.state['batches'][0]
    assert not raw.exists() and batch['error']=='28 offline' and not batch.get('release')
    assert all((Path(p)/'data').exists() for p in batch['outputs'].values())
    e.transfer=send;batch['retry_after']=0;e.tick()
    assert batch['release']['status']=='released'


def test_shared_asset_verification_failure_retains_raw(tmp_path):
    e,raw,_,_=setup(tmp_path)
    original=e.deliver_assets
    def failed(*args,**kw):
        if kw.get('verify_only'):raise OSError('shared asset mismatch')
        return original(*args,**kw)
    e.deliver_assets=failed;e.tick();item=next(iter(e.state['items'].values()))
    assert raw.exists() and 'shared asset' in item['cleanup_error']


def test_raw_changed_during_remote_recheck_is_never_deleted(tmp_path):
    e,raw,_,_=setup(tmp_path);verify=e.verify_backup
    def mutate(*args):
        verify(*args);(raw/'unexpected').write_text('new data')
    e.verify_backup=mutate;e.tick();item=next(iter(e.state['items'].values()))
    assert raw.exists() and (raw/'unexpected').exists() and item.get('cleanup_error')


def test_interrupted_raw_deletion_resumes_and_rechecks_remote(tmp_path,monkeypatch):
    e,raw,_,_=setup(tmp_path);original=retention.shutil.rmtree;failed=[False]
    def interrupt(path,*args,**kw):
        if '.dagger-release-' in str(path) and not failed[0]:
            failed[0]=True
            # Simulate a partially removed payload before process interruption.
            next(p for p in Path(path).iterdir() if p.is_file()).unlink()
            raise OSError('interrupted delete')
        return original(path,*args,**kw)
    interrupt.avoids_symlink_attacks=original.avoids_symlink_attacks
    monkeypatch.setattr(retention.shutil,'rmtree',interrupt)
    e.tick();item=next(iter(e.state['items'].values()))
    assert item['release']['status']=='releasing' and not raw.exists()
    monkeypatch.setattr(retention.shutil,'rmtree',original)
    again=engine(tmp_path,e.cfg);again.verify_backup=e.verify_backup;again.deliver_assets=e.deliver_assets
    again.tick();item=next(iter(again.state['items'].values()))
    assert item['release']['status']=='released'
    assert not (raw.parent/('.dagger-release-'+raw.name)).exists()


def test_disabled_destination_retains_local_lerobot(tmp_path):
    e,raw,_,_=setup(tmp_path,batch_size=1,upload_28=False);e.tick()
    batch=e.state['batches'][0]
    assert not raw.exists() and batch['state']=='completed' and not batch.get('release')
    assert all((Path(p)/'videos').is_dir() for p in batch['outputs'].values())


def test_missing_archive_proof_and_symlink_refuse_release(tmp_path):
    e,raw,_,_=setup(tmp_path);verify=e.verify_backup
    e.verify_backup=lambda *args:(_ for _ in ()).throw(OSError('offline'))
    e.tick();item=next(iter(e.state['items'].values()));e.verify_backup=verify
    proof=item.pop('raw_assets');e.release_raw(item)
    assert raw.exists() and '凭据' in item['cleanup_error']
    item['raw_assets']=proof
    outside=tmp_path/'outside';outside.write_text('keep')
    (raw/'link').symlink_to(outside);e.release_raw(item)
    assert raw.exists() and outside.read_text()=='keep'


def test_batch_remote_corruption_retains_local_then_recovers(tmp_path):
    e,raw,remotes,_=setup(tmp_path,batch_size=1);verify=e.verify_backup
    def fail_dataset(server,dest,files,identity):
        if 'BC' in Path(dest).parts:raise OSError('batch remote corrupt')
        return verify(server,dest,files,identity)
    e.verify_backup=fail_dataset;e.tick();batch=e.state['batches'][0]
    assert batch['state']=='completed' and not batch.get('release')
    assert 'corrupt' in batch['cleanup_error']
    assert all((Path(p)/'data').is_dir() for p in batch['outputs'].values())
    e.verify_backup=verify;e.tick();assert batch['release']['status']=='released'


def test_batch_partial_deletion_resumes_after_restart(tmp_path,monkeypatch):
    e,raw,_,_=setup(tmp_path,batch_size=1);original=retention.shutil.rmtree;once=[False]
    def interrupt(path,*args,**kw):
        if Path(path).name=='.dagger-release-data' and not once[0]:
            once[0]=True;next(p for p in Path(path).rglob('*') if p.is_file()).unlink()
            raise OSError('batch interrupted')
        return original(path,*args,**kw)
    interrupt.avoids_symlink_attacks=original.avoids_symlink_attacks
    monkeypatch.setattr(retention.shutil,'rmtree',interrupt)
    e.tick();batch=e.state['batches'][0];assert batch['release']['status']=='releasing'
    monkeypatch.setattr(retention.shutil,'rmtree',original)
    again=engine(tmp_path,e.cfg);again.verify_backup=e.verify_backup;again.deliver_assets=e.deliver_assets
    again.tick();batch=again.state['batches'][0]
    assert batch['release']['status']=='released'
    assert all(not (Path(p)/'data').exists() for p in batch['outputs'].values())


def test_original_episode_name_and_legacy_receipt_verification(tmp_path):
    e,raw,remotes,_=setup(tmp_path)
    e.scan();item=next(iter(e.state['items'].values()));e.archive(item)
    destination=Path(e.cfg['raw_root'])/'A'/raw.name
    assert item['raw_destination']==str(destination)
    retention.verify_raw(e,item)
    # Previously uploaded suffixed archives still verify against their exact receipt.
    legacy=destination.with_name(raw.name+'_'+item['id'][:10])
    key=next(iter(remotes));remotes[(str(legacy),key[1])]=remotes.pop(key)
    item['raw_destination']=str(legacy)
    retention.verify_raw(e,item)
    item['raw_destination']=str(destination.with_name('episode999'))
    with pytest.raises(ValueError,match='备份凭据'):retention.verify_raw(e,item)
