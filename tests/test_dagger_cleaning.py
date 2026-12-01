import gzip,json
from pathlib import Path
import numpy as np
from dagger_fixture import episode
from convest.dagger.legacy_preview import build as preview
from convest.dagger.clean_preview import build as clean
from bag_worker.idle_detection import IdleConfig,detect_runs


def test_clean_preview_uses_both_measured_arms_and_preserves_source_map(tmp_path):
    raw=episode(tmp_path/'raw',interventions=1);original=tmp_path/'original';preview(raw,original)
    for side in ('left','right'):
        file=original/'streams'/f'{side}_arm_state.jsonl.gz'
        with gzip.open(file,'rt') as f:rows=[json.loads(x) for x in f]
        for i,row in enumerate(rows[1:]):row[1]=[min(i,30)*.001+max(0,i-100)*.001]*7
        with gzip.open(file,'wt') as f:f.write(''.join(json.dumps(row)+'\n' for row in rows))
    output=tmp_path/'cleaned';result=clean(original,output)
    assert result['cleaning']['deleted_seconds']>.4 and result['cleaning']['same_as_ordinary']
    assert result['videos']['cam0']['frames']<15 and result['training_export_allowed'] is False
    t=json.loads((output/'timeline.json').read_text());assert t['time_map']
    assert all('source_timestamp_ns' in row for row in t['contexts'])
    # One arm moving keeps the interval, regardless of the other arm.
    times=np.arange(100)*10_000_000;positions=np.zeros((100,14));positions[:,7]=np.arange(100)*.001
    assert detect_runs(times,positions,np.ones(100,bool),IdleConfig())==[]


def test_training_chunks_stop_at_removed_idle_even_inside_one_human_segment(tmp_path):
    from dagger_fixture import CARD
    from convest.dagger.export import write_package,load_action_chunk
    import pyarrow.parquet as pq
    raw=episode(tmp_path/'raw',interventions=1,arm_idle=(53,72));output=tmp_path/'bc'
    write_package(raw,output,CARD,purpose='bc',cameras={},numeric_only=True)
    table=pq.read_table(output/'data/chunk-000/episode_000000.parquet').to_pydict()
    ids=np.asarray(table['dagger.clean_segment_id']);mask=np.asarray(table['dagger.action_mask'])
    assert len(set(ids))>1
    start=int(np.flatnonzero((ids==0)&mask[:,0])[0]);boundary=int(np.flatnonzero(ids!=ids[start])[0])
    assert mask[boundary:,0].any()  # Human follow continues after the removed hold.
    chunk=load_action_chunk(output,start,50)
    assert chunk['action_mask'][:boundary-start,0].all()
    assert not chunk['action_mask'][boundary-start:].any()
    trim=json.loads((output/'meta/trim_report.json').read_text());assert trim['deleted_seconds']>.02
