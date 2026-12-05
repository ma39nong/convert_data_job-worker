import json
from pathlib import Path

import pytest

from dagger_fixture import episode, seal
from convest.dagger import config, directory_layout as layout, retention
from convest.dagger.common import write_json
from convest.dagger.worker import Engine


def settings(tmp_path):
    cfg=config.defaults()
    cfg.update(local_output=str(tmp_path/'out'),source=str(tmp_path/'raw'),
               upload_raw=False,upload_202=False,upload_28=False,stable_seconds=0,batch_size=2)
    return cfg


def member(key,number,day='20261204',group='A'):
    return dict(id=key,uid=key,episode=f'episode{number}',episode_number=number,
                recording_date=day,group=group,first_seen=number,state='converted',outputs={})


def test_recording_uses_shanghai_start_time_and_rejects_guesses():
    # 2026-12-03 16:00:00 UTC is December 4 in Shanghai.
    from datetime import datetime,timezone
    stamp=int(datetime(2026,12,3,16,tzinfo=timezone.utc).timestamp())*10**9
    assert layout.recording({'start_time_ns':stamp},'episode184')==dict(recording_date='20261204',episode_number=184)
    for info,name in [({},'episode184'),({'start_time_ns':0},'episode184'),({'start_time_ns':stamp},'unknown')]:
        with pytest.raises(ValueError):layout.recording(info,name)


def test_old_specs_keep_paths_identity_and_defaults_are_new(tmp_path):
    cfg=settings(tmp_path);assert layout.dated(cfg)
    old={k:v for k,v in cfg.items() if k!='directory_layout'}
    loaded=config.validate(old)
    assert not layout.dated(loaded)
    assert config.identity(old)==config.identity(loaded)
    e=Engine(tmp_path/'runs/old',loaded)
    assert layout.raw_destination(e,{'group':'A','episode':'episode184'})==Path(cfg['raw_root'])/'A/episode184'
    assert layout.training_destination(loaded,{'id':'old'},'normal','A')==Path(cfg['normal_root'])/'A/old'
    assert all(cfg[k].endswith('/dagger') for k in ('raw_root','lerobot_root'))
    for key,kind in [('normal_root','full'),('bc_root','BC'),('recap_root','RECAP')]:
        assert cfg[key]==config.TRAIN+'/normal/dagger/'+kind


def test_seal_splits_dates_and_grades_and_preserves_range_names_on_restart(tmp_path):
    cfg=settings(tmp_path);cfg['batch_size']=3;e=Engine(tmp_path/'runs/new',cfg)
    items=[member('a',184),member('b',203),member('c',185,group='B'),member('d',204,'20261205')]
    e.state['items']={i['id']:i for i in items}
    e.finish_batch=lambda b:None
    e.seal()
    assert [(b['id'],b['members']) for b in e.state['batches']]==[
        ('20261204_184_203',['a','c','b'])]
    assert e.state['batches'][0]['package_names']=={'A':'20261204_184_203','B':'20261204_185_185'}
    e.seal(manual=True)
    assert e.state['batches'][-1]['id']=='20261205_204_204'
    again=Engine(e.root,cfg);again.finish_batch=lambda b:None;again.seal(manual=True)
    assert len(again.state['batches'])==2
    b=e.state['batches'][0]
    assert layout.training_destination(cfg,b,'normal','A')==Path(cfg['normal_root'])/'20261204/A/20261204_184_203'
    assert layout.training_destination(cfg,b,'RECAP','A')==Path(cfg['recap_root'])/'20261204/A/20261204_184_203'


def test_name_reservations_survive_tasks_retry_and_same_range(tmp_path):
    cfg=settings(tmp_path);e=Engine(tmp_path/'runs/one',cfg);a=[member('a',184),member('b',203)]
    assert layout.range_name(e,a,'BC/early')=='20261204_184_203'
    assert layout.range_name(e,a,'BC/early')=='20261204_184_203'
    assert layout.range_name(e,[member('c',184),member('d',203)],'BC/early')=='20261204_184_203_02'
    other=Engine(tmp_path/'runs/two',cfg)
    assert layout.range_name(other,a,'BC/early')=='20261204_184_203_03'
    assert layout.range_name(other,a,'BC/retry')=='20261204_184_203'


def test_gui_upgrades_editable_settings_without_rewriting_old_specs(tmp_path):
    old=settings(tmp_path);old.pop('directory_layout')
    old['raw_root']=config.DATA+'/mcap/sharpa/full-block-more/dagger-data-early'
    old['normal_root']=config.TRAIN+'/normal/full-block-more/dagger/dagger-data-retry'
    old['bc_root']='/custom/bc'
    saved=tmp_path/'settings.json';write_json(saved,old);before=saved.read_bytes()
    new=config.for_gui(config.load(tmp_path))
    assert layout.dated(new) and new['raw_root']==config.defaults()['raw_root']
    assert new['normal_root']==config.defaults()['normal_root'] and new['bc_root']=='/custom/bc'
    assert not layout.dated(config.validate(old)) and saved.read_bytes()==before


def test_gui_moves_previous_dated_builtin_roots_to_shared_scene(tmp_path):
    cfg=settings(tmp_path)
    for key,kind in [('normal_root','normal'),('bc_root','BC'),('recap_root','RECAP')]:
        cfg[key]=config.TRAIN+'/'+kind+'/full-block-more/dagger'
    before=dict(cfg);new=config.for_gui(cfg)
    assert cfg==before
    for key,kind in [('normal_root','normal'),('bc_root','BC'),('recap_root','RECAP')]:
        assert new[key]==config.TRAIN+'/normal/dagger/'+('full' if kind=='normal' else kind)


