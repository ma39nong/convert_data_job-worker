"""Build derivatives locally; route native only to 202 and normal/BC/RECAP to 28."""
import os
from pathlib import Path
import subprocess
import sys
from .common import write_json


def materialize(source,output,cfg,log):
    python=cfg['roi']['python'] if cfg['image_mode']=='four' else sys.executable
    # ROI uses its existing torch environment. Pure Python MCAP readers may be
    # supplied by the worker environment after the interpreter's own packages.
    sites=[p for p in sys.path if p.endswith('site-packages')]
    bootstrap='import sys,runpy;sys.path.extend('+repr(sites)+');runpy.run_module("convest.dagger.training",run_name="__main__")'
    command=[python,'-c',bootstrap,str(source),'--out',str(output),'--fps',str(cfg['training_fps']),'--layout',cfg.get('purpose_layout','legacy-v1'),'--purposes',*cfg['purposes']]
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[2]),'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
    with Path(log).open('w') as stream:code=subprocess.run(command,env=env,stdout=stream,stderr=subprocess.STDOUT).returncode
    if code:raise ValueError('normal/BC/RECAP生成未完成；本机数据保留，报告：'+str(log))
    from .training import verify
    result={'normal':verify(Path(output)/'normal')}
    if cfg.get('purpose_layout')=='reason-recap-v2':
        import json
        for purpose in cfg['purposes']:
            base=Path(output)/(purpose+'-v2');index=json.loads((base/'purpose-index.json').read_text())
            if purpose=='BC' and index.get('ignored_reason_rows'):result['_bc_ignored']=index['ignored_reason_rows']
            for name,item in index['outputs'].items():
                proof=verify(base/item['path']);proof['local_path']=str(base/item['path'])
                result[('BC/'+name) if purpose=='BC' else 'RECAP']=proof
    else:result.update({name:verify(Path(output)/name) for name in cfg['purposes']})
    return result
