"""Compare every original check outcome and count actual payload read bytes."""
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from convest.recorder_audit import ebsp_to_rbsp
from convest.native.common import write_json
from convest.native.workflow import recorder_inputs
from convest.native.support import TOOLS
from test_gui_native import native_recording
from dagger_fixture import seal

LAUNCHER=r'''
import json,pathlib,runpy,sys
source=pathlib.Path(sys.argv[1]).resolve();out=pathlib.Path(sys.argv[2]);optimized=sys.argv[3]=='yes'
original=pathlib.Path.open;read_bytes=0
class Reader:
 def __init__(self,file):self.file=file
 def read(self,*args):
  global read_bytes
  data=self.file.read(*args);read_bytes+=len(data);return data
 def __getattr__(self,name):return getattr(self.file,name)
 def __enter__(self):return self
 def __exit__(self,*args):return self.file.__exit__(*args)
def opened(path,*args,**kw):
 file=original(path,*args,**kw)
 if pathlib.Path(path).resolve()==source and (args[0]if args else kw.get('mode','r'))=='rb':return Reader(file)
 return file
pathlib.Path.open=opened
arguments=['check','--target',sys.argv[4],'--runs',sys.argv[5],'--out',str(out)]
if optimized:
 from convest.recorder_audit import main
 sys.argv=['recorder_audit','--cache-profile','ordinary',*arguments];code=main()
else:
 script=pathlib.Path(sys.argv[6]);sys.path.insert(0,str(script.parent));ns=runpy.run_path(str(script),run_name='baseline')
 sys.argv=[str(script),*arguments];code=ns['main']()
(out/'payload-read-bytes.json').write_text(json.dumps(read_bytes))
raise SystemExit(code)
'''


def run_both(raw,audit,*,warm=False,monkeypatch=None):
    recorder_inputs(raw,audit)
    if warm:
        from convest.native.verification import manifest
        manifest(raw)
    outputs=[]
    for optimized in (False,True):
        out=audit/('optimized'if optimized else'original')
        cmd=[sys.executable,'-c',LAUNCHER,str(raw/'data.mcap'),str(out),'yes'if optimized else'no',
             str(audit/'recorder-target.json'),str(audit/'recorder-runs.json'),
             str(TOOLS/'recorder-conformance/scripts/run_checks.py')]
        proc=subprocess.run(cmd,capture_output=True,text=True)
        assert proc.returncode in (0,1,2),proc.stderr
        outputs.append(json.loads((out/'report.json').read_text()))
    a,b=outputs
    assert a['results']==b['results']
    assert a['verdict']==b['verdict']
    assert b['execution_optimization']['decision_rules_changed'] is False
    return outputs


def test_ebsp_replacement_matches_original_for_boundary_patterns():
    def old(data):
        out=bytearray();zeros=0
        for byte in data:
            if zeros>=2 and byte==3:zeros=0;continue
            out.append(byte);zeros=zeros+1 if byte==0 else 0
        return bytes(out)
    for size in range(10):
        for values in itertools.product((0,3),repeat=size):
            data=bytes(values);assert ebsp_to_rbsp(data)==old(data)
    random=np.random.default_rng(42)
    for _ in range(100):
        data=random.integers(0,5,4096,dtype=np.uint8).tobytes()
        assert ebsp_to_rbsp(data)==old(data)


def test_warm_mcap_hash_is_not_read_again_by_manifest_and_checksums(tmp_path,monkeypatch):
    monkeypatch.setenv('DAGGER_VERIFICATION_CACHE',str(tmp_path/'cache'))
    raw=native_recording(tmp_path/'raw');seal(raw)
    audit=tmp_path/'audit';audit.mkdir()
    a,b=run_both(raw,audit,warm=True)
    old=json.loads((audit/'original/payload-read-bytes.json').read_text())
    new=json.loads((audit/'optimized/payload-read-bytes.json').read_text())
    assert old-new>=2*(raw/'data.mcap').stat().st_size
    assert b['execution_optimization']['metrics']['file_hash_hits']>0
    assert b['execution_optimization']['metrics']['episode_scans']==1


