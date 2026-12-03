"""Robot-specific joint names from the existing ordinary conversion contracts."""
from pathlib import Path
import numpy as np
import yaml

FR3_POLICY_TO_COMMAND={f'{side}_fr3_joint{i}':f'{side}_fr3v2_joint{i}' for side in ('left','right') for i in range(1,8)}

def layout(robot):
    if robot not in ('sharpa','wuji'):raise ValueError('未知手型')
    file=Path(__file__).resolve().parents[3]/'schemas'/('sharpa_contract.yaml' if robot=='sharpa' else 'gello_contract.yaml')
    contract=yaml.safe_load(file.read_text())
    groups={g:((('fr3_' if 'arm' in g else robot+'_')+g.split('_')[0]),tuple(contract['contract_joint_names'][g])) for g in ('left_arm','right_arm','left_hand','right_hand')}
    return groups,lambda g:f'/devices/{groups[g][0]}/action/command'

def joint_values(value,expected):
    aliases={FR3_POLICY_TO_COMMAND.get(n,n):n for n in expected}
    names=[aliases.get(n,n) for n in value.name]
    if len(set(names))!=len(names) or len(value.position)!=len(names) or not set(expected).issubset(names):
        raise ValueError('原生关节缺失、重复或名称不对应')
    result=np.asarray(value.position,dtype=np.float32)[[names.index(n) for n in expected]]
    if not np.isfinite(result).all():raise ValueError('Nonfinite joint sample')
    return result


def nearest(stamps,target):
    right=np.searchsorted(stamps,target);a=np.maximum(0,right-1);b=np.minimum(len(stamps)-1,right)
    return np.where(np.abs(stamps[a]-target)<=np.abs(stamps[b]-target),a,b)


def staleness_ns(robot):
    root=Path(__file__).resolve().parents[3]
    return int(yaml.safe_load((root/'configs'/(robot+'.yaml')).read_text())['max_staleness_ms']*1_000_000)
