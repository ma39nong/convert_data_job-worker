"""DAgger compatibility across discovery, ingest, cleaning and actual conversion."""
import json
from pathlib import Path
import sqlite3
import pytest
import yaml
from conversion_helpers import make_conversion_bag
from convest.config import WORKSPACE,load_config,atomic_json
from convest.sources.gello_rosbag2 import discover,load_collection_state,snapshot
from convest.jobs import check_ready
from convest.ingest.inputs import check_input,stage_input,snapshot as ingest_snapshot
from bag_worker.idle import trim_bag


def dagger_bag(root):
    bag=make_conversion_bag(root,'sharpa',frames=12)
    (bag/'collection_state.json').unlink()
    meta=yaml.safe_load((bag/'metadata.yaml').read_text())['rosbag2_bagfile_information']
    with sqlite3.connect(bag/'data.db3') as db:lo,hi=db.execute('SELECT min(timestamp),max(timestamp) FROM messages').fetchone()
    report=dict(status='COMPLETE',started_unix_ns=lo-10**7,ended_unix_ns=hi+10**7,
                topics={e['topic_metadata']['name']:e['topic_metadata']['type'] for e in meta['topics_with_message_count']},
                counts={e['topic_metadata']['name']:e['message_count'] for e in meta['topics_with_message_count']})
    (bag/'episode.json').write_text(json.dumps(dict(episode_uid='dagger-episode-identity',
        quality=dict(grade='B',execution=dict(outcome='FINISHED',returncode=130,recorder_closed=True)),
        run_summary={'recording.json':report})))
    return bag


def test_dagger_discover_does_full_readonly_postflight(tmp_path):
    bag=dagger_bag(tmp_path/'episode1');before=snapshot(bag)
    item=discover(bag)[0]
    assert item['eligible'],item
    assert item['source_recording_id']=='dagger-episode-identity'
    assert item['source_start_ns']==10**9 and item['source_end_ns']>item['source_start_ns']
    assert snapshot(bag)==before and not (bag/'collection_state.json').exists()
    doc=json.loads((bag/'episode.json').read_text());doc['run_summary']['recording.json']['status']='FAILED'
    (bag/'episode.json').write_text(json.dumps(doc))
    assert not discover(bag)[0]['eligible']


@pytest.mark.parametrize('legacy',[False,True])
def test_dagger_ingest_stage_and_trim_keep_original_completion_proof(tmp_path,legacy):
    raw=dagger_bag(tmp_path/'source'/'episode1')
    if legacy:legacy_hands(raw,get_typestore(Stores.ROS2_HUMBLE))
    before=ingest_snapshot(raw)
    cfg=load_config(WORKSPACE/'configs/sharpa.yaml');contract=yaml.safe_load(Path(cfg['contract']).read_text())
    ready=check_ready(raw,contract,cfg['schema_dir'])
    assert ready['collection_state_sha256'] is None and ready['lifecycle_state_file']=='episode.json'
    route=dict(conversion=cfg,robot='sharpa',group='B')
    proof=check_input(raw,route,before)
    copied=tmp_path/'working'/'episode1';receipt=stage_input(raw,copied,proof)
    receipt.assert_unchanged()
    assert discover(copied)[0]['eligible']
    cleaned=tmp_path/'cleaned'/'episode1'
    trim_bag(copied,cleaned,image_time_basis='capture')
    normalized=json.loads((cleaned/'source_collection_state.json').read_text())
    assert normalized['adapter']=='dagger-rosbag-postflight-v1'
    assert normalized['original_evidence']['recording']['status']=='COMPLETE'
    assert discover(cleaned)[0]['eligible']
    assert ingest_snapshot(raw)==before


