"""Restore native RGB without repeating cleaning, alignment or interaction ROI."""
import json
from pathlib import Path
import shutil
import uuid

from .common import digest,write_json
from .native_loader import NativeLoader
from .native_workflow import verify as verify_native,checksums
from .training import verify,VideoWriter,IMAGE_STORAGE_POLICY

CAMERAS=('head','wrist_left','wrist_right')
FRAME_ID=('available','source_frame_index','capture_timestamp_ns','delta_ns')


def restore(source,normal,output,*,fps):
    source,normal,output=map(Path,(source,normal,output))
    verify_native(source);parent=verify(normal)
    native_binding=digest(source/'checksums.sha256');normal_binding=digest(normal/'checksums.sha256')
    lineage=json.loads((normal/'processing/lineage.json').read_text())
    if parent['variant']!='normal' or parent['fps']!=fps or lineage['parent_checksums_sha256']!=native_binding:
        raise ValueError('Reusable normal is not bound to this native source/rate')
    if output.exists():
        proof=json.loads((output/'processing/lineage.json').read_text())
        if proof.get('image_storage_policy')!=IMAGE_STORAGE_POLICY or proof.get('image_restoration_parent_sha256')!=normal_binding or proof['parent_checksums_sha256']!=native_binding:
            raise ValueError('Existing restored normal has different inputs/policy')
        return verify(output)
    info=json.loads((normal/'meta/info.json').read_text())
    for camera in CAMERAS:
        if info['features'].get('observation.images.'+camera,{}).get('dtype')!='video':
            raise ValueError('Reusable normal must contain the three original cameras')
    members=json.loads((source/'native_collection.json').read_text())['members'] if (source/'native_collection.json').exists() else [{'path':'.'}]
    loaders={}
    for member in members:
        loader=NativeLoader(source/member['path'])
        for uid in loader.lineage:
            if uid in loaders:raise ValueError('Duplicate source UID in native collection')
            loaders[uid]=loader
    # Tables, all masks, source mappings and existing ROI are immutable reuse inputs.
    stage=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial')
    stage.parent.mkdir(parents=True,exist_ok=True)
    shutil.copytree(normal,stage,ignore=lambda directory,names:['videos'] if Path(directory)==normal else [])
    shapes={}
    for entry in map(json.loads,(normal/'meta/episodes.jsonl').read_text().splitlines()):
        ei=entry['episode_index'];proof=json.loads((normal/f'processing/episode_{ei:06d}.json').read_text())
        uid=proof['source_episode_uid'];loader=loaders[uid];offset=0;writers={};streams={}
        if proof.get('normal_episode_unit')!='source_recording_v1':raise ValueError('Reuse requires one recording per normal episode')
        first_child=proof['normal_source_segments'][0]['native_child']
        if hasattr(loader,'image_sequence'):
            streams={camera:iter(loader.image_sequence(first_child,camera,proof['source_timestamp_ns'])) for camera in CAMERAS}
        try:
            for segment in proof['normal_source_segments']:
                a,b=segment['output_start'],segment['output_end'];child=segment['native_child']
                if a!=offset or loader.index['training_episodes'][child]['source_episode_uid']!=uid:raise ValueError('Native image mapping differs')
                for row in range(a,b):
                    for camera in CAMERAS:
                        pixels,audit=next(streams[camera]) if streams else loader.image(child,camera,proof['source_timestamp_ns'][row])
                        old=proof['image_audit'][row][camera]
                        if pixels is None or any(audit.get(k)!=old.get(k) for k in FRAME_ID):raise ValueError('Restored image source identity differs')
                        key='observation.images.'+camera
                        if camera not in writers:
                            writers[camera]=VideoWriter(stage/info['video_path'].format(episode_chunk=ei//info['chunks_size'],episode_index=ei,video_key=key),fps)
                        writers[camera].add(pixels)
                offset=b
            if offset!=entry['length']:raise ValueError('Incomplete native image mapping')
        finally:
            for writer in writers.values():writer.close()
            for stream in streams.values():stream.close()
        for camera,writer in writers.items():
            if writer.count!=entry['length']:raise ValueError('Restored video row count differs')
            key='observation.images.'+camera
            if key in shapes and shapes[key]!=writer.shape:raise ValueError('Mixed native camera sizes')
            shapes[key]=writer.shape
        interaction='observation.images.interaction'
        if interaction in info['features']:
            if info['features'][interaction]['shape']!=[224,224,3]:raise ValueError('Reusable interaction must remain 224x224')
            relative=info['video_path'].format(episode_chunk=ei//info['chunks_size'],episode_index=ei,video_key=interaction)
            target=stage/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(normal/relative,target)
    for key,shape in shapes.items():
        info['features'][key]['shape']=shape
        info['features'][key]['info'].update({'video.height':shape[0],'video.width':shape[1]})
    write_json(stage/'meta/info.json',info)
    lineage.update(image_storage_policy=IMAGE_STORAGE_POLICY,image_restoration_parent_sha256=normal_binding,
                   source=str(source.resolve()),reused='all tables, masks, frame mappings and interaction video; no cleaning/alignment/ROI rerun')
    write_json(stage/'processing/lineage.json',lineage)
    success=json.loads((stage/'_SUCCESS').read_text());success['lineage_sha256']=digest(stage/'processing/lineage.json');write_json(stage/'_SUCCESS',success)
    checksums(stage);result=verify(stage)
    if digest(source/'checksums.sha256')!=native_binding or digest(normal/'checksums.sha256')!=normal_binding:raise ValueError('Restoration inputs changed')
    output.parent.mkdir(parents=True,exist_ok=True);stage.rename(output)
    return result
