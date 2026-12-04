"""Per-class choices control actual admission, publication and source retention."""
import copy
import json
import time
from pathlib import Path
import pytest

from convest.config import WORKSPACE,load_config
from convest.group_policies import defaults,policies
from convest.gui import config,worker,raw_archive,cleanup,retention,cleanup_work
from convest.capture.worker import context as capture_context
from convest.capture import daily
from convest.training import worker as training
from convest.ingest.batches import BatchPublisher
from test_gui import gui_spec,raw_archive_spec,local_transfer,local_verify
from test_capture_daily import daily_cfg,due
from test_capture import capture,ready
from test_ingest import service,bag


def runtime_environment(tmp_path,monkeypatch):
    from convest.capture import config as capture_config
    monkeypatch.setattr(config,'ROOT',tmp_path/'outputs/gui')
    monkeypatch.setattr(capture_config,'WORKSPACE',tmp_path)
    monkeypatch.setattr(capture_config,'load_config',lambda _:load_config(WORKSPACE/'configs/sharpa.yaml'))
    cfg=config.defaults();task=cfg['tasks'][0]
    task.update(source=str(tmp_path/'input'),input_format='rosbag',output_profile='legacy_30hz_v1')
    Path(task['source']).mkdir()
    return cfg,task


def test_legacy_migration_strict_validation_save_and_version(tmp_path,monkeypatch):
    cfg,t=runtime_environment(tmp_path,monkeypatch)
    t.pop('group_policies');t['delete_raw']=False
    migrated=config.validate(cfg);t=migrated['tasks'][0]
    assert all(not p['delete_raw'] and p['upload'] for p in t['group_policies'].values())
    assert [g for g,p in t['group_policies'].items() if p['convert']]==['A','B']
    first,_=config.runtime(migrated,t)
    t['group_policies']['D']['convert']=True
    other,spec=config.runtime(migrated,t)
    assert other!=first and [r['group'] for r in spec['capture']['routes']]==['A','B','D']
    from convest.gui.manager import Manager
    m=Manager();m.save(migrated)
    assert Manager().settings['tasks'][0]['group_policies']==t['group_policies']
    invalid=copy.deepcopy(migrated);invalid['tasks'][0]['group_policies']=None
    with pytest.raises(ValueError):config.validate(invalid)
    for group,key in [('C','convert'),('D','delete_raw')]:
        invalid=copy.deepcopy(migrated);invalid['tasks'][0]['group_policies'][group][key]=True
        if key=='delete_raw':invalid['tasks'][0]['group_policies'][group]['upload']=False
        with pytest.raises(ValueError):config.validate(invalid)


@pytest.mark.parametrize('group,convert,upload',[('C',False,True),('D',False,True),('A',False,True),('D',True,False),('C',False,False)])
def test_runtime_direct_class_archive_only_and_conversion_only(tmp_path,monkeypatch,group,convert,upload):
    cfg,t=runtime_environment(tmp_path,monkeypatch)
    (Path(t['source'])/group).mkdir();t['source']=str(Path(t['source'])/group)
    t['group_policies'][group].update(convert=convert,upload=upload,delete_raw=False)
    root,spec=config.runtime(cfg,t)
    assert [r['group'] for r in spec['capture']['routes']]==([group] if convert else [])
    assert spec['capture']['allow_archive_only']
    if convert:assert spec['capture']['routes'][0]['upload_raw'] is upload
    assert set(raw_archive.groups(spec))=={group}
    with capture_context(spec['capture']) as cap:
        # Empty conversion routes are a legitimate idle archive workflow.
        if not convert:assert cap.db.execute('select count(*) from jobs').fetchone()[0]==0


@pytest.mark.parametrize('group',['A','C','D'])
@pytest.mark.parametrize('fail',[False,True])
def test_archive_only_category_release_and_failed_backup_retains(gui_spec,tmp_path,monkeypatch,group,fail):
    s=raw_archive_spec(gui_spec,tmp_path);c=s['capture'];c['routes']=[]
    t=s['task'];t['group_policies']=defaults(False)
    for p in t['group_policies'].values():p.update(upload=False,convert=False,delete_raw=False)
    t['group_policies'][group].update(upload=True,delete_raw=True)
    source=Path(t['source'])/group/'episode7';source.mkdir(parents=True)
    (source/'data.db3').write_bytes(b'archive-only original bytes')
    (source/'metadata.yaml').write_text('archive only; no content conversion')
    monkeypatch.setattr(raw_archive,'check_raw_ready',lambda *a,**kw:(_ for _ in ()).throw(AssertionError('archive-only must not decode')))
    def send(*a,**kw):
        if fail:raise OSError('offline')
        return local_transfer(*a,**kw)
    monkeypatch.setattr(raw_archive,'transfer',send);monkeypatch.setattr(raw_archive,'verify_backup',local_verify)
    with capture_context(c) as cap,raw_archive.context(s) as archive:
        now=time.time_ns();raw_archive.scan(s,archive,cap,now);raw_archive.scan(s,archive,cap,now+2*10**9)
        assert source.exists() is fail
        assert archive.get('sharpa-'+group,'episode7')['state']==('retry' if fail else 'deleted')
        assert not cap.rows()


