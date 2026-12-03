"""Read-only ordinary native loader. No ownership, task outcomes or DAgger masks."""
from pathlib import Path
import json
import av
import numpy as np
import pyarrow.parquet as pq
from rosbags.typesys import Stores,get_typestore
from .protocol import layout,joint_values,nearest,staleness_ns


def align(times,values,timeline,max_age_ns):
    times=np.asarray(times,np.int64);indices=np.searchsorted(times,timeline,side='right')-1
    safe=np.maximum(indices,0);valid=(indices>=0)&(timeline-times[safe]<=max_age_ns)
    return np.asarray(values,np.float32)[safe],valid


class NativeLoader:
    def __init__(self,root):
        self.root=Path(root);self.plan={}
        if (self.root/'native_bundle.json').exists():
            self.plan=json.loads((self.root/'load_plan.json').read_text());self.root/='dataset'
        self.index=json.loads((self.root/'meta/platform_index.json').read_text())
        self.protocol=json.loads((self.root/'meta/platform_protocol.json').read_text())
        robot=self.plan.get('robot') or self.protocol['embodiment'].removeprefix('franka_')
        self.max_age_ns=staleness_ns(robot);self.groups,self.topic=layout(robot);self.store=get_typestore(Stores.ROS2_HUMBLE);self.cache={}

    def streams(self,uid):
        if uid not in self.cache:
            values={}
            for group,(_,names) in self.groups.items():
                for feature,topic in [('action',self.topic(group)),('observation.state',self.topic(group).replace('/action/command','/state/joints'))]:
                    desc=next(d for d in self.index['numeric_streams'] if d['source_episode_uid']==uid and d['topic']==topic)
                    rows=pq.read_table(self.root/desc['path']).to_pylist()
                    q=[joint_values(self.store.deserialize_cdr(r['payload'],desc['schema_name']),names) for r in rows]
                    values[(group,feature)]=(np.array([r['capture_timestamp_ns'] for r in rows],np.int64),np.asarray(q),np.array([r['receive_timestamp_ns'] for r in rows],np.int64))
            self.cache[uid]=values
        return self.cache[uid]

    def auxiliary(self,uid):
        required={self.topic(g) for g in self.groups}|{self.topic(g).replace('/action/command','/state/joints') for g in self.groups}
        return {d['topic']:{'description':d,'samples':pq.read_table(self.root/d['path'])} for d in self.index['numeric_streams'] if d['source_episode_uid']==uid and d['topic'] not in required}

    def sample_episode(self,episode_index,*,fps=None,clean_idle=None):
        fps=self.plan.get('fps',30) if fps is None else fps
        clean_idle=self.plan.get('clean_idle',True) if clean_idle is None else clean_idle
        if type(fps) is not int or not 1<=fps<=240:raise ValueError('无效采样频率')
        child=self.index['training_episodes'][episode_index];uid=child['source_episode_uid'];streams=self.streams(uid)
        lo,hi=child['source_time_range_ns'];times=lo+np.arange(max(0,(hi-lo-1)*fps//10**9+1),dtype=np.int64)*10**9//fps
        keep=np.ones(len(times),bool);idle={};cuts=[]
        if clean_idle:
            from bag_worker.idle import inspect_streams
            arms=[(streams[(g,'observation.state')][2],streams[(g,'observation.state')][1],list(self.groups[g][1])) for g in ('left_arm','right_arm')]
            idle=inspect_streams(arms,lo)
            cuts=[(max(lo,int(r['start_ns'])),min(hi,int(r['end_ns']))) for r in idle['runs'] if int(r['end_ns'])>lo and int(r['start_ns'])<hi]
            removed=np.array([b-a for a,b in cuts],np.int64)
            prefix=np.r_[0,np.cumsum(removed)]
            compact_starts=np.array([a for a,b in cuts],np.int64)-prefix[:-1]
            remaining=hi-lo-int(prefix[-1])
            compact=lo+np.arange(max(0,(remaining-1)*fps//10**9+1),dtype=np.int64)*10**9//fps
            times=compact+prefix[np.searchsorted(compact_starts,compact,side='right')]
            keep=np.ones(len(times),bool)
        cols={};valid=keep
        for feature in ('observation.state','action'):
            age=min(self.max_age_ns,self.protocol['load_sampling']['numeric_limits'][feature]['max_age_ns'])
            parts=[]
            for group in self.groups:
                ts,q,_=streams[(group,feature)];part,ok=align(ts,q,times,age);parts.append(part);valid&=ok
            cols[feature]=np.concatenate(parts,axis=1)
        selected_indices=np.flatnonzero(valid)
        cols={k:v[valid] for k,v in cols.items()};cols['source_timestamp_ns']=times[valid]
        cols['timestamp']=np.arange(valid.sum())/fps;cols['idle_report']=idle
        # Camera maps are indexed at publication time; never scan media for timing.
        cols['images']={};camera_valid=np.ones(len(cols['source_timestamp_ns']),bool)
        for mapping in child['maps']:
            source=next(s for s in self.index['sources'] if all(s[k]==v for k,v in mapping['source_ref'].items()))
            frames=pq.read_table(self.root/source['frame_index_path']).to_pylist();stamps=np.array([r['capture_timestamp_ns'] for r in frames],np.int64)
            selected=nearest(stamps,cols['source_timestamp_ns'])
            delta=stamps[selected]-cols['source_timestamp_ns']
            camera_valid&=2*np.abs(delta)<=source['sampling_period_ns']
            cols['images'][source['feature_key']]={'video':str(self.root/source['video_path']),'frame_indices':selected,'pts':np.array([frames[i]['pts'] for i in selected]),'color':self.protocol['video'][source['feature_key']]['color']}
        cols['sampling_exclusions']=int((~valid).sum()+(~camera_valid).sum())
        retained_indices=selected_indices[camera_valid]
        cols['segment_id']=np.cumsum(np.r_[False,np.diff(retained_indices)>1]).astype(np.int64) if len(retained_indices) else np.array([],np.int64)
        for key in ('action','observation.state','source_timestamp_ns'):cols[key]=cols[key][camera_valid]
        cols['timestamp']=np.arange(camera_valid.sum())/fps
        for media in cols['images'].values():
            for key in ('frame_indices','pts'):media[key]=media[key][camera_valid]
        cols.update(source_episode_uid=uid,native_episode_index=episode_index,native_dataset_fingerprint=json.loads((self.root/'meta/platform_manifest.json').read_text())['dataset_fingerprint'])
        meta=[json.loads(line) for line in (self.root/'meta/episodes.jsonl').read_text().splitlines()]
        cols['task_description']=meta[episode_index]['tasks'][0]
        return cols

    @staticmethod
    def speedup(episodes,*,cmax=3.,fps=30):
        from convest.training.adatempo.algorithm import adatempo
        if any(len(np.unique(e.get('segment_id',[0])))>1 for e in episodes):raise ValueError('包含采样缺口，请按segment_id拆分后运行speedup')
        inputs=[dict(id=str(i),qpos=e['observation.state'],actions=e['action'],gripper=np.zeros(len(e['action']))) for i,e in enumerate(episodes)]
        results,traces=adatempo(inputs,cmax=cmax);output=[]
        for original,result in zip(episodes,results):
            indices=np.rint(result['source_index']).astype(int)
            row={k:original[k] for k in ('source_episode_uid','native_episode_index','native_dataset_fingerprint','task_description') if k in original}
            row.update({'observation.state':np.asarray(result['qpos'],np.float32),'action':np.asarray(result['actions'],np.float32),
                 'source_timestamp_ns':original['source_timestamp_ns'][indices],'images':{k:{**v,'frame_indices':v['frame_indices'][indices],'pts':v['pts'][indices]} for k,v in original['images'].items()}})
            row['source_index']=np.asarray(result['source_index']);row['action_source_index']=np.asarray(result['action_source_index'])
            row['timestamp']=np.arange(len(indices))/fps;output.append(row)
        return output,traces

    @staticmethod
    def decode_frames(media,indices,color=None):
        color=color or {'matrix':'bt709','range':'limited'}
        matrix={'bt709':'ITU709','bt601':'ITU601'}[color['matrix']]
        wanted=set(map(int,indices));found={}
        if not wanted:return np.empty((0,0,0,3),np.uint8)
        with av.open(str(media)) as video:
            for i,frame in enumerate(video.decode(video=0)):
                if i in wanted:found[i]=av.video.reformatter.VideoReformatter().reformat(frame,format='rgb24',src_colorspace=matrix,dst_colorspace=matrix,src_color_range='MPEG' if color['range']=='limited' else 'JPEG',dst_color_range='JPEG').to_ndarray()
                if len(found)==len(wanted):break
        if set(found)!=wanted:raise ValueError('视频帧缺失')
        return np.asarray([found[int(i)] for i in indices])


class NativeCollectionLoader:
    def __init__(self,root):
        self.root=Path(root);self.index=json.loads((self.root/'native_collection.json').read_text())
    def episodes(self,**kwargs):
        for member in self.index['members']:
            loader=NativeLoader(self.root/member['path'])
            for i in range(len(loader.index['training_episodes'])):
                sample=loader.sample_episode(i,**kwargs)
                for segment in np.unique(sample['segment_id']):
                    ids=np.flatnonzero(sample['segment_id']==segment)
                    if len(ids)<2:continue
                    child={k:(v[ids] if isinstance(v,np.ndarray) and len(v)==len(sample['action']) else v) for k,v in sample.items() if k!='images'}
                    child['timestamp']=np.arange(len(ids))/kwargs.get('fps',loader.plan.get('fps',30))
                    child['images']={k:{**v,'frame_indices':v['frame_indices'][ids],'pts':v['pts'][ids]} for k,v in sample['images'].items()}
                    yield child
