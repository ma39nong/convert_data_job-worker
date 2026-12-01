"""Read-only preflight for a configured four-view export; no robot or uploads."""
import json
import os
from pathlib import Path
import subprocess
import numpy as np
from .common import digest

# Same reviewed locator versions as interaction_crop.locator_identity.
WEIGHTS={'model.pt':'8b06ab9aa07e513e73d305b7c2f3ca5d060ee0a05ed5ab08a822df144a1d89fb',
 'primary/model.pt':'19069cbd6fb9f1763798585685e3606bbe57e05f2a99ffdecd015e31bc04c305'}


def check(roi):
    issues=[];proof={}
    try:
        root=Path(roi['locator'])
        for name,expected in WEIGHTS.items():
            if digest(root/name)!=expected:raise ValueError('定位器版本不匹配')
        receipt=json.loads((root/'receipt.json').read_text())
        if receipt['parent_model_sha256']!=WEIGHTS['primary/model.pt']:raise ValueError('定位器依赖不匹配')
        proof['locator_sha256']=WEIGHTS['model.pt']
    except Exception:issues.append('四路定位器尚未准备好')
    try:
        path=Path(roi['norm_stats']);value=json.loads(path.read_text())['norm_stats']['state']
        low,high=np.asarray(value['q01']),np.asarray(value['q99'])
        if low.shape!=(58,) or high.shape!=(58,) or not np.isfinite([low,high]).all():raise ValueError('Invalid state statistics')
        proof['norm_stats_sha256']=digest(path)
    except Exception:issues.append('缺少配套的 58 维状态参数，需要完成一次资源准备')
    try:
        python=Path(roi['python'])
        if not python.is_file() or not os.access(python,os.X_OK):raise ValueError('No interpreter')
        code='import torch,torchvision,cv2,av,json;print(json.dumps({"cuda":torch.cuda.is_available()}))'
        result=subprocess.run([str(python),'-c',code],capture_output=True,text=True,timeout=25)
        if result.returncode:raise ValueError('Missing visual dependencies')
        if roi['device']=='cuda' and not json.loads(result.stdout.splitlines()[-1])['cuda']:raise ValueError('GPU unavailable')
        proof['python']=str(python);proof['device']=roi['device']
    except Exception:issues.append('四路视觉环境尚未就绪')
    return dict(ready=not issues,message='四路已准备好：三路 RGB + 交互区域，可直接开始转换' if not issues else '四路尚未准备好：'+'；'.join(issues),proof=proof)


def for_episode(info,roi,*,cache_root):
    """Honor recorded checkpoint statistics instead of reusing another model's preset."""
    from copy import deepcopy
    import re
    meta=(info.get('run_summary') or {}).get('model_metadata.json') or {}
    expected=meta.get('normalization_sha256') if isinstance(meta,dict) else None
    if not expected:return deepcopy(roi)
    if not isinstance(expected,str) or not re.fullmatch('[0-9a-f]{64}',expected):raise ValueError('原包中的模型参数哈希无效')
    candidates=[Path(roi['norm_stats'])] if roi.get('norm_stats') else []
    candidates.append(Path(cache_root)/'resources/norm-stats'/expected/'norm_stats.json')
    recorded=meta.get('norm_stats')
    if isinstance(recorded,str) and recorded:
        asset_id=Path(recorded).parent.name
        candidates.append(Path.home()/'tomato-openpi/assets'/asset_id/'norm_stats.json')
    for path in candidates:
        if path.is_file() and digest(path)==expected:
            result=deepcopy(roi);result['norm_stats']=str(path);return result
    raise ValueError('当前四路参数与原包记录的模型不匹配；需准备哈希为 '+expected+' 的配套参数')
