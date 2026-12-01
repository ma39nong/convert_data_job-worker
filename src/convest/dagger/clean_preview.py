"""Apply the ordinary idle cuts to historical videos, clocks and recorded streams."""
from fractions import Fraction
import bisect
import gzip
import json
from pathlib import Path
import uuid
import av
import numpy as np
from bag_worker.time_mapping import TimeMap
from .cleaning import inspect,select
from .common import digest,write_json


def read_arm(file):
    with gzip.open(file,'rt') as stream:
        header=json.loads(next(stream));names=header['joint_names'];order=np.argsort(names)
        if len(names)!=7 or len(set(names))!=7:raise ValueError('Expected seven measured arm joints')
        rows={int(row[0]):np.asarray(row[1],dtype=float)[order] for row in map(json.loads,stream)}
    stamps=np.asarray(list(rows),dtype=np.int64);values=np.asarray(list(rows.values()))
    if len(stamps)<2 or np.any(np.diff(stamps)<=0):raise ValueError('Measured arm clock is not increasing')
    return stamps,values,sorted(names)


def video(source,dest,stamps,keep,mapping,origin):
    expected=np.asarray([(mapping(int(t))-origin)/1e9 for t in stamps[keep]]);count=0;seen=0
    with av.open(str(source)) as native,av.open(str(dest),'w',options={'movflags':'+faststart'}) as target:
        incoming=native.streams.video[0];incoming.codec_context.thread_count=2
        out=target.add_stream('libx264',rate=incoming.average_rate or 30);out.width=incoming.width;out.height=incoming.height;out.pix_fmt='yuv420p'
        out.time_base=Fraction(1,1_000_000);out.codec_context.time_base=Fraction(1,1_000_000)
        out.options={'crf':'18','preset':'veryfast'};out.codec_context.thread_count=1
        for frame in native.decode(video=0):
            if seen>=len(stamps):raise ValueError('Source video has extra frames')
            take=keep[seen];stamp=int(stamps[seen]);seen+=1
            if not take:continue
            frame.pts=(mapping(stamp)-origin)//1000;frame.time_base=Fraction(1,1_000_000)
            for packet in out.encode(frame):target.mux(packet)
            count+=1
        for packet in out.encode():target.mux(packet)
    if seen!=len(stamps) or count!=len(expected):raise ValueError('Cleaned frame selection mismatch')
    decoded=0
    with av.open(str(dest)) as check:
        check.streams.video[0].codec_context.thread_count=2
        for frame in check.decode(video=0):
            if decoded>=len(expected) or abs(float(frame.pts*frame.time_base)-expected[decoded])>.002:raise ValueError('Cleaned video/source map mismatch')
            decoded+=1
    if decoded!=count:raise ValueError('Cleaned video decode count mismatch')
    return dict(frames=count,first_seconds=float(expected[0]),last_seconds=float(expected[-1]),file=dest.name,
        source_time_preserved=False,source_time_mapping_preserved=True,reencoded=True)


def build(source,output):
    source=Path(source);output=Path(output)
    if output.exists():
        previous=json.loads((output/'inspection.json').read_text())
        if previous.get('original_preview')!=str(source) or not previous.get('cleaning',{}).get('same_as_ordinary'):raise ValueError('Existing cleaned preview differs from source')
        return previous
    info=json.loads((source/'inspection.json').read_text());origin=info['origin_ns']
    if info.get('cleaning'):raise ValueError('Input is already cleaned; use the original preview')
    report=inspect([read_arm(source/'streams'/f'{side}_arm_state.jsonl.gz') for side in ('left','right')],origin)
    cuts=[(int(r['start_ns'])-origin,int(r['end_ns'])-origin) for r in report['runs']];mapping=TimeMap(origin,cuts)
    temp=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');temp.mkdir(parents=True);(temp/'streams').mkdir()
    write_json(temp/'trim_report.json',report)
    starts=[origin+a for a,b in cuts];ends=[origin+b for a,b in cuts]
    for file in (source/'streams').glob('*.jsonl.gz'):
        with gzip.open(file,'rt') as src,gzip.open(temp/'streams'/file.name,'wt',compresslevel=3) as target:
            header=json.loads(next(src));header.update(timestamp_fields=['cleaned_timestamp_ns','recorded_position','source_timestamp_ns'])
            target.write(json.dumps(header)+'\n')
            for row in map(json.loads,src):
                stamp=int(row[0])
                i=bisect.bisect_right(starts,stamp)-1
                if i<0 or stamp>=ends[i]:target.write(json.dumps([mapping(stamp),row[1],stamp])+'\n')
    videos={}
    for role in ('cam0','cam1','cam2'):
        stamps=np.asarray(json.loads((source/(role+'-source-timestamps.json')).read_text()),dtype=np.int64);keep=select(stamps,report)
        if not keep.any():raise ValueError('Idle rule removed every camera frame')
        videos[role]=video(source/(role+'.mp4'),temp/(role+'.mp4'),stamps,keep,mapping,origin)
        write_json(temp/(role+'-source-timestamps.json'),stamps[keep].tolist())
    timeline=json.loads((source/'timeline.json').read_text())
    for key in ('contexts','ownership'):
        for row in timeline[key]:
            stamp=int(row['timestamp_ns']);row['source_timestamp_ns']=stamp;row['timestamp_ns']=mapping(stamp)
    timeline['time_map']=[dict(source_start_ns=str(origin+a),source_end_ns=str(origin+b),removed_ns=str(b-a)) for a,b in cuts]
    write_json(temp/'timeline.json',timeline)
    before=max(v['last_seconds'] for v in info['videos'].values());after=max(v['last_seconds'] for v in videos.values())
    info.update(videos=videos,cleaning=dict(algorithm=report['algorithm'],before_seconds=before,after_seconds=after,
                deleted_seconds=report['deleted_seconds'],run_count=len(cuts),same_as_ordinary=True),
                original_preview=str(source),training_export_allowed=False)
    write_json(temp/'inspection.json',info)
    files=[p for p in sorted(temp.rglob('*')) if p.is_file()]
    (temp/'checksums.sha256').write_text(''.join(digest(p)+'  '+p.relative_to(temp).as_posix()+'\n' for p in files))
    output.parent.mkdir(parents=True,exist_ok=True);temp.rename(output);return info
