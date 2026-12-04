"""Persistent UI task control and read-only queue/telemetry snapshots."""
import copy
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from convest.ingest.batches import durable_json
from . import config
from .config import load_settings, runtime, validate


def read(p, default=None):
    try:return json.loads(Path(p).read_text())
    except (OSError, ValueError):return default


def alive(info, root):
    pid=info.get('pid')
    if type(pid) is not int or pid<2:return False
    try:
        args=(Path('/proc')/str(pid)/'cmdline').read_bytes().split(b'\0')
        return b'convest.gui.worker' in args and str(root/'spec.json').encode() in args
    except OSError:return False


def rows(path, sql):
    if not path.exists():return []
    try:
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.5) as db:
            db.row_factory=sqlite3.Row
            return [dict(r) for r in db.execute(sql)]
    except sqlite3.OperationalError:return []


class Manager:
    def __init__(self):
        self.lock=threading.RLock();self.root=config.ROOT;self.settings=load_settings();self.processes={}
    def task(self,tid):
        for t in self.settings['tasks']:
            if t['id']==tid:return t
        raise ValueError('任务不存在')
    def current(self,tid):
        value=read(self.root/'runs'/tid/'current.json',{})
        version=value.get('version','')
        if not version or any(x not in '0123456789abcdef' for x in version):return None
        return self.root/'runs'/tid/version
    def state(self,tid):
        root=self.current(tid)
        if root is None:return {'state':'stopped'}
        status=read(root/'runtime.json',{'state':'stopped'})
        if status.get('state') in ('starting','running','stopping') and not alive(status,root):
            status={**status,'state':'error','error':'工作进程已退出，队列和成品已保留，可重新开始'}
        return {**status,'root':str(root),'version':root.name}
    def save(self,settings):
        cfg=validate(settings)
        with self.lock:
            if any(self.state(t['id'])['state'] in ('starting','running','stopping') for t in self.settings['tasks']):
                raise ValueError('请先停止工作流并等待当前作业收尾，再保存配置')
            durable_json(self.root/'settings.json',cfg);self.settings=cfg
        return cfg
    @contextmanager
    def cleanup_start_lock(self):
        with (self.root/'cleanup.lock').open('a') as lock:
            try:fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError:raise ValueError('本机历史清理正在运行，请等待完成后开始工作流')
            yield
    def start(self,tid=None):
        with self.lock, self.cleanup_start_lock():
            selected=[self.task(tid)] if tid else [t for t in self.settings['tasks'] if t['enabled']]
            if tid and not selected[0]['enabled']:raise ValueError('请先启用此任务并保存设置')
            if not selected:raise ValueError('没有启用的任务')
            # Preflight ALL selected inputs before starting any worker.
            prepared=[]
            for t in selected:
                old=self.state(t['id'])
                if old['state'] in ('starting','running'):continue
                if old['state']=='stopping':raise ValueError('当前作业正在收尾，请等待停止完成')
                if t.get('output_profile')=='native_indexed_v2':
                    from convest.native.workflow import require_runtime
                    require_runtime()
                root,spec=runtime(self.settings,t)
                old_info=read(root/'runtime.json',{})
                for child in old_info.get('children',{}).values():
                    if alive(child,root):raise ValueError('旧的工作进程仍在收尾，请稍后重试')
                prepared.append((t,root))
            for t,root in prepared:
                (root/'stop-request.json').unlink(missing_ok=True)
                env={**os.environ,'PYTHONUNBUFFERED':'1','OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','NUMBA_NUM_THREADS':'1'}
                with (root/'supervisor.log').open('a') as log:
                    child=subprocess.Popen([sys.executable,'-u','-m','convest.gui.worker','--spec',str(root/'spec.json')],
                                           stdout=log,stderr=subprocess.STDOUT,start_new_session=True,env=env)
                self.processes[t['id']]=child
                durable_json(root/'runtime.json',{'state':'starting','pid':child.pid,'heartbeat_ns':time.time_ns()})
                durable_json(root.parent/'current.json',{'version':root.name})
        return self.snapshot()
    def stop(self,tid=None):
        with self.lock:
            tasks=[self.task(tid)] if tid else self.settings['tasks']
            for t in tasks:
                root=self.current(t['id'])
                if root and self.state(t['id'])['state'] in ('starting','running','stopping'):
                    durable_json(root/'stop-request.json',{'requested_ns':time.time_ns()})
        return self.snapshot()
    def upload_now(self,tid):
        from convest.capture import group_batches
        with self.lock:
            self.task(tid)
            if self.state(tid)['state']!='running':
                raise ValueError('请先开始当前任务，运行中才能立即上传')
            root=self.current(tid)
            spec=read(root/'spec.json',{})
            if spec.get('task',{}).get('output_profile')=='native_indexed_v2':
                durable_json(root/'native-flush.json',{'requested_ns':time.time_ns()})
                return self.snapshot()
            try:
                if not group_batches.flush(spec['capture']):
                    raise ValueError('当前没有可封包的有效录制，请等待清洗、转换完成')
            except BlockingIOError:
                raise ValueError('正在提交或封存批次，请稍后再点击立即上传') from None
        return self.snapshot()

    def retry_uploads(self,tid):
        """Make queued upload retries due without touching active transfers or processing."""
        with self.lock:
            self.task(tid)
            state=self.state(tid)['state']
            if state in ('starting','stopping'):
                raise ValueError('任务正在启动或收尾，请稍后重试上传')
            root=self.current(tid)
            counts={'data':0,'training':0,'raw':0}
            if root:
                if read(root/'spec.json',{}).get('task',{}).get('output_profile')=='native_indexed_v2':
                    durable_json(root/'native-retry.json',{'requested_ns':time.time_ns(),'scope':'upload'})
                for key,file,sql in [
                    ('raw',root/'raw-archive/state/queue.sqlite3',
                     "UPDATE jobs SET next_ns=0 WHERE state='retry'"),
                    ('data',root/'capture/state/queue.sqlite3',
                     "UPDATE uploads SET next_ns=0 WHERE state='retry'"),
                    ('training',root/'training/state/queue.sqlite3',
                     "UPDATE tasks SET next_ns=0 WHERE state='upload_retry'")]:
                    if file.exists():
                        # Never create a missing queue; the worker owns initialization.
                        with sqlite3.connect(file.as_uri()+'?mode=rw',uri=True,timeout=2) as db:
                            counts[key]=db.execute(sql).rowcount
            return {'task':tid,'state':state,'counts':counts}

    def retry(self,tid):
        with self.lock:
            self.task(tid)
            if self.state(tid)['state'] in ('running','starting','stopping'):raise ValueError('请先停止任务并等待收尾后重试')
            root=self.current(tid)
            if root is None:return self.snapshot()
            if read(root/'spec.json',{}).get('task',{}).get('output_profile')=='native_indexed_v2':
                durable_json(root/'native-retry.json',{'requested_ns':time.time_ns()})
            for file,queries in [
                (root/'capture/state/queue.sqlite3',[
                    "UPDATE jobs SET state='retry',attempts=0,next_ns=0 WHERE state IN ('failed','retry')",
                    "UPDATE uploads SET next_ns=0 WHERE state='retry'"]),
                (root/'training/state/queue.sqlite3',[
                    "UPDATE tasks SET next_ns=0 WHERE state IN ('retry','upload_retry','waiting_space')"]),
                (root/'raw-archive/state/queue.sqlite3',[
                    "UPDATE jobs SET next_ns=0 WHERE state IN ('retry','uploaded','deleting')"])]:
                if file.exists():
                    with sqlite3.connect(file) as db:
                        for sql in queries:db.execute(sql)
        return self.snapshot()

    def cleanup(self, apply=False):
        """Dispatch heavy remote hashing off the HTTP request/UI thread."""
        import fcntl
        from . import cleanup
        with self.lock:
            lock=(self.root/'cleanup.lock').open('a')
            try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close();raise ValueError('本机清理检查已在运行')
            report=self.root/'cleanup-report.json'
            durable_json(report,{'status':'running','apply':apply,'runs':[]})
            def run():
                def progress(runs):
                    durable_json(report,{'status':'running','apply':apply,'runs':runs})
                try:
                    runs=cleanup.scan(self.root,apply,progress)
                    durable_json(report,{'status':'completed','apply':apply,
                                         'runs':runs,'completed_ns':time.time_ns()})
                except Exception as exc:
                    durable_json(report,{'status':'error','error':str(exc),'apply':apply})
                finally: lock.close()
            threading.Thread(target=run,daemon=True).start()
        return {'status':'running'}

    def cleanup_policy(self, value):
        from . import cleanup
        return cleanup.validate(value)

    def cleanup_tick(self):
        from . import cleanup
        cfg=cleanup.policy(self.root)
        if not cfg['enabled']:return
        schedule=self.root/'cleanup-schedule.json'
        # Manual previews must not reset the retry timer. A stale 'running'
        # report is recoverable because cleanup() checks the actual OS lock.
        previous=read(schedule,{})
        if previous.get('mode')=='immediate-v1' and previous.get('next_ns',0)>time.time_ns():return
        try:
            self.cleanup(apply=True)
            durable_json(schedule,{'mode':'immediate-v1','next_ns':time.time_ns()+cleanup.INTERVAL})
        except ValueError:pass

    def snapshot(self):
        with self.lock:
            for child in self.processes.values():child.poll()
            settings=copy.deepcopy(self.settings)
        result=[]
        for task in settings['tasks']:
            item={'id':task['id'],**self.state(task['id']), 'batch_policy':{'mode':'combined-count','size':task.get('batch_group_size',100)}}
            root=self.current(task['id'])
            if root:
                capture=root/'capture/state';train=root/'training/state'
                item.update(jobs=rows(capture/'queue.sqlite3','SELECT route,episode,state,attempts,error FROM jobs ORDER BY route,episode'),
                            uploads=rows(capture/'queue.sqlite3','SELECT route,episode,state,raw_done,dataset_done,error FROM uploads ORDER BY updated_ns'),
                            batches=rows(capture/'queue.sqlite3','SELECT route,batch_id,name,state,deadline_ns,frames,sources,remote_path FROM capture_batches ORDER BY route,batch_id'),
                            training=rows(train/'queue.sqlite3','SELECT id,state,error,spec FROM tasks ORDER BY updated_ns'),
                            processing=read(capture/'progress.json',{}),data_upload=read(capture/'upload_progress.json',{}),
                            training_processing=read(train/'progress.json',{}),training_upload=read(train/'upload_progress.json',{}),
                            discovery=read(train/'discovery.json',{}),videos=read(train/'video_progress.json',{}),
                            raw_upload=read(capture/'upload_progress_raw.json',{}),batch_upload=read(capture/'upload_progress_batch.json',{}),
                            normal_upload=read(train/'upload_progress_normal.json',{}),speedup_upload=read(train/'upload_progress_speedup.json',{}))
                archive=root/'raw-archive/state'
                item['raw_archives']=rows(archive/'queue.sqlite3','SELECT route,episode,state,error FROM jobs ORDER BY route,episode')
                archive_progress=read(archive/'upload_progress.json',{})
                if archive_progress.get('updated_ns',0)>item['raw_upload'].get('updated_ns',0):
                    item['raw_upload']={**archive_progress,'archive':True}
                spec=read(root/'spec.json',{})
                item['batch_policy']['size']=spec.get('capture',{}).get('batch_group_size',task.get('batch_group_size',100))
                item['batch_policy']['groups']=[r['group'] for r in spec.get('capture',{}).get('routes',[])]
                from convest.group_policies import policies
                saved_task=spec.get('task',task)
                item['processing_policy']={'source':saved_task.get('source',task['source']),'input_format':saved_task.get('input_format','rosbag'),'group_policies':policies(saved_task)}
                routes=spec.get('capture',{}).get('routes',[])
                catalogue={}
                for route in routes:
                    for batch in read(Path(route['output'])/'.ingest/batches.json',{}).get('batches',[]):
                        catalogue[(route['id'],batch['id'])]=batch
                for batch in item['batches']:
                    source=catalogue.get((batch['route'],batch['batch_id']),{})
                    if batch['state']=='active' and source.get('state')=='sealed':
                        batch.update(state='sealed',name=source['name'])
                    for key in ('group_id','group_size','group_total','group_ready'):
                        if key in source:batch[key]=source[key]
                if saved_task.get('output_profile')=='native_indexed_v2':
                    native=read(root/'native.json',{'recordings':{},'batches':[]})
                    item['native']=native
                    item['processing_policy'].update(output_profile='native_indexed_v2',training_fps=saved_task.get('training_fps',30),materialize_training=saved_task.get('materialize_training',False))
                    item['jobs']=[dict(route=saved_task['robot']+'-'+r['group'],episode=Path(r['source']).name,state=r['state'],attempts=0,error=r.get('error')) for r in native['recordings'].values()]
                    item['batches']=[dict(route=saved_task['robot']+'-'+b['group'],batch_id=b['id'],name=b['id'],state=b['state'],frames=b['frames'],sources=b['sources'],deadline_ns=0,remote_path=None) for b in native['batches']]
                item['capture_status']=read(capture/'status.json',{})
                for row in item['training']:
                    source=json.loads(row.pop('spec'))
                    row.update(route=source.get('route'),name=source.get('name'),batch_id=source.get('batch_id'))
                versions=[{'version':p.name,'state':read(p/'runtime.json',{}).get('state','stopped')}
                          for p in root.parent.iterdir() if p.is_dir() and (p/'spec.json').exists()]
                item['versions']=versions
            result.append(item)
        disk=__import__('shutil').disk_usage(self.root)
        from . import cleanup
        return {'settings':settings,'tasks':result,'updated_ns':time.time_ns(),
                'cleanup':{'policy':cleanup.policy(self.root),'report':read(self.root/'cleanup-report.json',{}),
                           'active_reports':[{'run':str(p.parent),**read(p,{})} for p in (self.root/'runs').glob('task-*/*/cleanup-auto.json')]},
                'disk':{'free':disk.free,'total':disk.total},'batch_policy':{'mode':'combined-count'}}
    def logs(self,tid):
        self.task(tid);root=self.current(tid)
        if not root:return '尚未开始工作流。保存设置后点击“开始工作流”。'
        content=[]
        for p in sorted(root.glob('*.log')):
            with p.open('rb') as f:
                f.seek(max(0,p.stat().st_size-14000));tail=f.read().decode('utf-8',errors='replace')
            content.append('━━ '+p.name+' ━━\n'+tail)
        return '\n\n'.join(content)[-65000:]
