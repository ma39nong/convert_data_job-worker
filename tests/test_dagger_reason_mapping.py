import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
import pytest
from convest.dagger.annotation_policy import reason_mapping,STAGE_IDS
from convest.dagger.stages import label_frames,templates
from convest.dagger import config
from convest.dagger.purposes_v2 import derive_v2
from convest.dagger.training import verify
from test_dagger_purposes_v2 import fixture


def test_reason_labels_override_wrong_classifier_without_rewriting_it():
 info={'episode_uid':'one','dagger':{'segments':[{'intervention_id':1,'failure_code':'F01_early'},{'intervention_id':2,'failure_code':'F02_retry'}]}}
 contexts=[(0,{'mode':'POLICY','stage':'return','prompt':'wrong return'}),(10,{'mode':'HUMAN_LEFT','intervention_id':1,'stage':'return','prompt':'wrong return'}),(20,{'mode':'HUMAN_LEFT','intervention_id':2,'stage':None,'prompt':None})]
 mapping=reason_mapping();mapping['F01_early']='pickup';mapping['F02_retry']='adjust'
 out=label_frames(np.array([0,10,20]),contexts,info,prompt_mode='reason',reason_stage_map=mapping)
 assert out['training_stage_id'].tolist()==[0,2,3]
 assert out['training_stage_known'].tolist()==[False,True,True]
 assert out['coarse_stage_index'][0]==0
 assert out['recorded_prompt'].tolist()==['wrong return','wrong return',None]
 assert [out['tasks'][i] for i in out['task_index']]==[templates()['goal'],templates()['pickup'],templates()['adjust']]
 assert contexts[0][1]['stage']=='return'
 recorded=label_frames(np.array([0,10]),contexts,info,prompt_mode='recorded')
 assert recorded['tasks']==['wrong return'] and not recorded['training_stage_known'].any()


def test_goal_mode_accepts_no_stage_and_no_recorded_prompt():
 contexts=[(0,{'mode':'POLICY','stage':None,'prompt':None})]
 custom=templates();custom['goal']='Complete my task'
 out=label_frames(np.array([0,10]),contexts,{'episode_uid':'one'},prompt_mode='goal',prompt_templates=custom)
 assert out['tasks']==['Complete my task'] and not out['coarse_stage_index'].any()
 assert out['recorded_stage'].tolist()==[None,None] and not out['training_stage_known'].any()
 assert all(s['label'] is None for s in out['document']['segments'])


def test_mapping_persists_and_changes_semantic_identity(tmp_path):
 cfg=config.defaults();mapping=reason_mapping();mapping['F01_early']='return';mapping['F05_offset']='adjust'
 cfg.update(prompt_mode='reason',reason_stage_map=mapping)
 validated=config.validate(cfg)
 (tmp_path/'settings.json').write_text(json.dumps(validated))
 assert config.load(tmp_path)['reason_stage_map']==mapping
 cfg['prompt_presets']={'my task':templates()};cfg['reason_presets']={'my task':mapping}
 assert config.validate(cfg)['reason_presets']['my task']==mapping
 assert config.identity(validated)!=config.identity(config.defaults())
 with pytest.raises(ValueError,match='F04'):reason_mapping({**mapping,'F04_other':'harvest'})


@pytest.mark.parametrize('goal',[False,True])
def test_actual_bc_package_uses_configured_reason_targets(tmp_path,goal):
 mapping=reason_mapping();mapping.update(F01_early='pickup',F02_retry='adjust',F03_roll=None)
 custom=templates();custom.update(pickup='Lift fruit',adjust='Turn fruit',goal='Complete task')
 normal=tmp_path/'normal';fixture(normal,prompt_templates=custom,reason_stage_map=mapping,prompt_mode='goal' if goal else 'reason')
 original=(normal/'checksums.sha256').read_bytes();output=tmp_path/'BC';index=derive_v2(normal,output,'BC')
 assert set(index['outputs'])=={'F01_early','F02_retry'}
 for code,name in [('F01_early','pickup'),('F02_retry','adjust')]:
  root=output/code;tasks={r['task_index']:r['task'] for r in map(json.loads,(root/'meta/tasks.jsonl').read_text().splitlines())}
  for file in root.glob('data/**/*.parquet'):
   c=pq.read_table(file).to_pydict()
   assert {tasks[i] for i in c['task_index']}=={custom['goal' if goal else name]}
   assert set(c['dagger.correction_subtask'])=={0 if goal else STAGE_IDS[name]}
   assert set(c['dagger.training_stage_known'])=={not goal}
  assert verify(root)['status']=='PASSED'
 assert (normal/'checksums.sha256').read_bytes()==original
 recap=tmp_path/'RECAP';derive_v2(normal,recap,'RECAP');assert verify(recap/'RECAP')['frames']==48


