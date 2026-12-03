import json
from pathlib import Path
import threading
import time
import urllib.request
import urllib.error
import pytest
from convest.gui.server import Server
from convest.dagger import config
from convest.dagger.manager import Manager


def test_http_token_separate_state_and_static(tmp_path,monkeypatch):
    from convest.gui import config as ordinary
    monkeypatch.setattr(config,'ROOT',tmp_path/'dagger');monkeypatch.setattr(ordinary,'ROOT',tmp_path/'ordinary')
    server=Server(('127.0.0.1',0));thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url=f'http://127.0.0.1:{server.server_port}'
    def get(path):
        with urllib.request.urlopen(url+path) as r:return r.read()
    try:
        ordinary_before=(tmp_path/'ordinary/settings.json').read_bytes()
        boot=json.loads(get('/api/dagger/bootstrap'));assert boot['snapshot']['settings']['batch_size']==20
        assert 'DAgger'.encode() in get('/dagger');assert b'normal_root' in get('/dagger/app.js') or b'fields' in get('/dagger/app.js')
        assert b'normal' in get('/dagger/style.css') or b'dialog' in get('/dagger/style.css')
        req=urllib.request.Request(url+'/api/dagger/start',data=b'{}',headers={'Content-Type':'application/json'})
        with pytest.raises(urllib.error.HTTPError) as e:urllib.request.urlopen(req)
        assert e.value.code==403
        cfg=boot['snapshot']['settings'];cfg.update(source=str(tmp_path/'input'),local_output=str(tmp_path/'data'),upload_raw=False,upload_202=False,upload_28=False)
        (tmp_path/'input').mkdir()
        req=urllib.request.Request(url+'/api/dagger/save',data=json.dumps(cfg).encode(),headers={'Content-Type':'application/json','X-Workflow-Token':boot['token']})
        assert json.loads(urllib.request.urlopen(req).read())['settings']['source']==str(tmp_path/'input')
        assert (tmp_path/'dagger/settings.json').is_file();assert (tmp_path/'ordinary/settings.json').read_bytes()==ordinary_before
        req=urllib.request.Request(url+'/api/dagger/start',data=b'{}',headers={'X-Workflow-Token':boot['token'],'Origin':'http://evil.invalid'})
        with pytest.raises(urllib.error.HTTPError) as e:urllib.request.urlopen(req)
        assert e.value.code==403
    finally:server.shutdown();server.server_close();thread.join()


def test_worker_gui_control_start_stop_resume_and_config_lock(tmp_path):
    m=Manager(tmp_path/'ui');cfg=m.settings.copy();cfg.update(source=str(tmp_path/'input'),local_output=str(tmp_path/'output'),upload_raw=False,upload_202=False,upload_28=False,poll_seconds=.1)
    Path(cfg['source']).mkdir();m.save(cfg)
    try:
        m.start()
        deadline=time.monotonic()+8
        while m.status()['state']=='starting' and time.monotonic()<deadline:time.sleep(.05)
        assert m.status()['state']=='running',m.logs()
        with pytest.raises(ValueError):m.save(cfg)
        m.flush();m.stop();m.child.wait(timeout=8);assert m.status()['state']=='stopped'
        m.retry()
        deadline=time.monotonic()+8
        while m.status()['state']=='starting' and time.monotonic()<deadline:time.sleep(.05)
        assert m.status()['state']=='running',m.logs()
    finally:
        m.stop()
        if m.child:m.child.wait(timeout=8)


def test_four_view_preflight_rejects_missing_resources_before_worker(tmp_path):
    m=Manager(tmp_path/'ui');cfg=m.settings.copy();cfg.update(source=str(tmp_path/'input'),local_output=str(tmp_path/'output'),image_mode='four',output_profile=config.LEGACY)
    Path(cfg['source']).mkdir();cfg['roi']={**cfg['roi'],'locator':str(tmp_path/'missing-model'),'norm_stats':'','python':str(tmp_path/'missing-python')}
    m.save(cfg)
    with pytest.raises(ValueError,match='四路尚未准备好'):m.start()
    assert m.child is None and m.current() is None


def test_resource_check_verifies_shape_and_version(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from convest.dagger import resources
    from convest.dagger.common import digest,write_json
    model=tmp_path/'model';(model/'primary').mkdir(parents=True)
    for file in ('model.pt','primary/model.pt'):(model/file).write_bytes(file.encode())
    hashes={f:digest(model/f) for f in ('model.pt','primary/model.pt')};monkeypatch.setattr(resources,'WEIGHTS',hashes)
    write_json(model/'receipt.json',{'parent_model_sha256':hashes['primary/model.pt']})
    import sys
    roi=dict(locator=str(model),norm_stats=str(tmp_path/'stats.json'),python=sys.executable,device='cpu')
    monkeypatch.setattr(resources.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='{"cuda":false}\n'))
    write_json(Path(roi['norm_stats']),{'norm_stats':{'state':{'q01':[-1]*58,'q99':[1]*58}}})
    assert resources.check(roi)['ready']
    write_json(Path(roi['norm_stats']),{'norm_stats':{'state':{'q01':[-1]*2,'q99':[1]*2}}})
    assert not resources.check(roi)['ready']
    (model/'model.pt').write_bytes(b'changed')
    assert '定位器' in resources.check(roi)['message']


def test_four_view_uses_original_recording_model_stats(tmp_path):
    from convest.dagger.resources import for_episode
    from convest.dagger.common import digest
    wrong=tmp_path/'another-model.json';wrong.write_text('{"model":"another"}')
    correct=tmp_path/'correct.json';correct.write_text('{"model":"recorded"}');expected=digest(correct)
    cached=tmp_path/'resources/norm-stats'/expected/'norm_stats.json';cached.parent.mkdir(parents=True);cached.write_bytes(correct.read_bytes())
    info={'run_summary':{'model_metadata.json':{'normalization_sha256':expected}}}
    cfg={'norm_stats':str(wrong),'profile':'in_hand119_right_truss_v1'}
    assert for_episode(info,cfg,cache_root=tmp_path)['norm_stats']==str(cached)
    assert cfg['norm_stats']==str(wrong)
    cached.write_text('changed')
    with pytest.raises(ValueError,match='不匹配'):for_episode(info,cfg,cache_root=tmp_path)


def test_local_trial_does_not_display_retired_twenty_episode_report(tmp_path):
    from convest.dagger.common import write_json
    manager=Manager(tmp_path/'ui')
    write_json(manager.root/'trial-report.json',dict(selected_count=20,source='retired'))
    assert manager.snapshot()['trial_report'] is None
    current=dict(schema='dagger.local_trial.v1',selected_count=5,state='running',upload_enabled=False,results=[])
    write_json(manager.root/'local-trial-report.json',current)
    assert manager.snapshot()['trial_report']==current
