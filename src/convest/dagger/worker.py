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
from convest.capture.transfer import manifest
from convest.ingest.inputs import require_same
from convest.gui.transport import transfer,verify_backup
from convest.gui.mcap_assets import deliver as deliver_assets
from convest.mcap_input import integrity
from .common import digest,write_json
from . import source,retention
from .batch import merge,verify_package
from .export import write_package
from .validation import inspect,control_records


def read(file,default):
    return json.loads(file.read_text()) if file.exists() else deepcopy(default)


class Engine:
    def __init__(self,root,cfg):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.cfg=cfg
        self.state=read(self.root/'state.json',dict(schema_version=1,items={},batches=[]))
        self.transfer=transfer;self.deliver_assets=deliver_assets;self.verify_backup=verify_backup
        for item in self.state['items'].values():
            if item['state'] in ('validating','converting'):item['state']='ready'
        self.save()
    def save(self):write_json(self.root/'state.json',self.state)
    def progress(self,**detail):write_json(self.root/'progress.json',dict(updated_ns=time.time_ns(),**detail))
    def scan(self):
        now=time.time()
        for group,path in source.candidates(self.cfg['source']):
            try:
                info,quality=source.read_info(path);sig,snap=source.signature(path)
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
                old.update(source=str(path),group=group,task_result=info.get('task_result'),annotation_status=info.get('annotation_status'))
                if old['state'] not in ('waiting_stable','waiting_review','waiting_close','ready'):continue
                if now-old['first_seen']<self.cfg['stable_seconds']:old['state']='waiting_stable';continue
                marker=read(path/'manifest.json',{})
                if marker.get('status') in ('recording',None) or quality.get('review_ready') is not True:
                    old['state']='waiting_close';continue
                if group not in ('A','B','C','D') or quality.get('grade')!=group:
                    old['state']='waiting_review';continue
                old['state']='ready'
            except Exception as error:
                self.progress(phase='scan_error',source=str(path),error=str(error))
        self.save()
    def guard(self,item):require_same(item['source'],item['snapshot'])
    def archive(self,item):
        if not self.cfg['upload_raw']:
            item['raw_state']='disabled';return
        if item['raw_state']=='uploaded' or item.get('raw_retry',0)>time.time():return
        path=Path(item['source'])
        destination=Path(self.cfg['raw_root'])/item['group']/(item['episode']+'_'+item['id'][:10])
        def progress(**kw):self.progress(phase='raw_upload',episode=item['episode'],group=item['group'],**{k:v for k,v in kw.items() if k!='phase'})
        try:
            files=manifest(path);self.guard(item)
            item['raw_state']='uploading';self.save()
            receipt=self.transfer(self.cfg['data_server'],path,destination,files,object_digest(['dagger-raw',item['id']]),progress,lambda:self.guard(item))
            item.update(raw_receipt=receipt,raw_files=files,raw_server=deepcopy(self.cfg['data_server']));self.save()
            entries=source.archive_units(path)
            spec=dict(task={'raw_root':self.cfg['raw_root']},data_server=self.cfg['data_server'],root=str(self.root))
            self.deliver_assets(spec,path,destination,entries)
            item.update(raw_state='uploaded',raw_error=None,raw_destination=str(destination),raw_assets=entries)
        except Exception as error:
            item.update(raw_state='retry',raw_error=str(error),raw_retry=time.time()+30)
        self.save()
    def convert(self,item):
        if item['group'] not in ('A','B'):
            item['state']='archive_only';self.save();return
        source_path=Path(item['source'])
        try:
            item.update(state='validating',error=None);self.save();self.progress(phase='validating',episode=item['episode'])
            self.guard(item)
            checked=integrity(source_path)
            card,enrichment=source.annotation(source_path,self.cfg)
            report=inspect(source_path,card,effective_annotation=enrichment)
            report['format_certification']=dict(status='PASSED',messages=checked['messages'],volumes=checked['volumes'],metadata_sha256=checked['metadata_sha256'])
            write_json(self.root/'reports'/f'{item["id"]}.json',report)
            if report['status']!='PASSED':raise ValueError('; '.join(report['failures']))
            cameras,media=source.camera_topics(source_path);item['media']=media
            info,_=source.read_info(source_path)
            certificate=dict(status='PASSED',episode_uid=info['episode_uid'],manifest_sha256=digest(source_path/'manifest.json'))
            _,contexts,_=control_records(source_path)
            item['stages']=[dict(timestamp_ns=t,stage=c.get('stage'),prompt=c.get('prompt')) for t,c in contexts]
            roi_settings=self.cfg['roi']
            if self.cfg['image_mode']=='four':
                from .resources import for_episode
                roi_settings=for_episode(info,roi_settings,cache_root=self.root.parent.parent)
            item['state']='converting';self.save()
            for purpose in self.cfg['purposes']:
                if purpose=='RECAP' and info.get('task_result')=='unknown':
                    item['excluded'][purpose]='任务结果未知，RECAP 不收录；BC 仍可处理';continue
                target=Path(self.cfg['local_output'])/'.episodes'/self.root.name/item['id']/purpose
                if target.exists():
                    verify_package(target);item['outputs'][purpose]=str(target)
                    item.setdefault('output_files',{})[purpose]=manifest(target);self.save();continue
                self.progress(phase='converting',episode=item['episode'],purpose=purpose,image_mode=self.cfg['image_mode'])
                try:
                    write_package(source_path,target,card,purpose=purpose.lower(),cameras=cameras,
                       follow_trim_s=self.cfg['follow_trim_s'],pre_takeover_s=self.cfg['pre_takeover_s'],
                       format_report=certificate,effective_annotation=enrichment,prompt_mode=self.cfg['prompt_mode'],
                       image_mode=self.cfg['image_mode'],roi=roi_settings)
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
            item.update(state='needs_fix',error=str(error))
        self.save()
    def seal(self,manual=False):
        pending=[item for item in self.state['items'].values() if item['state']=='converted' and not item.get('batch_id')]
        pending.sort(key=lambda i:(i['first_seen'],i['id']))
        while len(pending)>=self.cfg['batch_size'] or manual and pending:
            selected=pending[:self.cfg['batch_size']];pending=pending[len(selected):]
            number=len(self.state['batches'])+1
            batch_id=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')+f'-{self.root.name[:10]}-{number:06d}-n{len(selected)}'
            batch=dict(id=batch_id,state='sealing',members=[i['id'] for i in selected],outputs={},deliveries={},error=None)
            self.state['batches'].append(batch)
            for item in selected:item['batch_id']=batch_id
            self.save();self.finish_batch(batch)
    def finish_batch(self,batch):
        try:
            if batch['state']=='sealing':
                for purpose in self.cfg['purposes']:
                    for group in ('A','B'):
                        packages=[self.state['items'][key]['outputs'][purpose] for key in batch['members']
                                  if self.state['items'][key]['group']==group and purpose in self.state['items'][key]['outputs']]
                        if not packages:continue
                        relative=Path(purpose)/(self.cfg['image_mode']+'-view')/group/batch['id']
                        output=Path(self.cfg['local_output'])/'batches'/self.root.name/relative
                        self.progress(phase='sealing',batch=batch['id'],purpose=purpose,group=group)
                        merge(packages,output,batch_id=batch['id'],purpose=purpose,group=group,image_mode=self.cfg['image_mode'])
                        batch['outputs'][str(relative)]=str(output);self.save()
                batch['state']='uploading';self.save()
            for relative,local in batch['outputs'].items():
                for role,enabled,target,base in [
                  ('202',self.cfg['upload_202'],self.cfg['data_server'],self.cfg['lerobot_root']),
                  ('28',self.cfg['upload_28'],self.cfg['training_server'],self.cfg['normal_root'])]:
                    key=role+':'+relative
                    if not enabled or key in batch['deliveries']:continue
                    self.progress(phase='dataset_upload',server=role,batch=batch['id'],dataset=relative)
                    source_path=Path(local);verify_package(source_path);files=manifest(source_path)
                    receipt=self.transfer(target,source_path,Path(base)/relative,files,object_digest(['dagger-batch',batch['id'],key,files]))
                    batch.setdefault('delivery_proofs',{})[key]=dict(server=deepcopy(target),destination=str(Path(base)/relative),files=files,identity=object_digest(['dagger-batch',batch['id'],key,files]))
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
        for batch in self.state['batches']:
            self.release_batch(batch)
        self.progress(phase='watching')


def main():
    import os
    p=argparse.ArgumentParser();p.add_argument('--spec',required=True);a=p.parse_args()
    spec=Path(a.spec);cfg=json.loads(spec.read_text());root=spec.parent
    with (root/'worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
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
