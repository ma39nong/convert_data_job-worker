"""Local learned fine proposals, constrained by human coarse ranges.

A source-specific experimental detector, not evidence of semantic success.
Runtime loads only SHA-verified numeric arrays (never pickle or external code).
"""
import copy
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import av
import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.signal import find_peaks

from .core import atomic_json, sha, validate_segments, values
from .fine_cycles import POLICY, binding, binding_matches, reviewed_coarse, validate_alignment
from .vocabulary import FINE_CYCLE_PROFILE

METHOD='qwen-local-learned-release-trial-v1'

class PortableForest:
    def __init__(self,record):
        path=Path(record['path'])
        if sha(path)!=record['sha256']:raise ValueError('本地模型SHA不一致')
        with np.load(path,allow_pickle=False) as data:
            count=int(data['trees'][0]);self.trees=[]
            if not 1<=count<=1000:raise ValueError('本地模型树数量无效')
            for i in range(count):
                a=[data[f'{i}_{key}'].copy() for key in ('left','right','feature','threshold','positive')]
                size=len(a[0])
                if any(v.ndim!=1 or len(v)!=size for v in a) or not np.isfinite(a[4]).all() or np.any((a[4]<0)|(a[4]>1)):
                    raise ValueError('本地模型格式无效')
                nonleaf=a[0]>=0
                if np.any(a[0][nonleaf]>=size) or np.any(a[1][nonleaf]<0) or np.any(a[1][nonleaf]>=size):raise ValueError('本地模型节点无效')
                self.trees.append(a)

    def predict(self,X):
        if X.ndim!=2 or not np.isfinite(X).all():raise ValueError('本地模型输入无效')
        result=np.zeros(len(X),dtype=np.float64);rows=np.arange(len(X))
        for left,right,feature,threshold,positive in self.trees:
            nodes=np.zeros(len(X),dtype=np.int64)
            for _ in range(len(left)+1):
                live=left[nodes]>=0
                if not live.any():break
                r=rows[live];n=nodes[live];f=feature[n]
                if np.any((f<0)|(f>=X.shape[1])):raise ValueError('本地模型特征超出范围')
                nodes[live]=np.where(X[r,f]<=threshold[n],left[n],right[n])
            else:raise ValueError('本地模型节点循环')
            result+=positive[nodes]
        return result/len(self.trees)


VERSIONS={'fine-learned-source-frames-v1','fine-learned-source-frames-v2'}
SCENE_NOTE='结构兼容；相机安装位置、左右手视角或场景改变时仍需试标复核，结构检查不代表精度验证。'


def model_directory(output):
    return Path(os.environ.get('SUBTASKS_FINE_MODEL_DIR') or Path(output)/'fine-learned-models').expanduser().resolve()


def selected_state_names(info):
    names=info.get('features',{}).get('observation.state',{}).get('names',[])
    return [n for n in names if n.endswith('.position') and ('fr3_joint' in n or n.startswith('left_'))]


def compatibility_profile(info):
    cameras={k:{'dtype':v['dtype'],'shape':v.get('shape'),'fps':v.get('info',{}).get('video.fps')}
             for k,v in info.get('features',{}).items() if v.get('dtype')=='video'}
    if not info.get('robot_type') or not selected_state_names(info) or not cameras:
        raise ValueError('参考包缺少机器人、关节或视频定义')
    return {'workflow':'without_return','codebase_version':info.get('codebase_version'),
            'robot_type':info['robot_type'],'fps':info['fps'],
            'state_names':selected_state_names(info),'cameras':cameras}


def _read_manifest(output):
    directory=model_directory(output);path=directory/'current.json'
    manifest=json.loads(path.read_text())
    if manifest.get('version') not in VERSIONS or manifest.get('step')!=3 or manifest.get('fps')!=30.:
        raise ValueError('本地学习模型版本不兼容')
    for record in manifest['forests']:
        old=Path(record['path'])
        # v1 absolute paths can migrate with their files; v2 is always bundle-relative.
        if manifest['version'].endswith('v2') and old.is_absolute():raise ValueError('可迁移模型不能引用绝对路径')
        candidate=directory/(old.name if old.is_absolute() else old)
        candidate=candidate.resolve()
        if not candidate.is_relative_to(directory):raise ValueError('模型文件必须位于模型包目录内')
        if not candidate.is_file():raise ValueError('本地学习模型文件缺失：'+candidate.name)
        record['path']=str(candidate)
    return manifest,sha(path)


