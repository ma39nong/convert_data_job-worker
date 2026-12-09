"""Shared RECAP-view configuration; independent of the legacy conversion recipe."""
from copy import deepcopy
import math
from pathlib import Path


def defaults():
    base='/mnt/data/train_platform/datasets/tomato_sharpa/normal/dagger'
    return dict(mode='full_episode',negative_window_s=2.0,horizon=50,
                source_root=base+'/full',native_catalog=base+'/.local01-build-20261208/native-catalog.json.gz',
                output_root=base+'/RECAP',python='/mnt/data/public_tools/miniconda3/envs/sht/bin/python')


def validate(value):
    if not isinstance(value,dict) or set(value)!=set(defaults()):
        raise ValueError('RECAP详细配置字段无效')
    c=deepcopy(value)
    if c['mode'] not in ('full_episode','local_intervention'):
        raise ValueError('未知RECAP评价模式')
    n=c['negative_window_s']
    if isinstance(n,bool) or not isinstance(n,(int,float)) or not math.isfinite(n) or n<=0:
        raise ValueError('接管前负反馈窗口必须为有限正数（秒）')
    c['negative_window_s']=float(n)
    if type(c['horizon']) is not int or c['horizon']<1:
        raise ValueError('Action Horizon必须为正整数')
    for key in ('source_root','native_catalog','output_root','python'):
        v=c[key]
        if not isinstance(v,str) or not v.startswith('/') or any(ch in v for ch in '\n\r\0'):
            raise ValueError('RECAP路径必须为绝对路径：'+key)
        c[key]=str(Path(v))
    a,b=Path(c['source_root']),Path(c['output_root'])
    if a.is_relative_to(b) or b.is_relative_to(a):
        raise ValueError('RECAP标签输出目录不能与normal/full来源重叠')
    return c


def label_configuration(config):
    c=validate(config)
    return dict(evaluation_mode=c['mode'],negative_window_s=c['negative_window_s'] if c['mode']=='local_intervention' else None,
                negative_window_source='explicit_generation_config' if c['mode']=='local_intervention' else 'unchanged_published_full_recap',
                positive_definition=('existing valid human correction: observed ownership + approved reason + action mask + source horizon + clock/image validity; published 0.3s follow-start trim retained'
                    if c['mode']=='local_intervention' else 'unchanged published Full RECAP feedback and supervision; original masks/horizons retained'),
                positive_follow_trim_s=0.3 if c['mode']=='local_intervention' else None,horizon=c['horizon'],unknown='null condition and known=false; never negative',
                data_storage=('lerobot_v2.1_numeric_rows_and_source_video_links; no cleaning/resampling/reencoding'
                              if c['mode']=='local_intervention' else 'references_only_no_cleaning_no_video_encoding_no_observation_copy'))
