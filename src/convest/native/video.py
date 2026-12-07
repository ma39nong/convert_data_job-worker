"""Decode a source once and fan selected RGB frames into normal/speedup encoders."""
from collections import OrderedDict
from fractions import Fraction
from pathlib import Path
import av
import numpy as np


class Sink:
    def __init__(self,path,fps,shape):
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        self.out=av.open(str(path),'w');self.fps=fps;self.shape=shape;self.count=0
        self.stream=self.out.add_stream('libx264',rate=fps)
        self.stream.width=shape[1];self.stream.height=shape[0];self.stream.pix_fmt='yuv420p'
        self.stream.thread_count=2;self.stream.time_base=Fraction(1,fps)
        self.stream.options={'crf':'18','preset':'veryfast','bf':'0','g':'30','x264-params':'scenecut=0:open-gop=0'}
        self.stream.codec_context.color_range=1;self.stream.codec_context.colorspace=1
        self.stream.codec_context.color_primaries=1;self.stream.codec_context.color_trc=13
        self.converter=av.video.reformatter.VideoReformatter()
    def add(self,rgb):
        frame=self.converter.reformat(av.VideoFrame.from_ndarray(rgb,format='rgb24'),format='yuv420p',
            src_colorspace='ITU709',dst_colorspace='ITU709',src_color_range='JPEG',dst_color_range='MPEG')
        frame.colorspace=1;frame.color_range=1;frame.pts=self.count;frame.time_base=Fraction(1,self.fps)
        for packet in self.stream.encode(frame):self.out.mux(packet)
        self.count+=1
    def close(self):
        try:
            for packet in self.stream.encode():self.out.mux(packet)
        finally:self.out.close()


def render(jobs):
    """Jobs may concatenate source parts; only one decoded frame is held at a time."""
    sources=OrderedDict();edges={};progress={};sinks={};shapes={}
    for number,job in enumerate(jobs):
        previous=None
        for part in job['parts']:
            source=str(Path(part['video']).resolve());part['source']=source
            indices=np.asarray(part['frame_indices'],np.int64)
            if not len(indices) or indices[0]<0 or np.any(np.diff(indices)<0):
                raise ValueError('Invalid source frame mapping')
            part['frame_indices']=indices
            sources.setdefault(source,[]).append((number,part))
            edges.setdefault(source,set())
            if previous and previous!=source:edges[source].add(previous)
            previous=source
        progress[number]=0
    order=[];remaining=dict(edges)
    while remaining:
        ready=[s for s,e in remaining.items() if not e.intersection(remaining)]
        if not ready:
            # Valid but interleaved source reuse cannot stream all outputs in one
            # source pass. Preserve correctness with independent sequential jobs.
            return sequential(jobs)
        order.extend(ready)
        for source in ready:remaining.pop(source)
    try:
        for source in order:
            entries=sources[source]
            cursors={id(part):0 for _,part in entries}
            with av.open(source) as reader:
                original=reader.streams.video[0];original.thread_count=2
                shape=[original.height,original.width,3]
                converter=av.video.reformatter.VideoReformatter()
                for index,frame in enumerate(reader.decode(video=0)):
                    if all(cursors[id(part)]==len(part['frame_indices']) for _,part in entries):break
                    rgb_by_color={}
                    for number,part in entries:
                        cursor=cursors[id(part)];selected=part['frame_indices']
                        if cursor==len(selected) or selected[cursor]!=index:continue
                        # A second part of this source must follow the first part.
                        expected=jobs[number]['parts'][progress[number]]
                        if expected is not part:raise ValueError('Source pieces are not chronological')
                        color=part['color'];key=(color['matrix'],color['range'])
                        if key not in rgb_by_color:
                            matrix={'bt709':'ITU709','bt601':'ITU601'}[color['matrix']]
                            rgb_by_color[key]=converter.reformat(frame,format='rgb24',src_colorspace=matrix,
                                dst_colorspace=matrix,src_color_range='MPEG' if color['range']=='limited' else 'JPEG',
                                dst_color_range='JPEG').to_ndarray()
                        if number not in sinks:sinks[number]=Sink(jobs[number]['destination'],jobs[number]['fps'],shape)
                        if sinks[number].shape!=shape:raise ValueError('Recording camera dimensions changed')
                        while cursor<len(selected) and selected[cursor]==index:
                            sinks[number].add(rgb_by_color[key]);cursor+=1
                        cursors[id(part)]=cursor
                        if cursor==len(selected):progress[number]+=1
            if any(cursors[id(part)]!=len(part['frame_indices']) for _,part in entries):
                raise ValueError('Source RGB frame missing')
            for number,_ in entries:
                if number in sinks and progress[number]==len(jobs[number]['parts']):
                    sink=sinks.pop(number);sink.close();shapes[str(jobs[number]['destination'])]=sink.shape
        if sinks or any(progress[n]!=len(job['parts']) for n,job in enumerate(jobs)):
            raise ValueError('Incomplete video selection')
    finally:
        for sink in sinks.values():sink.close()
    return shapes


def sequential(jobs):
    shapes={}
    for job in jobs:
        sink=None
        try:
            for part in job['parts']:
                with av.open(part['video']) as reader:
                    stream=reader.streams.video[0];stream.thread_count=2;shape=[stream.height,stream.width,3]
                    if sink is None:sink=Sink(job['destination'],job['fps'],shape)
                    if sink.shape!=shape:raise ValueError('Recording camera dimensions changed')
                    selected=part['frame_indices'];cursor=0;color=part['color']
                    matrix={'bt709':'ITU709','bt601':'ITU601'}[color['matrix']]
                    converter=av.video.reformatter.VideoReformatter()
                    for index,frame in enumerate(reader.decode(video=0)):
                        if cursor==len(selected):break
                        if selected[cursor]!=index:continue
                        rgb=converter.reformat(frame,format='rgb24',src_colorspace=matrix,dst_colorspace=matrix,
                            src_color_range='MPEG' if color['range']=='limited' else 'JPEG',dst_color_range='JPEG').to_ndarray()
                        while cursor<len(selected) and selected[cursor]==index:sink.add(rgb);cursor+=1
                    if cursor!=len(selected):raise ValueError('Source RGB frame missing')
            if sink is None:raise ValueError('Empty video job')
            shapes[str(job['destination'])]=sink.shape
        finally:
            if sink:sink.close()
    return shapes
