"""Read-only historical inspection. Native video/poses, never certified training data."""
from collections import Counter
from fractions import Fraction
import gzip
import json
from pathlib import Path
import shutil
import uuid

import av
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory
from .common import digest,write_json
from .protocol import GROUPS,output_topic

VIDEOS={f'/devices/cam{i}/cameras/color/color/image_h264':f'cam{i}' for i in range(3)}
JOINTS={topic:(group,kind) for group in GROUPS for kind,topic in [
 ('command',output_topic(group)),('state',output_topic(group).replace('/action/command','/state/joints'))]}
CONTROL=('/devices/rig/action/ownership','/recording/events','/recording/control_context')


def remux(source,destination,stamps,origin):
    """Copy encoded access units, assigning the original capture clock to MP4 PTS."""
    count=0
    with av.open(str(source),format='h264') as native,av.open(str(destination),'w',options={'movflags':'+faststart'}) as output:
        stream=output.add_stream_from_template(native.streams.video[0])
        for packet in native.demux(video=0):
            if not packet.size:continue
            if count>=len(stamps):raise ValueError('H264 packet count exceeds source timestamps')
            stamp=stamps[count]
            if count and stamp<=stamps[count-1]:raise ValueError('Nonmonotonic original camera clock')
            packet.pts=packet.dts=(stamp-origin)//1000;packet.time_base=Fraction(1,1_000_000)
            delta=stamps[count+1]-stamp if count+1<len(stamps) else stamp-stamps[count-1] if count else 33333333
            packet.duration=max(1,delta//1000);packet.stream=stream;output.mux(packet);count+=1
    if count!=len(stamps):raise ValueError('H264 access-unit/timestamp count mismatch')
    decoded=0;first=None;last=None
    with av.open(str(destination)) as check:
        check.streams.video[0].codec_context.thread_count=2
        for frame in check.decode(video=0):
            stamp=float(frame.pts*frame.time_base)
            expected=(stamps[decoded]-origin)/1e9
            if abs(stamp-expected)>.002:raise ValueError('Preview video changed the source timeline')
            first=stamp if first is None else first;last=stamp;decoded+=1
    if decoded!=len(stamps):raise ValueError('Preview decode count mismatch')
    return dict(frames=decoded,first_seconds=first,last_seconds=last,file=destination.name,
                source_time_preserved=True,reencoded=False)


def build(source,output):
    source=Path(source).resolve();output=Path(output).absolute()
    if output.exists():
        result=json.loads((output/'inspection.json').read_text())
        if result['source_manifest_sha256']!=digest(source/'manifest.json'):raise ValueError('Source changed since preview')
        return result
    if output.is_relative_to(source):raise ValueError('Preview must be outside raw recording')
    info=json.loads((source/'episode.json').read_text());temporary=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial')
    temporary.mkdir(parents=True);(temporary/'streams').mkdir()
    files={role:(temporary/(role+'.h264')).open('wb') for role in VIDEOS.values()};stamps={role:[] for role in files}
    joints={};counts=Counter();context=[];events=[];ownership=[];origin=None
    try:
        for path in sorted(source.glob('*.mcap')):
            with path.open('rb') as handle:
                reader=make_reader(handle,validate_crcs=True,decoder_factories=[DecoderFactory()])
                for _,channel,message,value in reader.iter_decoded_messages(topics=[*VIDEOS,*JOINTS,*CONTROL]):
                    topic=channel.topic;stamp=message.publish_time;origin=stamp if origin is None else min(origin,stamp);counts[topic]+=1
                    if topic in VIDEOS:
                        role=VIDEOS[topic]
                        if value.format.lower() not in ('h264','avc'):raise ValueError('Camera is not H264')
                        files[role].write(bytes(value.data));stamps[role].append(stamp)
                    elif topic in JOINTS:
                        key='_'.join(JOINTS[topic]);names=list(value.name)
                        if key not in joints:
                            file=gzip.open(temporary/'streams'/(key+'.jsonl.gz'),'wt',compresslevel=3);joints[key]=(file,names)
                            file.write(json.dumps({'topic':topic,'joint_names':names,'values':'recorded_position','action_semantics_verified':False})+'\n')
                        stream,native_names=joints[key]
                        if names!=native_names:raise ValueError('Joint names changed inside recording')
                        stream.write(json.dumps([stamp,[float(x) for x in value.position]],allow_nan=False)+'\n')
                    elif topic.endswith('/ownership'):
                        values=[int(x) for x in value.data]
                        if len(values)!=4:raise ValueError('Ownership does not have four body parts')
                        if not ownership or values!=ownership[-1]['values']:ownership.append(dict(timestamp_ns=stamp,values=values))
                    else:
                        event=json.loads(value.data);kind=event.get('event_type',event.get('event'))
                        if kind=='control_context':context.append(dict(timestamp_ns=event.get('source_timestamp_ns',event.get('stamp_ns',stamp)),context=event['context']))
                        elif kind in ('human_start','human_end'):events.append(event)
        for file in files.values():file.close()
        for file,_ in joints.values():file.close()
        if not context and (source/'events.jsonl').is_file():
            for line in (source/'events.jsonl').read_text().splitlines():
                event=json.loads(line)
                if event.get('event_type')=='control_context':context.append(dict(timestamp_ns=event.get('source_timestamp_ns',event.get('stamp_ns')),context=event['context']))
                elif event.get('event_type') in ('human_start','human_end'):events.append(event)
        context.sort(key=lambda x:x['timestamp_ns']);ownership.sort(key=lambda x:x['timestamp_ns'])
        if origin is None:raise ValueError('No preview messages')
        videos={}
        for role in files:
            if not stamps[role]:raise ValueError('Missing recorded camera '+role)
            videos[role]=remux(temporary/(role+'.h264'),temporary/(role+'.mp4'),stamps[role],origin)
            write_json(temporary/(role+'-source-timestamps.json'),stamps[role]);(temporary/(role+'.h264')).unlink()
        write_json(temporary/'timeline.json',dict(origin_ns=origin,contexts=context,ownership=ownership,events=events,
             control_origin='recorded_context_and_ownership',reviewed=False))
        metadata=(info.get('run_summary') or {}).get('model_metadata.json') or {}
        result=dict(status='PREVIEW_READY',schema='dagger.historical.inspection.v1',episode=source.name,
             source=str(source),source_episode_uid=info.get('episode_uid'),source_manifest_sha256=digest(source/'manifest.json'),
             task_result=info.get('task_result','unknown'),task_annotation=info.get('dagger'),checkpoint=metadata.get('checkpoint'),
             original_source_id=info.get('source_id'),origin_ns=origin,videos=videos,streams=dict(counts),
             context_count=len(context),ownership_change_count=len(ownership),training_export_allowed=False,
             note='Historical inspection only. Missing outcomes, failure causes and command semantics were not guessed.')
        write_json(temporary/'inspection.json',result)
        owned=[p for p in sorted(temporary.rglob('*')) if p.is_file()]
        (temporary/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(temporary).as_posix()+'\n' for p in owned))
        output.parent.mkdir(parents=True,exist_ok=True);temporary.rename(output);return result
    except BaseException:
        for file in files.values():file.close()
        for file,_ in joints.values():file.close()
        raise
