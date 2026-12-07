"""Small real Zstd/CRC MCAP with ROS2 CDR and independent H264 cameras."""
from collections import Counter
from fractions import Fraction
import json
import os
from pathlib import Path
import uuid
import av
import numpy as np
import yaml
from mcap.writer import Writer,CompressionType
from rosbags.typesys import Stores,get_typestore,get_types_from_msg
from convest.dagger.common import digest,write_json
from convest.dagger.protocol import GROUPS,output_topic

CARD=dict(task_card_ref='tomato@1',max_duration_s=120,failure_codes={'F01_offset':'采摘未对齐','F99_other':'其他'})
VIDEO='foxglove_msgs/msg/CompressedVideo'
VIDEO_DEF='''builtin_interfaces/Time timestamp
string frame_id
uint8[] data
string format
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
'''


def seal(path):
    files=[p for p in sorted(path.rglob('*')) if p.is_file() and p.name not in ('manifest.json','checksums.sha256')]
    write_json(path/'manifest.json',dict(status='complete',files=[dict(path=p.relative_to(path).as_posix(),size=p.stat().st_size,sha256=digest(p)) for p in files]))
    files.append(path/'manifest.json');(path/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(path).as_posix()+'\n' for p in files))


def episode(root,grade='A',name='episode0',*,interventions=5,result='success',missing=False,arm_idle=None,record_labels=True,compliant_codec=False):
    root=Path(root);path=root/grade/name;path.mkdir(parents=True)
    origin=1_700_000_000_000_000_000;frames=100*interventions+50
    store=get_typestore(Stores.ROS2_HUMBLE);store.register(get_types_from_msg(VIDEO_DEF,VIDEO));types=store.types
    topics={}
    for group in GROUPS:
        for topic in (output_topic(group),output_topic(group).replace('/action/command','/state/joints')):topics[topic]='sensor_msgs/msg/JointState'
    topics.update({'/devices/rig/action/ownership':'std_msgs/msg/UInt8MultiArray','/recording/events':'std_msgs/msg/String','/recording/control_context':'std_msgs/msg/String'})
    for c in range(3):topics[f'/devices/cam{c}/cameras/color/color/image_h264']=VIDEO
    enc=[]
    for c in range(3):
        codec=av.CodecContext.create('libx264','w');codec.width=64;codec.height=48;codec.pix_fmt='yuv420p';codec.time_base=Fraction(1,10)
        codec.options={'preset':'ultrafast','tune':'zerolatency','bf':'0','x264-params':'repeat-headers=1:annexb=1'}
        if compliant_codec:
            codec.color_range=1;codec.colorspace=1;codec.color_primaries=1;codec.color_trc=1
            codec.options={'preset':'medium','tune':'zerolatency','crf':str(18 if c==0 else 16),'g':'30','keyint_min':'30',
                           'sc_threshold':'0','bf':'0','x264-params':'open-gop=0:repeat-headers=1:annexb=1'}
        codec.open();enc.append(codec)
    schemas={};channels={};counts=Counter()
    with (path/'data.mcap').open('wb') as f:
        writer=Writer(f,compression=CompressionType.ZSTD,enable_crcs=True);writer.start(profile='ros2')
        for topic,kind in topics.items():
            if kind not in schemas:
                definition,_=store.generate_msgdef(kind,ros_version=2);schemas[kind]=writer.register_schema(kind,'ros2msg',definition.encode())
            channels[topic]=writer.register_channel(topic,'cdr',schemas[kind])
        def send(topic,message,stamp):
            writer.add_message(channels[topic],log_time=stamp,publish_time=stamp,data=bytes(store.serialize_cdr(message,topics[topic])));counts[topic]+=1
        mode='POLICY';identifier=None;owners=[1]*4
        stage_ids=['pickup','harvest_1','adjust_in_hand','harvest_2','return_stem']
        for i in range(frames):
            stamp=origin+i*10_000_000;tm=types['builtin_interfaces/msg/Time'](stamp//10**9,stamp%10**9);header=types['std_msgs/msg/Header'](tm,'fixture')
            cycle=i//100;phase=i%100;stage=stage_ids[min(cycle,4)]
            if cycle<interventions and phase in (10,15,80,90) or i==0 or phase==0:
                if cycle<interventions and phase==10:mode='HOLD';identifier=cycle+1;owners=[0]*4;kind='human_start'
                elif cycle<interventions and phase==15:mode='HUMAN_LEFT';owners=[2,2,0,0];kind=None
                elif cycle<interventions and phase==80:mode='RESUMING';owners=[0]*4;kind=None
                else:mode='POLICY';identifier=None;owners=[1]*4;kind='human_end' if phase==90 and cycle<interventions else None
                context=dict(mode=mode,intervention_id=identifier,stage=stage if record_labels else None,prompt='Record '+stage if record_labels else None,model_version='fixture-checkpoint',generation=i)
                if not record_labels:context.pop('stage');context.pop('prompt')
                event=dict(event_type='control_context',stamp_ns=stamp,context=context)
                send('/recording/control_context',types['std_msgs/msg/String'](json.dumps(event)),stamp)
                if kind:
                    ev=dict(event_type=kind,source_timestamp_ns=stamp,intervention_id=cycle+1,sides=['left'])
                    send('/recording/events',types['std_msgs/msg/String'](json.dumps(ev)),stamp)
            for group,(_,names) in GROUPS.items():
                v=(min(i,arm_idle[0])+max(0,i-arm_idle[1]))*.0001 if arm_idle and group.endswith('_arm') else i*.0001
                values=np.full(len(names),v)
                message=types['sensor_msgs/msg/JointState'](header,list(names),values,np.array([],dtype=float),np.array([],dtype=float))
                for topic in (output_topic(group),output_topic(group).replace('/action/command','/state/joints')):send(topic,message,stamp)
            layout=types['std_msgs/msg/MultiArrayLayout']([],0)
            send('/devices/rig/action/ownership',types['std_msgs/msg/UInt8MultiArray'](layout,np.array(owners,dtype=np.uint8)),stamp)
            if i%10==0:
                for c in range(3):
                    pixels=np.full((48,64,3),(i+c*40)%255,dtype=np.uint8)
                    packets=enc[c].encode(av.VideoFrame.from_ndarray(pixels,format='rgb24'));assert len(packets)==1
                    send(f'/devices/cam{c}/cameras/color/color/image_h264',types[VIDEO](tm,'fixture',np.frombuffer(bytes(packets[0]),dtype=np.uint8),'h264'),stamp)
        writer.finish()
    card=dict(CARD)
    if missing:card.update(max_duration_s=None,definition_status='review_taxonomy_only')
    card_text=yaml.safe_dump(card,allow_unicode=True);import hashlib
    card_path=root/'_shared/task-cards'/hashlib.sha256(card_text.encode()).hexdigest()/'configs/task_card.yaml';card_path.parent.mkdir(parents=True,exist_ok=True);card_path.write_text(card_text)
    quality=dict(grade=grade,review_ready=True,execution={'outcome':'FINISHED'})
    dagger=dict(round=None if missing else 1,scenario_tag=None if missing else 'ID',operator_id='fixture',task_card_ref=card['task_card_ref'],end_failure_code='F99_other' if result=='failure' else None,segments=[dict(intervention_id=i+1,failure_code='F01_offset') for i in range(interventions)])
    info=dict(episode_uid='fixture-'+uuid.uuid4().hex,episode_id=name,start_time_ns=origin,end_time_ns=origin+(frames-1)*10_000_000,
      source_type='hg_dagger',source_id='/checkpoints/fixture/20000',recording_id='run-1',task_result=result,end_reason='completed' if result=='success' else 'operator_stop',dagger=dagger,quality=quality,intervention_ids=list(range(1,interventions+1)),
      action_semantics={'arms':'gateway_validated_target','hands':'sdk_submitted_target'},assets={'task_card_ref':dict(path=os.path.relpath(card_path,path),sha256=digest(card_path))})
    write_json(path/'episode.json',info)
    meta=dict(storage_identifier='mcap',relative_file_paths=['data.mcap'],message_count=sum(counts.values()),compression_format='',compression_mode='',topics_with_message_count=[dict(topic_metadata=dict(name=k,type=v,serialization_format='cdr'),message_count=counts[k]) for k,v in topics.items()])
    (path/'metadata.yaml').write_text(yaml.safe_dump({'rosbag2_bagfile_information':meta}));seal(path)
    return path
