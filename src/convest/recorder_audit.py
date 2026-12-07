"""Run the supplied recorder checks with shared hashes/parsing, unchanged rules.

The received scripts stay byte-for-byte intact. This isolated execution adapter
records its code and optimization metrics beside the ordinary verdict report.
"""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from functools import lru_cache
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import sys


def ebsp_to_rbsp(data):
    return data.replace(b'\x00\x00\x03',b'\x00\x00')


def install(profile):
    from conformance import scan,h264,rvl
    from conformance.checks import depth
    from conformance.model import REGISTRY,failed,indeterminate,passed
    if profile=='dagger':
        from convest.dagger import verification_cache as cache
    else:
        from convest import verification_cache as cache
    import numpy as np
    metrics=Counter();before=dict(cache._METRICS)
    from conformance import util
    original_hash=util.sha256_file
    def shared_hash(path):
        metrics['hash_requests']+=1
        return cache.file_digest(path)
    for module in list(sys.modules.values()):
        if getattr(module,'__name__','').startswith('conformance.') and getattr(module,'sha256_file',None) is original_hash:
            module.sha256_file=shared_hash

    # Exact equivalent of the original byte loop; no parameter bits are skipped.
    h264.ebsp_to_rbsp=ebsp_to_rbsp
    for name in ('parse_sps','parse_pps_ids','parse_x264_sei'):
        original=getattr(h264,name)
        cached=lru_cache(maxsize=256)(original)
        def parse(data,_cached=cached,_name=name):
            previous=_cached.cache_info().hits
            result=deepcopy(_cached(data))
            metrics[_name+'_requests']+=1
            metrics[_name+'_hits']+=_cached.cache_info().hits-previous
            return result
        setattr(h264,name,parse)

    original_factory=scan.DecoderFactory
    @lru_cache(maxsize=128)
    def decoder(encoding,schema_encoding,name,data):
        from mcap.records import Schema
        metrics['schema_compilations']+=1
        return original_factory().decoder_for(encoding,Schema(id=1,encoding=schema_encoding,name=name,data=data))
    class SharedFactory:
        def decoder_for(self,encoding,schema):
            if schema is None:return original_factory().decoder_for(encoding,schema)
            metrics['schema_requests']+=1
            return decoder(encoding,schema.encoding,schema.name,bytes(schema.data))
    scan.DecoderFactory=SharedFactory

    active=[None];message=[None]
    original_parse=rvl.parse_payload;original_decode=rvl.decode_payload
    def once(function,kind,data):
        state=message[0]
        if state is None or state['data'] is not data:return function(data)
        if kind in state:
            metrics['rvl_'+kind+'_hits']+=1
            result,error=state[kind]
            if error:raise error
            return result
        try:result=function(data)
        except (ValueError,AttributeError) as exc:
            state[kind]=(None,exc);raise
        state[kind]=(result,None);return result
    rvl.parse_payload=lambda data:once(original_parse,'header',data)
    rvl.decode_payload=lambda data:once(original_decode,'decode',data)

    original_handle=scan._handle_decoded
    def handle(es,fs,info,key,ordinal,msg,obj,stride,ch_cfg,sink_for):
        previous=message[0]
        message[0]={'data':bytes(obj.data)} if info.kind=='rvl' else None
        try:
            original_handle(es,fs,info,key,ordinal,msg,obj,stride,ch_cfg,sink_for)
            context=active[0]
            if context is None or info.kind!='rvl':return
            ctx,summary=context
            if not summary['enabled']:return
            index=summary['index'][info.topic];summary['index'][info.topic]+=1
            sid=depth._sensor_id(info.topic)
            if not sid:return
            reference=Path(summary['root'])/sid/(str(index)+'.npy')
            if not reference.is_file():return
            try:
                ref=np.load(reference,allow_pickle=False)
                if ref.dtype!=np.uint16 or ref.ndim!=2:
                    summary['mismatches'].append(dict(topic=info.topic,frame=index,issue='参考帧须为二维 uint16'));return
            except (OSError,ValueError,EOFError) as exc:
                summary['mismatches'].append(dict(topic=info.topic,frame=index,issue=str(exc)));return
            try:_header,image=rvl.decode_payload(bytes(obj.data))
            except (ValueError,AttributeError) as exc:
                if len(summary['errors'])<10:summary['errors'].append(dict(topic=info.topic,frame=index,error=str(exc)))
                return
            summary['compared']+=1
            if ref.shape!=image.shape or int(np.count_nonzero(ref!=image))!=0:
                if len(summary['mismatches'])<10:summary['mismatches'].append(dict(topic=info.topic,frame=index,ref_shape=ref.shape,dec_shape=image.shape))
        finally:message[0]=previous
    scan._handle_decoded=handle
    original_scan=scan.scan_episode
    def scan_once(ctx):
        if 'scan' in ctx.cache:return original_scan(ctx)
        root=ctx.reference('depth_raw_dir')
        summary=dict(root=root,enabled=bool(root and Path(root).is_dir()),index=Counter(),compared=0,mismatches=[],errors=[])
        previous=active[0];active[0]=(ctx,summary)
        try:result=original_scan(ctx)
        finally:active[0]=previous
        ctx.cache['shared_depth_reference']=summary
        metrics['episode_scans']+=1
        return result
    for module in list(sys.modules.values()):
        if getattr(module,'__name__','').startswith('conformance.') and getattr(module,'scan_episode',None) is original_scan:
            module.scan_episode=scan_once

    original_spotcheck=depth.rvl_lossless_spotcheck
    def spotcheck(ctx):
        topics=depth._rvl_topics(ctx);es=scan_once(ctx);summary=ctx.cache.get('shared_depth_reference')
        # Malformed/truncated streams keep the original recovery/iteration path.
        if (not topics or not summary or not summary['enabled'] or not topics.issubset(es.topic_kind('rvl'))
                or any(f.error or f.chunk_crc_errors for f in es.files) or topics.intersection(es.decode_failures)):
            return original_spotcheck(ctx)
        metrics['depth_second_passes_avoided']+=1
        compared=summary['compared'];mismatches=summary['mismatches'];errors=summary['errors']
        if mismatches or errors:
            return failed('可选旁路深度抽检发现不一致或解码错误',compared=compared,mismatches=mismatches,decode_errors=errors)
        if compared==0:
            return indeterminate('指定了 depth_raw_dir 但未匹配到任何 <sensor_id>/<frame_index>.npy 抽检文件',depth_raw_dir=str(summary['root']))
        return passed(f'可选旁路抽检 {compared} 帧 RVL 与原始深度逐像素一致',compared=compared)
    REGISTRY['DP-002']=replace(REGISTRY['DP-002'],func=spotcheck)
    def measured():
        return {**metrics,**{'file_'+key:cache._METRICS[key]-before[key] for key in ('hash_reads','hash_hits')}}
    return measured


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache-profile',choices=('dagger','ordinary'),required=True)
    args,remaining=parser.parse_known_args()
    import convest
    scripts=Path(convest.__file__).resolve().parents[2]/'tools/conformance/recorder-conformance/scripts'
    sys.path.insert(0,str(scripts))
    namespace=runpy.run_path(str(scripts/'run_checks.py'),run_name='recorder_checks')
    measured=install(args.cache_profile)
    sys.argv=[str(scripts/'run_checks.py'),*remaining]
    code=namespace['main']()
    if '--out' in remaining:
        root=Path(remaining[remaining.index('--out')+1]);report=root/'report.json'
        if report.is_file():
            value=json.loads(report.read_text());value['execution_optimization']=dict(
                variant='shared-read-recorder-v1',decision_rules_changed=False,
                adapter_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                checker_sha256={p.relative_to(scripts).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(scripts.rglob('*.py'))},
                metrics=measured())
            temporary=report.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');temporary.replace(report)
    return code


if __name__=='__main__':raise SystemExit(main())
