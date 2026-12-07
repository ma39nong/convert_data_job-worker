"""Load native-indexed streams without changing the published media.

30 Hz sampling, supervision masks, action chunks and optional causal ROI are
computed in memory. No raw archive or publication file is written by this module.
"""
from .task_outcome import resolve as resolve_task_outcome
from pathlib import Path
import json

import av
import numpy as np
import pyarrow.parquet as pq
from rosbags.typesys import Stores, get_typestore

from .export import align
from .mcap_io import joint_values
from .protocol import GROUPS, output_topic
from .segments import classify, horizon_lengths, PART_SIZES
from .stages import label_frames
from convest.archive_policy import require_active_path


def rgb_array(frame, color):
    matrix = {'bt709': 'ITU709', 'bt601': 'ITU601'}[color['matrix']]
    # PyAV 14 skips sws_setColorspaceDetails when both matrix/range arguments
    # appear unchanged. Declare limited->full explicitly, as FFmpeg does.
    return av.video.reformatter.VideoReformatter().reformat(
        frame, format='rgb24', src_colorspace=matrix, dst_colorspace=matrix,
        src_color_range='MPEG' if color['range']=='limited' else 'JPEG',
        dst_color_range='JPEG').to_ndarray()


class ImageDecoderPool:
    """Bounded, explicit lifetime for decoding one normal recording's media."""
    def __init__(self):self.readers={}
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):
        for reader in self.readers.values():reader.close()
        self.readers.clear()
    def take(self,path,pts,color,keyframe_pts):
        key=(str(path.resolve()),json.dumps(color,sort_keys=True))
        if key not in self.readers:self.readers[key]=_ImageDecoder(path,color)
        return self.readers[key].take(pts,keyframe_pts)


class _ImageDecoder:
    def __init__(self,path,color):
        self.path=path;self.color=color;self.video=None;self.frame=None;self.pixels=None
    def close(self):
        if self.video is not None:self.video.close()
        self.video=None;self.frame=None;self.pixels=None
    def take(self,pts,keyframe_pts):
        if self.frame is not None and pts<self.frame.pts:self.close()
        if self.video is None:
            self.video=av.open(str(self.path));self.stream=self.video.streams.video[0];self.stream.thread_count=2
        if self.frame is None or keyframe_pts>self.frame.pts:
            self.video.seek(keyframe_pts,stream=self.stream,backward=True,any_frame=False)
            self.decoded=iter(self.video.decode(self.stream));self.frame=None
        changed=False
        while self.frame is None or self.frame.pts<pts:
            try:self.frame=next(self.decoded)
            except StopIteration:raise ValueError('Sequential native image is missing') from None
            changed=True
        if self.frame.pts!=pts:raise ValueError('Sequential native image PTS differs')
        if changed or self.pixels is None:self.pixels=rgb_array(self.frame,self.color)
        return self.pixels


