"""Both conversion modes share navigation while retaining independent state."""
import json
import threading
import urllib.request
from html.parser import HTMLParser
from convest.gui.server import Server
from convest.gui import config as teleop
from convest.dagger import config as dagger

class Navigation(HTMLParser):
    def __init__(self):
        super().__init__();self.inside=False;self.link=None;self.links=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='nav' and attrs.get('aria-label')=='转换模式':self.inside=True
        if self.inside and tag=='a':self.link=[attrs.get('href'),attrs.get('aria-current'), '']
    def handle_data(self,data):
        if self.link is not None:self.link[2]+=data
    def handle_endtag(self,tag):
        if tag=='a' and self.link is not None:self.links.append(tuple(self.link));self.link=None
        if tag=='nav':self.inside=False

def test_unified_server_modes_and_independent_settings(tmp_path,monkeypatch):
    monkeypatch.setattr(teleop,'ROOT',tmp_path/'teleop');monkeypatch.setattr(dagger,'ROOT',tmp_path/'dagger')
    server=Server(('127.0.0.1',0));thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def get(path):
        with urllib.request.urlopen(base+path) as response:return response.read()
    try:
        a=get('/').decode();b=get('/dagger').decode();na=Navigation();nb=Navigation();na.feed(a);nb.feed(b)
        assert na.links==[('/', 'page','遥操数据转换'),('/dagger',None,'DAgger数据转换')]
        assert nb.links==[('/',None,'遥操数据转换'),('/dagger','page','DAgger数据转换')]
        assert 'id="training_fps"' in a and 'data-task="training_fps"' in a
        assert 'id="bc-save-settings"' in b and 'id="category-settings"' in b
        assert b'applyInputFormat' in get('/app.js')
        assert get('/workspace-header.css')
        assert 'src="/ssh-status.js"' in a and 'src="/ssh-status.js"' in b
        assert b'root.SSHStatus' in get('/ssh-status.js')
        ordinary=json.loads(get('/api/bootstrap'));dag=json.loads(get('/api/dagger/bootstrap'))
        assert ordinary['token']==dag['token'] # one local service, separate workflow managers
        assert 'tasks' in ordinary['snapshot'] and dag['snapshot']['runtime']['state']=='stopped'
        assert all(task['state']=='stopped' for task in ordinary['snapshot']['tasks'])
        before=(tmp_path/'teleop/settings.json').read_bytes()
        cfg=dag['snapshot']['settings'];cfg['bc_batch_size']=7
        req=urllib.request.Request(base+'/api/dagger/save',data=json.dumps(cfg).encode(),headers={'Content-Type':'application/json','X-Workflow-Token':dag['token']})
        json.load(urllib.request.urlopen(req))
        assert (tmp_path/'teleop/settings.json').read_bytes()==before
        assert json.loads(get('/api/dagger/bootstrap'))['snapshot']['settings']['bc_batch_size']==7
    finally:server.shutdown();server.server_close();thread.join()
