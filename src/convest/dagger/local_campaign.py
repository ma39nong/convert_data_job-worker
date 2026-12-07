"""Bounded local download/convert/upload campaign; no server-side conversion.

Pilot first, immutable UID exclusions, per-record delivery verification before
retirement, and a durable journal. C/D only archive and produce screening reports.
"""
import argparse
from collections import defaultdict
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import time

from convest.gui.transport import ssh_args
from .verification_cache import verify_backup
from .verification_cache import manifest
from . import campaign,config,history_migration,bc_screening,native_workflow
from .bc_queue import tick as bc_tick
from .common import digest,write_json,recipe
from .source import signature
from .worker import Engine

STOP_REQUESTED=False


class StopRequested(RuntimeError):pass


def check_stop(root):
    if STOP_REQUESTED or (Path(root)/'stop-request.json').exists():
        raise StopRequested('已请求停止；当前作业与凭据保留，未开始后续删除')


def fetch(row,history,root,server):
    source=Path(row['source']);relative=source.relative_to(history)
    download=root/'download';destination=download/relative
    names={relative.as_posix()+'/'}
    for asset in row['assets']:
        path=Path(asset['path'])
        names.add(path.relative_to(history).as_posix()+('/' if asset['key'] in ('model_ref','calibration_ref','config_ref') else ''))
    listing=root/'reports'/row['uid']/'download.files';listing.parent.mkdir(parents=True,exist_ok=True)
    listing.write_text('\n'.join(sorted(names))+'\n');download.mkdir(exist_ok=True)
    command=['rsync','-rlt','--partial','--checksum','--protect-args','--files-from='+str(listing),
             '-e',shlex.join(ssh_args(server)),server['host']+':'+str(history)+'/',str(download)+'/']
    existing=(destination/'episode.json').is_file()and(destination/'manifest.json').is_file()
    if not existing or digest(destination/'episode.json')!=row['episode_sha256'] or digest(destination/'manifest.json')!=row['manifest_sha256']:
        with listing.with_suffix('.log').open('a') as stream:
            subprocess.run(command,check=True,stdout=stream,stderr=stream)
    if digest(destination/'episode.json')!=row['episode_sha256'] or digest(destination/'manifest.json')!=row['manifest_sha256']:
        raise ValueError('下载元数据与已核对清单不一致')
    target=root/'input'/row['date']/row['group']/row['episode']
    receipt=history_migration.archive(destination,target,download,root/'input',row['uid'],row['episode_sha256'],row['manifest_sha256'])
    write_json(listing.parent/'local-archive.json',receipt)
    return destination,target


def proofs_for(engine,uid):
    matches=[i for i in engine.state['items'].values() if i['uid']==uid and i['state']!='superseded']
    if len(matches)!=1 or matches[0]['state']!='completed':raise ValueError('该录制尚未完成转换/封包')
    item=matches[0];batch=next(b for b in engine.state['batches']if b['id']==item['batch_id'])
    keys=[k for k in batch.get('delivery_proofs',{}) if k.startswith(('28:normal/'+item['group']+'/', '28:RECAP/'+item['group']+'/'))]
    if len(keys)!=2:raise ValueError('缺少full或RECAP交付凭据')
    proofs=[batch['delivery_proofs'][k] for k in keys]
    queue=engine.state.get('bc_queue',{})
    for clip in queue.get('clips',{}).values():
        if clip['source_episode_uid']!=uid:continue
        if clip['state']!='delivered':raise ValueError('BC接管仍待封包/交付')
        b=next(b for b in queue['batches']if b['id']==clip['batch_id'] and b['reason']==clip['reason'])
        if b['proof'] not in proofs:proofs.append(b['proof'])
    return proofs