def test_gui_moves_intermediate_scene_roots_to_existing_normal(tmp_path):
    cfg=settings(tmp_path)
    for key,kind in [('normal_root','normal'),('bc_root','BC'),('recap_root','RECAP')]:
        cfg[key]=config.TRAIN+'/full-block-more/dagger/'+kind
    before=dict(cfg);new=config.for_gui(cfg)
    assert cfg==before
    for key,kind in [('normal_root','full'),('bc_root','BC'),('recap_root','RECAP')]:
        assert new[key]==config.TRAIN+'/normal/dagger/'+kind


def test_dated_raw_archive_shared_references_retry_and_retention_proof(tmp_path):
    path=episode(tmp_path/'raw',name='episode184',grade='C',interventions=1)
    cfg=settings(tmp_path);cfg['upload_raw']=True
    e=Engine(tmp_path/'runs/new',cfg);e.scan();item=next(iter(e.state['items'].values()))
    calls=[];assets=[]
    def offline(*args):
        calls.append(args[2]);raise OSError('offline')
    e.transfer=offline;e.archive(item)
    assert item['raw_state']=='retry'
    item['raw_retry']=0
    e.transfer=lambda *a,**k:(calls.append(a[2]) or {'committed':True})
    e.deliver_assets=lambda *a,**k:assets.append((a,k))
    e.archive(item)
    expected=Path(cfg['raw_root'])/'20231115/C/episode184'
    assert calls==[expected,expected]
    assert assets[0][0][0]['task']['raw_root']==str(Path(cfg['raw_root'])/'20231115')
    e.verify_backup=lambda *a:None
    retention.verify_raw(e,item)
    assert assets[-1][1]['verify_only']
    item['raw_destination']=str(expected.parent/'wrong')
    with pytest.raises(ValueError,match='完整备份凭据'):retention.verify_raw(e,item)
    assert path.exists()


def test_missing_recording_date_never_archives_or_converts(tmp_path):
    path=episode(tmp_path/'raw',interventions=1)
    info=json.loads((path/'episode.json').read_text());info.pop('start_time_ns')
    write_json(path/'episode.json',info);seal(path)
    cfg=settings(tmp_path);e=Engine(tmp_path/'runs/new',cfg);e.tick()
    item=next(iter(e.state['items'].values()))
    assert item['state']=='needs_fix' and 'start_time_ns' in item['error']
    assert not e.state['batches'] and path.exists()


def test_bc_complete_lerobot_packs_by_date_reason_and_range_retry(tmp_path):
    from test_dagger_purposes_v2 import fixture
    from convest.dagger.purposes_v2 import derive_v2
    from convest.dagger.bc_queue import enqueue,tick
    from convest.dagger.training import verify
    normal=tmp_path/'normal';fixture(normal,uid='sample')
    shards=tmp_path/'shards';derive_v2(normal,shards,'BC')
    cfg=settings(tmp_path);cfg.update(bc_batch_size=1,upload_28=True)
    e=Engine(tmp_path/'runs/new',cfg)
    e.state['items']['sample']=member('sample',184)
    for reason in ('F01_early','F02_retry'):
        enqueue(e,shards/reason,'A','mother')
    attempted=[]
    def offline(server,path,target,*args):
        attempted.append(str(target));raise OSError('offline')
    e.transfer=offline;tick(e)
    assert len(e.state['bc_queue']['batches'])==2
    e.transfer=lambda server,path,target,*a:(attempted.append(str(target)) or {'committed':True})
    e.verify_backup=lambda *a:None;tick(e,force=True)
    batches=e.state['bc_queue']['batches']
    for b in batches:
        assert b['state']=='completed' and b['id']=='20261204_184_184'
        expected=Path(cfg['bc_root'])/'20261204'/b['reason']/b['id']
        assert b['proof']['destination']==str(expected)
        assert verify(b['path'])['episodes']>=1
        p=json.loads((Path(b['path'])/'processing/episode_000000.json').read_text())
        assert p['episode_number']==184 and p['source_episode_uid']=='sample'
    assert attempted[:2]==attempted[2:]


def test_bc_new_day_seals_previous_day_without_mixing_clips(tmp_path):
    from test_dagger_purposes_v2 import fixture
    from convest.dagger.purposes_v2 import derive_v2
    from convest.dagger.bc_queue import enqueue,tick
    from convest.dagger.training import verify
    cfg=settings(tmp_path);cfg['bc_batch_size']=2
    e=Engine(tmp_path/'runs/new',cfg)
    for uid,day,number in [('first','20261204',184),('second','20261205',190)]:
        normal=tmp_path/uid;fixture(normal,uid=uid)
        shards=tmp_path/(uid+'-shards');derive_v2(normal,shards,'BC')
        e.state['items'][uid]=member(uid,number,day)
        enqueue(e,shards/'F01_early','A','mother-'+uid)
    tick(e)
    batches=e.state['bc_queue']['batches']
    assert len(batches)==1 and batches[0]['id']=='20261204_184_184'
    tick(e,force=True)
    assert [b['recording_date'] for b in batches]==['20261204','20261205']
    for b in batches:
        # Internal source pieces stay within one complete intervention episode.
        assert len(b['clips'])==1 and verify(b['path'])['episodes']==1
