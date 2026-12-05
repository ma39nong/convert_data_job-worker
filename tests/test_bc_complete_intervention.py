import json
from pathlib import Path
import numpy as np
import pytest
from test_dagger_purposes_v2 import fixture
from convest.dagger.purposes_v2 import derive_v2,rows,cut_images
from convest.dagger.training import DatasetWriter,verify
from convest.dagger.bc_intervention import verify_segments
from convest.dagger.common import digest
from convest.dagger.bc_queue import enqueue,tick
from convest.dagger.config import defaults
from convest.dagger.worker import Engine


def metadata(root,ei=0):
 return json.loads((root/f'processing/episode_{ei:06d}.json').read_text())


def test_one_intervention_spans_normal_children_and_cleaning_hole(tmp_path):
 source=tmp_path/'source';fixture(source)
 info=json.loads((source/'meta/info.json').read_text());c=rows(source,0,info);p=metadata(source)
 c['bc.max_horizon'][:]=10
 normal=tmp_path/'split-normal';w=DatasetWriter(normal,10,'normal',['original pickup'])
 for ei,(a,b) in enumerate([(0,6),(6,48)]):
  part={k:v[a:b] for k,v in c.items()};part['dagger.boundary']=np.full(b-a,ei,np.int64)
  w.add(part,cut_images(source,0,info,a,b,p['image_audit']),{**p,'parent_rows':list(range(a,b))})
 w.finish('test-native');before=digest(normal/'checksums.sha256')
 out=tmp_path/'BC';derive_v2(normal,out,'BC');early=out/'F01_early'
 assert verify(early)['episodes']==1 and verify(early)['frames']==5
 proof=metadata(early);assert proof['intervention_id']==1
 assert [(s['parent_episode_index'],s['parent_rows']) for s in proof['bc_source_segments']]==[(0,[3,4]),(1,[0,1,2])]
 cols=rows(early,0,json.loads((early/'meta/info.json').read_text()))
 assert cols['source_timestamp_ns'].tolist()==c['source_timestamp_ns'][[3,4,6,7,8]].tolist()
 assert proof['original_task_indices']==[0]*5
 assert np.all(cols['dagger.max_horizon'][:2]<=np.array([2,1])[:,None])
 assert digest(normal/'checksums.sha256')==before
 bad={**cols,'dagger.max_horizon':cols['dagger.max_horizon'].copy()};bad['dagger.max_horizon'][1,0]=2
 with pytest.raises(ValueError,match='horizon crosses'):verify_segments(bad,proof,5,10)
 bad={**cols,'dagger.intervention_id':cols['dagger.intervention_id'].copy()};bad['dagger.intervention_id'][-1]=99
 with pytest.raises(ValueError,match='mixes interventions'):verify_segments(bad,proof,5,10)


def test_twenty_complete_interventions_make_twenty_episode_package(tmp_path):
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),bc_batch_size=20,upload_28=False)
 e=Engine(tmp_path/'run',cfg)
 for i in range(21):
  normal=tmp_path/f'n{i}';fixture(normal,uid=f'uid{i}');out=tmp_path/f'bc{i}';derive_v2(normal,out,'BC')
  enqueue(e,out/'F01_early','A',f'mother{i}');tick(e)
 q=e.state['bc_queue'];assert len(q['batches'])==1
 assert verify(q['batches'][0]['path'])['episodes']==20
 assert sum(c['state']=='pending' for c in q['clips'].values())==1
 tick(e,force=True);assert verify(q['batches'][1]['path'])['episodes']==1


def test_pending_legacy_pieces_merge_without_changing_queue_identity(tmp_path):
 # Reconstruct the durable pre-change shard layout: two episodes, one correction.
 normal=tmp_path/'normal';fixture(normal);out=tmp_path/'new';derive_v2(normal,out,'BC')
 new=out/'F01_early';info=json.loads((new/'meta/info.json').read_text());c=rows(new,0,info);p=metadata(new)
 shard=tmp_path/'old/F01_early';tasks=[json.loads(x)['task'] for x in (new/'meta/tasks.jsonl').read_text().splitlines()]
 w=DatasetWriter(shard,10,'BC',tasks);w.selection_profile='reason-recap-v2'
 for segment in p['bc_source_segments']:
  a,b=segment['output_start'],segment['output_end']
  proof={k:v for k,v in p.items() if k not in ('bc_source_segments','bc_episode_unit')}
  proof.update(parent_rows=segment['parent_rows'],parent_episode_index=segment['parent_episode_index'])
  for key in ('original_coarse_stage_indices','original_task_indices'):proof[key]=p[key][a:b]
  w.add({k:v[a:b] for k,v in c.items()},cut_images(new,0,info,a,b,p['image_audit']),proof)
 w.finish('legacy-parent',reason_code='F01_early')
 assert verify(shard)['episodes']==2
 cfg=defaults();cfg.update(directory_layout='legacy-v1',local_output=str(tmp_path/'out'),bc_batch_size=1,upload_28=False)
 e=Engine(tmp_path/'run',cfg);keys=enqueue(e,shard,'A','old-mother');tick(e)
 q=e.state['bc_queue'];assert keys==['F01_early:sample:1'] and len(q['clips'][keys[0]]['pieces'])==2
 result=verify(q['batches'][0]['path']);assert result['episodes']==1 and result['frames']==5
