"""Processing-side labels, independent of recorded classifier decisions."""
import re

STAGE_IDS={None:0,'harvest':1,'pickup':2,'adjust':3,'return':4}
DEFAULT_REASONS={'F01_early':'harvest','F02_retry':'harvest','F03_roll':'harvest','F04_other':None}


def reason_mapping(value=None):
    if value is None:return dict(DEFAULT_REASONS)
    if not isinstance(value,dict):raise ValueError('接管原因映射须为表格配置')
    result=dict(value)
    for code,stage in result.items():
        if not isinstance(code,str) or not re.fullmatch(r'F[0-9]{2}_[A-Za-z0-9_]+',code) or code.startswith('F00_'):
            raise ValueError('原因编码须与采集记录一致，例如 F01_early')
        if stage not in STAGE_IDS:raise ValueError('未知训练阶段')
    if result.get('F04_other') is not None:raise ValueError('F04_other 保留记录，不参与训练')
    result.setdefault('F04_other',None)
    # Numeric reason IDs remain the acquisition code's number, never row order.
    if len({int(k[1:3]) for k in result})!=len(result):raise ValueError('原因编号不能重复')
    return result


def reason_id(code):
    match=re.fullmatch(r'F([0-9]{2})_[A-Za-z0-9_]+',code or '')
    return int(match[1]) if match else 0
