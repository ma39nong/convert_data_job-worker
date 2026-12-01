"""Offline fourth view: same causal locator/selector as deployment, no future frames."""
import argparse
from fractions import Fraction
import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
from .common import digest,write_json,recipe


def generate(root,timeline,state,config):
    if not config or not config.get('locator') or not config.get('norm_stats'):
        raise ValueError('四路输出需要选择 ROI 定位器和配套状态统计；不会复制全图伪造第四路')
    root=Path(root);inputs=root/'processing/roi_inputs.npz';inputs.parent.mkdir(parents=True,exist_ok=True)
    np.savez_compressed(inputs,stamps=timeline,state=state)
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[2])}
    env.pop('PYTHONHOME',None)
    python=config.get('python') or sys.executable
    command=[python,'-m','convest.dagger.roi','--root',str(root),'--locator',config['locator'],
             '--stats',config['norm_stats'],'--profile',config.get('profile','in_hand119_right_truss_v1'),
             '--device',config.get('device','cpu')]
    log=root/'processing/roi-worker.log'
    with log.open('w') as stream:
        result=subprocess.run(command,env=env,stdout=stream,stderr=subprocess.STDOUT)
    if result.returncode:raise ValueError('四路 ROI 生成失败：'+log.read_text()[-2000:])
    report=json.loads((root/'processing/roi_report.json').read_text())
    if report['frames']!=len(timeline):raise ValueError('ROI 帧数未与原三路对齐')
    inputs.unlink()
    return report['feature']


def build(root,locator,stats,profile,device):
    import av
    import cv2
    import torch
    from .interaction_crop import InteractionCropper,locator_identity
    from .crop_vendor.repair import RgbLocator
    root=Path(root);locator,locator_sha=locator_identity(locator)
    norm=json.loads(Path(stats).read_text())['norm_stats']['state']
    scale=np.asarray(norm['q99'])-np.asarray(norm['q01'])
    if scale.shape!=(58,) or not np.isfinite(scale).all():raise ValueError('ROI 状态统计必须是 canonical58')
    torch.set_num_threads(4);cv2.setNumThreads(1)
    cropper=InteractionCropper(RgbLocator(locator,device=device),scale,roi_profile=profile)
    values=np.load(root/'processing/roi_inputs.npz');stamps,state=values['stamps'],values['state']
    source=root/'videos/chunk-000/observation.images.cam0/episode_000000.mp4'
    dest=root/'videos/chunk-000/observation.images.interaction/episode_000000.mp4';dest.parent.mkdir(parents=True)
    counts={};count=0
    with av.open(str(source)) as video,av.open(str(dest),'w') as output,(root/'processing/roi.jsonl').open('w') as log:
        stream=output.add_stream('libx264',rate=30);stream.width=stream.height=224;stream.pix_fmt='yuv420p'
        stream.options={'crf':'18','preset':'fast'};stream.codec_context.thread_count=1
        for index,frame in enumerate(video.decode(video=0)):
            if index>=len(stamps):raise ValueError('头部视频帧数超出状态帧数')
            observation={'observation/image':frame.to_ndarray(format='rgb24'),
              'observation/state':state[index], '_crop_context':{'source_monotonic_ns':int(stamps[index]),'session':'offline-dagger','offline_causal':True}}
            pixels=cropper.apply(observation)['observation/interaction_image']
            detail=dict(frame_index=index,source_timestamp_ns=int(stamps[index]),**cropper.last)
            log.write(json.dumps(detail)+'\n');counts[detail['mode']]=counts.get(detail['mode'],0)+1
            out=av.VideoFrame.from_ndarray(pixels,format='rgb24');out.pts=index;out.time_base=Fraction(1,30)
            for packet in stream.encode(out):output.mux(packet)
            count+=1
        for packet in stream.encode():output.mux(packet)
    if count!=len(stamps):raise ValueError('ROI 与状态帧数不一致')
    with av.open(str(dest)) as check:
        if sum(1 for _ in check.decode(video=0))!=count:raise ValueError('ROI 视频回读帧数不一致')
    feature=dict(dtype='video',shape=[224,224,3],names=['height','width','channel'],
        info={'video.fps':30,'video.height':224,'video.width':224,'video.channels':3,'video.codec':'h264',
              'video.pix_fmt':'yuv420p','video.is_depth_map':False,'has_audio':False})
    write_json(root/'processing/roi_report.json',dict(status='COMPLETE',frames=count,feature=feature,
        recipe_sha256=recipe(),locator_sha256=locator_sha,norm_stats_sha256=digest(stats),roi_profile=profile,
        roi_revision=cropper.revision,uses_future_frames=False,source_camera='cam0',input_basis='causal_current_frame_of_exported_cam0_video',
        primary_locator_sha256=digest(Path(locator)/'primary/model.pt'),receipt_sha256=digest(Path(locator)/'receipt.json'),modes=counts))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--locator',required=True)
    p.add_argument('--stats',required=True);p.add_argument('--profile',required=True);p.add_argument('--device',default='cpu')
    a=p.parse_args();build(a.root,a.locator,a.stats,a.profile,a.device)