def strip_payload(root):
    """Retain JSON/log/receipts; only caller-owned, verified transient payloads."""
    root=Path(root)
    removed=[]
    for p in root.rglob('*'):
        if p.is_file() and p.suffix in ('.mcap','.mp4','.parquet','.npy','.npz'):
            removed.append(dict(path=str(p),bytes=p.stat().st_size));p.unlink()
    return removed


def run(plan_file,settings_file,root,mode,pilot_uids=(),accepted_state=None,native_cache=None,oss_relay_config=None):
    root=Path(root).resolve();root.mkdir(parents=True,exist_ok=True)
    with (root/'campaign.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        plan=json.loads(Path(plan_file).read_text());accepted={r['uid'] for r in plan['records']if r['reuse_accepted']}
        rows=campaign.prepare(plan['records'],accepted)
        if len(accepted)!=18:raise ValueError('本历史任务必须明确排除18条已验收UID')
        cfg=config.validate(json.loads(Path(settings_file).read_text()))
        from convest.gui.config import ROOT as GUI_ROOT
        from .training_transport import load_delivery,load_relay,verifier,configure as configure_transport
        delivery=load_delivery(GUI_ROOT/'settings.json')
        relay_config=oss_relay_config
        if relay_config is None and (root/'oss-relay.json').is_file():
            relay_config=root/'oss-relay.json'
        relay=load_relay(relay_config,delivery)
        verify_delivery=verifier(verify_backup,delivery,relay)
        write_json(root/'reports/training-delivery.json',{**delivery,'relay':relay})
        cfg.update(upload_raw=False,upload_202=False,upload_28=True,group_policies=None,
            batch_size=5,stable_seconds=0,admission_profile='historical_rgb_joint_v1')
        cfg['roi']['device']='cuda'
        history=Path(rows[0]['source']).parents[2];formal=Path(cfg['raw_root'])
        pilot_file=root/'pilot-acceptance.json'
        pilot=json.loads(pilot_file.read_text())if pilot_file.exists()else None
        selected=[r for r in rows if r['uid']in set(pilot_uids)]if mode=='pilot'else rows
        if mode=='pilot' and (not selected or len(selected)!=len(set(pilot_uids))):raise ValueError('小批UID不存在或重复')
        for row in selected:
            if row['action']=='convert':campaign.admit(row,accepted,pilot=mode=='pilot',pilot_report=pilot)
        if mode!='pilot' and (not pilot or pilot.get('status')!='PASSED' or pilot.get('recipe')!=recipe()):
            raise ValueError('当前版本未完成小批验收，不能迁移/处理剩余数据')
        journal=root/'status.json';state=json.loads(journal.read_text())if journal.exists()else dict(records={})
        state.update(status='RUNNING',error=None,recipe=recipe(),mode=mode,accepted_excluded=sorted(accepted));write_json(journal,state)
        engines={};pending=[];all_proofs=[]

        def release_verified(row,proofs):
            check_stop(root)
            uid=row['uid']
            archived=campaign.migration_call(cfg['data_server'],dict(operation='archive',source=row['source'],target=row['target'],history=str(history),formal=str(formal),expected_uid=uid,expected_episode_sha=row['episode_sha256'],expected_manifest_sha=row['manifest_sha256']))
            write_json(root/'reports'/uid/'remote-archive.json',archived)
            check_stop(root)
            retired=campaign.retire_history(cfg['data_server'],row,history,formal,proofs=proofs,verify=verify_delivery)
            write_json(root/'reports'/uid/'history-retirement.json',retired)
            record=state['records'][uid]
            if record.get('download') and Path(record['download']).exists():
                campaign.release_download(record['download'],signature(record['download'])[1],proofs,verify_delivery,root/'reports'/uid/'local-release.json')
            if record.get('input') and Path(record['input']).exists():shutil.rmtree(record['input'])
            record.update(status='COMPLETED',proofs=proofs);write_json(journal,state)

        def release_ready(force=False):
            for engine in engines.values():
                engine.seal(manual=force);bc_tick(engine,force=force);engine.save()
                errors=[b.get('error') for b in [*engine.state['batches'],*engine.state.get('bc_queue',{}).get('batches',[])]if b.get('error')]
                if errors:raise ValueError('封包/上传失败，保留所有对应输入：'+str(errors))
            for row,engine in list(pending):
                try:proofs=proofs_for(engine,row['uid'])
                except ValueError:
                    if force:raise
                    continue
                release_verified(row,proofs);pending.remove((row,engine))
            for engine in engines.values():
                for batch in engine.state['batches']:
                    if batch.get('payload_released') or batch['state']!='completed':continue
                    members=[engine.state['items'][k] for k in batch['members']]
                    if any(state['records'].get(i['uid'],{}).get('status')!='COMPLETED'for i in members):continue
                    paths=[*batch['outputs'].values(),*batch.get('training_outputs',{}).values()]
                    paths.extend(p for i in members for p in i.get('outputs',{}).values())
                    removed=[r for path in paths for r in strip_payload(path)]
                    write_json(engine.root/(batch['id']+'-payload-release.json'),dict(status='RELEASED',files=removed))
                    batch['payload_released']=True;engine.save()
        try:
            for row in sorted(selected,key=lambda r:(r['action']=='convert',r['date'],r['group'],int(r['episode'].removeprefix('episode')))):
                check_stop(root)
                uid=row['uid'];record=state['records'].setdefault(uid,dict(source=row['source'],target=row['target'],action=row['action']))
                if record.get('status')=='COMPLETED':continue
                remote=campaign.migration_call(cfg['data_server'],dict(operation='status',source=row['source'],target=row['target'],history=str(history),formal=str(formal),expected_uid=uid))
                if remote['status']=='HISTORY_RETIRED':
                    approval=remote['retirement_approval'];evidence=approval['evidence']
                    if row['group']in ('A','B'):campaign.verify_deliveries(evidence['proofs'],verify_delivery)
                    for path in (root/'download'/Path(row['source']).relative_to(history),root/'input'/row['date']/row['group']/row['episode']):
                        if path.exists():
                            if json.loads((path/'episode.json').read_text())['episode_uid']!=uid:raise ValueError('恢复清理UID不匹配')
                            original={r['path']:r for r in remote['source_files']if r['path'].endswith('.mcap')}
                            if any(not(path/k).is_file()or digest(path/k)!=v['sha256']for k,v in original.items()):raise ValueError('恢复清理的本地载荷不匹配')
                            shutil.rmtree(path)
                    record.update(status='COMPLETED',recovered_from_remote_receipt=True);write_json(journal,state);continue
                if row['action']=='reuse':continue  # finalized using the original verified-delivery ledger below
                if row['group']in ('C','D') and (not row.get('candidate_BC_reasons') or '测试'in str(row.get('quality_note')or'')):
                    screen=dict(episode_uid=uid,group=row['group'],training_exported=False,full=False,RECAP=False,candidates=[],
                                archive_source=row['target'],status='EXCLUDED_TEST_RECORDING'if'测试'in str(row.get('quality_note')or'')else'NO_REGISTERED_BC_REASON')
                    write_json(root/'reports'/uid/'bc-screen.json',screen)
                    proof=campaign.migration_call(cfg['data_server'],dict(operation='archive',source=row['source'],target=row['target'],history=str(history),formal=str(formal),expected_uid=uid,expected_episode_sha=row['episode_sha256'],expected_manifest_sha=row['manifest_sha256']))
                    write_json(root/'reports'/uid/'remote-archive.json',proof)
                    retired=campaign.retire_history(cfg['data_server'],row,history,formal,screen_report=screen)
                    write_json(root/'reports'/uid/'history-retirement.json',retired)
                    record.update(status='COMPLETED',bc_screen=screen);write_json(journal,state);continue
                record['status']='DOWNLOADING';state['current']=uid;write_json(journal,state)
                if shutil.disk_usage(root).free<60*1024**3:release_ready(force=True)
                if shutil.disk_usage(root).free<30*1024**3:raise ValueError('本地可用空间不足30GiB，暂停下载并保留作业')
                downloaded,source=fetch(row,history,root,cfg['data_server'])
                check_stop(root)
                record.update(download=str(downloaded),input=str(source),status='LOCAL_ARCHIVE_VERIFIED');write_json(journal,state)
                if row['group']in ('C','D'):
                    screen=bc_screening.screen(source);screen['archive_source']=row['target'];write_json(root/'reports'/uid/'bc-screen.json',screen)
                    proof=campaign.migration_call(cfg['data_server'],dict(operation='archive',source=row['source'],target=row['target'],history=str(history),formal=str(formal),expected_uid=uid,expected_episode_sha=row['episode_sha256'],expected_manifest_sha=row['manifest_sha256']))
                    write_json(root/'reports'/uid/'remote-archive.json',proof)
                    retired=campaign.retire_history(cfg['data_server'],row,history,formal,screen_report=screen)
                    write_json(root/'reports'/uid/'history-retirement.json',retired)
                    record.update(status='COMPLETED',bc_screen=screen)
                    shutil.rmtree(downloaded);shutil.rmtree(source);write_json(journal,state);continue
                day=row['date']
                if day not in engines:
                    effective=deepcopy(cfg);effective.update(source=str(root/'input'/day),local_output=str(root/'datasets'/day))
                    effective=config.validate(effective);runroot=root/'runs'/config.identity(effective)
                    from .cleanup_policy import load as load_policy,same_processing
                    compatible=[]
                    for spec in (root/'runs').glob('*/spec.json'):
                        policy=load_policy(spec.parent)
                        if policy and policy.get('resume_current_queue') and same_processing(json.loads(spec.read_text()),effective):compatible.append(spec.parent)
                    if len(compatible)>1:raise ValueError('存在多个同配置队列，禁止猜测恢复目标')
                    if compatible:runroot=compatible[0]
                    else:
                        write_json(runroot/'spec.json',effective)
                        write_json(runroot/'cleanup-policy.json',dict(schema='dagger.cleanup.v1',spec_sha256=digest(runroot/'spec.json'),delete_downloaded_inputs=False,resume_current_queue=True,defer_cleanup=True))
                    engines[day]=Engine(runroot,effective)
                    configure_transport(engines[day],delivery,relay)
                engine=engines[day]
                cache=Path(native_cache)/uid if native_cache else None
                if cache and cache.is_dir():
                    verified=native_workflow.verify(cache)
                    lineage=json.loads((cache/'dataset/processing/source_lineage.json').read_text())
                    plan=json.loads((cache/'load_plan.json').read_text())
                    matching=[r for r in lineage if r['source_episode_uid']==uid and r['source_manifest_sha256']==digest(source/'manifest.json')]
                    if len(matching)!=1 or plan.get('admission_profile','recorder_complete_v1')!=cfg['admission_profile']:
                        raise ValueError('已有母本未绑定当前源内容或准入配置')
                    engine.scan();item=next(i for i in engine.state['items'].values()if i['uid']==uid and i['state']!='superseded')
                    from .source import camera_topics
                    _,media=camera_topics(source)
                    if item['state']not in ('completed','converted'):
                        item.update(state='converted',outputs={'NATIVE':str(cache)},output_files={'NATIVE':manifest(cache)},media=media,warnings=[],
                            validation=dict(source_integrity='PASSED',dagger_business='NOT_APPLICABLE',output_profile=config.NATIVE,
                                recorder_conformance=verified['recorder_conformance'],publication_conformance='PASSED_COMPATIBILITY_VARIANT'))
                        engine.save()
                allowed={r['uid']for r in selected if r['action']=='convert'}
                for info_file in Path(engine.cfg['source']).glob('[AB]/episode*/episode.json'):
                    if json.loads(info_file.read_text())['episode_uid']not in allowed:raise ValueError('处理输入出现已验收或未授权UID，停止')
                if any(i['uid']not in allowed for i in engine.state['items'].values()if i['group']in ('A','B')and i['state']!='superseded'):
                    raise ValueError('处理队列包含未授权或已验收UID，停止')
                engine.tick();record['status']='CONVERTED_OR_PENDING';pending.append((row,engine))
                item=next(i for i in engine.state['items'].values()if i['uid']==uid and i['state']!='superseded')
                if item['state']=='needs_fix':raise ValueError(row['episode']+': '+str(item.get('error')))
                write_json(journal,state)
                if mode!='pilot':release_ready(force=len(pending)>=20)
            for engine in engines.values():
                engine.seal(manual=True);bc_tick(engine,force=True);engine.save()
            # Bulk remains gated until every selected pilot source is delivered.
            for row,engine in pending:
                proofs=proofs_for(engine,row['uid']);campaign.verify_deliveries(proofs,verify_delivery);all_proofs.extend(p for p in proofs if p not in all_proofs)
            pilot_sources=[r['uid']for r,_ in pending]
            release_ready(force=True)
            for engine in engines.values():
                removed=strip_payload(engine.cfg['local_output']);write_json(engine.root/'payload-release.json',dict(status='RELEASED',files=removed))
            if mode=='pilot':
                pilot=campaign.pilot_acceptance(pilot_sources,all_proofs,verify_delivery,pilot_file)
            if mode!='pilot':
                if not accepted_state:raise ValueError('缺少原18条已验收交付账本，保留其history副本')
                original=json.loads(Path(accepted_state).read_text());oldproofs={}
                for b in original['batches']:
                    for k,p in b.get('delivery_proofs',{}).items():
                        if k.startswith('28:'):oldproofs[p['destination']]=p
                for b in original.get('bc_queue',{}).get('batches',[]):oldproofs[b['proof']['destination']]=b['proof']
                for row in selected:
                    if row['action']!='reuse' or state['records'][row['uid']].get('status')=='COMPLETED':continue
                    targets=[row['planned_normal_target'],row['planned_RECAP_target'],*row.get('existing_BC_targets',[])]
                    proofs=[oldproofs[t]for t in targets];campaign.verify_deliveries(proofs,verify_delivery)
                    release_verified(row,proofs)
                if any(state['records'].get(r['uid'],{}).get('status')!='COMPLETED'for r in rows):raise ValueError('并非173条均已归并，保留history')
                final=campaign.migration_call(cfg['data_server'],dict(operation='finalize',history=str(history),formal=str(formal),expected=[{k:r[k]for k in('uid','source','target')}for r in rows]))
                write_json(root/'reports/history-finalization.json',final)
            state.update(status='PILOT_PASSED'if mode=='pilot'else'ALL173_COMPLETED',completed_ns=time.time_ns());write_json(journal,state)
        except BaseException as error:
            state.update(status='STOPPED'if isinstance(error,(StopRequested,KeyboardInterrupt))else'NEEDS_ATTENTION',error=str(error));write_json(journal,state);raise


def main():
    def stop(*args):
        global STOP_REQUESTED
        STOP_REQUESTED=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',required=True,type=Path);parser.add_argument('--settings',required=True,type=Path)
    parser.add_argument('--root',required=True,type=Path);parser.add_argument('--mode',choices=('pilot','remaining'),required=True)
    parser.add_argument('--pilot-uid',action='append',default=[])
    parser.add_argument('--accepted-state',type=Path)
    parser.add_argument('--native-cache',type=Path)
    parser.add_argument('--oss-relay-config',type=Path)
    args=parser.parse_args();run(args.plan,args.settings,args.root,args.mode,args.pilot_uid,args.accepted_state,args.native_cache,args.oss_relay_config)


if __name__=='__main__':main()