@pytest.mark.parametrize('mode',['good','pixel','rvl_payload'])
def test_depth_reference_reuses_main_scan_and_same_pixel_verdict(tmp_path,mode,monkeypatch):
    from conversion_helpers import make_conversion_bag
    from test_mcap_input import to_mcap
    monkeypatch.setenv('DAGGER_VERIFICATION_CACHE',str(tmp_path/'cache'))
    raw=to_mcap(make_conversion_bag(tmp_path/'raw','sharpa'),standard=True,video=True,rvl=True)
    if mode=='rvl_payload':
        from mcap.reader import make_reader
        from mcap.writer import Writer,CompressionType
        source=raw/'data.mcap';replacement=raw/'replace.mcap'
        with source.open('rb') as inp,replacement.open('wb') as out:
            writer=Writer(out,compression=CompressionType.ZSTD,enable_crcs=True);writer.start(profile='ros2')
            schemas={};channels={}
            for schema,channel,message in make_reader(inp).iter_messages(log_time_order=False):
                if schema.id not in schemas:schemas[schema.id]=writer.register_schema(schema.name,schema.encoding,schema.data)
                if channel.id not in channels:channels[channel.id]=writer.register_channel(channel.topic,channel.message_encoding,schemas[schema.id])
                data=message.data
                if channel.topic.endswith('/compressedDepth'):data=data[:-4]+b'\x00'*4
                writer.add_message(channels[channel.id],log_time=message.log_time,publish_time=message.publish_time,data=data,sequence=message.sequence)
            writer.finish()
        replacement.replace(source)
    # Standard context generator accepts missing optional recorder/device evidence.
    info=json.loads((raw/'episode.json').read_text());info['recorder']={};write_json(raw/'episode.json',info);seal(raw)
    audit=tmp_path/'audit';audit.mkdir();recorder_inputs(raw,audit)
    root=tmp_path/'reference';(root/'head').mkdir(parents=True)
    np.save(root/'head/0.npy',np.full((8,8),int(mode=='pixel'),np.uint16))
    runs=json.loads((audit/'recorder-runs.json').read_text())
    runs['runs'][0]['reference']={'depth_raw_dir':str(root)};write_json(audit/'recorder-runs.json',runs)
    # Preserve the explicitly supplied reference while using the common comparison.
    def inputs(*args):pass
    monkeypatch.setattr(sys.modules[__name__],'recorder_inputs',inputs)
    a,b=run_both(raw,audit)
    assert b['execution_optimization']['metrics']['depth_second_passes_avoided']==1
    assert b['execution_optimization']['metrics']['rvl_decode_hits']>=1
    old=json.loads((audit/'original/payload-read-bytes.json').read_text())
    new=json.loads((audit/'optimized/payload-read-bytes.json').read_text())
    assert old-new>=(raw/'data.mcap').stat().st_size
    check=next(r for r in b['results']if r['check_id']=='DP-002')
    assert check['status']==('pass'if mode=='good' else'fail')


@pytest.mark.parametrize('damage',['corrupt','truncated'])
def test_bad_mcap_retains_identical_failures(tmp_path,monkeypatch,damage):
    monkeypatch.setenv('DAGGER_VERIFICATION_CACHE',str(tmp_path/'cache'))
    raw=native_recording(tmp_path/'raw');seal(raw)
    source=raw/'data.mcap';data=bytearray(source.read_bytes())
    if damage=='corrupt':data[len(data)//2]^=1
    else:data=data[:-20]
    source.write_bytes(data)
    audit=tmp_path/'audit';audit.mkdir()
    original,optimized=run_both(raw,audit)
    assert optimized['verdict']['result']!='certified'
