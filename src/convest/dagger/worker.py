"""Persistent DAgger workflow. Raw archival and model-training exports have independent status."""
import argparse
from copy import deepcopy
from datetime import datetime
import fcntl
import json
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from convest.config import digest as object_digest
from .task_outcome import resolve as resolve_task_outcome
from .verification_cache import manifest
from convest.ingest.inputs import require_same
from .verification_cache import transfer,verify_backup
from convest.gui.mcap_assets import deliver as deliver_assets
from .input_policy import integrity, admission_file, folder_group
from .common import digest,write_json
from . import source,retention
from .conformance import integrity_evidence, recorder_evidence, OUTPUT_PROFILE
from .batch import merge,verify_package
from .export import write_package
from .config import NATIVE,LEGACY
from .group_policies import policy,converting,archive_converted
from .validation import inspect,control_records
from . import directory_layout as layout


def read(file,default):
    return json.loads(file.read_text()) if file.exists() else deepcopy(default)


def prompt_receipt(root, mode, *, correction=False):
    """Read the texts actually used by completed episodes; UI-only evidence."""
    try:
        episodes=Path(root)/'meta/episodes.jsonl'
        if not episodes.is_file():return None
        tasks=list(dict.fromkeys(task for line in episodes.read_text().splitlines()
                                for task in json.loads(line).get('tasks',[])))
        source='接管原因对应的纠偏目标' if correction and mode!='goal' else {
            'recorded':'采集时的实际指令','stage':'采集阶段匹配指令（历史、未复核）','reason':'接管原因映射（未映射区间使用整任务指令）',
            'goal':'整任务训练指令'}.get(mode,'未登记')
        return dict(source=source,tasks=tasks)
    except (OSError,ValueError,TypeError):return None


