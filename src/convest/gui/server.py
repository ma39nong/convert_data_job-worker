"""Loopback-only web GUI. No web framework or Node installation required."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser
from .config import ROOT, defaults, new_task
from .manager import Manager
from .transport import call, endpoint

STATIC=Path(__file__).parent/'static'


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address):
        self.cleanup_stopped=threading.Event()
        self.manager=Manager();self._dagger=None;self.token=secrets.token_urlsafe(32)
        super().__init__(address,Handler)
        def tick():
            while not self.cleanup_stopped.wait(60):
                try:self.manager.cleanup_tick()
                except Exception:pass  # failed scans retain their persistent report
        threading.Thread(target=tick,daemon=True).start()
    @property
    def dagger(self):
        if self._dagger is None:
            from convest.dagger.manager import Manager as DaggerManager
            self._dagger=DaggerManager()
        return self._dagger
    def dagger_snapshot(self):
        from .dagger_campaign import attached_snapshot
        from convest.dagger.config import ROOT as DAGGER_ROOT
        base=self.dagger.snapshot()
        result=attached_snapshot(base, DAGGER_ROOT/'campaign-current.json')
        if base.get('recap_job'):
            # Keep historical conversion records, but show the current label job.
            result.update(runtime=base['runtime'],progress=base['progress'])
        return result

    def server_close(self):
        self.cleanup_stopped.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def host_ok(self):
        return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}')
    def send(self,value,status=200,mime='application/json; charset=utf-8'):
        data=value if isinstance(value,bytes) else json.dumps(value,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if not self.host_ok():return self.send({'error':'Invalid host'},403)
        route=urlsplit(self.path);query=parse_qs(route.query)
        try:
            if route.path=='/api/bootstrap':return self.send({'app':'convert-data-workflow','token':self.server.token,'snapshot':self.server.manager.snapshot()})
            if route.path=='/api/status':return self.send(self.server.manager.snapshot())
            if route.path=='/api/logs':return self.send({'text':self.server.manager.logs(query.get('task',[''])[0])})
            if route.path=='/api/dagger/bootstrap':return self.send({'token':self.server.token,'snapshot':self.server.dagger_snapshot()})
            if route.path=='/api/dagger/status':return self.send(self.server.dagger_snapshot())
            if route.path=='/api/dagger/campaign':
                from .dagger_campaign import snapshot
                from convest.dagger.config import ROOT as DAGGER_ROOT
                return self.send(snapshot(DAGGER_ROOT/'campaign-current.json'))
            if route.path=='/api/dagger/logs':
                from .dagger_campaign import snapshot,logs
                from convest.dagger.config import ROOT as DAGGER_ROOT
                pointer=DAGGER_ROOT/'campaign-current.json'
                return self.send({'text':logs(pointer) if snapshot(pointer)['available'] else self.server.dagger.logs()})
            if route.path in ('/api/dagger/preview','/api/dagger/video') and query['item'][0].startswith('campaign-'):
                from .dagger_campaign import package
                from convest.dagger.config import ROOT as DAGGER_ROOT
                from convest.dagger.native_preview import preview,video
                if query['purpose'][0]!='NATIVE':raise ValueError('当前记录只提供母本预览')
                path=package(DAGGER_ROOT/'campaign-current.json',query['item'][0])
                if route.path.endswith('preview'):return self.send(preview(path))
                return self.stream_video(video(path,query['key'][0]))
            if route.path=='/api/dagger/preview':return self.send(self.server.dagger.preview(query['item'][0],query['purpose'][0]))
            if route.path=='/api/dagger/video':return self.stream_video(self.server.dagger.video(query['item'][0],query['purpose'][0],query['key'][0]))
            if route.path in ('/dagger','/dagger/','/dagger/app.js','/dagger/style.css'):
                file=Path(__file__).parents[1]/'dagger/static'/({'/dagger':'index.html','/dagger/':'index.html'}.get(route.path,route.path.rsplit('/',1)[-1]))
                mime={'html':'text/html','js':'text/javascript','css':'text/css'}[file.suffix[1:]]+'; charset=utf-8'
                return self.send(file.read_bytes(),mime=mime)
            files={'/ssh-status.js':'ssh-status.js','/':'index.html','/app.js':'app.js','/style.css':'style.css','/workspace-header.css':'workspace-header.css','/brand-logo.png':'brand-logo.png'}
            if route.path in files:
                file=STATIC/files[route.path]
                mime={'html':'text/html','js':'text/javascript','css':'text/css','png':'image/png'}[file.suffix[1:]]
                if mime.startswith('text/'):mime+='; charset=utf-8'
                return self.send(file.read_bytes(),mime=mime)
            return self.send({'error':'Not found'},404)
        except Exception as e:self.send({'error':str(e)},400)
    def stream_video(self,path):
        size=path.stat().st_size;start=0;end=size-1;status=200
        if self.headers.get('Range'):
            import re
            match=re.fullmatch(r'bytes=(\d+)-(\d*)',self.headers['Range'])
            if not match:return self.send({'error':'Invalid range'},416)
            start=int(match[1]);end=min(int(match[2]) if match[2] else end,end);status=206
            if start>end:return self.send({'error':'Invalid range'},416)
        self.send_response(status);self.send_header('Content-Type','video/mp4')
        self.send_header('Accept-Ranges','bytes');self.send_header('Content-Length',str(end-start+1))
        if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.end_headers()
        with path.open('rb') as source:
            source.seek(start);remaining=end-start+1
            while remaining:
                data=source.read(min(1024*1024,remaining))
                if not data:break
                try:self.wfile.write(data)
                except (BrokenPipeError,ConnectionResetError):break
                remaining-=len(data)
    def do_POST(self):
        if not self.host_ok() or self.headers.get('X-Workflow-Token')!=self.server.token:
            return self.send({'error':'请求校验失败，请刷新界面'},403)
        origin=self.headers.get('Origin')
        if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'):
            return self.send({'error':'Cross-origin request refused'},403)
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=512000:raise ValueError('请求大小无效')
            body=json.loads(self.rfile.read(length));route=urlsplit(self.path).path;m=self.server.manager
            if route.startswith('/api/dagger/'):
                action=route.rsplit('/',1)[-1];d=self.server.dagger
                if action in ('recap-generate','recap-stop'):
                    from .dagger_campaign import snapshot
                    from convest.dagger.config import ROOT as DAGGER_ROOT
                    if action=='recap-generate':
                        if snapshot(DAGGER_ROOT/'campaign-current.json').get('running'):
                            raise ValueError('请等待当前转换任务收尾后生成RECAP标签')
                        return self.send(d.generate_recap(body))
                    if d.status().get('operation')!='recap_view':raise ValueError('当前没有RECAP标签任务')
                    return self.send(d.stop())
                if action=='prepare-roi':
                    from convest.dagger.config import defaults as dagger_defaults,validate as dagger_validate
                    from convest.dagger.resources import check
                    cfg=dagger_defaults();cfg['roi']=body['roi'];cfg=dagger_validate(cfg)
                    return self.send(check(cfg['roi']))
                if action=='check':return self.send(call(endpoint(body['server']),{'operation':'check'},timeout=20))
                if action in ('save','start','stop','flush','retry'):
                    from .dagger_campaign import snapshot,stop_current
                    from convest.dagger.config import ROOT as DAGGER_ROOT
                    pointer=DAGGER_ROOT/'campaign-current.json'
                    attached=snapshot(pointer)
                    if attached['available']:
                        if action=='stop':
                            stop_current(pointer)
                            return self.send(self.server.dagger_snapshot())
                        raise ValueError('当前本地任务已挂入；按既定规则自动封包，请先等待当前任务收尾')
                if action=='save':return self.send(d.save(body))
                if action in ('start','stop','flush','retry'):return self.send(getattr(d,action)())
                if action=='browse':
                    if body.get('server'):return self.send(call(endpoint(body['server']),{'operation':'list','path':body.get('path','')},timeout=20))
                    p=Path(body.get('path') or str(Path.home())).expanduser().resolve(strict=True)
                    if not p.is_dir():p=p.parent
                    entries=[{'name':c.name,'path':str(c),'directory':c.is_dir()} for c in sorted(p.iterdir()) if not c.is_symlink() and (c.is_dir() or body.get('files'))]
                    return self.send({'path':str(p),'parent':str(p.parent),'entries':entries[:1000]})
            if route=='/api/save':return self.send({'settings':m.save(body)})
            if route=='/api/start':return self.send(m.start(body.get('task')))
            if route=='/api/stop':return self.send(m.stop(body.get('task')))
            if route=='/api/upload-now':return self.send(m.upload_now(body['task']))
            if route=='/api/retry-uploads':return self.send(m.retry_uploads(body['task']))
            if route=='/api/retry':return self.send(m.retry(body['task']))
            if route=='/api/cleanup-policy':return self.send(m.cleanup_policy(body))
            if route=='/api/cleanup-preview':return self.send(m.cleanup(apply=False))
            if route=='/api/cleanup-apply':return self.send(m.cleanup(apply=True))
            if route=='/api/new-task':
                task=new_task(body.get('index',1))
                for group in ('A','B'):(Path(task['source'])/group).mkdir(parents=True,exist_ok=True)
                return self.send(task)
            if route=='/api/check':return self.send(call(endpoint(body['server']),{'operation':'check'},timeout=20))
            if route=='/api/browse':
                if body.get('server'):
                    return self.send(call(endpoint(body['server']),{'operation':'list','path':body.get('path','')},timeout=20))
                p=Path(body.get('path') or str(Path.home())).expanduser().resolve(strict=True)
                entries=[]
                for child in p.iterdir():
                    try:
                        if child.is_dir():entries.append({'name':child.name,'path':str(child),'symlink':child.is_symlink()})
                    except OSError:pass
                return self.send({'path':str(p),'parent':str(p.parent),'entries':sorted(entries,key=lambda e:e['name'])[:1000]})
            if route=='/api/mkdir':
                return self.send(call(endpoint(body['server']),{'operation':'mkdir','parent':body['parent'],
                                      'name':body['name'],'with_ab':body.get('with_ab',True)},timeout=20))
            return self.send({'error':'Not found'},404)
        except Exception as e:self.send({'error':str(e)},400)


def main(argv=None):
    p=argparse.ArgumentParser(description='ROSbag 自动清洗、转换和上传控制台')
    p.add_argument('--port',type=int,default=8765);p.add_argument('--no-browser',action='store_true')
    args=p.parse_args(argv)
    try:server=Server(('127.0.0.1',args.port))
    except OSError as exc:
        if exc.errno!=98:raise
        import urllib.request
        url=f'http://127.0.0.1:{args.port}'
        try:
            with urllib.request.urlopen(url+'/api/bootstrap',timeout=3) as response:
                if json.load(response).get('app')!='convert-data-workflow':raise ValueError('端口已被其他程序使用')
        except Exception:raise SystemExit(f'端口 {args.port} 已被占用，请用 --port 选择其他端口')
        if not args.no_browser:webbrowser.open(url)
        print('Workflow GUI already running: '+url,flush=True);return
    url=f'http://127.0.0.1:{server.server_port}'
    print('Workflow GUI: '+url,flush=True)
    if not args.no_browser:threading.Timer(.5,lambda:webbrowser.open(url)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()

if __name__=='__main__':main()
