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