def test_reason_feedback_accepts_additional_registered_code():
 from convest.dagger.purpose_rules import signals
 info={'dagger':{'segments':[{'intervention_id':1,'failure_code':'F05_offset'}]}}
 control={'contexts':[(0,{'mode':'HUMAN_LEFT','intervention_id':1})],'ownership':[(0,[2,2,0,0])],'events':[]}
 s=signals(np.array([0,10]),control,info,1.,{'F05_offset':'adjust','F04_other':None})
 assert s['reason_id'].tolist()==[5,5] and s['feedback_known'][:,:2].all()


def test_real_mcap_without_stage_or_prompt_exports_goal_and_video(tmp_path):
 from dagger_fixture import episode
 from test_dagger_workflow import config as workflow_config,engine
 from convest.dagger.batch import verify_package
 from convest.dagger.common import digest
 source=episode(tmp_path/'raw',interventions=1,record_labels=False)
 before={str(p):digest(p) for p in source.rglob('*') if p.is_file()}
 cfg=workflow_config(tmp_path,tmp_path/'raw');cfg.update(prompt_mode='goal',batch_size=1)
 custom=templates();custom['goal']='Complete this collection task';cfg['prompt_templates']=custom
 worker=engine(tmp_path,cfg);worker.tick()
 item=next(iter(worker.state['items'].values()));assert item['state']=='completed',item
 for output in worker.state['batches'][0]['outputs'].values():
  root=Path(output);assert verify_package(root)['episodes']==1
  tasks=[json.loads(line)['task'] for line in (root/'meta/tasks.jsonl').read_text().splitlines()]
  assert tasks==['Complete this collection task']
  table=pq.read_table(next(root.glob('data/**/*.parquet'))).to_pydict()
  assert set(table['recorded_stage'])=={None} and not any(table['dagger.training_stage_known'])
  assert set(table['coarse_stage_index'])=={0}
 assert before=={str(p):digest(p) for p in source.rglob('*') if p.is_file()}


