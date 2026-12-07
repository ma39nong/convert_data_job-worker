"""GUI native conversion: original recorder audit, export, codec audit, native audit.

Each recording stays a self-contained native dataset. Batches collect verified
datasets instead of applying the legacy 30 Hz merge to asynchronous payloads.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
from .input_policy import admission_file, verify_admission, folder_group, required_training_streams

import yaml

from .verification_cache import verified
from .common import digest,write_json
from .conformance import TOOLS,recording_context
from .native import export


def audit_env():
    from .config import ROOT
    site=Path(os.environ.get('DAGGER_AUDIT_SITE',str(ROOT/'runtime/site-packages')))
    paths=[str(Path(__file__).resolve().parents[2])]
    if (site/'av').is_dir():paths.insert(0,str(site))
    return {**os.environ,'PYTHONPATH':os.pathsep.join(paths),'OPENBLAS_NUM_THREADS':'1',
            'OMP_NUM_THREADS':'1','PYTHONDONTWRITEBYTECODE':'1'}


def run(command,log):
    with Path(log).open('w') as stream:
        result=subprocess.run([sys.executable,'-B',*map(str,command)],env=audit_env(),
                              stdout=stream,stderr=subprocess.STDOUT)
    return result.returncode


def recorder_inputs(source,out):
    source=Path(source).resolve();info=json.loads((source/'episode.json').read_text())
    recorder=deepcopy(info.get('recorder',{}));files=[]
    for key in ('devices_ref','config_ref'):
        ref=info.get('assets',{}).get(key,{})
        if not ref.get('path'):continue
        path=(source/ref['path']).resolve()
        for file in ([path] if path.is_file() else sorted(path.rglob('*'))):
            if file.is_file():files.append(dict(path=os.path.relpath(file,source),sha256=digest(file)))
    target=dict(spec={'document':'数据格式要求','version':'2.0'},
        target=dict(recorder=recorder,encoder={},config_files=files),
        required_scenarios=['S1'],optional_scenarios=['S2','S3','S4'],waivers=[],
        depth_policy={'decode_stride':1},event_types={
            'clock':['clock'],'forced_keyframe':['forced_idr'],'interrupted':['interrupted'],
            'recovery':['recovery'],'unavailable':['unavailable']},
        encoding_policy=dict(role_crf=dict(head=18,interaction=18,wrist_left=16,wrist_right=16),
            fallback_crf=20,expected_psy_rd='1.00:0.00',approved_aux={},color_aliases={},preset_fingerprint={}))
    # Source-reported identity is a comparison basis, not a fabricated approval.
    write_json(out/'recorder-target.json',target)
    write_json(out/'recorder-runs.json',dict(runs=[dict(run_id=info['episode_uid'],scenario='S1',
        episode_dir=str(source),**recording_context(source))]))


def checksums(root):
    root=Path(root);file=root/'checksums.sha256'
    paths=[p for p in sorted(root.rglob('*')) if p.is_file() and p!=file]
    file.write_text(''.join(digest(p)+'  '+p.relative_to(root).as_posix()+'\n' for p in paths))


def verify_tree(root):
    root=Path(root).resolve();listed=[]
    for line in (root/'checksums.sha256').read_text().splitlines():
        sha,name=line.split('  ',1);p=(root/name).resolve()
        if not p.is_relative_to(root) or digest(p)!=sha:raise ValueError('原生成品校验和不匹配：'+name)
        listed.append(name)
    actual={p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p!=root/'checksums.sha256'}
    if len(listed)!=len(set(listed)) or set(listed)!=actual:raise ValueError('原生成品文件清单不完整')


@verified('dagger-native-v1')
def verify(root):
    root=Path(root);verify_tree(root)
    if (root/'native_collection.json').is_file():
        collection=json.loads((root/'native_collection.json').read_text())
        uids=set();frames=0
        for member in collection['members']:
            path=(root/member['path']).resolve()
            if not path.is_relative_to(root.resolve()):raise ValueError('原生批次成员路径无效')
            result=verify(path);entry=json.loads((path/'native_bundle.json').read_text())
            if uids.intersection(entry['source_uids']) or member['dataset_fingerprint']!=entry['dataset_fingerprint']:
                raise ValueError('原生批次来源重复或指纹不匹配')
            uids.update(entry['source_uids']);frames+=result['frames']
        if len(uids)!=collection['source_count'] or frames!=collection['frames']:raise ValueError('原生批次计数不一致')
        return dict(status='PASSED',episodes=collection['source_count'],frames=collection['frames'],
                    output_profile='native_indexed_v2',scope='verified_native_collection')
    entry=json.loads((root/'native_bundle.json').read_text())
    package=root/'dataset';manifest=package/'meta/platform_manifest.json'
    report=json.loads((root/'audit/compat-final.json').read_text())
    proof=json.loads((root/'audit/compat-final.provenance.json').read_text())
    if (report.get('result')!='pass' or report.get('validator_variant')!='convest_native_compat_v1'
            or report.get('unmodified_upstream') is not False
            or proof['report_sha256']!=digest(root/'audit/compat-final.json')
            or proof['input_manifest_sha256']!=digest(manifest)
            or proof['dataset_fingerprint']!=entry['dataset_fingerprint']
            or entry['dataset_fingerprint']!=json.loads(manifest.read_text())['dataset_fingerprint']):
        raise ValueError('原生核验证据与成品不匹配')
    files=json.loads(manifest.read_text())['files'];listed=[]
    for file in files:
        path=(package/file['path']).resolve()
        if not path.is_relative_to(package.resolve()) or path.stat().st_size!=file['size'] or digest(path)!=file['sha256']:
            raise ValueError('原生平台清单与载荷不匹配')
        listed.append(file['path'])
    actual={p.relative_to(package).as_posix() for p in package.rglob('*') if p.is_file() and p not in (manifest,package/'_SUCCESS')}
    if len(set(listed))!=len(listed) or set(listed)!=actual:raise ValueError('原生平台文件清单不完整')
    lineage=json.loads((package/'processing/source_lineage.json').read_text())
    source_ids={str(Path(r['source']).resolve()):r['source_episode_uid'] for r in lineage};covered=set()
    recorder_status='PASSED'
    for file in entry['recorder_reports']:
        raw=json.loads((root/file).read_text())
        admission=root/Path(file).with_name('dagger-admission.json')
        if admission.is_file():
            accepted=json.loads(admission.read_text())
            runs=raw.get('runs',[])
            if len(runs)!=1:raise ValueError('DAgger 准入报告必须绑定单条原包')
            matching=[r for r in lineage if str(Path(r['source']).resolve())==str(Path(runs[0]['episode_dir']).resolve())]
            if len(matching)!=1:raise ValueError('DAgger 准入报告与原包来源不一致')
            if accepted.get('admission_profile','recorder_complete_v1')!=json.loads((root/'load_plan.json').read_text()).get('admission_profile','recorder_complete_v1'):
                raise ValueError('DAgger准入配置与导出计划不一致')
            verify_admission(accepted,root/file,matching[0]['episode'],
                             json.loads((root/'load_plan.json').read_text()).get('effective_group'))
            if raw['verdict']['result']!='certified':recorder_status='NOT_CERTIFIED_DAGGER_ADMITTED'
        else:
            if raw.get('verdict',{}).get('result')!='certified' or raw.get('partial_run'):
                raise ValueError('原包录制端完整核验未通过')
            counted=[r for r in raw.get('results',[]) if r.get('counts_toward_verdict')]
            if not counted or any(r['status']!='pass' for r in counted):raise ValueError('录制端核验报告结论不一致')
        covered.update(source_ids[str(Path(r['episode_dir']).resolve())] for r in raw['runs']
                       if str(Path(r['episode_dir']).resolve()) in source_ids)
    if covered!=set(entry['source_uids']):raise ValueError('录制端核验报告与成品来源不匹配')
    if not (package/'_SUCCESS').is_file():raise ValueError('原生转换尚未完成')
    info=json.loads((package/'meta/info.json').read_text())
    return dict(status='PASSED',episodes=len(entry['source_uids']),frames=info['total_frames'],
                output_profile='native_indexed_v2',scope='compatibility_audit',counts=report['counts'],recorder_conformance=recorder_status)


def finish_envelope(root,load_plan):
    root=Path(root);package=root/'dataset'
    manifest=json.loads((package/'meta/platform_manifest.json').read_text())
    index=json.loads((package/'meta/platform_index.json').read_text())
    write_json(root/'load_plan.json',load_plan)
    raw_reports=[p.relative_to(root).as_posix() for p in sorted((root/'audit/recorder').rglob('report.json'))]
    if not raw_reports:raise ValueError('缺少录制端核验报告')
    write_json(root/'native_bundle.json',dict(schema_version=1,output_profile='native_indexed_v2',
        source_uids=sorted({s['source_episode_uid'] for s in index['sources']}),
        dataset_fingerprint=manifest['dataset_fingerprint'],validator_variant='convest_native_compat_v1',recorder_reports=raw_reports))
    write_json(package/'_SUCCESS',dict(dataset_fingerprint=manifest['dataset_fingerprint'],
        validator_variant='convest_native_compat_v1',report_sha256=digest(root/'audit/compat-final.json')))
    checksums(root);verify(root)


def build(source,output,cfg,*,purposes,guard,progress,roi=None):
    source=Path(source).resolve();output=Path(output)
    if output.exists():verify(output);return output
    temporary=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial')
    audit=temporary/'audit';audit.mkdir(parents=True)
    guard();recorder_inputs(source,audit);progress('recorder_check')
    code=run([TOOLS/'recorder-conformance/scripts/run_checks.py','check','--target',audit/'recorder-target.json',
              '--runs',audit/'recorder-runs.json','--out',audit/'recorder'],audit/'recorder.log')
    if code not in (0,1):raise ValueError('录制端核验未完成，原包保留；报告：'+str(audit/'recorder'))
    write_json(audit/'recorder/dagger-admission.json',admission_file(audit/'recorder/report.json',source,
               profile=cfg.get('admission_profile','recorder_complete_v1')))
    required_training_streams(source)
    progress('native_export');export([source],temporary/'dataset',dagger_policy=True);guard()
    package=temporary/'dataset'
    write_json(audit/'codec-binding.json',dict(package=str(package.resolve()),manifest_sha256=digest(package/'meta/platform_manifest.json')))
    progress('native_codec_audit')
    code=run([TOOLS/'lerobot-conformance/scripts/check_lerobot.py',package,'--profile','native_indexed_v2',
              '--phase','staging','--archive',source,'--report',audit/'upstream.json'],audit/'upstream.log')
    if code not in (0,1,2) or not (audit/'upstream.json').is_file():raise ValueError('原生视频核验未完成：'+str(audit))
    progress('native_audit')
    code=run(['-m','convest.dagger.native_audit',package,'--codec-report',audit/'upstream.json',
              '--codec-binding',audit/'codec-binding.json','--archive',source,'--report',audit/'compat-final.json'],audit/'compat.log')
    if code:raise ValueError('原生成品核验未通过，原包保留；报告：'+str(audit/'compat-final.json'))
    guard()
    plan=dict(purposes=purposes,admission_profile=cfg.get('admission_profile','recorder_complete_v1'),effective_group=folder_group(source),image_mode=cfg['image_mode'],prompt_mode=cfg['prompt_mode'],
              follow_trim_s=cfg['follow_trim_s'],pre_takeover_s=cfg['pre_takeover_s'],
              fps=30,clean_idle=True,roi=roi or cfg['roi'])
    if cfg.get('prompt_templates') is not None:plan['prompt_templates']=cfg['prompt_templates']
    if cfg.get('reason_stage_map') is not None:plan['reason_stage_map']=cfg['reason_stage_map']
    if cfg['image_mode']=='four':
        from .resources import for_episode
        from .config import ROOT
        info=json.loads((source/'episode.json').read_text())
        try:
            plan['roi']=for_episode(info,plan['roi'],cache_root=ROOT)
            norm=Path(plan['roi']['norm_stats'])
            if norm.is_file():
                dest=temporary/'load_assets/norm_stats.json';dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(norm,dest);plan['norm_stats_ref']='load_assets/norm_stats.json'
        except (ValueError,KeyError,FileNotFoundError):
            # Native storage and its audit do not run ROI. Keep the requested
            # view for the loader, which reports unavailable runtime resources.
            plan['roi_resources']='configure_at_load_time'
    finish_envelope(temporary,plan)
    output.parent.mkdir(parents=True,exist_ok=True);temporary.rename(output)
    return output


def collect(packages,output,*,batch_id,group):
    output=Path(output)
    if not packages:raise ValueError('不能封装空原生批次')
    if output.exists():
        verify(output)
        old=json.loads((output/'native_collection.json').read_text())
        expected=[json.loads((Path(p)/'native_bundle.json').read_text())['dataset_fingerprint'] for p in packages]
        if [r['dataset_fingerprint'] for r in old['members']]!=expected:raise ValueError('已有原生批次来源不同，不能覆盖')
        return output
    temporary=output.with_name('.'+output.name+'-'+uuid.uuid4().hex+'.partial');temporary.mkdir(parents=True)
    members=[];frames=0;uids=set()
    for i,source in enumerate(packages):
        source=Path(source);result=verify(source);entry=json.loads((source/'native_bundle.json').read_text())
        if uids.intersection(entry['source_uids']):raise ValueError('同一录制不能重复封入原生批次')
        uids.update(entry['source_uids']);frames+=result['frames'];relative=f'episodes/{i:06d}'
        # Independent copies: later changes to a staging source cannot change a batch.
        shutil.copytree(source,temporary/relative)
        members.append(dict(path=relative,source_uids=entry['source_uids'],dataset_fingerprint=entry['dataset_fingerprint']))
    write_json(temporary/'native_collection.json',dict(schema_version=1,output_profile='native_indexed_v2',
        batch_id=batch_id,group=group,source_count=len(uids),frames=frames,members=members,
        layout='independently_verified_native_datasets',purposes='per_member_load_plan'))
    checksums(temporary);verify(temporary);output.parent.mkdir(parents=True,exist_ok=True);temporary.rename(output)
    return output
