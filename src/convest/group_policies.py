"""Per-category workflow intent, shared by admission, delivery and retention."""
from pathlib import Path

GROUPS=('A','B','C','D')


def defaults(delete_raw=True):
    return {g:{'upload':True,'convert':g in ('A','B'),'delete_raw':delete_raw} for g in GROUPS}


def policies(task):
    if 'group_policies' not in task:return defaults(task.get('delete_raw',True))
    value=task['group_policies']
    if not isinstance(value,dict) or set(value)!=set(GROUPS):raise ValueError('类别处理设置须包含 A/B/C/D')
    result={}
    for g in GROUPS:
        row=value[g]
        if not isinstance(row,dict) or set(row)!={'upload','convert','delete_raw'} or any(type(v) is not bool for v in row.values()):
            raise ValueError('类别处理设置须为上传、转换、删除三个布尔开关')
        if g=='C' and row['convert']:raise ValueError('C 类不支持转换')
        if row['delete_raw'] and not row['upload']:raise ValueError('删除原包必须启用该类别原包上传')
        result[g]=dict(row)
    return result


def policy(task,group):
    return policies(task)[group]


def source_groups(task):
    source=Path(task['source'])
    return {source.name:source} if source.name in GROUPS else {g:source/g for g in GROUPS}


def converts(task,group):
    return group in GROUPS and policy(task,group)['convert']