def load_models(output):
    try:
        manifest,key=_read_manifest(output)
        if not manifest['forests']:raise ValueError('缺少数值模型')
        return manifest,[PortableForest(r) for r in manifest['forests']],key
    except (OSError,ValueError,KeyError,TypeError) as exc:
        raise ValueError('本地学习模型不可用：'+str(exc)) from exc


def model_scope(output):
    """Capability metadata only; SHA and numeric arrays are validated before processing."""
    try:return _read_manifest(output)
    except (OSError,ValueError,KeyError,TypeError) as exc:
        return {'unavailable_reason':'本地学习模型不可用：'+str(exc)},None


def compatibility(entry,manifest):
    if manifest.get('unavailable_reason'):return False,manifest['unavailable_reason']
    if not manifest:return False,'未配置本地学习模型；请安装可迁移模型包'
    if entry.get('fps')!=manifest.get('fps'):return False,'帧率与本地模型不一致'
    profile=manifest.get('compatibility')
    if not profile:
        roots={manifest.get('dataset'),*manifest.get('compatible_datasets',[])}
        if entry.get('dataset') in roots:return True,'旧版模型仅适用于已登记目录；建议导出可迁移模型包'
        return False,'旧版模型绑定本机目录；请先导出可迁移模型包'
    from .workflow import workflow_group,entry_source_path
    if workflow_group(entry_source_path(entry))!=profile.get('workflow'):return False,'任务类型与本地模型不一致'
    try:
        info=json.loads((Path(entry['dataset'])/'meta/info.json').read_text())
        actual=compatibility_profile(info)
    except (OSError,ValueError,KeyError,TypeError) as exc:return False,'无法检查数据结构：'+str(exc)
    for key,title in [('robot_type','机器人类型'),('codebase_version','LeRobot版本'),('fps','帧率'),('state_names','关节名称及顺序'),('cameras','相机名称、尺寸或帧率')]:
        if actual.get(key)!=profile.get(key):return False,title+'与本地模型不一致'
    if actual['state_names']!=manifest.get('state_names'):return False,'模型关节特征定义不一致'
    if manifest.get('camera') not in actual['cameras']:return False,'缺少模型所需左腕相机'
    return True,SCENE_NOTE


def supports(entry,manifest):
    return compatibility(entry,manifest)[0]


def export_bundle(output,destination,reference):
    """Explicit portable export: numeric models and manifest only, no videos or secrets."""
    import shutil
    manifest,forests,key=load_models(output)
    reference=Path(reference).resolve();info=json.loads((reference/'meta/info.json').read_text())
    profile=compatibility_profile(info)
    from .workflow import entry_source_path,workflow_group
    if workflow_group(entry_source_path({'dataset':str(reference)}))!='without_return':raise ValueError('参考包必须是无放回采摘任务')
    if profile['state_names']!=manifest['state_names'] or profile['fps']!=manifest['fps'] or manifest['camera'] not in profile['cameras']:
        raise ValueError('参考数据与模型输入不一致')
    target=Path(destination).expanduser().resolve()
    if target.exists():raise ValueError('目标模型包目录已存在，请使用新目录')
    target.parent.mkdir(parents=True,exist_ok=True)
    temp=target.with_name('.'+target.name+'-'+uuid.uuid4().hex);temp.mkdir()
    try:
        portable={k:v for k,v in manifest.items() if k not in {'dataset','compatible_datasets','forests'}}
        portable.update(version='fine-learned-source-frames-v2',compatibility=profile,
                        source_manifest_sha256=key,compatibility_note=SCENE_NOTE,forests=[])
        for i,record in enumerate(manifest['forests']):
            name=f'forest-{i}.npz';shutil.copyfile(record['path'],temp/name)
            if sha(temp/name)!=record['sha256']:raise ValueError('导出模型SHA校验失败')
            portable['forests'].append({**record,'path':name})
        atomic_json(temp/'current.json',portable)
        temp.rename(target)
    finally:
        if temp.exists():shutil.rmtree(temp)
    return {'directory':str(target),'forests':len(forests),'manifest_sha256':sha(target/'current.json')}