@pytest.mark.parametrize('oss',[False,True])
def test_enabled_D_converts_seals_with_AB_delivers_and_is_not_legacy_cleanup(gui_spec,tmp_path,monkeypatch,oss):
    s=raw_archive_spec(gui_spec,tmp_path);c=s['capture'];t=s['task'];t['group_policies']=defaults(False)
    t['group_policies']['D'].update(convert=True,delete_raw=True)
    if oss:
        from convest.gui import oss_remote,oss_transfer
        s['training_delivery']={'mode':'oss','final_root':str(Path(t['normal_root']).parents[2]),'transit_root':str(tmp_path/'oss')}
        monkeypatch.setattr(oss_remote,'require_oss_mount',lambda root:None)
        monkeypatch.setattr(oss_remote,'require_final_mount',lambda root:None)
        monkeypatch.setattr(oss_transfer,'call',lambda target,q,**kw:oss_remote.run(q,kw.get('progress',lambda **event:None)))
        def send(target,source,request,pending,total,progress):
            import io
            data=b''.join((Path(source)/name).read_bytes() for name in pending)
            oss_remote.receive({**request,'paths':pending},io.BytesIO(data))
        monkeypatch.setattr(oss_transfer,'stream_files',send)
    d=copy.deepcopy(c['routes'][0]);d.update(id='sharpa-D',group='D',source=str(Path(t['source'])/'D'),output=str(Path(c['local_batch_root'])/'sharpa/D'))
    d['conversion']['source_root']=d['source'];Path(d['source']).mkdir()
    c['routes'].append(d);c['batch_group_size']=3
    for r in c['routes']:r.update(batch_group_size=3,batch_name_format='seal-mmdd-v1')
    c['route_targets']={r['id']:{'raw':str(Path(t['raw_root'])/r['group'])} for r in c['routes']}
    c['group_policies']=t['group_policies'];s['training']['group_policies']=t['group_policies']
    original=[bag(c,i,1) for i in range(3)]
    with capture_context(c) as cap:
        ready(c,cap)
        assert all(j['state']=='converted' for j in cap.rows())
        batches=[BatchPublisher(r,c['fingerprint']).status()[0] for r in c['routes']]
        assert all(b['state']=='sealed' and b['group_ready'] and b['group_total']==3 for b in batches)
        assert len({b['group_id'] for b in batches})==1
        for _ in range(6):assert worker.capture_upload(s,cap)
        assert original[0].exists() and original[1].exists() and not original[2].exists()
        assert (Path(t['raw_root'])/'D/episode1/metadata.yaml').is_file()
    monkeypatch.setattr(retention,'verify_backup',local_verify)
    with training.context(s['training']) as db:
        active=worker.prepare_training(s['training'],db)
        assert [r['group'] for r in active['capture']['routes']]==['A','B','D']
        training.discover(active,db)
        for _ in range(3):assert training.process_once(active,db)
        assert all(r['state']=='local_ready' for r in db.execute('select state from tasks'))
        for _ in range(3):assert worker.training_upload(s,db)
        assert all(r['state']=='uploaded' for r in db.execute('select state from tasks'))
        def forbidden(*a,**kw):raise AssertionError('Enabled D must use normal verified cleanup')
        monkeypatch.setattr(cleanup_work,'legacy_cd',forbidden)
        result=cleanup.sweep(s,db,apply=False,allow_legacy_cd=True)
        assert len(result)==3 and all(r['status']=='candidate' for r in result),result
        result=cleanup.sweep(s,db,apply=True)
        assert all(r['status']=='released' for r in result),result
    assert list((Path(t['normal_root'])/'D').glob('*/meta/info.json'))
    assert list((Path(t['speedup_root'])/'D').glob('*/meta/info.json'))


def test_conversion_only_never_enqueues_or_uploads_raw_and_keeps_source(gui_spec,tmp_path,monkeypatch):
    s=raw_archive_spec(gui_spec,tmp_path);c=s['capture'];t=s['task'];c['routes']=c['routes'][:1]
    t['group_policies']=defaults(False);t['group_policies']['A'].update(upload=False,delete_raw=False)
    c['routes'][0].update(upload_raw=False,delete_raw_after_upload=False,batch_group_size=1,batch_name_format='seal-mmdd-v1')
    c['batch_group_size']=1
    source=bag(c,0,1)
    with capture_context(c) as cap:
        ready(c,cap)
        payloads=[json.loads(r['payload']) for r in cap.db.execute('select payload from uploads')]
        assert len(payloads)==1 and payloads[0]['kind']=='batch'
        assert worker.capture_upload(s,cap)
        assert source.exists() and not (Path(t['raw_root'])/'A/episode1').exists()
        assert list((Path(t['lerobot_root'])/'A').glob('*/meta/info.json'))
    monkeypatch.setattr(retention,'verify_backup',local_verify)
    with training.context(s['training']) as db:
        training.discover(s['training'],db);assert training.process_once(s['training'],db)
        assert worker.training_upload(s,db)
        result=cleanup.sweep(s,db,apply=True)
        assert all(r['status']=='released' for r in result),result
    assert source.exists() and not (Path(t['raw_root'])/'A/episode1').exists()


def test_enabled_conversion_waiting_never_deletes_after_backup(gui_spec,tmp_path,monkeypatch):
    s=raw_archive_spec(gui_spec,tmp_path);t=s['task'];t['group_policies']=defaults(True)
    source=bag(s['capture'],0,1)
    monkeypatch.setattr(raw_archive,'transfer',local_transfer);monkeypatch.setattr(raw_archive,'verify_backup',local_verify)
    with capture_context(s['capture']) as cap,raw_archive.context(s) as archive:
        now=time.time_ns();raw_archive.scan(s,archive,cap,now);raw_archive.scan(s,archive,cap,now+2*10**9)
        assert source.exists() and archive.get('sharpa-A','episode1')['state']=='uploaded'
        cap.put('sharpa-A','episode1',None,'failed',error='conversion failed')
        raw_archive.scan(s,archive,cap,now+4*10**9)
        assert source.exists()
