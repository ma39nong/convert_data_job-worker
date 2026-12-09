"""Configured label-only views over existing published normal/full datasets."""
from pathlib import Path
import hashlib
import json
import time
import uuid
import gzip
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from .config import validate, label_configuration


def _datasets(root):
    root=Path(root)
    if root.is_symlink():raise ValueError('Source root cannot be a symlink')
    for f in sorted(root.rglob('meta/info.json')):
        if not any(p.startswith('.') for p in f.relative_to(root).parts):yield f.parent.parent


def source_identity(source_root):
    from .export import digest
    roots=list(_datasets(Path(source_root)))
    if not roots:raise ValueError('来源目录下没有已完成的normal/full数据')
    return [dict(dataset=str(p.resolve()),manifest_sha256=digest(p/'checksums.sha256')) for p in roots]


def plan(config, code_version):
    from .export import digest
    c=validate(config)
    identity=dict(labels=label_configuration(c),source_identities=source_identity(c['source_root']),
                  code_source_tree_sha256=code_version['source_tree_sha256'])
    if c['mode']=='local_intervention':
        identity['native_catalog_sha256']=digest(c['native_catalog'])
    else:
        # Full view labels are inherited byte-for-byte from the paired publication.
        identity['paired_recap_identities']=[]
        for s in identity['source_identities']:
            paired=Path(c['source_root']).parent/'RECAP'/Path(s['dataset']).relative_to(c['source_root'])
            identity['paired_recap_identities'].append(dict(dataset=str(paired),manifest_sha256=digest(paired/'checksums.sha256')))
    key=hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:20]
    name=Path('local')/(str(float(c['negative_window_s']))+'s') if c['mode']=='local_intervention' else Path('views/full_episode')
    parent=Path(c['output_root'])/name
    # Human-readable paths; immutable identity remains in metadata for reuse.
    for existing in sorted(parent.glob('*/meta/generation.json')):
        if existing.parent.parent.name.startswith('.'):
            continue
        if json.loads(existing.read_text()).get('generation_id')==key:
            return dict(config=c,code_version=code_version,identity=identity,generation_id=key,
                        output=str(existing.parent.parent))
    date=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    numbers=[int(m.group(1)) for p in parent.iterdir() if (m:=re.fullmatch(r'v(\d+)-'+date,p.name))] if parent.exists() else []
    version=f"v{max(numbers,default=0)+1}-{date}"
    return dict(config=c,code_version=code_version,identity=identity,generation_id=key,
                output=str(parent/version),dataset_version=version)


def check_view(view):
    from .export import check,digest
    import pyarrow.parquet as pq
    root=Path(view);info=json.loads((root/'meta/info.json').read_text())
    if info.get('local_recap_format')=='local-recap-lerobot-v1':
        from .lerobot_export import verify
        return verify(root)
    if info.get('schema')!='recap-full-view-v1':return check(root)
    if digest(root/'manifest.json')!=json.loads((root/'_SUCCESS').read_text())['manifest_sha256']:
        raise ValueError('RECAP view proof mismatch')
    for f in json.loads((root/'manifest.json').read_text())['files']:
        p=root/f['path']
        if not p.resolve().is_relative_to(root.resolve()) or p.stat().st_size!=f['size'] or digest(p)!=f['sha256']:
            raise ValueError('Full RECAP view SHA mismatch')
    if pq.ParquetFile(root/'value/full_episode_index.parquet').metadata.num_rows!=info['summary']['frames']:
        raise ValueError('Full RECAP index coverage mismatch')
    return dict(status='PASSED',**info['summary'])


