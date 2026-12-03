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
    command=[python,'-c',bootstrap,str(source),'--out',str(output),'--fps',str(cfg['training_fps']),'--purposes',*cfg['purposes']]
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[2]),'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
    with Path(log).open('w') as stream:code=subprocess.run(command,env=env,stdout=stream,stderr=subprocess.STDOUT).returncode
    if code:raise ValueError('normal/BC/RECAP生成未完成；本机数据保留，报告：'+str(log))
    from .training import verify
    return {name:verify(Path(output)/name) for name in ['normal',*cfg['purposes']]}
