"""One cleaned source recording per materialized normal episode."""
from itertools import chain
import numpy as np


def assemble(parts):
    parts=sorted(parts,key=lambda part:int(part[0]['source_timestamp_ns'][0]))
    first=parts[0][1];segments=[];offset=0;columns=[]
    for index,(c,p,_) in enumerate(parts):
        if any(p[k]!=first[k] for k in ('source_episode_uid','native_dataset_fingerprint','context_ref')):
            raise ValueError('Cannot merge different normal recordings')
        n=len(c['action']);c=dict(c)
        c['dagger.normal_segment_id']=np.full(n,index,np.int64)
        for key in ('bc.max_horizon','recap.max_horizon'):
            c[key]=np.minimum(c[key],(n-np.arange(n))[:,None])
        columns.append(c)
        segments.append(dict(output_start=offset,output_end=offset+n,native_child=p['native_child'],parent_rows=p['parent_rows']))
        offset+=n
    out={k:np.concatenate([c[k] for c in columns]) for k in columns[0]}
    if np.any(np.diff(out['source_timestamp_ns'])<=0):raise ValueError('Normal source times overlap or are unordered')
    proof={**first,'normal_episode_unit':'source_recording_v1','normal_source_segments':segments,
           'parent_rows':[r for s in segments for r in s['parent_rows']]}
    return out,proof,chain.from_iterable(images() for _,_,images in parts)


def verify_recording(c,p,n):
    offset=0;parents=[]
    segments=p.get('normal_source_segments',[])
    if not segments:raise ValueError('Missing normal source mapping')
    if np.any(np.diff(np.asarray(c['source_timestamp_ns'],np.int64))<=0):raise ValueError('Normal source time must increase')
    for index,s in enumerate(segments):
        a,b=s['output_start'],s['output_end'];rows=s['parent_rows']
        if a!=offset or not a<b<=n or len(rows)!=b-a or not isinstance(s['native_child'],int) or not np.array_equal(np.diff(rows),np.ones(b-a-1,dtype=int)):
            raise ValueError('Invalid normal source coverage')
        if c['dagger.normal_segment_id'][a:b]!=[index]*(b-a):raise ValueError('Normal boundary mapping differs')
        for key in ('bc.max_horizon','recap.max_horizon'):
            if np.any(np.asarray(c[key][a:b])>(b-np.arange(a,b))[:,None]):raise ValueError('Normal horizon crosses source boundary')
        parents.extend(rows);offset=b
    if offset!=n or parents!=p['parent_rows']:raise ValueError('Incomplete normal source coverage')