class NativeLoader:
    def __init__(self, root):
        self.root = require_active_path(root)
        self.bundle_root = self.root
        self._croppers = {}
        self.load_plan = {}
        if (self.root/'native_bundle.json').is_file():
            self.load_plan = json.loads((self.root/'load_plan.json').read_text())
            self.root = self.root/'dataset'
        self.index = json.loads((self.root / 'meta/platform_index.json').read_text())
        self.protocol = json.loads((self.root / 'meta/platform_protocol.json').read_text())
        self.lineage = {r['source_episode_uid']: r for r in json.loads(
            (self.root / 'processing/source_lineage.json').read_text())}
        self._recap = {}
        self._numeric = {}
        self._frames = {}
        self._store = get_typestore(Stores.ROS2_HUMBLE)

    def streams(self, uid):
        if uid in self._numeric:
            return self._numeric[uid]
        result = {}
        groups = {output_topic(g): g for g in GROUPS}
        groups.update({output_topic(g).replace('/action/command', '/state/joints'): g for g in GROUPS})
        for stream in self.index['numeric_streams']:
            if stream['source_episode_uid'] != uid:
                continue
            rows = pq.read_table(self.root / stream['path']).to_pylist()
            result[stream['topic']] = [
                (r['capture_timestamp_ns'], joint_values(self._store.deserialize_cdr(
                    r['payload'], stream['schema_name']), groups[stream['topic']])) for r in rows]
        self._numeric[uid] = result
        return result

    def sample_episode(self, episode_index, *, purpose='bc', **kwargs):
        plan=getattr(self,'load_plan',{})
        if plan and purpose.upper() not in plan['purposes']:
            raise ValueError('该成品未选择此训练用途')
        for key in ('fps','clean_idle','follow_trim_s','pre_takeover_s','prompt_mode','prompt_templates','reason_stage_map'):
            if key in plan:kwargs.setdefault(key,plan[key])
        if purpose != 'recap':
            return self._sample_episode(episode_index, purpose=purpose, **kwargs)
        uid = self.index['training_episodes'][episode_index]['source_episode_uid']
        key = (uid, json.dumps(kwargs,sort_keys=True))
        if key not in self._recap:
            children = [c for c in self.index['training_episodes'] if c['source_episode_uid'] == uid]
            values = {c['episode_index']: self._sample_episode(c['episode_index'], purpose=purpose, **kwargs)
                      for c in children}
            eligible = np.concatenate([~values[c['episode_index']]['dagger.excluded'] for c in children])
            remaining = np.cumsum(eligible[::-1])[::-1] - eligible
            offset = 0
            for child in children:
                columns = values[child['episode_index']]
                n = len(columns['action'])
                # A physical camera-gap split is not the end of the task.
                columns['dagger.steps_to_end'] = remaining[offset:offset+n]
                offset += n
            self._recap[key] = values
        return self._recap[key][episode_index]

    def _sampling_data(self,episode_index,uid,stamps,fps,clean_idle,clean_recording_edges):
        child=self.index['training_episodes'][episode_index]
        limits=self.protocol['load_sampling']['numeric_limits']
        cache=self.__dict__.setdefault('_sampling_cache',{})
        key=(episode_index,uid,fps,clean_idle,clean_recording_edges,json.dumps(limits,sort_keys=True))
        if key in cache:return cache[key]
        streams = self.streams(uid)
        reference = pq.read_table(self.root / child['parquet_path'], columns=['source_timestamp_ns'])
        reference = reference.column(0).to_numpy()
        lower = max(int(reference[0]), int(stamps[0]), *(rows[0][0] for rows in streams.values()))
        upper = min(child['source_time_range_ns'][1], int(stamps[-1]) + 1)
        from bag_worker.time_mapping import TimeMap
        cuts = []
        origin = int(stamps[0])
        if clean_idle:
            plans=self.__dict__.setdefault('_cleaning_plans',{})
            plan_key=(uid,origin,clean_recording_edges)
            if plan_key not in plans:
                from .cleaning import inspect
                arms = []
                for group in ('left_arm', 'right_arm'):
                    rows = streams[output_topic(group).replace('/action/command', '/state/joints')]
                    arms.append((np.asarray([t for t, _ in rows], np.int64),
                                 np.asarray([v for _, v in rows]), list(GROUPS[group][1])))
                report = inspect(arms, origin, include_edges=clean_recording_edges)
                cuts = [(int(r['start_ns']) - origin, int(r['end_ns']) - origin) for r in report['runs']]
                plans[plan_key]=tuple(cuts)
            cuts=list(plans[plan_key])
        mapping = TimeMap(origin, cuts)
        # Construct the integer nanosecond clock without float timestamp rounding.
        lo = -(-(mapping(lower) - origin) * fps // 1_000_000_000)
        hi = (mapping(upper - 1) - origin) * fps // 1_000_000_000
        compact = origin + np.arange(lo, hi + 1, dtype=np.int64) * 1_000_000_000 // fps
        timeline = np.asarray([mapping.inverse(int(t)) for t in compact], np.int64)
        inside = (timeline >= lower) & (timeline < upper)
        timeline, compact = timeline[inside], compact[inside]
        actions, states, state_valid, action_valid = [], [], [], []
        limits = self.protocol['load_sampling']['numeric_limits']
        for g, group in enumerate(GROUPS):
            action, va = align(streams[output_topic(group)], timeline,
                               limits['action']['max_age_ns'] / 1e9)
            state, vs = align(streams[output_topic(group).replace('/action/command', '/state/joints')],
                              timeline, limits['observation.state']['max_age_ns'] / 1e9)
            actions.append(action); states.append(state); state_valid.append(vs); action_valid.append(va)
        # The existing model observes all body parts at once.
        # A load-time clock can hit a camera gap between two valid native rows.
        # Retain the row for audit, but do not supervise it with missing RGB.
        from .native import nearest
        images_available = np.ones(len(timeline), bool)
        for source in self.index['sources']:
            if source['source_episode_uid'] != uid:
                continue
            captures = pq.read_table(self.root / source['frame_index_path'],
                                     columns=['capture_timestamp_ns']).column(0).to_numpy()
            selected = nearest(captures, timeline)
            images_available &= 2 * np.abs(captures[selected] - timeline) <= source['sampling_period_ns']
        boundaries = np.asarray([a - mapping.totals[i] for i, (a, _) in enumerate(mapping.ranges)], np.int64)
        clean_segment = np.searchsorted(boundaries, compact, side='right')
        result=(timeline,compact,actions,states,state_valid,action_valid,images_available,clean_segment)
        cache[key]=result
        return result

    def _sample_episode(self, episode_index, *, purpose='bc', fps=30, clean_idle=True,
                       follow_trim_s=.3, pre_takeover_s=1., latest_round=None, auto_weight=.3, prompt_mode='stage',prompt_templates=None,reason_stage_map=None,clean_recording_edges=False):
        """Use the existing DAgger eligibility and freshness settings at load time."""
        child = self.index['training_episodes'][episode_index]
        uid = child['source_episode_uid']
        info = self.lineage[uid]['episode']
        control = json.loads((self.root / f'processing/{uid}/dagger_control.json').read_text())
        events, contexts, ownership = (control[k] for k in ('events', 'contexts', 'ownership'))
        stamps = np.asarray([t for t, _ in ownership], dtype=np.int64)
        labels = classify(stamps, [v for _, v in ownership], contexts, events, info,
                          purpose=purpose, follow_trim_s=follow_trim_s,
                          pre_takeover_s=pre_takeover_s, latest_round=latest_round, auto_weight=auto_weight)
        native_horizon = horizon_lengths(stamps, labels['group_mask'], labels['segment_id'],
                                         labels['stage_tokens'], fps=fps)
        timeline,compact,actions,states,state_valid,action_valid,images_available,clean_segment=self._sampling_data(episode_index,uid,stamps,fps,clean_idle,clean_recording_edges)
        timeline=timeline.copy();images_available=images_available.copy()
        ids = np.searchsorted(stamps, timeline, side='right') - 1
        mask = labels['group_mask'][ids].copy()
        weights = labels['group_weight'][ids].copy()
        mask &= (timeline - stamps[ids] <= 50_000_000)[:, None]
        for g,valid in enumerate(action_valid):mask[:,g]&=valid
        mask[~np.all(state_valid,axis=0),:]=False
        mask[~images_available,:]=False
        bounds = native_horizon[ids].copy()
        for g in range(4):
            remaining = 0
            for i in range(len(timeline) - 1, -1, -1):
                if i + 1 < len(timeline) and clean_segment[i] != clean_segment[i + 1]:
                    remaining = 0
                remaining = remaining + 1 if mask[i, g] else 0
                bounds[i, g] = min(bounds[i, g], remaining)
        coarse = label_frames(timeline, contexts, info, prompt_mode=prompt_mode,prompt_templates=prompt_templates,reason_stage_map=reason_stage_map)
        columns = {'source_timestamp_ns': timeline,
                   'observation.state': np.concatenate(states, axis=1),
                   'action': np.concatenate(actions, axis=1),
                   'dagger.action_mask': np.repeat(mask, PART_SIZES, axis=1),
                   'dagger.action_weight': np.repeat(weights * mask, PART_SIZES, axis=1),
                   'dagger.max_horizon': bounds, 'dagger.excluded': ~mask.any(axis=1),
                   'dagger.images_available': images_available,
                   'dagger.normal_available': images_available & np.all(state_valid,axis=0) & np.all(action_valid,axis=0),
                   'task_index': np.asarray(coarse['task_index'], np.int64),
                   'coarse_stage_index': coarse['coarse_stage_index']}
        for key in ('training_stage_id','training_stage_known','prompt_source'):columns['dagger.'+key]=coarse[key]
        if purpose == 'recap':
            eligible = mask.any(axis=1)
            columns['dagger.steps_to_end'] = np.cumsum(eligible[::-1])[::-1] - eligible
            outcome = resolve_task_outcome(info, self.load_plan.get('effective_group'))
            columns['dagger.task_success'] = np.full(len(timeline), outcome['task_result'] == 'success')
            known = outcome['result_known']
            columns['recap.result_known'] = np.full(len(timeline), known)
            columns['recap.value_mask'] = np.full(len(timeline), known)
        return columns

    def image(self, episode_index, camera, stamp):
        """Seek to an indexed IDR and decode only the requested GOP prefix."""
        child = self.index['training_episodes'][episode_index]
        source = next(s for s in self.index['sources'] if s['source_episode_uid'] == child['source_episode_uid']
                      and camera in (s['camera_id'], s['feature_key'], s['feature_key'].rsplit('.', 1)[-1]))
        key = source['frame_index_path']
        if key not in self._frames:
            self._frames[key] = pq.read_table(self.root / key).to_pydict()
        frames = self._frames[key]
        times = np.asarray(frames['capture_timestamp_ns'], np.int64)
        from .native import nearest
        i = int(nearest(times, np.asarray([stamp], np.int64))[0])
        delta = int(times[i]) - int(stamp)
        period = source['sampling_period_ns']
        if 2 * abs(delta) > period:
            return None, {'available': False, 'delta_ns': delta}
        k = frames['preceding_keyframe_index'][i]
        with av.open(str(self.root / source['video_path'])) as video:
            stream = video.streams.video[0]
            video.seek(frames['pts'][k], stream=stream, backward=True, any_frame=False)
            for frame in video.decode(stream):
                if frame.pts == frames['pts'][i]:
                    # PyAV 14's implicit RGB path assumes BT.601. Declare the
                    # recorded matrix; no RGB gamut/transfer transformation.
                    rgb = rgb_array(frame, self.protocol['video'][source['feature_key']]['color'])
                    return rgb, {'available': True, 'source_frame_index': i,
                                 'capture_timestamp_ns': int(times[i]), 'delta_ns': delta}
                if frame.pts > frames['pts'][i]:
                    break
        raise ValueError('Indexed frame not found after IDR seek')

    def image_sequence(self, episode_index, camera, stamps, *, decoder_pool=None):
        """Decode ordered selections once; use the same frame choice as image()."""
        child=self.index['training_episodes'][episode_index]
        source=next(s for s in self.index['sources'] if s['source_episode_uid']==child['source_episode_uid']
                    and camera in (s['camera_id'],s['feature_key'],s['feature_key'].rsplit('.',1)[-1]))
        key=source['frame_index_path']
        if key not in self._frames:self._frames[key]=pq.read_table(self.root/key).to_pydict()
        frames=self._frames[key];times=np.asarray(frames['capture_timestamp_ns'],np.int64)
        stamps=np.asarray(stamps,np.int64)
        if np.any(np.diff(stamps)<0):raise ValueError('Sequential image timestamps must not decrease')
        from .native import nearest
        ids=nearest(times,stamps)
        if decoder_pool is not None:
            for i,stamp in zip(ids,stamps):
                i=int(i);delta=int(times[i])-int(stamp)
                if 2*abs(delta)>source['sampling_period_ns']:
                    yield None,{'available':False,'delta_ns':delta};continue
                k=frames['preceding_keyframe_index'][i]
                pixels=decoder_pool.take(self.root/source['video_path'],frames['pts'][i],self.protocol['video'][source['feature_key']]['color'],frames['pts'][k])
                yield pixels,{'available':True,'source_frame_index':i,'capture_timestamp_ns':int(times[i]),'delta_ns':delta}
            return
        with av.open(str(self.root/source['video_path'])) as video:
            stream=video.streams.video[0];stream.thread_count=2
            decoded=None;frame=None;previous=None;pixels=None
            for i,stamp in zip(ids,stamps):
                i=int(i);delta=int(times[i])-int(stamp)
                if 2*abs(delta)>source['sampling_period_ns']:
                    yield None,{'available':False,'delta_ns':delta};continue
                if decoded is None:
                    # A cleaned span can begin deep into a recording. Decode
                    # from its indexed preceding IDR, not from video start.
                    # Keep the same target PTS, RGB conversion and ROI order.
                    k=frames['preceding_keyframe_index'][i]
                    video.seek(frames['pts'][k],stream=stream,backward=True,any_frame=False)
                    decoded=iter(video.decode(stream))
                target=frames['pts'][i]
                while frame is None or frame.pts<target:
                    try:frame=next(decoded)
                    except StopIteration:raise ValueError('Sequential native image is missing') from None
                if frame.pts!=target:raise ValueError('Sequential native image PTS differs')
                if previous!=i:
                    pixels=rgb_array(frame,self.protocol['video'][source['feature_key']]['color']);previous=i
                yield pixels,{'available':True,'source_frame_index':i,'capture_timestamp_ns':int(times[i]),'delta_ns':delta}

    def configured_cropper(self, uid):
        if uid not in self._croppers:
            from .resources import for_episode
            from .config import ROOT
            from .interaction_crop import InteractionCropper,locator_identity
            from .crop_vendor.repair import RgbLocator
            roi=dict(self.load_plan.get('roi') or {})
            if self.load_plan.get('norm_stats_ref'):
                roi['norm_stats']=str(self.bundle_root/self.load_plan['norm_stats_ref'])
            if not roi.get('locator') or not roi.get('norm_stats'):
                raise ValueError('已选择四路加载，请配置ROI定位器和配套状态统计；原生转换不受影响')
            roi=for_episode(self.lineage[uid]['episode'],roi,cache_root=ROOT)
            locator,_=locator_identity(roi['locator'])
            stats=json.loads(Path(roi['norm_stats']).read_text())['norm_stats']['state']
            scale=np.asarray(stats['q99'])-np.asarray(stats['q01'])
            if scale.shape!=(58,) or not np.isfinite(scale).all():raise ValueError('ROI状态统计必须为canonical58')
            self._croppers[uid]=InteractionCropper(RgbLocator(locator,device=roi.get('device','cpu')),scale,
                roi_profile=roi.get('profile','in_hand119_right_truss_v1'))
        return self._croppers[uid]

    def observation(self, episode_index, columns, row, *, cropper=None, preprocess=False, apply_roi=None, sampled_images=None):
        uid=self.index['training_episodes'][episode_index]['source_episode_uid']
        if cropper is None and (apply_roi is True or apply_roi is None and self.load_plan.get('image_mode')=='four'):
            cropper=self.configured_cropper(uid)
        stamp = int(columns['source_timestamp_ns'][row])
        result = {'observation.state': columns['observation.state'][row], 'images': {}, 'image_audit': {}}
        for camera in self.protocol['cameras']:
            result['images'][camera], result['image_audit'][camera] = (sampled_images[camera] if sampled_images is not None else self.image(episode_index, camera, stamp))
        if cropper is not None:
            head = result['images']['head']
            if head is not None:
                crop = cropper.apply({'observation/image': head, 'observation/state': result['observation.state'],
                    '_crop_context': {'source_monotonic_ns': stamp, 'session': self.index['training_episodes'][episode_index]['source_episode_uid']+':'+str(episode_index), 'offline_causal': True}})
                result['images']['interaction'] = crop['observation/interaction_image']
                result['image_audit']['interaction'] = dict(cropper.last)
        if preprocess:
            import cv2
            width, height = self.protocol['preprocessing']['input_size']
            for camera, pixels in result['images'].items():
                if pixels is None:
                    continue
                h, w = pixels.shape[:2]
                scale = min(width / w, height / h)
                rw, rh = round(w * scale), round(h * scale)
                canvas = np.full((height, width, 3), self.protocol['preprocessing']['pad_value'], np.uint8)
                x, y = (width - rw) // 2, (height - rh) // 2
                canvas[y:y + rh, x:x + rw] = cv2.resize(pixels, (rw, rh), interpolation=cv2.INTER_AREA)
                result['images'][camera] = canvas
        return result

    def observations(self, episode_index, columns, rows, *, decoder_pool=None, **kwargs):
        """Ordered decode with exactly the indexed observation/causal ROI path."""
        rows=list(rows);stamps=columns['source_timestamp_ns'][rows]
        options={} if decoder_pool is None else {'decoder_pool':decoder_pool}
        streams={camera:iter(self.image_sequence(episode_index,camera,stamps,**options))for camera in self.protocol['cameras']}
        try:
            for row in rows:
                sampled={camera:next(stream)for camera,stream in streams.items()}
                yield self.observation(episode_index,columns,row,sampled_images=sampled,**kwargs)
        finally:
            for stream in streams.values():stream.close()

    @staticmethod
    def action_chunk(columns, row, horizon):
        actions = np.zeros((horizon, 58), np.float32)
        mask = np.zeros((horizon, 58), bool)
        weights = np.zeros((horizon, 58), np.float32)
        n = min(horizon, len(columns['action']) - row)
        actions[:n] = columns['action'][row:row + n]
        mask[:n] = columns['dagger.action_mask'][row:row + n]
        weights[:n] = columns['dagger.action_weight'][row:row + n]
        safe = np.repeat(columns['dagger.max_horizon'][row], PART_SIZES)
        mask &= np.arange(horizon)[:, None] < safe[None, :]
        weights *= mask
        return actions, mask, weights


class NativeCollectionLoader:
    """One iteration space over a GUI batch of independently audited recordings."""
    def __init__(self, root):
        root=Path(root).resolve()
        manifest=json.loads((root/'native_collection.json').read_text())
        self.members=[];self.episodes=[]
        for member in manifest['members']:
            path=(root/member['path']).resolve()
            if not path.is_relative_to(root):raise ValueError('原生集合成员路径无效')
            loader=NativeLoader(path);self.members.append(loader)
            self.episodes.extend((loader,c['episode_index']) for c in loader.index['training_episodes'])

    def __len__(self):return len(self.episodes)

    def sample_episode(self, index, **kwargs):
        loader,local=self.episodes[index]
        return loader.sample_episode(local,**kwargs)

    def observation(self, index, columns, row, **kwargs):
        loader,local=self.episodes[index]
        return loader.observation(local,columns,row,**kwargs)

    action_chunk=staticmethod(NativeLoader.action_chunk)
