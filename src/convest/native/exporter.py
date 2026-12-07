"""Native MCAP publication. No storage resampling or stored ROI.

The existing masked-30Hz exporter remains independent. DAgger purpose and ROI
are applied by the native loader using preserved control records.
"""
from pathlib import Path
from fractions import Fraction
import argparse
import copy
import hashlib
import json
import subprocess
import tempfile

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory

from .common import digest, write_json, recipe
from .protocol import layout, joint_values, FR3_POLICY_TO_COMMAND, nearest, staleness_ns
from .identity import camera_identity

MAP_DTYPE=np.dtype([('row_index','<i8'),('source_frame_index','<u8'),('source_pts','<i8'),
 ('preceding_keyframe_pts','<i8'),('capture_timestamp_ns','<i8'),('delta_ns','<i8'),('sampling_period_ns','<u8')])
FRAME_SCHEMA=pa.schema([('frame_index',pa.uint64()),('pts',pa.int64()),('capture_timestamp_ns',pa.int64()),('is_keyframe',pa.bool_()),('preceding_keyframe_index',pa.uint64())])
STREAM_SCHEMA=pa.schema([('sample_index',pa.uint64()),('capture_timestamp_ns',pa.int64()),('receive_timestamp_ns',pa.int64()),('payload',pa.binary())])
NS=1_000_000_000


def json_lines(path, rows):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
 path.write_text(''.join(json.dumps(r,ensure_ascii=False,allow_nan=False)+'\n' for r in rows))


def table(path,rows,schema):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);pq.write_table(pa.Table.from_pylist(rows,schema=schema),path,compression='zstd')


def cameras(episode,info):
 devices=yaml.safe_load((episode/info['assets']['devices_ref']['path']).read_text());result={}
 for device in devices.get('devices',[]):
  for ch in device.get('channels',[]):
   if ch.get('type')=='foxglove_msgs/msg/CompressedVideo' and ch.get('recording')=='enabled':
    result[ch['topic']]=dict(ch,device_id=device['device_id'],sensor_id=ch.get('sensor_id'),**camera_identity(ch))
 return result


def modality(topic,cameras):
 name=topic.lower()
 if '/depth/' in name:
  for rgb,config in cameras.items():
   if topic.startswith(rgb.split('/color/')[0]+'/depth/'):
    return 'convert_head_depth' if config['role']=='head' else 'convert_wrist_depth'
  return 'convert_head_depth' if any(v in name for v in ('/head/','/cam0/')) else 'convert_wrist_depth'
 if any(v in name for v in ('tactile','deformation')) or ('wrench' in name and any(v in name for v in ('sharpa','wuji','/hand/','/finger/'))):return 'convert_hand_tactile'
 return None


def reference_timing(stamps):
 stamps=np.asarray(stamps,np.int64)
 gaps=np.diff(stamps)
 if not len(gaps) or np.any(gaps<=0):raise ValueError('Reference stream clock must be increasing')
 period=float(np.median(gaps));exact=NS/period
 return dict(method='measured_median_inter_message_interval',median_interval_ns=period,
             nominal_fps=max(1,round(exact)),exact_rate_hz=exact,declared_device_rate_hz=None)


