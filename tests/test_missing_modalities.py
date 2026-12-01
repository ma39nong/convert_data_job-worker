"""Missing acquisition is explicit; existing gaps never become synthetic good data."""
import json
import sqlite3
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
import yaml
from conversion_helpers import make_conversion_bag
from test_mcap_input import to_mcap
from convest.config import WORKSPACE,load_config
from convest import jobs,pipeline
from convest.sources.robot_rosbag2 import modalities,missing_policies
from convest.quality import RecordingRejected


def config(source):
    cfg=load_config(WORKSPACE/'configs/sharpa.yaml')
    cfg.update(source_root=str(source),convert_head_depth=True,convert_wrist_depth=True,convert_hand_tactile=True,
               **{k:'skip' for k in missing_policies()})
    cfg['zero_fill_shapes']={k:([6] if s['kind']=='wrench' else [8,8]) for k,s in modalities('sharpa',cfg).items()}
    return cfg


@pytest.mark.parametrize('fmt',['rosbag','mcap'])
@pytest.mark.parametrize('missing',['head_depth','wrist_depth','hand_tactile'])
def test_missing_zero_actual_conversion_independent_verify_and_tamper(tmp_path,monkeypatch,fmt,missing):
    raw=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={
        'convert_head_depth':missing!='head_depth','convert_wrist_depth':missing!='wrist_depth','convert_hand_tactile':missing!='hand_tactile'})
    if fmt=='mcap':to_mcap(raw,'sharpa',standard=True,video=True,rvl=True)
    cfg=config(raw.parent)
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job'
    assert jobs.run(cfg,out,episodes=['episode1'])==0
    summary=json.loads((out/'summary.json').read_text());assert summary['completed']==1,summary
    dataset=out/'dataset';info=json.loads((dataset/'meta/info.json').read_text())
    file=next(dataset.glob('data/**/*.parquet'));table=pq.read_table(file)
    names=info['features']['audit.modality_available']['names']
    flags=np.array(table['audit.modality_available'].to_pylist())
    from convest.sources.robot_rosbag2 import policy_key
    for col,key in enumerate(names):
        absent=policy_key(modalities('sharpa',cfg)[key])==missing+'_missing_policy'
        assert (flags[:,col]==int(not absent)).all()
        if absent:assert not np.asarray(table[key].to_pylist()).any()
    from convest.verify import verify
    # Independent source oracle has already passed in jobs.run. Verify markers even without source.
    col=next(i for i,k in enumerate(names) if not flags[0,i]);flags[:,col]=2
    from convest.formats.multimodal import nested_array
    table=table.set_column(table.column_names.index('audit.modality_available'),'audit.modality_available',nested_array(flags.astype('uint8')))
    pq.write_table(table,file)
    assert verify(dataset,compare_source=False,raise_on_error=False)['status']=='failed'


def test_error_excludes_whole_episode_and_next_is_converted(tmp_path,monkeypatch):
    first=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={'convert_hand_tactile':False,'convert_wrist_depth':True})
    make_conversion_bag(tmp_path/'input/episode2','sharpa',conversion_config={'convert_wrist_depth':True})
    cfg=config(first.parent);cfg['hand_tactile_missing_policy']='error'
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job';jobs.run(cfg,out)
    summary=json.loads((out/'summary.json').read_text())
    assert summary['excluded']==1 and summary['completed']==1 and summary['failed']==0,summary
    assert not (out/'cleaned/episode1').exists()


def test_stable_input_missing_error_returns_exclusion_proof(tmp_path):
    from convest.ingest.inputs import check_input,snapshot
    raw=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={'convert_hand_tactile':False,'convert_wrist_depth':True})
    cfg=config(raw.parent);cfg['hand_tactile_missing_policy']='error'
    proof=check_input(raw,{'robot':'sharpa','group':'A','conversion':cfg},snapshot(raw))
    assert proof['modality_rejection']['details']['policy']=='missing_modality'
    assert proof['content_identity'] and all(f['sha256'] for f in proof['files'])


def test_partial_recorded_gap_is_never_zero_filled(tmp_path):
    from convest.sources.robot_rosbag2 import Bag,read_streams
    from convest.recipes.multimodal import prepare,output_segments
    from convest.sources.gello_rosbag2 import discover
    raw=make_conversion_bag(tmp_path/'episode1','sharpa',frames=40,conversion_config={'convert_wrist_depth':True})
    with sqlite3.connect(raw/'data.db3') as db:
        tid=db.execute("select id from topics where name='/cam0/depth/image_raw'").fetchone()[0]
        db.execute('delete from messages where topic_id=? and timestamp between ? and ?',(tid,1_300_000_000,1_700_000_000))
    cfg=config(raw.parent);contract=yaml.safe_load(Path(cfg['contract']).read_text())
    from convest.sources import robot_rosbag2 as source
    with Bag(raw,cfg['schema_dir']) as bag:
        streams,aligned=prepare(source,bag,discover(raw)[0],cfg,contract)
        assert not getattr(streams['observation.depths.cam0'],'not_collected',False)
        with pytest.raises(RecordingRejected):output_segments(discover(raw)[0],aligned,cfg)


