import json
from copy import deepcopy
from pathlib import Path

import pytest

from dagger_fixture import episode, seal
from convest.dagger import campaign, bc_screening, history_migration as migration
from convest.dagger.common import digest
from convest.dagger.source import signature


def test_campaign_excludes_accepted_and_keeps_cd_out_of_full():
    rows=[dict(uid=g,group=g,target='/archive/'+g)for g in 'ABCD']
    result=campaign.prepare(rows,{'A'})
    assert [r['action']for r in result]==['reuse','convert','archive_screen','archive_screen']
    with pytest.raises(ValueError):campaign.admit(rows[0],{'A'},pilot=True)
    with pytest.raises(ValueError):campaign.admit(rows[2],set(),pilot=True)
    with pytest.raises(ValueError):campaign.admit(rows[1],set())
    campaign.admit(rows[1],set(),pilot=True)
    with pytest.raises(ValueError):campaign.prepare(rows+rows[:1],set())
    with pytest.raises(ValueError):campaign.prepare(rows,{'unknown'})


def test_local_release_waits_for_fresh_delivery_checks_and_preserves_reports(tmp_path):
    source=tmp_path/'download';source.mkdir();(source/'data.mcap').write_bytes(b'raw')
    snap=signature(source)[1];proof=dict(server={},destination='/remote',files=[],identity='test')
    def failed(*args):raise OSError('remote unavailable')
    report=tmp_path/'reports/receipt.json'
    with pytest.raises(OSError):campaign.release_download(source,snap,[proof],failed,report)
    assert source.exists() and not report.exists()
    def changing(*args):
        (source/'data.mcap').write_bytes(b'changed');return {'status':'verified'}
    with pytest.raises(ValueError):campaign.release_download(source,snap,[proof],changing,report)
    assert source.exists()
    campaign.release_download(source,signature(source)[1],[proof],lambda *a:{'status':'verified'},report)
    assert not source.exists() and json.loads(report.read_text())['status']=='RELEASED'


def test_cd_screen_keeps_test_f04_old_codes_and_open_tails_out():
    info=dict(quality={'grade':'D'},dagger={'segments':[
        {'intervention_id':1,'failure_code':'F01_early'},
        {'intervention_id':2,'failure_code':'F04_other'},
        {'intervention_id':3,'failure_code':'F01_pick_offset'}]})
    contexts=[(0,dict(mode='HUMAN_LEFT',intervention_id=1)),(1_000_000_000,dict(mode='POLICY',intervention_id=None))]
    ownership=[(i*100_000_000,[2,2,0,0])for i in range(10)]
    result=bc_screening.select(info,contexts,ownership)
    assert len(result['candidates'])==1 and len(result['rejected'])==2
    assert result['candidates'][0]['start_ns']==300_000_000
    assert not bc_screening.select(info,contexts[:1],ownership)['candidates']
    info['quality']['note']='测试回合'
    assert bc_screening.select(info,contexts,ownership)['status']=='EXCLUDED_TEST_RECORDING'


def source_and_target(tmp_path):
    history=tmp_path/'dagger-history';source=episode(history/'early',interventions=1)
    formal=tmp_path/'dagger';target=formal/'20231115/A/episode0'
    return history,source,formal,target


def test_archive_retargets_assets_without_mutating_source_then_retires_verified_copy(tmp_path):
    history,source,formal,target=source_and_target(tmp_path)
    before=migration.files(source);mcap_sha=digest(source/'data.mcap')
    uid=json.loads((source/'episode.json').read_text())['episode_uid']
    receipt=migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    assert migration.files(source)==before and digest(target/'data.mcap')==mcap_sha
    info=json.loads((target/'episode.json').read_text());asset=info['assets']['task_card_ref']
    assert (target/asset['path']).resolve().is_relative_to(formal.resolve())
    assert (formal/'_reports/migrations'/uid/'original-episode.json').exists()
    assert receipt['status']=='ARCHIVE_VERIFIED'
    assert migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))==json.loads((formal/'_reports/migrations'/uid/'receipt.json').read_text())
    with pytest.raises(ValueError):migration.retire(source,target,history,formal,uid)
    approval=dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'})
    migration.retire(source,target,history,formal,uid,approval)
    assert not source.exists() and digest(target/'data.mcap')==mcap_sha
    assert migration.retire(source,target,history,formal,uid,approval)['status']=='HISTORY_RETIRED'


