"""Read-only native RGB preview with stages on the original capture clock."""
import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq
from .stages import label_frames


def dataset(root):
    root=Path(root)
    return root/'dataset' if (root/'native_bundle.json').is_file() else root


def preview(root):
    bundle=Path(root);plan_file=bundle/'load_plan.json'
    plan=json.loads(plan_file.read_text()) if plan_file.is_file() else {}
    root=dataset(root);info=json.loads((root/'meta/info.json').read_text())
    index=json.loads((root/'meta/platform_index.json').read_text())
    lineage={r['source_episode_uid']:r for r in json.loads((root/'processing/source_lineage.json').read_text())}
    options=[];annotations={}
    for i,s in enumerate(index['sources']):
        uid=s['source_episode_uid'];episode=lineage[uid]['episode']
        contexts=json.loads((root/f'processing/{uid}/dagger_control.json').read_text())['contexts']
        stamps=pq.read_table(root/s['frame_index_path'],columns=['capture_timestamp_ns']).column(0).to_numpy()
        stamps=stamps[stamps>=contexts[0][0]] if contexts else np.array([],np.int64)
        segments=[]
        if len(stamps):
            document=label_frames(stamps,contexts,episode,prompt_mode=plan.get('prompt_mode','goal'),prompt_templates=plan.get('prompt_templates'),reason_stage_map=plan.get('reason_stage_map'))['document']
            for segment in document['segments']:
                a,b=segment['start_frame'],segment['end_frame']
                segment['start_seconds']=(int(stamps[a])-s['capture_origin_ns'])/1e9
                end=int(stamps[b]) if b<len(stamps) else int(stamps[-1])+s['sampling_period_ns']
                segment['end_seconds']=(end-s['capture_origin_ns'])/1e9
                segments.append(segment)
        key=f'native:{i}';annotations[key]={'segments':segments}
        options.append(dict(key=key,label=f"{episode.get('episode_id',uid)} · {s['feature_key'].rsplit('.',1)[-1]} · {s['camera_id']}"))
    return dict(native=True,info=info,protocol=json.loads((root/'meta/platform_protocol.json').read_text()),
        videos=[r['key'] for r in options],video_options=options,annotations_by_video=annotations,
        annotations=annotations[options[0]['key']] if options else {'segments':[]},source_count=len(lineage))


def video(root,key):
    root=dataset(root).resolve();index=json.loads((root/'meta/platform_index.json').read_text())
    options={f'native:{i}':s for i,s in enumerate(index['sources'])}
    if key not in options:raise ValueError('原生视频不存在')
    path=(root/options[key]['video_path']).resolve(strict=True)
    if not path.is_relative_to(root):raise ValueError('原生视频路径无效')
    return path
