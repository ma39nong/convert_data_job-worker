import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from convest.subtasks import qwen
from convest.subtasks.server import Server
from test_subtasks import dataset

KEY='test-only-token-not-valid-for-qwen-123456'


def test_private_atomic_key_file_and_validation(tmp_path,monkeypatch):
    target=tmp_path/'private/token-plan.key';monkeypatch.setattr(qwen,'KEY_PATH',target)
    assert not qwen.configured()
    assert qwen.save_api_key('  '+KEY+'  ')=={'configured':True}
    assert target.read_text()==KEY+'\n' and target.stat().st_mode&0o777==0o600
    assert target.parent.stat().st_mode&0o777==0o700 and qwen.configured()
    for invalid in ['',None,'short',KEY+'\nextra','x'*4097]:
        with pytest.raises(ValueError) as exc:qwen.save_api_key(invalid)
        assert KEY not in str(exc.value)
        assert target.read_text()==KEY+'\n'
    original=target.read_bytes()
    def fail(*args):raise OSError('test write failure')
    monkeypatch.setattr(os,'replace',fail)
    with pytest.raises(ValueError,match='保存失败'):qwen.save_api_key(KEY+'updated')
    assert target.read_bytes()==original and not list(target.parent.glob('.qwen-key-*'))


def test_config_api_auth_status_no_secret_or_model_request_and_active_job_guard(tmp_path,monkeypatch,capsys):
    target=tmp_path/'private/key';monkeypatch.setattr(qwen,'KEY_PATH',target)
    # A configuration save must never make an outbound request.
    monkeypatch.setattr(qwen,'video_response',lambda *a,**k:pytest.fail('must not call Qwen'))
    ep=dataset(tmp_path/'data');server=Server(('127.0.0.1',0),[ep.root],tmp_path/'review')
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base=f'http://127.0.0.1:{server.server_port}'
    def post(key=KEY,token=None,origin=None):
        headers={'X-Subtasks-Token':server.token if token is None else token}
        if origin:headers['Origin']=origin
        req=urllib.request.Request(base+'/api/qwen/config',data=json.dumps({'api_key':key}).encode(),headers=headers)
        return json.load(urllib.request.urlopen(req))
    try:
        with pytest.raises(urllib.error.HTTPError):post(token='bad')
        with pytest.raises(urllib.error.HTTPError):post(origin='https://untrusted.example')
        assert not target.exists()
        saved=post();assert saved['saved'] and not saved['connection_tested'] and saved['qwen']['configured']
        assert KEY not in json.dumps(saved)
        for route in ['/api/qwen/config','/api/bootstrap']:
            d=json.load(urllib.request.urlopen(base+route));assert d['qwen']['configured'] and KEY not in json.dumps(d)
        with server.jobs_lock:server.jobs['test-active']={'state':'running'}
        with pytest.raises(urllib.error.HTTPError):post(KEY+'different')
        assert target.read_text().strip()==KEY
        with server.jobs_lock:server.jobs['test-active']['state']='completed'
        with pytest.raises(urllib.error.HTTPError):post('')
        assert target.read_text().strip()==KEY
        assert KEY not in capsys.readouterr().err
    finally:server.shutdown();server.server_close();thread.join()
