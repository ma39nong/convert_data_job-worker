"""Per-grade actions with an explicit bridge for historical immutable tasks."""
GROUPS=('A','B','C','D')

def policy(cfg,group):
    policies=cfg.get('group_policies')
    if policies is not None:return policies[group]
    return dict(upload=cfg['upload_raw'],convert=group in ('A','B'),delete_raw=cfg['upload_raw'])

def converting(cfg):
    return tuple(g for g in GROUPS if policy(cfg,g)['convert'])

def archive_converted(cfg):
    return cfg.get('group_policies') is not None or cfg['upload_202']

def validate(policies):
    if policies is None:return
    if not isinstance(policies,dict) or set(policies)!=set(GROUPS):raise ValueError('类别策略须包含A/B/C/D')
    for g,p in policies.items():
        if not isinstance(p,dict) or set(p)!={'upload','convert','delete_raw'} or any(type(v) is not bool for v in p.values()):raise ValueError('类别处理开关无效')
        if g=='C' and p['convert']:raise ValueError('C类不支持转换')
        if p['delete_raw'] and not p['upload']:raise ValueError('未上传的类别不能删除本机原包')