class Engine:
    def __init__(self,root,cfg):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.cfg={**cfg,'output_profile':cfg.get('output_profile',LEGACY)}
        self.state=read(self.root/'state.json',dict(schema_version=1,items={},batches=[]))
        self.transfer=transfer;self.deliver_assets=deliver_assets;self.verify_backup=verify_backup
        for item in self.state['items'].values():
            if item.get('group') in ('A','B','C','D'):
                item.setdefault('recorded_task_result',item.get('task_result'))
                item['task_result']='success' if item['group'] in ('A','B') else 'failure'
            if item['state'] in ('validating','converting'):item['state']='ready'
        self.save()
    def save(self):write_json(self.root/'state.json',self.state)
    def progress(self,**detail):write_json(self.root/'progress.json',dict(updated_ns=time.time_ns(),**detail))
    def scan(self):
        now=time.time()
        for group,path in source.candidates(self.cfg['source']):
            try:
                info,_=source.read_info(path);sig,snap=source.signature(path)
                uid=info.get('episode_uid') or 'missing-'+path.name
                identifier=object_digest([uid,sig])[:24]
                old=self.state['items'].get(identifier)
                if old is None:
                    for previous in self.state['items'].values():
                        if previous['uid']==uid and not previous.get('batch_id') and previous['state'] not in ('superseded',):
                            previous['state']='superseded'
                    old=dict(id=identifier,uid=uid,source=str(path),episode=path.name,group=group,signature=sig,
                             snapshot=snap,first_seen=now,raw_state='pending',state='waiting_stable',outputs={},excluded={},error=None)
                    self.state['items'][identifier]=old
                old.update(source=str(path),group=group,recorded_task_result=info.get('task_result'),task_result=resolve_task_outcome(info,group)['task_result'],annotation_status=info.get('annotation_status'))
                if old['state'] not in ('waiting_stable','waiting_review','waiting_close','ready'):continue
                if now-old['first_seen']<self.cfg['stable_seconds']:old['state']='waiting_stable';continue
                if group not in ('A','B','C','D'):
                    old['state']='waiting_review';continue
                if layout.dated(self.cfg):
                    try:old.update(layout.recording(info,path.name))
                    except ValueError as error:
                        old.update(state='needs_fix',error=str(error));continue
                old['state']='ready'
            except Exception as error:
                self.progress(phase='scan_error',source=str(path),error=str(error))
        self.save()
    def guard(self,item):require_same(item['source'],item['snapshot'])
    def archive(self,item):
        if not policy(self.cfg,item['group'])['upload']:
            item['raw_state']='disabled';return
        if item['raw_state']=='uploaded' or item.get('raw_retry',0)>time.time():return
        path=Path(item['source'])
        def progress(**kw):self.progress(phase='raw_upload',episode=item['episode'],group=item['group'],**{k:v for k,v in kw.items() if k!='phase'})
        try:
            destination=layout.raw_destination(self,item)
            files=manifest(path);self.guard(item)
            item['raw_state']='uploading';self.save()
            receipt=self.transfer(self.cfg['data_server'],path,destination,files,object_digest(['dagger-raw',item['id']]),progress,lambda:self.guard(item))
            item.update(raw_receipt=receipt,raw_files=files,raw_server=deepcopy(self.cfg['data_server']));self.save()
            entries=source.archive_units(path)
            spec=layout.raw_spec(self,item)
            self.deliver_assets(spec,path,destination,entries)
            item.update(raw_state='uploaded',raw_error=None,raw_destination=str(destination),raw_assets=entries)
        except Exception as error:
            item.update(raw_state='retry',raw_error=str(error),raw_retry=time.time()+30)
        self.save()
    def convert(self,item):
        if not policy(self.cfg,item['group'])['convert']:
            item['state']='archive_only';self.save();return
        source_path=Path(item['source'])
        try:
            item.update(state='validating',error=None);self.save();self.progress(phase='validating',episode=item['episode'])
            self.guard(item)
            if folder_group(source_path) != item['group']:
                raise ValueError('DAgger 实际文件夹分类已变化，请重新扫描')
            checked=integrity(source_path)
            profile=self.cfg['output_profile']
            card=enrichment=None
            if profile==NATIVE:
                # Native acceptance belongs to the two supplied conformance bundles.
                report=dict(status='PASSED',failures=[],warnings=[],checks={},
                            business_validation='NOT_APPLICABLE')
            else:
                card,enrichment=source.annotation(source_path,self.cfg)
                report=inspect(source_path,card,effective_annotation=enrichment,allowed_grades=converting(self.cfg),require_stage=self.cfg['prompt_mode']=='stage')
            evidence=integrity_evidence(source_path,checked)
            compliance=recorder_evidence(source_path,self.root.parent.parent)
            if compliance['status'] in ('FAILED','INCOMPLETE'):
                compliance['dagger_admission']=admission_file(compliance['report'],source_path,
                    profile=self.cfg.get('admission_profile','recorder_complete_v1'))
            report.update(source_integrity=evidence,format_certification=compliance,output_profile=profile)
            item['validation']=dict(source_integrity='PASSED',dagger_business='NOT_APPLICABLE' if profile==NATIVE else report['status'],
                recorder_conformance='NOT_CERTIFIED_DAGGER_ADMITTED' if compliance.get('dagger_admission') else compliance['status'],output_profile=profile,
                publication_conformance='NOT_APPLICABLE')
            if compliance['status']=='NOT_CHECKED':
                report['warnings'].append(compliance['reason'])
            write_json(self.root/'reports'/f'{item["id"]}.json',report)
            if report['status']!='PASSED':raise ValueError('; '.join(report['failures']))
            cameras,media=source.camera_topics(source_path);item['media']=media
            info,_=source.read_info(source_path)
            _,contexts,_=control_records(source_path)
            item['stages']=[dict(timestamp_ns=t,stage=c.get('stage'),prompt=c.get('prompt')) for t,c in contexts]
            if profile==NATIVE:
                from .native_workflow import build,verify
                purposes=list(self.cfg['purposes'])
                target=Path(self.cfg['local_output'])/'.episodes'/self.root.name/item['id']/'NATIVE'
                item['state']='converting';self.save()
                build(source_path,target,self.cfg,purposes=purposes,guard=lambda:self.guard(item),
                      progress=lambda phase:self.progress(phase=phase,episode=item['episode']))
                proof=verify(target);self.guard(item)
                item['outputs']={'NATIVE':str(target)}
                item.setdefault('output_files',{})['NATIVE']=manifest(target)
                report['warnings']=[w for w in report['warnings'] if w!=compliance.get('reason')]
                report['format_certification']={'status':proof.get('recorder_conformance','PASSED'),'scope':'recorder_S1','report':str(target/'audit/recorder/report.json'),'approval':'NOT_ASSERTED'}
                report['publication_conformance']={'status':'PASSED_COMPATIBILITY_VARIANT','report':str(target/'audit/compat-final.json'),'counts':proof.get('counts',{})}
                write_json(self.root/'reports'/f'{item["id"]}.json',report)
                item['validation'].update(recorder_conformance=proof.get('recorder_conformance','PASSED'),publication_conformance='PASSED_COMPATIBILITY_VARIANT',native_counts=proof.get('counts',{}))
                item['media'].update(output_rgb_count=3,load_rgb_count=4 if self.cfg['image_mode']=='four' else 3)
                item.update(state='converted',warnings=report['warnings'])
                self.save();return
            roi_settings=self.cfg['roi']
            if self.cfg['image_mode']=='four':
                from .resources import for_episode
                roi_settings=for_episode(info,roi_settings,cache_root=self.root.parent.parent)
            item['state']='converting';self.save()
            for purpose in self.cfg['purposes']:
                target=Path(self.cfg['local_output'])/'.episodes'/self.root.name/item['id']/purpose
                if target.exists():
                    verify_package(target);item['outputs'][purpose]=str(target)
                    item.setdefault('output_files',{})[purpose]=manifest(target);self.save();continue
                self.progress(phase='converting',episode=item['episode'],purpose=purpose,image_mode=self.cfg['image_mode'])
                try:
                    write_package(source_path,target,card,purpose=purpose.lower(),cameras=cameras,
                       follow_trim_s=self.cfg['follow_trim_s'],pre_takeover_s=self.cfg['pre_takeover_s'],
                       integrity_report=evidence,conformance_report=compliance,effective_annotation=enrichment,prompt_mode=self.cfg['prompt_mode'],prompt_templates=self.cfg.get('prompt_templates'),reason_stage_map=self.cfg.get('reason_stage_map'),
                       image_mode=self.cfg['image_mode'],roi=roi_settings,allowed_grades=converting(self.cfg))
                except ValueError as error:
                    if any(word in str(error) for word in ('no eligible intervention','No eligible frames')):
                        item['excluded'][purpose]=str(error);continue
                    raise
                self.guard(item);verify_package(target);item['outputs'][purpose]=str(target)
                item.setdefault('output_files',{})[purpose]=manifest(target);self.save()
            self.guard(item)
            if item['outputs']:
                first=Path(next(iter(item['outputs'].values())))
                item['media']['output_rgb_count']=read(first/'meta/info.json',{})['total_videos']
            item['state']='converted' if item['outputs'] else 'excluded'
            item['warnings']=report['warnings']
        except Exception as error:
            if self.cfg['output_profile']==NATIVE and item.get('validation'):
                item['validation']['publication_conformance']='FAILED'
            item.update(state='needs_fix',error=str(error))
        self.save()
    def seal(self,manual=False):
        pending=[item for item in self.state['items'].values() if item['state']=='converted' and not item.get('batch_id')]
        pending.sort(key=lambda i:(i['first_seen'],i['id']))
        if layout.dated(self.cfg):
            buckets={}
            for item in pending:
                layout.source_fields(item)
                buckets.setdefault(item['recording_date'],[]).append(item)
            newest=max(buckets,default='')
            for day,items in sorted(buckets.items()):
                items.sort(key=lambda i:(i['episode_number'],i['id']))
                while len(items)>=self.cfg['batch_size'] or items and (manual or day<newest):
                    selected=items[:self.cfg['batch_size']];items=items[len(selected):]
                    identifier=layout.range_name(self,selected,'mother:'+self.cfg['lerobot_root'])
                    batch=dict(id=identifier,recording_date=day,state='sealing',members=[i['id'] for i in selected],outputs={},deliveries={},error=None)
                    batch['package_names']={g:layout.range_name(self,[i for i in selected if i['group']==g],Path(self.cfg['lerobot_root'])/day/g)
                                            for g in sorted({i['group'] for i in selected})}
                    self.state['batches'].append(batch)
                    for item in selected:item['batch_id']=identifier
                    self.save();self.finish_batch(batch)
            return
        while len(pending)>=self.cfg['batch_size'] or manual and pending:
            selected=pending[:self.cfg['batch_size']];pending=pending[len(selected):]
            number=len(self.state['batches'])+1
            batch_id=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')+f'-{self.root.name[:10]}-{number:06d}-n{len(selected)}'
            batch=dict(id=batch_id,state='sealing',members=[i['id'] for i in selected],outputs={},deliveries={},error=None)
            self.state['batches'].append(batch)
            for item in selected:item['batch_id']=batch_id
            self.save();self.finish_batch(batch)
    def deliver_package(self,batch,key,server,path,destination):
        if key in batch['deliveries']:return
        path=Path(path);verify_package(path);files=manifest(path)
        identity=object_digest(['dagger-batch',batch['id'],key,files])
        receipt=self.transfer(server,path,destination,files,identity)
        batch.setdefault('delivery_proofs',{})[key]=dict(server=deepcopy(server),destination=str(destination),files=files,identity=identity)
        batch['deliveries'][key]=receipt;self.save()
    def finish_batch(self,batch):
        try:
            if batch['state']=='sealing':
                if self.cfg['output_profile']==NATIVE:
                    from .native_workflow import collect
                    for group in converting(self.cfg):
                        packages=[self.state['items'][key]['outputs']['NATIVE'] for key in batch['members']
                                  if self.state['items'][key]['group']==group and 'NATIVE' in self.state['items'][key]['outputs']]
                        if not packages:continue
                        relative=((Path(batch['recording_date'])/group/batch['package_names'][group]) if layout.dated(self.cfg)
                                  else Path('native-indexed-v2')/group/batch['id'])
                        output=Path(self.cfg['local_output'])/'batches'/self.root.name/relative
                        self.progress(phase='sealing',batch=batch['id'],group=group)
                        collect(packages,output,batch_id=batch['id'],group=group)
                        batch['outputs'][str(relative)]=str(output);self.save()
                for purpose in ([] if self.cfg['output_profile']==NATIVE else self.cfg['purposes']):
                    for group in converting(self.cfg):
                        packages=[self.state['items'][key]['outputs'][purpose] for key in batch['members']
                                  if self.state['items'][key]['group']==group and purpose in self.state['items'][key]['outputs']]
                        if not packages:continue
                        relative=Path(purpose)/(self.cfg['image_mode']+'-view')/group/batch['id']
                        if layout.dated(self.cfg):relative=Path(batch['recording_date'])/purpose/(self.cfg['image_mode']+'-view')/group/batch['package_names'][group]
                        output=Path(self.cfg['local_output'])/'batches'/self.root.name/relative
                        self.progress(phase='sealing',batch=batch['id'],purpose=purpose,group=group)
                        merge(packages,output,batch_id=batch['id'],purpose=purpose,group=group,image_mode=self.cfg['image_mode'])
                        batch['outputs'][str(relative)]=str(output);self.save()
                batch['state']='uploading';self.save()
            layered=self.cfg['output_profile']==NATIVE and self.cfg.get('materialize_training',False)
            if layered:
                from .training_delivery import materialize
                for relative,local in batch['outputs'].items():
                    group=Path(relative).parts[-2]
                    target=Path(self.cfg['local_output'])/'training'/self.root.name/group/batch['id']
                    self.progress(phase='training_alignment',batch=batch['id'],group=group)
                    if self.cfg.get('purpose_layout')=='reason-recap-v2':
                        # normal is independently completed/delivered before any
                        # BC/RECAP extraction can fail or wait for its own queue.
                        normal=materialize(local,target,{**self.cfg,'purposes':[]},self.root/(batch['id']+'-'+group+'-normal.log'))['normal']
                        key=str(Path('normal')/group/batch['id'])
                        batch.setdefault('training_outputs',{})[key]=str(target/'normal')
                        batch.setdefault('training_validation',{})[key]=normal
                        receipt=prompt_receipt(target/'normal',self.cfg['prompt_mode'])
                        if receipt is not None:batch.setdefault('training_prompts',{})[key]=receipt
                        self.save()
                        if archive_converted(self.cfg):self.deliver_package(batch,'202:'+relative,self.cfg['data_server'],local,Path(self.cfg['lerobot_root'])/relative)
                        if self.cfg['upload_28']:self.deliver_package(batch,'28:'+key,self.cfg['training_server'],target/'normal',layout.training_destination(self.cfg,batch,'normal',group))
                    results=materialize(local,target,self.cfg,self.root/(batch['id']+'-'+group+'-training.log'))
                    for variant,result in results.items():
                        if variant=='_bc_ignored':batch['bc_ignored_reason_rows']=result;self.save();continue
                        if variant.startswith('BC/'):
                            receipt=prompt_receipt(result['local_path'],self.cfg['prompt_mode'],correction=True)
                            if receipt is not None:batch.setdefault('training_prompts',{})[str(Path(variant)/group/batch['id'])]=receipt
                            from .bc_queue import enqueue
                            keys=enqueue(self,result['local_path'],group,batch['id'])
                            batch['bc_clip_keys']=sorted(set(batch.get('bc_clip_keys',[])+keys));self.save();continue
                        key=str(Path(variant)/group/batch['id'])
                        batch.setdefault('training_outputs',{})[key]=result.get('local_path',str(target/variant))
                        batch.setdefault('training_validation',{})[key]=result
                        receipt=prompt_receipt(batch['training_outputs'][key],self.cfg['prompt_mode'])
                        if receipt is not None:batch.setdefault('training_prompts',{})[key]=receipt
                    self.save()
            for relative,local in batch['outputs'].items():
                for role,enabled,target,base in [
                  ('202',archive_converted(self.cfg),self.cfg['data_server'],self.cfg['lerobot_root']),
                  ('28',self.cfg['upload_28'],self.cfg['training_server'],self.cfg['normal_root'])]:
                    key=role+':'+relative
                    if layered and role=='28':continue
                    if not enabled or key in batch['deliveries']:continue
                    self.progress(phase='dataset_upload',server=role,batch=batch['id'],dataset=relative)
                    source_path=Path(local);verify_package(source_path);files=manifest(source_path)
                    receipt=self.transfer(target,source_path,Path(base)/relative,files,object_digest(['dagger-batch',batch['id'],key,files]))
                    batch.setdefault('delivery_proofs',{})[key]=dict(server=deepcopy(target),destination=str(Path(base)/relative),files=files,identity=object_digest(['dagger-batch',batch['id'],key,files]))
                    batch['deliveries'][key]=receipt;self.save()
            if layered and self.cfg['upload_28']:
                for relative,local in batch['training_outputs'].items():
                    variant,group,identifier=Path(relative).parts
                    key='28:'+relative
                    if key in batch['deliveries']:continue
                    source_path=Path(local);verify_package(source_path);files=manifest(source_path)
                    target=layout.training_destination(self.cfg,batch,variant,group)
                    identity=object_digest(['dagger-batch',batch['id'],key,files])
                    self.progress(phase='dataset_upload',server='28',batch=batch['id'],dataset=relative)
                    receipt=self.transfer(self.cfg['training_server'],source_path,target,files,identity)
                    batch.setdefault('delivery_proofs',{})[key]=dict(server=deepcopy(self.cfg['training_server']),destination=str(target),files=files,identity=identity)
                    batch['deliveries'][key]=receipt;self.save()
            batch.update(state='completed',error=None)
            for key in batch['members']:self.state['items'][key]['state']='completed'
        except Exception as error:
            batch['error']=str(error);batch['retry_after']=time.time()+30
        self.save()
    def release_raw(self,item):
        try:retention.release_raw(self,item)
        except Exception as error:
            item['cleanup_error']=str(error);self.save()
    def release_batch(self,batch):
        try:retention.release_batch(self,batch)
        except Exception as error:
            batch['cleanup_error']=str(error);self.save()
    def tick(self):
        self.scan()
        for item in self.state['items'].values():
            if item['state'] in ('waiting_stable','waiting_review','waiting_close','superseded'):continue
            if item['raw_state'] not in ('uploaded','disabled'):self.archive(item)
            if item['state']=='ready':self.convert(item)
            self.release_raw(item)
            if (self.root/'stop-request.json').exists():return
        for batch in self.state['batches']:
            if batch['state']!='completed' and batch.get('retry_after',0)<=time.time():self.finish_batch(batch)
        manual=(self.root/'flush-request.json').exists()
        self.seal(manual=manual)
        if manual:(self.root/'flush-request.json').unlink(missing_ok=True)
        if self.cfg.get('purpose_layout')=='reason-recap-v2':
            from .bc_queue import tick
            tick(self,force=manual)
        for batch in self.state['batches']:
            self.release_batch(batch)
        self.progress(phase='watching')


def main():
    import os
    p=argparse.ArgumentParser();p.add_argument('--spec',required=True);p.add_argument('--recap-view',action='store_true');a=p.parse_args()
    spec=Path(a.spec);cfg=json.loads(spec.read_text());root=spec.parent
    with (root/'worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.recap_view:
            from convest.local01.worker import run
            run(root,cfg)
            return
        write_json(root/'runtime.json',dict(state='running',pid=os.getpid()))
        engine=Engine(root,cfg)
        try:
            while not (root/'stop-request.json').exists():
                engine.tick()
                write_json(root/'runtime.json',dict(state='running',pid=os.getpid(),heartbeat_ns=time.time_ns()))
                for _ in range(max(1,int(cfg['poll_seconds']*10))):
                    if (root/'stop-request.json').exists():break
                    time.sleep(.1)
        except Exception as error:
            write_json(root/'runtime.json',dict(state='error',pid=os.getpid(),error=str(error)));raise
        else:write_json(root/'runtime.json',dict(state='stopped',pid=os.getpid()))


if __name__=='__main__':main()
