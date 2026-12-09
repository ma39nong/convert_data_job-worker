"""DAgger GUI controller with a separate, recoverable worker and queue."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import threading
import time
from . import config
from .common import write_json


def read(path,default=None):
    try:return json.loads(Path(path).read_text())
    except (OSError,ValueError):return default


def alive(runtime,root):
    pid=runtime.get('pid')
    if type(pid) is not int or pid<2:return False
    try:
        args=(Path('/proc')/str(pid)/'cmdline').read_bytes().split(b'\0')
        return b'convest.dagger.worker' in args and str(root/'spec.json').encode() in args
    except OSError:return False


class Manager:
    def __init__(self,root=None):
        self.root=Path(root or config.ROOT);self.settings=config.for_gui(config.load(self.root))
        self.lock=threading.RLock();self.child=None
    def current(self):
        version=read(self.root/'current.json',{}).get('version','')
        return self.root/'runs'/version if len(version)==20 and all(c in '0123456789abcdef' for c in version) else None
    def status(self):
        root=self.current();runtime=read(root/'runtime.json',{}) if root else {}
        if runtime.get('state') in ('starting','running','stopping'):
            if not alive(runtime,root):runtime.update(state='error',error='处理进程已退出；数据和队列已保留，可重新开始')
            elif (root/'stop-request.json').exists():runtime['state']='stopping'
        return runtime or dict(state='stopped')
    def save(self,value):
        with self.lock:
            if self.status()['state'] in ('starting','running','stopping'):raise ValueError('先停止并等待当前作业收尾，再保存设置')
            self.settings=config.for_gui(value);write_json(self.root/'settings.json',self.settings)
            return self.snapshot()
    def start(self):
        with self.lock:
            if self.status()['state'] in ('starting','running','stopping'):return self.snapshot()
            cfg=config.validate(self.settings)
            if not cfg['source'] or not Path(cfg['source']).is_dir():raise ValueError('请选择存在的原始 MCAP 分类目录')
            if cfg['image_mode']=='four' and cfg['output_profile']==config.LEGACY:
                from .resources import check
                ready=check(cfg['roi'])
                if not ready['ready']:raise ValueError(ready['message'])
            root=self.root/'runs'/config.identity(cfg)
            from .cleanup_policy import load as cleanup_policy,same_processing
            previous=self.current();resume=False
            if previous:
                cleanup=cleanup_policy(previous)
                if cleanup and cleanup['resume_current_queue'] and same_processing(read(previous/'spec.json',{}),cfg):
                    root=previous;resume=True
            root.mkdir(parents=True,exist_ok=True)
            if not resume:write_json(root/'spec.json',cfg)
            (root/'stop-request.json').unlink(missing_ok=True)
            env={**os.environ,'PYTHONUNBUFFERED':'1','PYTHONPATH':str(Path(__file__).resolve().parents[2]),'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
            if cfg['output_profile']==config.NATIVE:
                from .native_workflow import audit_env
                env['PYTHONPATH']=audit_env()['PYTHONPATH']
            with (root/'worker.log').open('a') as log:
                self.child=subprocess.Popen([sys.executable,'-u','-m','convest.dagger.worker','--spec',str(root/'spec.json')],stdout=log,stderr=log,env=env,start_new_session=True)
            write_json(root/'runtime.json',dict(state='starting',pid=self.child.pid))
            write_json(self.root/'current.json',dict(version=root.name))
            return self.snapshot()
    def stop(self):
        with self.lock:
            root=self.current()
            if root and alive(read(root/'runtime.json',{}),root):write_json(root/'stop-request.json',dict(requested_ns=time.time_ns()))
            return self.snapshot()
    def generate_recap(self,value):
        """One-shot labels operation in the existing worker/run/status machinery."""
        from convest.config import digest
        with self.lock:
            if self.status()['state'] in ('starting','running','stopping'):
                raise ValueError('请等待当前作业收尾后生成RECAP标签')
            cfg=config.for_gui(value)
            self.settings=cfg;write_json(self.root/'settings.json',cfg)
            root=self.root/'runs'/digest(['recap-view',cfg,time.time_ns()])[:20]
            root.mkdir(parents=True);write_json(root/'spec.json',cfg)
            env={**os.environ,'PYTHONUNBUFFERED':'1','PYTHONPATH':str(Path(__file__).resolve().parents[2]),'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1'}
            with (root/'worker.log').open('a') as log:
                self.child=subprocess.Popen([sys.executable,'-u','-m','convest.dagger.worker','--spec',str(root/'spec.json'),'--recap-view'],stdout=log,stderr=log,env=env,start_new_session=True)
            write_json(root/'runtime.json',dict(state='starting',pid=self.child.pid,operation='recap_view'))
            write_json(self.root/'current.json',dict(version=root.name))
            return self.snapshot()
    def flush(self):
        with self.lock:
            if self.status()['state']!='running':raise ValueError('请先开始处理，再提前封批')
            write_json(self.current()/'flush-request.json',dict(requested_ns=time.time_ns()))
            return self.snapshot()
    def retry(self):
        with self.lock:
            if self.status()['state'] in ('starting','running','stopping'):raise ValueError('请先停止并等待收尾，再重试')
            root=self.current()
            if root:
                state=read(root/'state.json',{})
                for item in state.get('items',{}).values():
                    if item['state']=='needs_fix':item['state']='ready'
                    item['raw_retry']=0
                for batch in state.get('batches',[]):batch['retry_after']=0
                for batch in state.get('bc_queue',{}).get('batches',[]):batch['retry_after']=0
                write_json(root/'state.json',state)
            return self.start()
    def snapshot(self):
        with self.lock:
            if self.child:self.child.poll()
            root=self.current();state=read(root/'state.json',{}) if root else {}
            items=list(state.get('items',{}).values());items.sort(key=lambda i:i['first_seen'],reverse=True)
            output=Path(self.settings['local_output'])
            volume=next(p for p in (output,*output.parents) if p.is_dir())
            disk=shutil.disk_usage(volume)
            return dict(trial_report=read(self.root/'local-trial-report.json'),disk=dict(free=disk.free,total=disk.total),settings=self.settings,runtime=self.status(),progress=read(root/'progress.json',{}) if root else {},
                recap_job=dict(runtime=self.status(),progress=read(root/'progress.json',{}),result=read(root/'recap-result.json',{})) if root and read(root/'runtime.json',{}).get('operation')=='recap_view' else None,
                items=items,batches=state.get('batches',[]),bc_queue=state.get('bc_queue',{}),pending=sum(i['state']=='converted' and not i.get('batch_id') for i in items))
    def logs(self):
        root=self.current()
        if not root:return ''
        file=root/'worker.log'
        if not file.exists():return ''
        with file.open('rb') as f:f.seek(max(0,file.stat().st_size-24000));return f.read().decode('utf8',errors='replace')
    def package(self,item_id,purpose):
        if item_id=='trial-native' and purpose=='NATIVE':
            trial=read(self.root/'local-trial-report.json',{})
            native=trial.get('native_trial',{})
            value=native.get('package') or native.get('output')
            if not value:raise ValueError('尚无原生试包')
            path=Path(value).resolve(strict=True)
            if not path.is_relative_to(self.root.parent.resolve()):raise ValueError('试包目录无效')
            return path
        root=self.current();item=read(root/'state.json',{}).get('items',{}).get(item_id) if root else None
        if not item or purpose not in ('BC','RECAP','NATIVE') or purpose not in item['outputs']:raise ValueError('成品不存在')
        batch=next((b for b in read(root/'state.json',{}).get('batches',[]) if b['id']==item.get('batch_id')),None)
        if batch and batch.get('release'):
            raise ValueError('本机成品已交付并进入空间释放，请从服务器查看视频')
        path=Path(item['outputs'][purpose]).resolve(strict=True)
        if not path.is_relative_to(Path(self.settings['local_output']).resolve()):raise ValueError('成品目录无效')
        return path
    def preview(self,item_id,purpose):
        package=self.package(item_id,purpose)
        if purpose=='NATIVE':
            from .native_preview import preview
            return preview(package)
        info=read(package/'meta/info.json');stages=read(package/'stage_annotations.json')
        protocol=read(package/'meta/platform_protocol.json');entry=json.loads((package/'meta/episodes.jsonl').read_text())
        return dict(info=info,annotations=stages,protocol=protocol,episode=entry,
                    videos=[key for key,feature in info['features'].items() if feature['dtype']=='video'])
    def video(self,item_id,purpose,key):
        package=self.package(item_id,purpose)
        if purpose=='NATIVE':
            from .native_preview import video
            return video(package,key)
        info=read(package/'meta/info.json')
        if key not in info['features'] or info['features'][key]['dtype']!='video':raise ValueError('视频不存在')
        return package/info['video_path'].format(episode_chunk=0,episode_index=0,video_key=key)