def build_full(generation):
    """Reference original full RECAP labels without recomputing rewards/terminal."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from .export import Published,write_json,snapshot,digest
    c=generation['config'];source=Path(c['source_root']).resolve();out=Path(generation['output'])
    stage=out.with_name('.'+out.name+'-'+uuid.uuid4().hex+'.partial')
    (stage/'value').mkdir(parents=True);before=snapshot(source);frames=0;sources={};writer=None
    try:
        for root in _datasets(source):
            pub=Published(root);info=pub.json('meta/info.json')
            if info.get('variant')!='normal' or info.get('fps')!=30:raise ValueError('Full view requires published 30Hz normal/full')
            labels_root=source.parent/'RECAP'/root.relative_to(source);labels=Published(labels_root)
            label_info=labels.json('meta/info.json')
            if str(label_info.get('variant','')).upper()!='RECAP':raise ValueError('Missing original full RECAP publication')
            for line in pub.bytes('meta/episodes.jsonl').decode().splitlines():
                ep=json.loads(line);uid=ep['source_episode_uid'];ei=ep['episode_index']
                if uid in sources:raise ValueError('Duplicate source UID')
                data=info['data_path'].format(episode_chunk=ei//1000,episode_index=ei)
                orig=pub.table(data,columns=['source_timestamp_ns','frame_index'])
                label_data=label_info['data_path'].format(episode_chunk=ei//1000,episode_index=ei)
                buf=pa.BufferReader(labels.bytes(label_data));pf=pq.ParquetFile(buf)
                keys=[k for k in pf.schema_arrow.names if k.startswith('recap.') or k in (
                    'dagger.feedback','dagger.feedback_known','dagger.ownership','dagger.intervention_id',
                    'coarse_stage_index','task_index')]
                if not keys or not any(k.startswith('recap.') for k in keys):raise ValueError('No published RECAP label columns')
                table=pf.read(columns=['source_timestamp_ns',*keys])
                if not table['source_timestamp_ns'].equals(orig['source_timestamp_ns']) or table.num_rows!=ep['length']:
                    raise ValueError('Full/RECAP time mapping differs')
                n=table.num_rows
                table=table.append_column('episode_uid',pa.array([uid]*n))
                table=table.append_column('source_frame_index',orig['frame_index'])
                for name,column in [('observation_reference','video'),('state_reference','observation.state'),('action_reference','action')]:
                    table=table.append_column(name,pa.array([json.dumps(dict(dataset=str(root),episode_index=ei,frame_index=i,column=column),separators=(',',':')) for i in range(n)]))
                if writer is None:writer=pq.ParquetWriter(stage/'value/full_episode_index.parquet',table.schema,compression='zstd')
                writer.write_table(table);frames+=n
                sources[uid]=dict(dataset=str(root),episode_index=ei,frames=n,source_manifest_sha256=pub.manifest_digest,
                                  labels_dataset=str(labels_root),labels_manifest_sha256=labels.manifest_digest,
                                  video_references={k:info['video_path'].format(episode_chunk=ei//1000,episode_index=ei,video_key=k)
                                                    for k,v in info['features'].items() if v['dtype']=='video'})
            if digest(root/'checksums.sha256')!=pub.manifest_digest or digest(labels_root/'checksums.sha256')!=labels.manifest_digest:
                raise ValueError('Published data changed')
    finally:
        if writer:writer.close()
    if not sources or snapshot(source)!=before:raise ValueError('No input or source changed')
    summary=dict(recordings=len(sources),frames=frames,evaluation_mode='full_episode',source_tree_unchanged=True)
    write_json(stage/'meta/info.json',dict(schema='recap-full-view-v1',summary=summary,source_root=str(source),fps=30))
    write_json(stage/'meta/generation.json',dict(**generation,labels=label_configuration(c)))
    write_json(stage/'lineage/source_mapping.json',dict(episodes=sources))
    write_json(stage/'lineage/source_snapshot.json',dict(root=str(source),before=before,after=snapshot(source),unchanged=True))
    files=[dict(path=str(p.relative_to(stage)),size=p.stat().st_size,sha256=digest(p)) for p in sorted(stage.rglob('*')) if p.is_file()]
    write_json(stage/'manifest.json',dict(files=files,generation=generation));write_json(stage/'_SUCCESS',dict(manifest_sha256=digest(stage/'manifest.json'),source_tree_unchanged=True))
    out.parent.mkdir(parents=True,exist_ok=True);stage.rename(out)
    return dict(status='PASSED',output=str(out),summary=summary)


def generate(config, code_version):
    # Serialize version allocation and publication across existing Worker jobs.
    import fcntl
    root=Path(validate(config)['output_root']);root.mkdir(parents=True,exist_ok=True)
    with (root/'.generation.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _generate(config,code_version)


def _generate(config, code_version):
    from .export import build
    job=plan(config,code_version);out=Path(job['output'])
    if out.exists():return dict(status='REUSED',output=str(out),check=check_view(out),generation_id=job['generation_id'])
    if job['config']['mode']=='full_episode':result=build_full(job)
    else:
        with gzip.open(job['config']['native_catalog'],'rt') as f:catalog=json.load(f)
        if any(r.get('follow_trim_s')!=0.3 for r in catalog['records']):
            raise ValueError('当前Local模式要求来源保持已有0.3秒人工跟随起始裁剪')
        del catalog
        from .lerobot_export import materialize
        import shutil
        sidecar=out.with_name('.'+out.name+'-labels-'+uuid.uuid4().hex)
        build(job['config']['source_root'],job['config']['native_catalog'],sidecar,
              horizon=job['config']['horizon'],generation=job)
        result=materialize(sidecar,out)
        shutil.rmtree(sidecar)
    result.update(check=check_view(out),generation_id=job['generation_id'])
    return result