@pytest.mark.parametrize('legacy',[False,True])
def test_dagger_real_multimodal_conversion_verifies_against_original(tmp_path,legacy):
    pytest.importorskip('pyarrow');pytest.importorskip('av')
    from convest.sources import robot_rosbag2 as source
    from convest.recipes.multimodal import prepare,output_segments
    from convest.formats.multimodal import write_segment,reindex_segment,write_metadata
    from convest.verify import verify
    raw=dagger_bag(tmp_path/'episode1')
    if legacy:legacy_hands(raw,get_typestore(Stores.ROS2_HUMBLE))
    before=snapshot(raw)
    cfg=load_config(WORKSPACE/'configs/sharpa.yaml');cfg['source_root']=str(raw)
    contract=yaml.safe_load(Path(cfg['contract']).read_text())
    item=discover(raw)[0];assert item['eligible'],item
    out=tmp_path/'dataset';out.mkdir()
    with source.Bag(raw,cfg['schema_dir']) as bag:
        streams,aligned=prepare(source,bag,item,cfg,contract)
        assert aligned.action.shape[1]==58
        assert np.min(aligned.action)>-100
        spec=output_segments(item,aligned,cfg)[0]
        ep=write_segment(out,bag,streams,aligned,spec['bounds'],0,0,cfg,contract,spec)
        reindex_segment(out,ep,0,0)
        for relative in ep['paths']:(out/'final'/relative).replace(out/relative)
    record=dict(source=str(raw),source_snapshot=before,alignment=aligned.report,episodes=[ep])
    write_metadata(out,[record],cfg);atomic_json(out/'conversion/manifest.json',{'config':cfg})
    atomic_json(out/'conversion/records/000000.json',record)
    verified=verify(out,compare_source=True)
    assert verified['episodes']==1 and verified['lossless_sensor_rows_compared']==12*21
    assert snapshot(raw)==before


import numpy as np
from convest.sources import dagger_rosbag_lifecycle as life
from rosbags.typesys import Stores,get_typestore

def legacy_hands(path,store,filename='data.db3'):
    """Keep actual SDK hand targets in legacy 58D; poison its nonaccepted arms."""
    with sqlite3.connect(path/filename) as db:
        sides={}
        for side in ('left','right'):
            tid=db.execute('SELECT id FROM topics WHERE name=?',(f'/sharpa/{side}/command',)).fetchone()[0]
            sides[side]=db.execute('SELECT timestamp,data FROM messages WHERE topic_id=? ORDER BY timestamp',(tid,)).fetchall()
            db.execute('DELETE FROM messages WHERE topic_id=?',(tid,));db.execute('DELETE FROM topics WHERE id=?',(tid,))
        tid=db.execute('SELECT max(id)+1 FROM topics').fetchone()[0]
        db.execute('INSERT INTO topics VALUES(?,?,?,?,?)',(tid,life.LEGACY_HANDS,'sensor_msgs/msg/JointState','cdr',''))
        for (rx,left),(_,right) in zip(sides['left'],sides['right']):
            l=store.deserialize_cdr(left,'sensor_msgs/msg/JointState');r=store.deserialize_cdr(right,'sensor_msgs/msg/JointState')
            names=[];positions=[]
            for side,msg in [('left',l),('right',r)]:
                names.extend([f'{side}_fr3_joint{i}' for i in range(1,8)]+[side+'_'+n for n in msg.name])
                positions.extend([-999.]*7+list(msg.position))
            msg=store.types['sensor_msgs/msg/JointState'](l.header,names,np.array(positions),np.zeros(0),np.zeros(0))
            db.execute('INSERT INTO messages(topic_id,timestamp,data) VALUES(?,?,?)',(tid,rx,bytes(store.serialize_cdr(msg,'sensor_msgs/msg/JointState'))))
        meta=yaml.safe_load((path/'metadata.yaml').read_text());m=meta['rosbag2_bagfile_information'];rows=[]
        for ident,name,kind in db.execute('SELECT id,name,type FROM topics').fetchall():
            n=db.execute('SELECT count(*) FROM messages WHERE topic_id=?',(ident,)).fetchone()[0]
            rows.append(dict(topic_metadata=dict(name=name,type=kind,serialization_format='cdr'),message_count=n))
        m['topics_with_message_count']=rows;m['message_count']=sum(e['message_count'] for e in rows)
    (path/'metadata.yaml').write_text(yaml.safe_dump(meta))
    doc=json.loads((path/'episode.json').read_text());report=doc['run_summary']['recording.json']
    report['topics']={e['topic_metadata']['name']:e['topic_metadata']['type'] for e in rows}
    report['counts']={e['topic_metadata']['name']:e['message_count'] for e in rows}
    (path/'episode.json').write_text(json.dumps(doc))