def test_changed_destination_never_allows_history_deletion(tmp_path):
    history,source,formal,target=source_and_target(tmp_path)
    uid=json.loads((source/'episode.json').read_text())['episode_uid']
    migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    # Replace, rather than edit, a hardlinked immutable payload.
    (target/'data.mcap').unlink();(target/'data.mcap').write_bytes(b'corrupt')
    with pytest.raises(ValueError):migration.retire(source,target,history,formal,uid,dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'}))
    assert source.exists()


def test_migration_refuses_wrong_uid_date_and_foreign_destination(tmp_path):
    history,source,formal,target=source_and_target(tmp_path)
    uid=json.loads((source/'episode.json').read_text())['episode_uid'];sha=digest(source/'episode.json')
    with pytest.raises(ValueError):migration.archive(source,target,history,formal,'wrong',sha)
    with pytest.raises(ValueError):migration.archive(source,formal/'20231116/A/episode0',history,formal,uid,sha)
    with pytest.raises(ValueError):migration.archive(source,tmp_path/'outside',history,formal,uid,sha)
    assert source.exists()


def test_finalization_retains_unclassified_remainders_and_refuses_live_production(tmp_path):
    history,source,formal,target=source_and_target(tmp_path)
    with pytest.raises(ValueError):migration.finalize(history,formal,[])
    assert history.exists()
    uid=json.loads((source/'episode.json').read_text())['episode_uid']
    migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    with pytest.raises(ValueError):migration.finalize(history,formal,[dict(uid=uid,source=str(source),target=str(target))])
    migration.retire(source,target,history,formal,uid,dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'}))
    remainder=history/'early/.uploading/unknown';remainder.mkdir(parents=True);(remainder/'data').write_text('preserve')
    result=migration.finalize(history,formal,[dict(uid=uid,source=str(source),target=str(target))])
    assert result['history_absent'] and not history.exists()
    assert (formal/'_legacy_review/early/.uploading/unknown/data').read_text()=='preserve'


def test_full_recap_and_pending_bc_must_all_be_delivered():
    from types import SimpleNamespace
    from convest.dagger.local_campaign import proofs_for
    item=dict(uid='source',state='completed',batch_id='batch',group='A')
    normal={'destination':'/full'};recap={'destination':'/recap'};bc={'destination':'/bc'}
    batch=dict(id='batch',delivery_proofs={'28:normal/A/batch':normal,'28:RECAP/A/batch':recap})
    engine=SimpleNamespace(state=dict(items={'one':item},batches=[batch],bc_queue=dict(clips={},batches=[])))
    assert proofs_for(engine,'source')==[normal,recap]
    engine.state['bc_queue']['clips']['clip']=dict(source_episode_uid='source',state='pending',reason='F01_early',batch_id='bc')
    with pytest.raises(ValueError):proofs_for(engine,'source')
    engine.state['bc_queue']['clips']['clip']['state']='delivered'
    engine.state['bc_queue']['batches']=[dict(id='bc',reason='F01_early',proof=bc)]
    assert proofs_for(engine,'source')==[normal,recap,bc]


def test_transient_payload_cleanup_keeps_reports_and_resources(tmp_path):
    from convest.dagger.local_campaign import strip_payload
    for name in ('data.mcap','frames.parquet','video.mp4','map.npy','report.json','receipt.log','model.pt'):
        (tmp_path/name).write_bytes(b'content')
    removed=strip_payload(tmp_path)
    assert len(removed)==4
    assert {p.name for p in tmp_path.iterdir()}=={'report.json','receipt.log','model.pt'}


def test_remaining_mode_cannot_start_io_before_pilot_passes(tmp_path,monkeypatch):
    from convest.dagger import local_campaign,config
    rows=[dict(uid=str(i),group='A',target=f'/formal/20231115/A/episode{i}',
               source=f'/history/early/A/episode{i}',reuse_accepted=i<18)for i in range(19)]
    plan=tmp_path/'plan.json';plan.write_text(json.dumps({'records':rows}))
    settings=tmp_path/'settings.json';settings.write_text(json.dumps(config.defaults()))
    monkeypatch.setattr(local_campaign,'fetch',lambda *a,**k:pytest.fail('Downloaded before pilot acceptance'))
    monkeypatch.setattr(campaign,'migration_call',lambda *a,**k:pytest.fail('Migrated before pilot acceptance'))
    with pytest.raises(ValueError,match='小批'):
        local_campaign.run(plan,settings,tmp_path/'run','remaining')


def test_one_hash_per_physical_version_and_hardlink_changes_are_detected(tmp_path,monkeypatch):
    import os
    a=tmp_path/'one';a.write_bytes(b'original');b=tmp_path/'alias';os.link(a,b)
    original=Path.open;reads=[]
    def opened(path,*args,**kw):
        if path in (a,b) and (args[0]if args else kw.get('mode','r'))=='rb':reads.append(path)
        return original(path,*args,**kw)
    monkeypatch.setattr(Path,'open',opened)
    first=migration.sha(a);assert migration.sha(b)==first and len(reads)==1
    old=b.stat();b.write_bytes(b'changed!');os.utime(b,ns=(old.st_atime_ns,old.st_mtime_ns))
    assert migration.sha(a)!=first and len(reads)==2


def test_hash_refuses_file_changed_during_read(tmp_path,monkeypatch):
    p=tmp_path/'file';p.write_bytes(b'old');original=Path.open
    class Changed:
        def __init__(self,stream):self.stream=stream;self.changed=False
        def __enter__(self):return self
        def __exit__(self,*args):self.stream.close()
        def fileno(self):return self.stream.fileno()
        def read(self,size):
            data=self.stream.read(size)
            if data and not self.changed:self.changed=True;p.write_bytes(b'new')
            return data
    def opened(path,*args,**kw):
        value=original(path,*args,**kw)
        return Changed(value)if path==p and args and args[0]=='rb'else value
    monkeypatch.setattr(Path,'open',opened)
    with pytest.raises(ValueError,match='发生变化'):migration.sha(p)


def test_partial_immutable_asset_unit_adds_missing_files_without_overwriting(tmp_path):
    history,source,formal,target=source_and_target(tmp_path)
    info=json.loads((source/'episode.json').read_text());uid=info['episode_uid']
    migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    card=(source/info['assets']['task_card_ref']['path']).resolve();unit=card.parent.parent
    (unit/'extra.yaml').write_text('newly referenced immutable file\n')
    second=episode(history/'early',grade='B',name='episode1',interventions=1)
    other=json.loads((second/'episode.json').read_text());target2=formal/'20231115/B/episode1'
    migration.archive(second,target2,history,formal,other['episode_uid'],digest(second/'episode.json'))
    current=(target2/json.loads((target2/'episode.json').read_text())['assets']['task_card_ref']['path']).resolve()
    assert (current.parent.parent/'extra.yaml').read_text()=='newly referenced immutable file\n'
    current.write_text('conflicting content')
    third=episode(history/'early',grade='B',name='episode2',interventions=1)
    new=json.loads((third/'episode.json').read_text())
    with pytest.raises(ValueError,match='冲突'):migration.archive(third,formal/'20231115/B/episode2',history,formal,new['episode_uid'],digest(third/'episode.json'))
    assert third.exists()


def test_exact_unmodified_original_stage_can_resume(tmp_path):
    history,source,formal,target=source_and_target(tmp_path);info=json.loads((source/'episode.json').read_text())
    uid=info['episode_uid'];stage=target.parent/('.'+target.name+'.migration-'+uid)
    migration.clone(source,stage)
    result=migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    assert result['status']=='ARCHIVE_VERIFIED' and source.exists()and target.exists()and not stage.exists()


def test_same_inode_optimization_still_freshly_checks_before_retirement(tmp_path):
    history,source,formal,target=source_and_target(tmp_path);info=json.loads((source/'episode.json').read_text());uid=info['episode_uid']
    migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
    raw=bytearray((source/'data.mcap').read_bytes());raw[100]^=1;(source/'data.mcap').write_bytes(raw)
    approval=dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'})
    with pytest.raises(ValueError):migration.retire(source,target,history,formal,uid,approval)
    assert source.exists()and target.exists()


def test_manifest_revision_is_bound_before_archival(tmp_path):
    history,source,formal,target=source_and_target(tmp_path);info=json.loads((source/'episode.json').read_text())
    with pytest.raises(ValueError,match='清单变化'):
        migration.archive(source,target,history,formal,info['episode_uid'],digest(source/'episode.json'),'0'*64)
    assert source.exists()and not target.exists()


def test_archive_and_retirement_read_one_mcap_version_once(tmp_path,monkeypatch):
 history,source,formal,target=source_and_target(tmp_path);info=json.loads((source/'episode.json').read_text());uid=info['episode_uid']
 original=Path.open;read_sizes=[];size=(source/'data.mcap').stat().st_size
 class Reader:
  def __init__(self,stream):self.stream=stream
  def __enter__(self):return self
  def __exit__(self,*args):self.stream.close()
  def __getattr__(self,name):return getattr(self.stream,name)
  def read(self,n):
   data=self.stream.read(n);read_sizes.append(len(data));return data
 def opened(path,*args,**kw):
  stream=original(path,*args,**kw)
  return Reader(stream)if path.suffix=='.mcap'and args and args[0]=='rb'else stream
 monkeypatch.setattr(Path,'open',opened)
 migration.archive(source,target,history,formal,uid,digest(source/'episode.json'))
 migration.retire(source,target,history,formal,uid,dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'}))
 assert sum(read_sizes)==size
 assert not source.exists()and target.exists()


def test_standalone_remote_retirement_reuses_prior_process_evidence(tmp_path):
 import subprocess,sys
 from convest.dagger import verification_cache
 history,source,formal,target=source_and_target(tmp_path);info=json.loads((source/'episode.json').read_text());uid=info['episode_uid']
 # The live SSH program uses this exact standard-library bundle, no remote installation.
 base=Path(__file__).parent
 helper=(base/'verification_cache.py').read_text()if(base/'verification_cache.py').exists()else Path(verification_cache.__file__).read_text()
 script=(base/'history_migration.py').read_text()if(base/'history_migration.py').exists()else Path(migration.__file__).read_text()
 program=helper+'\n'+script.split("if __name__=='__main__':")[0]+"\nimport sys\nresult=dispatch(json.load(sys.stdin));print(json.dumps({'result':result,'metrics':_METRICS}))\n"
 common=dict(source=str(source),target=str(target),history=str(history),formal=str(formal),expected_uid=uid)
 def call(request):
  done=subprocess.run([sys.executable,'-c',program],input=json.dumps(request),capture_output=True,text=True,check=True)
  return json.loads(done.stdout)
 archive=call(dict(common,operation='archive',expected_episode_sha=digest(source/'episode.json')))
 assert archive['result']['status']=='ARCHIVE_VERIFIED'
 retired=call(dict(common,operation='retire',approval=dict(episode_uid=uid,scope='TRAINING_VERIFIED',evidence={'receipt':'verified'})))
 assert retired['result']['status']=='HISTORY_RETIRED'and retired['metrics']['hash_reads']==0


def test_single_pass_mcap_keeps_all_integrity_results_with_one_data_read(tmp_path,monkeypatch):
 from convest import mcap_input
 raw=episode(tmp_path/'raw',interventions=5);file=raw/'data.mcap';size=file.stat().st_size
 expected=mcap_input.integrity(raw);original=Path.open;sizes=[]
 class Reader:
  def __init__(self,stream):self.stream=stream
  def __enter__(self):return self
  def __exit__(self,*args):self.stream.close()
  def __getattr__(self,name):return getattr(self.stream,name)
  def read(self,n=-1):
   data=self.stream.read(n);sizes.append(len(data));return data
 def opened(path,*args,**kw):
  stream=original(path,*args,**kw)
  return Reader(stream)if path==file and args and args[0]=='rb'else stream
 monkeypatch.setattr(Path,'open',opened)
 actual=mcap_input.integrity(raw,single_pass=True)
 assert actual==expected
 assert size<=sum(sizes)<size*1.2  # One data pass plus the small indexed summary/header.


@pytest.mark.parametrize('single_pass',[False,True])
def test_single_pass_keeps_corrupt_chunk_rejection(tmp_path,single_pass):
 from convest import mcap_input
 raw=episode(tmp_path/'raw',interventions=1);file=raw/'data.mcap';data=bytearray(file.read_bytes());i=data.find(bytes.fromhex('28b52ffd'));assert i>=0;data[i+12]^=1;file.write_bytes(data)
 with pytest.raises(Exception):mcap_input.integrity(raw,single_pass=single_pass)
