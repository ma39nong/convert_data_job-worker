"""Independent DAgger settings. No legacy queue, deletion or speedup settings are inherited."""
from copy import deepcopy
import math
import os
from pathlib import Path
import sys
from convest.config import WORKSPACE,digest
from convest.gui.config import path
from convest.gui.transport import endpoint
from .common import write_json,recipe,digest as file_digest
from .directory_layout import DATED, LEGACY as LEGACY_DIRECTORIES
from convest.archive_policy import require_active_path

ROOT=Path(os.environ.get('DAGGER_UI_ROOT',str(WORKSPACE/'outputs/dagger-ui'))).expanduser().absolute()
DATA='/data/data-demo/real/tomato/data'
TRAIN='/mnt/data/train_platform/datasets/tomato_sharpa'
NATIVE='native_indexed_v2'
LEGACY='dagger_masked_30hz_v1'


def defaults():
    from convest.local01.config import defaults as recap_defaults
    roi_python=Path.home()/'sharpa-pi05/.venv/bin/python'
    # Only reuse statistics whose identity matches the reviewed in-hand119 model.
    candidates=(ROOT/'resources/inhand119/norm_stats.json',Path.home()/'tomato-openpi/assets/tomato_in_hand119_rgb_crop_v3_r1_delta_30hz/norm_stats.json')
    norm_stats=next((str(p) for p in candidates if p.is_file() and file_digest(p)=='8b06358841e0570ff842883ab8a49a0fd3c9be7b68b59820d93741cd8a06ccde'),'')
    return dict(recap_generation=recap_defaults(),group_policies=None,admission_profile='recorder_complete_v1',schema_version=1,directory_layout=DATED,output_profile=NATIVE,source='',local_output=str(ROOT/'datasets'),
      data_server=dict(host='192.168.10.202',user='user',port=22),
      training_server=dict(host='28',user='mengxiang',port=28),
      raw_root=DATA+'/mcap/sharpa/full-block-more/dagger',
      lerobot_root=DATA+'/lerobot/sharpa/full-block-more/dagger',
      normal_root=TRAIN+'/normal/dagger/full',
      speedup_root=TRAIN+'/speedup/full-block-more/dagger/dagger-data-early',
      training_fps=30,materialize_training=True,bc_root=TRAIN+'/normal/dagger/BC',recap_root=TRAIN+'/normal/dagger/RECAP',
      purpose_layout='reason-recap-v2',bc_batch_size=20,batch_size=20,purposes=['BC','RECAP'],image_mode='three',prompt_mode='reason',prompt_templates=None,prompt_presets={},reason_stage_map=None,reason_presets={},
      upload_raw=True,upload_202=True,upload_28=True,follow_trim_s=.3,pre_takeover_s=1.,
      poll_seconds=3,stable_seconds=5,enrich_missing=False,round=1,scenario_tag='ID',operator_id='',
      success_criteria='',max_duration_s=120,
      roi=dict(locator=str(Path.home()/'sharpa-pi05/.deployment/crop_locator'),norm_stats=norm_stats,
          python=str(roi_python) if roi_python.exists() else sys.executable,
          profile='in_hand119_right_truss_v1',device='cpu'))


