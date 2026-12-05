"""Store one correction as one episode, preserving internal source boundaries."""
from itertools import chain
import numpy as np


def combine(parts):
    """Parts are (columns, provenance, lazy image factory), already source ordered."""
    if not parts:
        raise ValueError('Empty BC intervention')
    first=parts[0][1]
    identity=('source_episode_uid','correction_uid','intervention_id','reason_code','correction_subtask','correction_prompt')
    segments=[];offset=0
    for c,p,_ in parts:
        if any(p.get(k)!=first.get(k) for k in identity):
            raise ValueError('Cannot merge different BC interventions or targets')
        n=len(c['action'])
        existing=p.get('bc_source_segments') or [dict(output_start=0,output_end=n,parent_episode_index=p['parent_episode_index'],parent_rows=p['parent_rows'])]
        for s in existing:
            segments.append({**{k:p[k] for k in ('staging_parent','staging_episode_index') if k in p},**s,'output_start':s['output_start']+offset,'output_end':s['output_end']+offset})
        offset+=n
    columns={k:np.concatenate([c[k] for c,_,_ in parts]) for k in parts[0][0]}
    if np.any(np.diff(columns['source_timestamp_ns'])<=0):
        raise ValueError('Overlapping or unordered BC intervention parts')
    for s in segments:
        a,b=s['output_start'],s['output_end']
        columns['dagger.max_horizon'][a:b]=np.minimum(columns['dagger.max_horizon'][a:b],(b-np.arange(a,b))[:,None])
    proof={**first,'bc_episode_unit':'complete_intervention_v1','bc_source_segments':segments,
           'parent_rows':[r for s in segments for r in s['parent_rows']]}
    for key in ('original_coarse_stage_indices','original_task_indices'):
        if all(key in p for _,p,_ in parts):proof[key]=[v for _,p,_ in parts for v in p[key]]
    return columns,proof,chain.from_iterable(images() for _,_,images in parts)


def verify_segments(c,p,n,fps):
    """Keep old continuity checks inside each piece and cap supervision at seams."""
    segments=p.get('bc_source_segments',[]);offset=0;parents=[]
    if not segments or p.get('correction_uid')!=p.get('source_episode_uid','')+':'+str(p.get('intervention_id')):
        raise ValueError('Missing BC intervention identity/segments')
    if set(c['dagger.intervention_id'])!={p['intervention_id']}:
        raise ValueError('BC episode mixes interventions')
    stamps=np.asarray(c['source_timestamp_ns'],np.int64)
    if np.any(np.diff(stamps)<=0):raise ValueError('BC source time must increase')
    for s in segments:
        a,b=s['output_start'],s['output_end'];rows=s['parent_rows']
        if a!=offset or not a<b<=n or len(rows)!=b-a or not isinstance(s['parent_episode_index'],int):
            raise ValueError('Invalid BC source coverage')
        if not np.array_equal(np.diff(rows),np.ones(b-a-1,dtype=int)) or len(set(c['dagger.boundary'][a:b]))!=1 or np.any(np.diff(stamps[a:b])>1_500_000_000/fps):
            raise ValueError('BC source segment crosses a gap or boundary')
        if 'dagger.normal_segment_id' in c and len(set(c['dagger.normal_segment_id'][a:b]))!=1:
            raise ValueError('BC source segment crosses normal boundary')
        h=np.asarray(c['dagger.max_horizon'][a:b])
        if np.any(h>(b-np.arange(a,b))[:,None]):raise ValueError('BC horizon crosses internal boundary')
        parents.extend(rows);offset=b
    if offset!=n or parents!=p['parent_rows']:raise ValueError('Incomplete BC source coverage')
