"""RECAP operation executed by the existing DAgger worker and run directory."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
import zipfile


def code_bundle():
    root=Path(__file__).resolve().parents[1]
    files=[root/'__init__.py',*sorted((root/'local01').glob('*.py'))]
    files += [root/'dagger'/name for name in ('__init__.py','protocol.py','annotation_policy.py','purpose_rules.py','stages.py','task_outcome.py')]
    contents={str(p.relative_to(root.parent)):p.read_bytes() for p in files}
    versions={p:hashlib.sha256(b).hexdigest() for p,b in contents.items()}
    version=dict(source_tree_sha256=hashlib.sha256(json.dumps(versions,sort_keys=True).encode()).hexdigest(),files=versions)
    repo=root.parents[1]
    version['git_commit']=subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip()
    version['git_dirty']=bool(subprocess.check_output(['git','status','--porcelain','--','src'],cwd=repo,text=True).strip())
    data=io.BytesIO()
    with zipfile.ZipFile(data,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,content in contents.items():
            info=zipfile.ZipInfo(name,date_time=(2020,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(info,content)
    return data.getvalue(),version


BOOTSTRAP=r'''
import sys,json,base64,hashlib,pathlib,contextlib,os
request=json.load(sys.stdin);data=base64.b64decode(request['code_base64'])
if hashlib.sha256(data).hexdigest()!=request['zip_sha256']:raise ValueError('Code archive SHA mismatch')
root=pathlib.Path(request['config']['output_root']);source=pathlib.Path(request['config']['source_root']).resolve()
if root.resolve().is_relative_to(source) or source.is_relative_to(root.resolve()):raise ValueError('Output aliases source data')
code=root/'.code'/request['zip_sha256'];code.mkdir(parents=True,exist_ok=True)
path=code/'recap.zip'
if path.exists():
 if hashlib.sha256(path.read_bytes()).hexdigest()!=request['zip_sha256']:raise ValueError('Existing code archive changed')
else:
 with path.open('xb') as stream:stream.write(data)
sys.path.insert(0,str(path));os.environ['CUDA_VISIBLE_DEVICES']='';os.environ['PYTHONDONTWRITEBYTECODE']='1'
from convest.local01.generation import generate
with contextlib.redirect_stdout(sys.stderr):result=generate(request['config'],request['code_version'])
print(json.dumps(result,ensure_ascii=False))
'''


def run(root,cfg):
    from convest.dagger.common import write_json
    from convest.gui.transport import ssh_args
    from .config import validate
    root=Path(root);config=validate(cfg['recap_generation'])
    def progress(**kw):write_json(root/'progress.json',dict(updated_ns=time.time_ns(),operation='recap_view',**kw))
    def runtime(state,**kw):write_json(root/'runtime.json',dict(state=state,pid=os.getpid(),operation='recap_view',**kw))
    runtime('running');progress(phase='recap_labels',episode='复用已有轨迹和源视频，生成LeRobot RECAP')
    data,version=code_bundle();request=dict(config=config,code_version=version,code_base64=base64.b64encode(data).decode(),zip_sha256=hashlib.sha256(data).hexdigest())
    write_json(root/'recap-request.json',dict(config=config,code_version=version,zip_sha256=request['zip_sha256']))
    cmd=[*ssh_args(cfg['training_server']),cfg['training_server']['host'],shlex.join([config['python'],'-u','-c',BOOTSTRAP])]
    try:
        # SSH stderr is streamed into the existing worker log. Stop drains this one job.
        result=subprocess.run(cmd,input=json.dumps(request),stdout=subprocess.PIPE,text=True,check=True)
        response=json.loads(result.stdout);write_json(root/'recap-result.json',response)
        progress(phase='completed',episode=response['output']);runtime('completed',output=response['output'])
    except Exception as error:
        progress(phase='error',error=str(error));runtime('error',error=str(error));raise