def validate(value):
    # Old saved settings and immutable run specs keep their original contract.
    if isinstance(value,dict) and 'output_profile' not in value:
        value={**value,'output_profile':LEGACY}
    if isinstance(value,dict):
        value={**value}
        value.setdefault('recap_generation',defaults()['recap_generation'])
        value.setdefault('admission_profile','recorder_complete_v1')
        value.setdefault('directory_layout',LEGACY_DIRECTORIES)
        value.setdefault('group_policies',None)
        value.setdefault('prompt_templates',None)
        value.setdefault('prompt_presets',{})
        value.setdefault('reason_stage_map',None)
        value.setdefault('reason_presets',{})
        value.setdefault('purpose_layout','legacy-v1');value.setdefault('bc_batch_size',value.get('batch_size',20))
        value.setdefault('training_fps',30);value.setdefault('materialize_training',False)
        for name in ('bc_root','recap_root'):value.setdefault(name,defaults()[name])
    if not isinstance(value,dict) or set(value)!=set(defaults()):raise ValueError('DAgger 设置格式无效')
    cfg=deepcopy(value)
    from convest.local01.config import validate as validate_recap
    if not isinstance(cfg['recap_generation'],dict):raise ValueError('RECAP详细配置字段无效')
    cfg['recap_generation']=validate_recap(dict(cfg['recap_generation'],output_root=cfg['recap_root']))
    if cfg['admission_profile'] not in ('recorder_complete_v1','historical_rgb_joint_v1','rgb_joint_v1'):raise ValueError('未知DAgger准入配置')
    if cfg['directory_layout'] not in (DATED,LEGACY_DIRECTORIES):raise ValueError('目录布局无效')
    from .group_policies import validate as validate_groups
    validate_groups(cfg['group_policies'])
    if cfg['purpose_layout'] not in ('legacy-v1','reason-recap-v2'):raise ValueError('Unknown purpose layout')
    if type(cfg['bc_batch_size']) is not int or cfg['bc_batch_size']<1:raise ValueError('BC每包接管片段数须为正整数')
    if type(cfg['training_fps']) is not int or cfg['training_fps'] not in (10,20,30):raise ValueError('训练采样率须为10、20或30Hz')
    if type(cfg['materialize_training']) is not bool:raise ValueError('训练落盘开关无效')
    if cfg['output_profile'] not in (NATIVE,LEGACY):raise ValueError('转换格式无效')
    if cfg['schema_version']!=1:raise ValueError('设置版本无效')
    for name in ('data_server','training_server'):cfg[name]=endpoint(cfg[name])
    for name in ('local_output','raw_root','lerobot_root','normal_root','speedup_root','bc_root','recap_root'):cfg[name]=path(cfg[name])
    for name in ('local_output','raw_root','lerobot_root','normal_root','bc_root','recap_root'):
        require_active_path(cfg[name])
    if cfg['materialize_training']:
        roots=[Path(cfg[k]) for k in ('normal_root','bc_root','recap_root')]
        if any(a.is_relative_to(b) or b.is_relative_to(a) for i,a in enumerate(roots) for b in roots[i+1:]):raise ValueError('normal、BC和RECAP目标目录不能重叠')
    cfg['source']=path(cfg['source']) if cfg['source'] else ''
    if cfg['source']:
        require_active_path(cfg['source'])
        source=Path(cfg['source']).resolve();output=Path(cfg['local_output']).resolve()
        if source.is_relative_to(output) or output.is_relative_to(source):raise ValueError('本地成品目录不能与原始录制目录重叠')
    if Path(cfg['raw_root']).is_relative_to(Path(cfg['lerobot_root'])) or Path(cfg['lerobot_root']).is_relative_to(Path(cfg['raw_root'])):
        raise ValueError('202 原包目录和 LeRobot 目录不能重叠')
    if type(cfg['batch_size']) is not int or not 1<=cfg['batch_size']<=1000000:raise ValueError('批次条数必须为正整数')
    if not isinstance(cfg['purposes'],list) or (not cfg['purposes'] and not (cfg['output_profile']==NATIVE and cfg['materialize_training'])) or len(set(cfg['purposes']))!=len(cfg['purposes']) or set(cfg['purposes'])-{'BC','RECAP'}:
        raise ValueError('至少选择 BC 或 RECAP 一种用途')
    if cfg['image_mode'] not in ('three','four') or cfg['prompt_mode'] not in ('stage','reason','goal','recorded'):
        raise ValueError('图像路数或 Prompt 模式无效')
    for name in ('upload_raw','upload_202','upload_28','enrich_missing'):
        if type(cfg[name]) is not bool:raise ValueError('开关必须为勾选值')
    for name in ('follow_trim_s','pre_takeover_s','poll_seconds','stable_seconds'):
        n=cfg[name]
        if isinstance(n,bool) or not isinstance(n,(int,float)) or not math.isfinite(n) or n<0:raise ValueError('切分或扫描时长无效')
    if cfg['poll_seconds']<.05:raise ValueError('扫描周期至少0.05秒')
    if type(cfg['round']) is not int or cfg['round']<0 or cfg['scenario_tag'] not in ('ID','OOD','replay'):raise ValueError('采集轮次或场景标签无效')
    if not isinstance(cfg['operator_id'],str) or not isinstance(cfg['success_criteria'],str):raise ValueError('任务说明无效')
    if cfg['enrich_missing'] and (not cfg['success_criteria'].strip() or not isinstance(cfg['max_duration_s'],(float,int)) or isinstance(cfg['max_duration_s'],bool) or not math.isfinite(cfg['max_duration_s']) or cfg['max_duration_s']<=0):
        raise ValueError('补齐标注前请选择本批次任务，并确认任务超时时长')
    from .stages import templates
    if cfg['prompt_templates'] is not None:cfg['prompt_templates']=templates(cfg['prompt_templates'])
    presets=cfg['prompt_presets']
    if not isinstance(presets,dict) or any(not isinstance(k,str) or not k.strip() or k=='番茄采摘' for k in presets):raise ValueError('预设名称须为非空文本；番茄采摘为内置预设')
    cfg['prompt_presets']={k:templates(v) for k,v in presets.items()}
    from .annotation_policy import reason_mapping
    if cfg['reason_stage_map'] is not None:cfg['reason_stage_map']=reason_mapping(cfg['reason_stage_map'])
    if not isinstance(cfg['reason_presets'],dict):raise ValueError('原因映射预设格式无效')
    cfg['reason_presets']={k:reason_mapping(v) for k,v in cfg['reason_presets'].items() if k in cfg['prompt_presets']}
    roi=cfg['roi']
    if not isinstance(roi,dict) or set(roi)!=set(defaults()['roi']):raise ValueError('ROI 设置无效')
    for name in ('locator','norm_stats','python'):
        roi[name]=path(roi[name]) if roi[name] else ''
    if roi['profile'] not in ('in_hand119_right_truss_v1','old100_r11') or roi['device'] not in ('cpu','cuda'):raise ValueError('ROI 模式或设备无效')
    return cfg


