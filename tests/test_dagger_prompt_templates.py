import json
import numpy as np
import pytest
from convest.dagger import config
from convest.dagger.stages import templates,label_frames
from convest.dagger.common import write_json
from convest.dagger.native_loader import NativeLoader


def test_templates_persist_and_old_configs_need_no_extra_input(tmp_path):
 old=config.defaults();old.pop('prompt_templates');assert config.validate(old)['prompt_templates'] is None
 custom=templates();custom['goal']='Collect ripe fruit';custom['harvest']='Pick fruit'
 cfg=config.validate({**old,'prompt_templates':custom})
 write_json(tmp_path/'settings.json',cfg);assert config.load(tmp_path)['prompt_templates']==custom
 assert config.identity(cfg)!=config.identity(config.validate(old))
 with pytest.raises(ValueError,match='训练指令'):config.validate({**cfg,'prompt_templates':{**custom,'goal':' '}})


def test_custom_stage_goal_and_recorded_prompts_are_distinct():
 custom=templates();custom.update(goal='Collect fruit',pickup='Lift fruit',harvest='Pick fruit')
 contexts=[(0,{'stage':'pickup','prompt':'recorded lift'}),(100,{'stage':'harvest','prompt':'recorded pick'})]
 for mode,expected in [('stage',['Lift fruit','Pick fruit']),('goal',['Collect fruit']),('recorded',['recorded lift','recorded pick'])]:
  result=label_frames(np.array([0,100]),contexts,{'episode_uid':'test'},prompt_mode=mode,prompt_templates=custom)
  assert result['tasks']==expected
  assert result['recorded_prompt'].tolist()==['recorded lift','recorded pick']
  assert result['recorded_stage'].tolist()==['pickup','harvest']


def test_custom_template_load_plan_and_recap_cache():
 loader=NativeLoader.__new__(NativeLoader);loader.load_plan={'purposes':['BC','RECAP'],'prompt_templates':templates()};loader._recap={}
 loader.index={'training_episodes':[{'source_episode_uid':'u','episode_index':0}]}
 seen=[]
 def sample(index,**kwargs):
  seen.append(kwargs);return {'action':np.ones((2,58)), 'dagger.excluded':np.zeros(2,bool)}
 loader._sample_episode=sample
 loader.sample_episode(0,purpose='bc');loader.sample_episode(0,purpose='recap');loader.sample_episode(0,purpose='recap')
 assert len(seen)==2 and seen[0]['prompt_templates']==templates()
 loader.load_plan['prompt_templates']['goal']='Changed goal'
 loader.sample_episode(0,purpose='recap');assert len(seen)==3


def test_named_presets_save_without_changing_effective_conversion(tmp_path):
 old=config.defaults();old.pop('prompt_presets')
 original=config.validate(old);assert original['prompt_presets']=={}
 custom=templates();custom['goal']='My task'
 bank=config.validate({**original,'prompt_presets':{'我的任务':custom}})
 assert config.identity(bank)==config.identity(original)
 write_json(tmp_path/'settings.json',bank)
 restored=config.load(tmp_path);assert restored['prompt_presets']['我的任务']==custom
 selected=config.validate({**restored,'prompt_templates':restored['prompt_presets']['我的任务']})
 assert config.identity(selected)!=config.identity(original)
 assert selected['roi']==original['roi'] and selected['training_fps']==original['training_fps']