def features(ep,output,source,manifest):
    ok,reason=compatibility({'dataset':str(ep.root),'fps':ep.fps},manifest)
    if not ok:raise ValueError(reason)
    names=ep.info['features'].get('observation.state',{}).get('names',[])
    selected=selected_state_names(ep.info)
    if selected!=manifest['state_names']:raise ValueError('关节特征定义与本地模型不同')
    key=hashlib.sha256(json.dumps({'source':source,'feature_version':manifest['version']},sort_keys=True).encode()).hexdigest()
    path=Path(output)/'fine-learned-features'/(key+'.npz')
    if path.exists():
        with np.load(path,allow_pickle=False) as data:frames,X=data['frames'].copy(),data['X'].copy()
    else:
        ep.validate_media(Path(output),source)
        q=values(ep.table,'observation.state')[:,[names.index(n) for n in selected]]
        frames=np.arange(0,ep.length,3);colors=[]
        with av.open(str(ep.cameras[manifest['camera']])) as video:
            for n,frame in enumerate(video.decode(video=0)):
                if n%3:continue
                if frame.time is None or abs(float(frame.time)*ep.fps-n)>.51:raise ValueError('腕部视频源帧时间轴不一致')
                rgb=frame.reformat(width=96,height=72,format='rgb24').to_ndarray().astype(np.float32);r,g,b=rgb.transpose(2,0,1)
                red=(r>80)&(r>1.4*g)&(r>1.35*b)
                white=(np.min(rgb,axis=2)>140)&(np.max(rgb,axis=2)-np.min(rgb,axis=2)<50)
                colors.append(np.r_[red.reshape(6,12,8,12).mean((1,3)).ravel(),white.reshape(6,12,8,12).mean((1,3)).ravel()])
        colors=np.asarray(colors,dtype=np.float32)
        if len(colors)!=len(frames):raise ValueError('腕部视频帧数不足')
        parts=[q[frames]]
        for d in (-60,-30,-15,15,30,60):parts.append(q[np.clip(frames+d,0,ep.length-1)]-q[frames])
        for d in (-3,0,3):parts.append(colors[np.clip(np.arange(len(frames))+d,0,len(frames)-1)])
        X=np.concatenate(parts,axis=1).astype(np.float32)
        path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_name('.'+uuid.uuid4().hex+'.npz')
        try:np.savez_compressed(temp,frames=frames,X=X);os.replace(temp,path)
        finally:temp.unlink(missing_ok=True)
    if X.shape!=(len(frames),manifest['feature_count']) or not np.isfinite(X).all() or not np.array_equal(frames,np.arange(0,ep.length,3)):
        raise ValueError('本地学习特征缓存无效')
    return frames,X


def candidates(probability,frames,parent,manifest):
    mask=(frames>=parent['start_frame'])&(frames<parent['end_frame']);f=frames[mask];p=gaussian_filter1d(probability[mask],1)
    indices=find_peaks(p,height=manifest['threshold'],distance=20,prominence=.05)[0]
    # Same prototype: quantized source peak +3, initial margin +6, final checked margin +6.
    result=[int(f[i]+3+manifest['right_offset_frames']) for i in indices if f[i]+3+manifest['right_offset_frames']<parent['end_frame']]
    return result


def predict_rounds(ep,coarse,manifest,forests,frames,X):
    probabilities=[forest.predict(X) for forest in forests];rounds=[]
    for phase,parent in enumerate(coarse['segments'],1):
        if parent['label']!='harvest':continue
        cuts=candidates(probabilities[0],frames,parent,manifest)
        folds=[candidates(p,frames,parent,manifest) for p in probabilities[1:]]
        rounds.append({'phase':phase,'coarse_range':[parent['start_frame'],parent['end_frame']],
            'cuts':cuts,'candidate_cycles':len(cuts)+1,'fold_predictions':folds,
            'same_count_votes':sum(len(v)==len(cuts) for v in folds),
            'boundary_votes':[sum(any(abs(c-d)<=15 for d in v) for v in folds) for c in cuts]})
    return rounds