@pytest.mark.parametrize('historical',[False,True])
def test_native_mother_to_normal_bc_recap_without_stage_labels(tmp_path,monkeypatch,historical):
 import av,yaml
 if int(av.__version__.split('.')[0])<17:pytest.skip('native media fixture uses existing isolated PyAV17')
 from dagger_fixture import episode,seal
 from convest.dagger.native import export
 from convest.dagger import native_workflow
 from convest.dagger.training import build_normal
 from convest.dagger.common import write_json,digest
 raw=episode(tmp_path/'raw',interventions=1,record_labels=False)
 color=dict(matrix='bt709',range='limited',primaries='bt709',transfer='bt709')
 channels=[dict(type='foxglove_msgs/msg/CompressedVideo',recording='enabled',topic=f'/devices/cam{i}/cameras/color/color/image_h264',role=role,serial_number=f'fixture-camera-{i}',sensor_id=f'fixture-camera-{i}',width=64,height=48,fps=10,crf=18 if i==0 else 16,color=color) for i,role in enumerate(['head','wrist_left','wrist_right'])]
 devices=raw/'devices.yaml';devices.write_text(yaml.safe_dump({'devices':[{'device_id':'rig','channels':channels}]}))
 info=json.loads((raw/'episode.json').read_text());info['assets']['devices_ref']={'path':'devices.yaml','sha256':digest(devices)}
 info['task_description']='Complete a task with no stage annotations'
 calibration=raw/'calibration.yaml';calibration.write_text('fixture: true\n');info['assets']['calibration_ref']={'path':'calibration.yaml','sha256':digest(calibration)}
 info['dagger']['segments'][0]['failure_code']='F01_early';write_json(raw/'episode.json',info);seal(raw)
 if historical:
  info.pop('task_result');info.pop('end_reason');info['quality'].update(grade='D',review_ready=False)
  write_json(raw/'episode.json',info);seal(raw)
  marker=json.loads((raw/'manifest.json').read_text());marker['status']='failed';write_json(raw/'manifest.json',marker)
  files=[p for p in sorted(raw.rglob('*')) if p.is_file() and p.name!='checksums.sha256']
  (raw/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(raw).as_posix()+'\n' for p in files))
 before={str(p):digest(p) for p in raw.rglob('*') if p.is_file()}
 bundle=tmp_path/'mother';export([raw],bundle/'dataset',dagger_policy=True)
 custom=templates();custom['goal']='Complete a task with no stage annotations'
 write_json(bundle/'native_bundle.json',{})
 write_json(bundle/'load_plan.json',{'effective_group':'A','purposes':['BC','RECAP'],'image_mode':'three','prompt_mode':'goal','prompt_templates':custom,'follow_trim_s':.3,'pre_takeover_s':1.})
 native_workflow.checksums(bundle)
 # This synthesized fixture tests conversion, not recorder certification; no production audit is bypassed.
 monkeypatch.setattr(native_workflow,'verify',native_workflow.verify_tree)
 normal=tmp_path/'normal';result=build_normal(bundle,normal,10)
 assert result['frames']>0 and result['episodes']==1
 features=json.loads((normal/'meta/info.json').read_text())['features']
 assert all(f['shape']==[48,64,3]for f in features.values()if f['dtype']=='video')
 # Ordered streaming must select exactly the same pixels/audits as indexed reads,
 # including repeated targets; restoration must not rerun sampling or ROI.
 from convest.dagger.native_loader import NativeLoader
 from convest.dagger.native_images import restore
 from convest.dagger import native_images
 monkeypatch.setattr(native_images,'verify_native',native_workflow.verify_tree)
 loader=NativeLoader(bundle)
 proof=json.loads((normal/'processing/episode_000000.json').read_text())
 child=proof['normal_source_segments'][0]['native_child']
 sampled=loader.sample_episode(child,purpose='bc',fps=10)
 indices=list(range(min(5,len(sampled['source_timestamp_ns']))))
 indexed=[loader.observation(child,sampled,i,preprocess=False,apply_roi=False)for i in indices]
 sequential=list(loader.observations(child,sampled,indices,preprocess=False,apply_roi=False))
 for left,right in zip(indexed,sequential):
  assert left['image_audit']==right['image_audit']
  assert np.array_equal(left['observation.state'],right['observation.state'])
  assert all(np.array_equal(left['images'][k],right['images'][k])for k in left['images'])
 stamps=np.repeat(proof['source_timestamp_ns'][:3],2)
 for camera in ['head','wrist_left','wrist_right']:
  for stamp,(pixels,audit) in zip(stamps,loader.image_sequence(child,camera,stamps)):
   expected,identity=loader.image(child,camera,int(stamp))
   assert np.array_equal(pixels,expected) and audit==identity
  with pytest.raises(ValueError,match='must not decrease'):list(loader.image_sequence(child,camera,stamps[::-1]))
 restored=tmp_path/'restored';assert restore(bundle,normal,restored,fps=10)['frames']==result['frames']
 for purpose in ['BC','RECAP']:
  root=tmp_path/purpose;result=derive_v2(normal,root,purpose)
  for entry in result['outputs'].values():
   package=root/entry['path'];assert verify(package)['status']=='PASSED'
   task_map={r['task_index']:r['task'] for r in map(json.loads,(package/'meta/tasks.jsonl').read_text().splitlines())}
   for file in package.glob('data/**/*.parquet'):
    c=pq.read_table(file).to_pydict()
    assert {task_map[i] for i in c['task_index']}=={custom['goal']}
    assert not any(c['dagger.training_stage_known']) and set(c['coarse_stage_index'])=={0}
    if purpose=='RECAP' and historical:
     assert all(c['recap.result_known']) and any(c['recap.value_mask'])
     assert all(c['dagger.task_success']) and c['recap.reward_type'][-1]==1
   if purpose=='BC':
    provenance=json.loads((package/'processing/episode_000000.json').read_text())
    assert provenance['quality_grade']=='A'
 assert before=={str(p):digest(p) for p in raw.rglob('*') if p.is_file()}