def media(raw,dest,stamps,config):
 """Copy each original AU once with original nanosecond PTS (no CFR demux clock)."""
 dest.parent.mkdir(parents=True,exist_ok=True);origin=int(stamps[0]);pts=stamps-origin
 source_size=[config['width'],config['height']];resize=max(source_size)>640
 if resize:
  ratio=640/max(source_size)
  def even(x):
   v=x*ratio;lo=max(2,int(v//2)*2);hi=lo+2
   return lo if abs(v-lo)<abs(hi-v) or abs(v-lo)==abs(hi-v) and lo%4==0 else hi
  size=[even(x) for x in source_size];filt='bicubic'
 else:size=source_size;filt=None
 frames=[];previous_key=0
 with av.open(str(raw),format='h264') as inp,av.open(str(dest),'w',options={'movflags':'+write_colr','video_track_timescale':str(NS)}) as out:
  if resize:
   stream=out.add_stream('libx264',rate=int(config['fps']));stream.width,stream.height=size;stream.pix_fmt='yuv420p'
   stream.options={'preset':'medium','crf':str(config['crf']),'g':'30','keyint_min':'30','sc_threshold':'0','bf':'0','x264-params':'open-gop=0:repeat-headers=1:annexb=1'}
  else:stream=out.add_stream_from_template(inp.streams.video[0],opaque=True)
  # Opaque copying keeps the original SPS/PPS. Opening an encoder here silently
  # creates a second set even when the VCL packets themselves are copied.
  if resize:
   stream.time_base=Fraction(1,NS);stream.codec_context.time_base=Fraction(1,NS)
  color=config['color'];stream.codec_context.color_range={'limited':1,'full':2}[color['range']]
  stream.codec_context.colorspace={'bt709':1}[color['matrix']];stream.codec_context.color_primaries={'bt709':1}[color['primaries']]
  stream.codec_context.color_trc={'bt709':1,'iec61966-2-1':13}[color['transfer']]
  count=0
  if resize:
   for frame in inp.decode(video=0):
    frame=frame.reformat(width=size[0],height=size[1],format='yuv420p',interpolation='BICUBIC');frame.pts=int(pts[count]);frame.time_base=Fraction(1,NS)
    for packet in stream.encode(frame):out.mux(packet)
    count+=1
   for packet in stream.encode():out.mux(packet)
  else:
   for packet in inp.demux(video=0):
    if not packet.size:continue
    if count>=len(stamps):raise ValueError('Annex-B access-unit count mismatch')
    packet.stream=stream;packet.time_base=Fraction(1,NS);packet.pts=packet.dts=int(pts[count]);packet.duration=int(pts[count+1]-pts[count]) if count+1<len(pts) else NS//int(config['fps']);out.mux(packet);count+=1
  if count!=len(stamps):raise ValueError('Native media frame count changed')
 # Record the actual container clock and keyframe positions, never guessed metadata.
 with av.open(str(dest)) as check:
  clock=check.streams.video[0].time_base
  for packet in check.demux(video=0):
   if not packet.size:continue
   idx=len(frames)
   if packet.is_keyframe:previous_key=idx
   frames.append(dict(frame_index=idx,pts=int(packet.pts),capture_timestamp_ns=int(stamps[idx]),is_keyframe=bool(packet.is_keyframe),preceding_keyframe_index=previous_key))
 if len(frames)!=len(stamps):raise ValueError('Native MP4 sample count mismatch')
 return frames,clock,size,('resize_transcode' if resize else 'remux'),filt


def template():
 doc=Path(__file__).resolve().parents[3]/'tools/conformance/lerobot-conformance/references/published-contract.md'
 marker='```json\n';p=json.loads(doc.read_text().split('## E.1 schema_version=2')[-1].split(marker)[1].split('```')[0]);p.pop('example_only',None)
 return p


def seal(root,commit):
 root=Path(root);info=json.load(open(root/'meta/info.json'))
 entries=[dict(path=p.relative_to(root).as_posix(),size=p.stat().st_size,sha256=digest(p)) for p in sorted(root.rglob('*')) if p.is_file() and p.name!='_SUCCESS' and p!=root/'meta/platform_manifest.json']
 names=[r['path'] for r in entries];canonical=sorted(entries,key=lambda x:tuple(x['path'].split('/')))
 fingerprint=hashlib.sha256(json.dumps(canonical,sort_keys=True,separators=(',',':')).encode()).hexdigest()
 counts=dict(episodes=info['total_episodes'],frames=info['total_frames'],mp4=sum(x.endswith('.mp4') for x in names),parquet=sum(x.endswith('.parquet') for x in names),training_parquet=sum(x.startswith('data/') and x.endswith('.parquet') for x in names),frame_indices=sum(x.startswith('indices/source/') and x.endswith('.parquet') for x in names),numeric_stream_tables=sum(x.startswith('streams/') and x.endswith('.parquet') for x in names))
 write_json(root/'meta/platform_manifest.json',dict(schema_version=2,generator_commit=commit,fingerprint_algorithm='sha256:canonical-json-v1',dataset_fingerprint=fingerprint,files=entries,counts=counts))


def export(archives,output,robot="sharpa",options=None):
 GROUPS,output_topic=layout(robot)
 options=options or {}
 output=Path(output).resolve()
 if robot not in ('sharpa','wuji'):raise ValueError('未知手型')
 if output.exists():raise ValueError('Use a new output directory; old outputs are preserved')
 archives=[Path(p).resolve() for p in archives]
 if any(output.is_relative_to(p) or p.is_relative_to(output) for p in archives):raise ValueError('Output and raw archives must be separate')
 output.mkdir(parents=True);proto=template();commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=Path(__file__).resolve().parents[3],text=True).strip()
 names=[n for _,ns in GROUPS.values() for n in ns];spec=[]
 for group,(_,joints) in GROUPS.items():
  for name in joints:spec.append(dict(index=len(spec),name=name,**{'class':'joint_pos'},unit='rad',frame='joint',reference='absolute',block=group))
 proto.update(protocol_id=f'franka_{robot}_native_absolute/v2',embodiment='franka_'+robot,state_spec=spec,action_spec=copy.deepcopy(spec),joint_blocks=[dict(name=g,size=len(v[1])) for g,v in GROUPS.items()],cameras={},cameras_hardware={},cameras_unused=[],numeric_sources={},video={},quality_tier='h264_role_crf18_16',quality_status='not_evaluated')
 proto['lineage']=dict(source_dataset_id='mcap_archive',status='verified_manifest_and_uid',derivation=dict(rgb='native_full_media',numerics='native_reference_rows_and_full_native_streams',training_episode_split='physical_parquet_only'),generator=dict(name='convest.native.exporter',version='0.1',commit=commit,working_tree_sha256=recipe()))
 proto['hardware']=dict(robot_model='Franka FR3 + '+robot,calibration_version='')
 proto['action_space']=dict(kind='absolute',target='joint_position',reference='joint',delta_applied_by='none')
 proto['time'].update(reference_stream='left_arm_cmd',timestamps_uniform=False,native_fps={})
 proto['frame_indexing'].update(max_abs_delta_ns_by_camera={},global_max_abs_delta_ns=0,audit_status='measured')
 proto['load_sampling'].update(plan_id='ordinary-native-causal-v1',plan_version='1',state='previous',action='previous',numeric_limits={'observation.state':{'max_age_ns':staleness_ns(robot)},'action':{'max_age_ns':staleness_ns(robot)}})
 proto['preprocessing'].pop('action_transform',None)
 proto['preprocessing']['stored_resize']=False
 proto['stage']=dict(coarse_vocab_id=None,fine_vocab_id=None,task_index_carries_stage=False)
 proto['compatibility'].update(loader_required='convest.native.exporter_loader',loader_version='0.1')
 proto['config_compliance']['status']='not_evaluated'
 proto['publication_status']='draft_unverified'
 features={k:dict(dtype=t,shape=[1],names=None) for k,t in [('index','int64'),('episode_index','int64'),('frame_index','int64'),('task_index','int64'),('timestamp','float32'),('source_timestamp_ns','int64')]}
 for key in ('observation.state','action'):features[key]=dict(dtype='float32',shape=[len(names)],names=names)
 index=dict(schema_version=2,sources=[],training_episodes=[],numeric_streams=[],global_max_abs_delta_ns=0,mapping_dtypes={'row_to_frame_v2':MAP_DTYPE.descr})
 episodes=[];segments=[];stats=[];lineage=[];offset=0
 for source_index,episode in enumerate(archives):
  print('READ',episode.name,flush=True)
  from convest.mcap_input import metadata
  from .verification import integrity
  verified=integrity(episode);info=json.load(open(episode/'episode.json'));uid=info['episode_uid'];cam_cfg=cameras(episode,info)
  if any(not c.get('camera_id') or '/' in c['camera_id'] or c['camera_id'] in ('.','..') for c in cam_cfg.values()) or '/' in uid or uid in ('.','..'):raise ValueError('原生来源/相机身份不能用作安全目录名')
  if len({c['role'] for c in cam_cfg.values()})!=len(cam_cfg):raise ValueError('RGB相机角色重复')
  if not cam_cfg:raise ValueError('devices.yaml缺少实际启用的RGB角色与相机身份')
  streams={};vectors={};schema_hashes={};cam_data={topic:[] for topic in cam_cfg};selectors={}
  topics={}
  auxiliaries={}
  for group in GROUPS:
   topics[output_topic(group)]=(group+'_cmd',group,'action');topics[output_topic(group).replace('/action/command','/state/joints')]=(group+'_state',group,'observation.state')
  with tempfile.TemporaryDirectory(prefix='native-media-') as temporary:
   raw_files={t:Path(temporary)/(c['role']+'.h264') for t,c in cam_cfg.items()};handles={t:p.open('wb') for t,p in raw_files.items()}
   try:
    for file in metadata(episode)[1]:
     with file.open('rb') as f:
      reader=make_reader(f,validate_crcs=True,decoder_factories=[DecoderFactory()])
      for schema,ch,msg,value in reader.iter_decoded_messages():
       if ch.topic in cam_cfg:
        handles[ch.topic].write(bytes(value.data));cam_data[ch.topic].append(msg.publish_time)
       elif ch.topic not in topics:
        selected=options.get(modality(ch.topic,cam_cfg),True) if modality(ch.topic,cam_cfg) else False
        if selected:
         sid='aux_'+hashlib.sha256(ch.topic.encode()).hexdigest()[:16]
         entry=auxiliaries.setdefault(sid,dict(topic=ch.topic,schema_name=schema.name,schema_sha256=hashlib.sha256(schema.data).hexdigest(),rows=[]))
         entry['rows'].append(dict(sample_index=len(entry['rows']),capture_timestamp_ns=msg.publish_time,receive_timestamp_ns=msg.log_time,payload=msg.data))
       else:
        sid,group,feature=topics[ch.topic];rows=streams.setdefault(sid,[]);rows.append(dict(sample_index=len(rows),capture_timestamp_ns=msg.publish_time,receive_timestamp_ns=msg.log_time,payload=msg.data))
        vectors.setdefault(sid,[]).append(joint_values(value,GROUPS[group][1]));schema_hashes[sid]=(schema.name,hashlib.sha256(schema.data).hexdigest())
        aliases={FR3_POLICY_TO_COMMAND.get(n,n):n for n in GROUPS[group][1]};raw_names=[aliases.get(n,n) for n in value.name]
        current=['position['+str(raw_names.index(n))+']' for n in GROUPS[group][1]]
        if sid in selectors and selectors[sid]!=current:raise ValueError('原生流关节顺序发生变化；不能复用固定field_selector')
        selectors[sid]=current
   finally:
    for h in handles.values():h.close()
   availability={}
   for key in ('convert_head_depth','convert_wrist_depth','convert_hand_tactile'):
    found=[e['topic'] for e in auxiliaries.values() if modality(e['topic'],cam_cfg)==key]
    availability[key]=dict(requested=options.get(key,True),status=('collected' if found else 'not_collected') if options.get(key,True) else 'not_selected',topics=found)
   write_json(output/f'processing/{uid}/modalities.json',dict(modalities=availability,missing_policy='not_collected_no_synthetic_samples'))
   for sid,entry in auxiliaries.items():
    path=f'streams/{uid}/{sid}.parquet';rows=sorted(entry.pop('rows'),key=lambda r:r['capture_timestamp_ns'])
    rows=[dict(r,sample_index=i) for i,r in enumerate(rows)];table(output/path,rows,STREAM_SCHEMA)
    index['numeric_streams'].append(dict(source_episode_uid=uid,stream_id=sid,path=path,payload_encoding='ros2_cdr',sample_count=len(rows),**entry))
   proto['hardware']['calibration_version']=info['assets']['calibration_ref']['sha256']
   if set(streams)!={g+s for g in GROUPS for s in ('_cmd','_state')}:raise ValueError('缺少原生 state/action 关节流，不能推测或补零')
   for sid,rows in streams.items():
    order=np.argsort([r['capture_timestamp_ns'] for r in rows],kind='stable')
    streams[sid]=[dict(rows[i],sample_index=j) for j,i in enumerate(order)]
    vectors[sid]=[vectors[sid][i] for i in order]
    if any(b['capture_timestamp_ns']<=a['capture_timestamp_ns'] for a,b in zip(streams[sid],streams[sid][1:])):
     raise ValueError('原生关节时间必须严格递增：'+sid)
   for topic,(sid,group,feature) in topics.items():
    path=f'streams/{uid}/{sid}.parquet';table(output/path,streams[sid],STREAM_SCHEMA)
    schema_name,sha=schema_hashes[sid];index['numeric_streams'].append(dict(source_episode_uid=uid,stream_id=sid,topic=topic,path=path,payload_encoding='ros2_cdr',schema_name=schema_name,schema_sha256=sha,sample_count=len(streams[sid])))
    if source_index==0:
     block=dict(block=group,stream_id=sid,topic=topic,field_selector=selectors[sid],assembly='load_time',payload_encoding='ros2_cdr',unit_conversion='identity_rad',training_dtype='float32')
     if feature=='action':block['action_stage']='command'
     proto['numeric_sources'].setdefault(feature,[]).append(block)
   source_media=[]
   for topic,config in cam_cfg.items():
    role=config['role'];key='observation.images.'+role;cam=config['camera_id'];stamps=np.asarray(cam_data[topic],np.int64)
    vp=f'videos/chunk-000/{key}/episode_{source_index:06d}_part_000000.mp4'
    frames,clock,size,mode,filt=media(raw_files[topic],output/vp,stamps,config)
    fp=f'indices/source/{uid}/{cam}/part_000000/frames.parquet';table(output/fp,frames,FRAME_SCHEMA)
    source=dict(source_episode_uid=uid,camera_id=cam,feature_key=key,source_video_index=source_index,media_segment_index=0,source_topic=topic,video_path=vp,frame_index_path=fp,time_base_num=clock.numerator,time_base_den=clock.denominator,capture_origin_ns=int(stamps[0]),pts_origin=frames[0]['pts'],pts_rounding='nearest_ties_to_even',frame_count=len(frames),native_rate_hz=config['fps'],sampling_period_ns=NS//int(config['fps']),period_source='nominal_config',capture_time_range_ns=[int(stamps[0]),int(stamps[-1])+NS//int(config['fps'])],publication=dict(source_size=[config['width'],config['height']],output_size=size,mode=mode,reencoded=mode!='remux',resize_filter=filt))
    index['sources'].append(source);source_media.append((source,stamps,frames));features[key]=dict(dtype='video',shape=[size[1],size[0],3],names=['height','width','channel'])
    proto['cameras'][role]=key;proto['cameras_hardware'][key]={k:config[k] for k in ('camera_id','sensor_id','device_id','serial','role','camera_id_source')};proto['time']['native_fps'][cam]=config['fps']
    proto['video'][key]=dict(codec='h264',encoder='libx264',preset='medium',rc='crf',crf=config['crf'],psy_rd=1.,psy_trellis=0.,pix_fmt='yuv420p',width=size[0],height=size[1],bframes=0,scenecut=0,open_gop=False,keyint_declared=30,color=config['color'],publication=dict(max_long_edge=640,allow_upscale=False,mode=mode,reencoded=mode!='remux',sources_ref='meta/platform_index.json#/sources',color_container_box='colr/nclx',color_validation='not_evaluated'))
    proto['preprocessing']['stored_resize']|=mode!='remux'
   if any(not streams.get(g+'_cmd') or not streams.get(g+'_state') for g in GROUPS):
    raise ValueError('缺少有名称的原生 state/action 分组；不推测动作或控制接管状态')
   ref=np.asarray([r['capture_timestamp_ns'] for r in streams['left_arm_cmd']],np.int64)
   timing=reference_timing(ref)
   if source_index==0:
    proto['time'].update(nominal_fps=timing['nominal_fps'],exact_nominal_fps=timing['exact_rate_hz'],fps_rounding='nearest_integer_from_measured_reference_median',reference_rate_source=timing['method'])
   index.setdefault('reference_timing_by_source',{})[uid]=timing
   end_ns=max(int(ref[-1])+1,int(info['end_time_ns']));valid=np.ones(len(ref),bool);matches=[]
   for desc,stamps,frames in source_media:
    match=nearest(stamps,ref);delta=stamps[match]-ref;valid&=2*np.abs(delta)<=desc['sampling_period_ns'];matches.append((desc,stamps,frames,match,delta))
   boundaries=np.r_[0,np.flatnonzero(valid[1:]!=valid[:-1])+1,len(ref)]
   for begin,end in zip(boundaries[:-1],boundaries[1:]):
    lo=int(ref[begin]);hi=int(ref[end]) if end<len(ref) else end_ns
    if not valid[begin]:
     segments.append(dict(kind='excluded',source_episode_uid=uid,source_reference_rows=[int(begin),int(end)],gap_start_ns=lo,gap_end_ns=hi,reason='camera nearest sample outside specified half-period tolerance',affected_stream_ids=[],camera_ids=[s[0]['camera_id'] for s in matches],last_valid_reference_sample=int(begin)-1 if begin else None,next_valid_reference_sample=int(end) if end<len(ref) else None));continue
    ei=len(episodes);n=int(end-begin);path=f'data/chunk-000/episode_{ei:06d}.parquet';maps=[];times=ref[begin:end]
    cols={k:pa.array(v,type=pa.int64()) for k,v in {'index':np.arange(offset,offset+n),'episode_index':np.full(n,ei),'frame_index':np.arange(n),'task_index':np.zeros(n,np.int64),'source_timestamp_ns':times}.items()}
    cols['timestamp']=pa.array(((times-int(ref[begin]))/NS).astype(np.float32));cols['observation.state']=pa.nulls(n,type=pa.list_(pa.float32()));cols['action']=pa.nulls(n,type=pa.list_(pa.float32()))
    (output/path).parent.mkdir(parents=True,exist_ok=True);pq.write_table(pa.table(cols),output/path,compression='zstd')
    for desc,stamps,frames,match,delta in matches:
     selected=match[begin:end];arr=np.zeros(n,dtype=MAP_DTYPE);arr['row_index']=np.arange(n);arr['source_frame_index']=selected;arr['source_pts']=[frames[i]['pts'] for i in selected];arr['preceding_keyframe_pts']=[frames[frames[i]['preceding_keyframe_index']]['pts'] for i in selected];arr['capture_timestamp_ns']=stamps[selected];arr['delta_ns']=delta[begin:end];arr['sampling_period_ns']=desc['sampling_period_ns']
     mp=f'indices/episodes/episode_{ei:06d}/{desc["camera_id"]}/row_to_frame.npy';(output/mp).parent.mkdir(parents=True,exist_ok=True);np.save(output/mp,arr)
     maximum=int(np.max(np.abs(arr['delta_ns'])));maps.append(dict(camera_id=desc['camera_id'],source_ref={k:desc[k] for k in ('source_episode_uid','camera_id','media_segment_index')},path=mp,rows=n,max_abs_delta_ns=maximum,dtype_ref='mapping_dtypes.row_to_frame_v2'))
     proto['frame_indexing']['max_abs_delta_ns_by_camera'][desc['camera_id']]=max(maximum,proto['frame_indexing']['max_abs_delta_ns_by_camera'].get(desc['camera_id'],0))
    child=dict(episode_index=ei,episode_uid=uid+'-segment-'+str(ei),source_episode_uid=uid,parquet_path=path,length=n,global_index_start=offset,source_reference_row_start=int(begin),source_reference_row_end_exclusive=int(end),timestamp_origin_ns=int(ref[begin]),source_time_range_ns=[lo,hi],maps=maps);index['training_episodes'].append(child);episodes.append(dict(episode_index=ei,length=n,tasks=[info['task_description']],source_episode_uid=uid))
    segments.append(dict(kind='segment',episode_index=ei,episode_uid=child['episode_uid'],source_episode_uid=uid,source_reference_rows=[int(begin),int(end)],source_time_range_ns=[lo,hi]))
    stat={}
    for feature in ('observation.state','action'):
     moments={k:[] for k in ('min','max','mean','std','count')}
     for block in proto['numeric_sources'][feature]:
      sid=block['stream_id'];ts=np.asarray([r['capture_timestamp_ns'] for r in streams[sid]],np.int64);v=np.asarray(vectors[sid],np.float64)[(ts>=lo)&(ts<hi)]
      for key,fn in [('min',np.min),('max',np.max),('mean',np.mean),('std',np.std)]:moments[key].extend(fn(v,axis=0).tolist() if len(v) else [0.]*len(GROUPS[block['block']][1]))
      moments['count'].extend([len(v)]*len(GROUPS[block['block']][1]))
     stat[feature]=moments
    for desc,stamps,_ in source_media:stat[desc['feature_key']]={'count':[int(np.sum((stamps>=lo)&(stamps<hi)))]}
    stats.append(dict(episode_index=ei,stats=stat));offset+=n
   lineage.append(dict(source_episode_uid=uid,source_manifest_sha256=digest(episode/'manifest.json'),source_integrity=verified,devices=cam_cfg,episode=info,source=str(episode)))
  print('EXPORTED',uid,flush=True)
 # One common task is carried by each source without inventing labels.
 tasks=[]
 for ep in episodes:
  text=ep['tasks'][0]
  if text not in tasks:tasks.append(text)
  p=output/index['training_episodes'][ep['episode_index']]['parquet_path'];t=pq.read_table(p);t=t.set_column(t.schema.get_field_index('task_index'),'task_index',pa.array(np.full(len(t),tasks.index(text)),type=pa.int64()));pq.write_table(t,p,compression='zstd')
 maximum=max(proto['frame_indexing']['max_abs_delta_ns_by_camera'].values());proto['frame_indexing']['global_max_abs_delta_ns']=maximum;index['global_max_abs_delta_ns']=maximum
 write_json(output/'meta/info.json',dict(codebase_version='v2.1',robot_type='franka-'+robot,fps=proto['time']['nominal_fps'],total_episodes=len(episodes),total_frames=offset,total_tasks=len(tasks),total_videos=len(index['sources']),chunks_size=1000,features=features,data_path='data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{source_video_index:06d}_part_{media_segment_index:06d}.mp4'))
 json_lines(output/'meta/episodes.jsonl',episodes);json_lines(output/'meta/tasks.jsonl',[dict(task_index=i,task=t) for i,t in enumerate(tasks)]);json_lines(output/'meta/episodes_stats.jsonl',stats);json_lines(output/'meta/platform_segments.jsonl',segments)
 write_json(output/'meta/platform_protocol.json',proto);write_json(output/'meta/platform_index.json',index);write_json(output/'processing/source_lineage.json',lineage)
 seal(output,commit)
 return output


if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('archives',type=Path,nargs='+');p.add_argument('--out',type=Path,required=True);p.add_argument('--robot',choices=['sharpa','wuji'],default='sharpa');p.add_argument('--options',type=Path);a=p.parse_args();print(export(a.archives,a.out,a.robot,json.loads(a.options.read_text()) if a.options else {}))