def process_one(ws,id_,manifest,forests,model_key):
    from .quarantine import assert_included
    with ws.lock,ws.store.lock:
        assert_included(ws,id_);ep=ws.store.episode(id_);current=ws.store.load(ep);stage=ws.stages(ep,current)['fine']
        if stage.get('saved_at') or current.get('status')=='reviewed':return {'id':id_,'state':'preserved','reason':'人工保存结果跳过'}
        coarse=reviewed_coarse(ws,ep);snapshot=binding(coarse);source=ep.identity()
        proposal_path=ws.root/'fine-proposals'/(id_+'.json');raw=proposal_path.read_bytes() if proposal_path.exists() else None
        old=json.loads(raw) if raw else None
        if old and old['source']==source and binding_matches(coarse,old.get('coarse_binding',{})) and old['base_annotation_revision']==current['revision']:
            learned=old.get('provenance',{}).get('local_learning',{})
            if old.get('provenance',{}).get('request_policy')==METHOD and (learned.get('model_manifest_sha256')==model_key or learned.get('model_sha256')==manifest.get('legacy_model_sha256')):
                return {'id':id_,'state':'already_ready','reason':'同源当前本地模型已生成，跳过重复处理'}
    frames,X=features(ep,ws.store.output,source,manifest);rounds=predict_rounds(ep,coarse,manifest,forests,frames,X)
    rows=[];notes=['Qwen旧稿保留历史。当前细分由本地学习模型提出，使用已审核0–24的关节与左腕画面，不重新调用模型API。',
        '留出5条/10轮：7轮数量与人工一致，仍存在漏分和多分；候选周期不代表成功入盘计数，需人工审核。']
    risks=[]
    if str(ep.root)!=manifest.get('dataset'):
        notes.append(SCENE_NOTE)
    for phase,parent in enumerate(coarse['segments'],1):
        if parent['label']!='harvest':rows.append({**parent,'reviewed':False});continue
        r=next(r for r in rounds if r['phase']==phase);points=[parent['start_frame'],*r['cuts'],parent['end_frame']]
        for a,b in zip(points,points[1:]):rows.append({'start_frame':a,'end_frame':b,'label':'harvest','reviewed':False})
        if not r['cuts']:risks.append(f'第{phase}粗阶段未检出内部界点，保留整轮一个候选周期，请重点复核漏分。')
        if r['same_count_votes']<len(forests)-1:risks.append(f'第{phase}粗阶段分段数量仅{r["same_count_votes"]}/{len(forests)-1}个留组模型一致。')
        for cut,votes in zip(r['cuts'],r['boundary_votes']):
            if votes<len(forests)-1:risks.append(f'第{phase}粗阶段{cut}帧候选仅{votes}/{len(forests)-1}个留组模型支持。')
        notes.append(f'第{phase}粗阶段候选{r["candidate_cycles"]}个周期，界点：'+', '.join(f'{x}帧/{x/ep.fps:.2f}秒' for x in r['cuts'])+'；粗首末范围未改。')
    notes.extend(risks);rows=validate_segments(rows,ep.length,ep.fps);validate_alignment(rows,coarse)
    provenance={'provider':'qwen','refinement_provider':'local-learned','policy':POLICY,'request_policy':METHOD,'network_requests':0,
        'local_learning':{'model_manifest_sha256':model_key,'validation':manifest['validation'],'rounds':rounds,'right_offset_frames':manifest['right_offset_frames'],'reference_sha256':manifest['references_sha256'],'risk_notes':risks},
        'model_analysis':{'method':'qwen_original_plus_local_learned_event_candidates','review_notes':notes}}
    if old:provenance['original_qwen_provenance']=old['provenance']
    counts=[r['candidate_cycles'] for r in rounds]
    warning=f'本地学习校准草稿：两轮候选周期数{counts[0]}、{counts[1]}；固定粗范围，内部投放候选向右保留余量；仍需看片审核。'
    if risks:warning+=f' 有{len(risks)}项模型分歧或漏分提示，见分析说明。'
    with ws.lock,ws.store.lock:
        assert_included(ws,id_)
        if ws.stage_path(id_,'fine').exists():return {'id':id_,'state':'preserved','reason':'处理期间人工已保存'}
        fresh=ws.store.load(ep)
        if fresh['source']!=current['source'] or fresh['revision']!=current['revision'] or ep.identity()!=source or not binding_matches(ws.stages(ep)['coarse'],snapshot):
            raise ValueError('处理期间来源或粗阶段变化，未覆盖')
        if (proposal_path.read_bytes() if proposal_path.exists() else None)!=raw:raise ValueError('处理期间细草稿变化，未覆盖')
        if raw:
            history=ws.root/'fine-proposal-history'/id_/('before-learned-bulk-'+hashlib.sha256(raw).hexdigest()+'.json');history.parent.mkdir(parents=True,exist_ok=True)
            if history.exists():
                if history.read_bytes()!=raw:raise ValueError('细草稿历史不一致')
            else:
                temp=history.with_name('.'+uuid.uuid4().hex)
                try:
                    with temp.open('wb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
                    os.replace(temp,history)
                finally:temp.unlink(missing_ok=True)
        proposal={'source':source,'base_annotation_revision':current['revision'],'fine_profile':FINE_CYCLE_PROFILE,'coarse_binding':snapshot,'segments':rows,'provenance':provenance,'warning':warning,'created_at':time.time()}
        atomic_json(proposal_path,proposal);ws.queue[id_]={'state':'ready','mode':'fine'};ws._checkpoint()
    return {'id':id_,'state':'ready','episode_index':ep.index,'rounds':rounds,'risk_notes':risks,'network_requests':0}



def process_qwen(ws,ep,current,*,retry_namespace=None,allow_network=True,strategy='calibrated'):
    """Explicit reference bootstrap or calibrated processing; preserve saved layers."""
    from . import fine_cycles
    if strategy not in {'reference','calibrated'}:raise ValueError('未知细标注用途')
    if strategy=='reference':
        return fine_cycles.process(ws,ep,current,retry_namespace=retry_namespace,allow_network=allow_network)
    with ws.lock,ws.store.lock:
        if ws.stages(ep,current)['fine'].get('saved_at') or current.get('status')=='reviewed':return 'preserved'
        coarse=reviewed_coarse(ws,ep)
        path=ws.root/'fine-proposals'/(ep.id+'.json')
        old=json.loads(path.read_text()) if path.exists() else None
        reusable=bool(old and old['source']==ep.identity() and old['base_annotation_revision']==current['revision']
                      and binding_matches(coarse,old.get('coarse_binding',{}))
                      and old.get('provenance',{}).get('request_policy') in {METHOD,fine_cycles.REQUEST_POLICY})
    manifest,forests,key=load_models(ws.store.output)
    ok,reason=compatibility(ws.store.entries[ep.id],manifest)
    if not ok:raise ValueError(reason)
    if not reusable:fine_cycles.process(ws,ep,current,retry_namespace=retry_namespace,allow_network=allow_network)
    result=process_one(ws,ep.id,manifest,forests,key)
    return 'preserved' if result['state'] in {'preserved','already_ready'} else result['state']

def run_batch(ws,ids,progress=None):
    manifest,forests,key=load_models(ws.store.output);batch_id=uuid.uuid4().hex
    path=ws.root/'fine-learned-batches'/(batch_id+'.json');batch={'id':batch_id,'order':ids,'state':'running','results':{},'created_at':time.time(),'model_manifest_sha256':key}
    atomic_json(path,batch)
    for retry in (False,True):
        pending=[i for i in ids if i not in batch['results'] or retry and batch['results'][i]['state']=='failed'] if retry else ids
        for id_ in pending:
            try:result=process_one(ws,id_,manifest,forests,key)
            except Exception as exc:result={'id':id_,'state':'failed','error':str(exc)}
            prior=batch['results'].get(id_,{}).get('attempts',[]);batch['results'][id_]={**result,'attempts':prior+[{'retry':retry,'state':result['state'],'error':result.get('error')}]}
            batch['current_id']=id_;batch['updated_at']=time.time();atomic_json(path,batch)
            if progress:progress(len(batch['results']),len(ids))
    batch.update(state='completed',current_id=None,finished_at=time.time());atomic_json(path,batch)
    return {'batch_id':batch_id,'episodes':list(batch['results'].values()),'network_requests':0,'calibrated':sum(r['state']=='ready' for r in batch['results'].values()),'preserved':sum(r['state'] in {'preserved','already_ready'} for r in batch['results'].values()),'failed':sum(r['state']=='failed' for r in batch['results'].values())}


def main():
    import argparse
    parser=argparse.ArgumentParser(description='导出可迁移的细阶段本地学习模型包（不含数据或凭据）')
    parser.add_argument('--output',required=True,help='原审核工作区')
    parser.add_argument('--destination',required=True,help='新模型包目录')
    parser.add_argument('--reference',required=True,help='与模型匹配的无放回LeRobot参考包')
    args=parser.parse_args();print(json.dumps(export_bundle(args.output,args.destination,args.reference),ensure_ascii=False))


if __name__=='__main__':main()
