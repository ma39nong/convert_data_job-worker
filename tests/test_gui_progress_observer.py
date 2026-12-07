import time
from convest.gui import progress_observer as observer


def test_processing_samples_actual_io_and_resets_at_stage_change(tmp_path,monkeypatch):
    observer._SAMPLES.clear()
    moments=iter([10.,12.,14.]);reads=iter([100,300,400])
    monkeypatch.setattr(observer.time,'monotonic',lambda:next(moments))
    monkeypatch.setattr(observer,'process_tree',lambda pid:{pid:'same-start-time'})
    monkeypatch.setattr(observer,'read_io',lambda pid:next(reads))
    monkeypatch.setattr(observer,'open_media',lambda pid,root:['head/part.mp4'])
    stage={'phase':'native_audit','updated_ns':time.time_ns()}
    first=observer.processing(tmp_path,100,'uid',stage)
    assert first['read_bytes_s'] is None
    second=observer.processing(tmp_path,100,'uid',stage)
    assert second['read_bytes_s']==100 and second['files']==['head/part.mp4']
    assert second['speed_scope']=='logical_read_io'
    next_stage=observer.processing(tmp_path,100,'next-uid',stage)
    assert next_stage['read_bytes_s'] is None


def test_download_uses_latest_rsync_rate_not_previous_episode(tmp_path):
    log=tmp_path/'download.log'
    log.write_text('9,000 100% 99.00MB/s 0:00:00\nDOWNLOADED previous /path\n'
                   '\r1,000 20% 12.50MB/s 0:01:30\r2,000 40% 14.25MB/s 0:01:10')
    result=observer.download(tmp_path,{'status':'DOWNLOADING','current':'uid','updated':0},
                             {'uid':{'relative':'retry/A/episode1'}})
    assert result['rate']=='14.25MB/s' and result['percent']==40
    assert result['transferred_bytes']==2000 and result['eta']=='0:01:10'
    log.write_text('9,000 100% 99.00MB/s 0:00:00\nDOWNLOADED previous /path\n')
    assert observer.download(tmp_path,{'status':'DOWNLOADING','updated':0},{})['rate'] is None
    assert observer.download(tmp_path,{'status':'VERIFYING'},{})['rate'] is None


def test_stopped_process_does_not_invent_read_rate(tmp_path):
    result=observer.processing(tmp_path,None,'uid',{})
    assert not result['active'] and result['read_bytes_s'] is None and result['files']==[]