def for_gui(value):
    """New editable GUI choices; immutable historical specs still use validate."""
    cfg=validate(value)
    if cfg['directory_layout']==LEGACY_DIRECTORIES:
        cfg['directory_layout']=DATED
    # Only replace former built-in roots, never custom targets or sealed specs.
    current=defaults()
    for name in ('raw_root','lerobot_root','normal_root','bc_root','recap_root'):
        old_base=(DATA+('/mcap' if name=='raw_root' else '/lerobot')+'/sharpa/full-block-more'
                  if name in ('raw_root','lerobot_root') else
                  TRAIN+'/'+{'normal_root':'normal','bc_root':'BC','recap_root':'RECAP'}[name]+'/full-block-more/dagger')
        old_values=(old_base+'/dagger-data-early',old_base+'/dagger-data-retry')
        if name not in ('raw_root','lerobot_root'):
            old_values+= (old_base,TRAIN+'/full-block-more/dagger/'+{'normal_root':'normal','bc_root':'BC','recap_root':'RECAP'}[name])
        if cfg[name] in old_values:cfg[name]=current[name]
    if cfg['prompt_mode'] in ('stage','recorded'):cfg['prompt_mode']='reason'
    cfg['recap_generation']['output_root']=cfg['recap_root']
    return cfg


def identity(cfg):
    # The batch size can change prospectively without reconverting old episodes.
    settings={k:v for k,v in cfg.items() if k not in ('recap_generation','batch_size','bc_batch_size','poll_seconds','stable_seconds','prompt_presets','reason_presets') and not (k in ('group_policies','prompt_templates','reason_stage_map') and v is None) and not (k=='directory_layout' and v==LEGACY_DIRECTORIES)}
    norm=Path(cfg['roi']['norm_stats']) if cfg['roi']['norm_stats'] else None
    return digest(dict(settings=settings,recipe=recipe(),norm_stats_sha256=file_digest(norm) if cfg['image_mode']=='four' and norm and norm.is_file() else None))[:20]


def load(root=ROOT):
    file=Path(root)/'settings.json'
    if file.exists():
        import json
        return validate(json.loads(file.read_text()))
    return defaults()