def test_unknown_depth_geometry_is_excluded_not_guessed(tmp_path):
    raw=make_conversion_bag(tmp_path/'episode1','sharpa',conversion_config={'convert_head_depth':False,'convert_wrist_depth':True})
    cfg=config(raw.parent);cfg.pop('zero_fill_shapes')
    with pytest.raises(RecordingRejected,match='补零尺寸'):
        jobs.check_ready(raw,yaml.safe_load(Path(cfg['contract']).read_text()),cfg['schema_dir'],conversion_config=cfg)


@pytest.mark.parametrize('worker_kind',['capture','ingest'])
def test_worker_error_is_terminal_and_continues_to_next(service,worker_kind):
    import time
    cfg=service;route=cfg['routes'][0]
    route['conversion'].update(config(Path(route['source'])))
    route['conversion']['hand_tactile_missing_policy']='error'
    make_conversion_bag(Path(route['source'])/'episode1','sharpa',conversion_config={'convert_hand_tactile':False,'convert_wrist_depth':True})
    make_conversion_bag(Path(route['source'])/'episode2','sharpa',conversion_config={'convert_wrist_depth':True})
    if worker_kind=='capture':
        from convest.capture.worker import context,scan
        cfg.update(remote_raw_root=str(Path(cfg['state_root'])/'remote-raw'),remote_dataset_root=str(Path(cfg['state_root'])/'remote-data'),require_mount=None)
        for r in cfg['routes']:r['history']={'mode':'all','episodes':[]}
        context_manager=context
    else:
        from convest.ingest.worker import worker_context,scan
        context_manager=worker_context
    with context_manager(cfg) as q:
        t=time.time_ns();scan(cfg,q,now_ns=t);scan(cfg,q,now_ns=t+2_000_000_000)
        assert q.get(route['id'],'episode1')['state']=='excluded'
        assert q.get(route['id'],'episode2')['state']==('converted' if worker_kind=='capture' else 'published')
        before=q.get(route['id'],'episode1')['updated_ns']
        scan(cfg,q,now_ns=t+4_000_000_000)
        assert q.get(route['id'],'episode1')['updated_ns']==before


def test_mixed_presence_episodes_share_same_dataset_schema(tmp_path,monkeypatch):
    first=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={'convert_hand_tactile':False,'convert_wrist_depth':True})
    make_conversion_bag(tmp_path/'input/episode2','sharpa',conversion_config={'convert_wrist_depth':True})
    cfg=config(first.parent)
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job';assert jobs.run(cfg,out)==0
    summary=json.loads((out/'summary.json').read_text());assert summary['completed']==2,summary
    from convest.verify import verify
    assert verify(out/'dataset',compare_source=True)['episodes']==2


def test_policy_saved_and_forwarded_per_task(tmp_path,monkeypatch):
    from convest.gui import config as gui
    from convest.capture import config as capture_config
    from convest.gui.manager import Manager
    monkeypatch.setattr(gui,'ROOT',tmp_path/'outputs/gui')
    monkeypatch.setattr(capture_config,'WORKSPACE',tmp_path)
    monkeypatch.setattr(capture_config,'load_config',lambda _:load_config(WORKSPACE/'configs/sharpa.yaml'))
    m=Manager();task=m.settings['tasks'][0]
    old,spec=gui.runtime(m.settings,task)
    assert all(task[k]=='error' for k in missing_policies())
    task['hand_tactile_missing_policy']='skip';m.save(m.settings)
    new=Manager();saved=new.settings['tasks'][0]
    changed,spec=gui.runtime(new.settings,saved)
    assert changed!=old and saved['hand_tactile_missing_policy']=='skip'
    assert spec['capture']['routes'][0]['conversion']['hand_tactile_missing_policy']=='skip'
    saved['head_depth_missing_policy']='unknown'
    with pytest.raises(ValueError):gui.validate(new.settings)

# Shared integration fixture only; it creates isolated local queues and no network uploads.
from test_ingest import service


def test_cleaner_cannot_turn_a_recorded_modality_into_uncollected(tmp_path,monkeypatch):
    raw=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={'convert_wrist_depth':True})
    cfg=config(raw.parent)
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job';assert jobs.run(cfg,out)==0
    cleaned=out/'cleaned/episode1'
    meta=yaml.safe_load((cleaned/'metadata.yaml').read_text())['rosbag2_bagfile_information']
    assert meta['convest_original_message_counts']['/cam0/depth/image_raw']>0
    for file in cleaned.glob('*.db3'):
        with sqlite3.connect(file) as db:db.execute("delete from messages where topic_id in (select id from topics where name='/cam0/depth/image_raw')")
    from convest.sources.robot_rosbag2 import Bag,read_streams
    with Bag(cleaned,cfg['schema_dir']) as bag:
        with pytest.raises(ValueError,match='no retained samples'):
            read_streams(bag,yaml.safe_load(Path(cfg['contract']).read_text()),cfg)


def test_default_sharpa_zero_profile_writes_real_sized_tactile_arrays(tmp_path,monkeypatch):
    raw=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config={'convert_hand_tactile':False})
    cfg=load_config(WORKSPACE/'configs/sharpa.yaml');cfg.update(source_root=str(raw.parent),hand_tactile_missing_policy='skip')
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job';assert jobs.run(cfg,out)==0
    info=json.loads((out/'dataset/meta/info.json').read_text())
    assert info['features']['observation.tactile.left.thumb.deformation']['shape']==[240,240]
    assert info['features']['observation.tactile.left.thumb.wrench']['shape']==[6]
