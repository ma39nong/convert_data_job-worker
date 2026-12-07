"""DAgger-only verified-content reuse; caches are disposable and outside payloads."""
from copy import deepcopy
from functools import wraps
import hashlib
import json
import inspect
import os
from pathlib import Path
import sys
import tempfile
import time

_MEMORY={}
_CODE=None
_METRICS={'hash_reads':0,'hash_hits':0,'full_verifications':0,'verification_hits':0}


def _forced():return os.environ.get('DAGGER_VERIFY_FORCE')=='1'
def _json(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def _key(value):return hashlib.sha256(_json(value)).hexdigest()
def _stamp(st):return [st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns]


def _root():
 if os.environ.get('DAGGER_VERIFICATION_CACHE'):return Path(os.environ['DAGGER_VERIFICATION_CACHE'])
 from convest.config import WORKSPACE
 return Path(os.environ.get('DAGGER_VERIFICATION_CACHE',str(WORKSPACE/'outputs/dagger-ui/verification-cache-v1')))


def _read(kind,key):
 if _forced():return None
 cache_key=(str(_root()),kind,key)
 if cache_key in _MEMORY:return deepcopy(_MEMORY[cache_key])
 try:
  value=json.loads((_root()/kind/(key+'.json')).read_text())
  if value['key']!=key or value['sha256']!=_key(value['body']):return None
  body=value['body']
 except (OSError,ValueError,KeyError,TypeError):return None
 _MEMORY[cache_key]=deepcopy(body)
 return body


def _write(kind,key,body):
 if _forced():return
 cache_key=(str(_root()),kind,key)
 if len(_MEMORY)>8192:_MEMORY.clear()
 _MEMORY[cache_key]=deepcopy(body)
 path=_root()/kind/(key+'.json');temporary=None
 try:
  path.parent.mkdir(parents=True,exist_ok=True)
  with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as stream:
   temporary=Path(stream.name);json.dump(dict(key=key,body=body,sha256=_key(body)),stream)
  temporary.replace(path)
 except OSError:pass  # Missing cache storage must never replace an actual validation.
 finally:
  if temporary is not None:temporary.unlink(missing_ok=True)


def _settle(read_stamp,ctimes):
 # Avoid reusing evidence within a filesystem timestamp tick after a write.
 # This matters for tiny files rewritten with their original mtime restored.
 value=read_stamp()
 for _ in range(3):
  age=time.time_ns()-max(ctimes(value),default=0)
  if age<0:return value,False
  if age>=20_000_000:return value,True
  time.sleep((20_000_000-age)/1e9);value=read_stamp()
 return value,False


def file_digest(path):
 path=Path(path);before,stable=_settle(lambda:_stamp(path.stat()),lambda value:[value[4]])
 key=_key(['file-sha256-v1',before]);cached=_read('files',key) if stable else None
 if isinstance(cached,dict) and isinstance(cached.get('sha256'),str) and len(cached['sha256'])==64 and all(c in '0123456789abcdef' for c in cached['sha256']):
  if _stamp(path.stat())!=before:raise ValueError('Hash input changed')
  _METRICS['hash_hits']+=1;return cached['sha256']
 h=hashlib.sha256()
 with path.open('rb') as stream:
  if _stamp(os.fstat(stream.fileno()))!=before:raise ValueError('Hash input changed')
  for block in iter(lambda:stream.read(8*1024*1024),b''):h.update(block)
  if _stamp(os.fstat(stream.fileno()))!=before:raise ValueError('Hash input changed')
 if _stamp(path.stat())!=before:raise ValueError('Hash input changed')
 result=h.hexdigest();_METRICS['hash_reads']+=1
 if stable:_write('files',key,{'sha256':result})
 return result


def remember_file_digest(path,digest,stamp):
 if _stamp(Path(path).stat())!=list(stamp):raise ValueError('Hash input changed')
 if len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):raise ValueError('Invalid digest')
 _write('files',_key(['file-sha256-v1',list(stamp)]),{'sha256':digest})


def tree_snapshot(root):
 root=Path(root)
 if root.is_symlink() or not root.is_dir():return None
 result=[]
 for path in sorted(root.rglob('*')):
  if path.is_symlink():return None  # Preserve full validation for legacy symlink layouts.
  if path.is_file():result.append([path.relative_to(root).as_posix(),_stamp(path.stat())])
  elif path.is_dir():result.append([path.relative_to(root).as_posix(),'directory'])
  else:return None
 return result


def _scope():
 global _CODE
 from .common import recipe
 from bag_worker import idle_detection,time_mapping,idle_audit
 paths=[*Path(__file__).parent.rglob('*.py'),*[Path(m.__file__) for m in (idle_detection,time_mapping,idle_audit)]]
 paths.append(Path(__file__).parent.parent/'recorder_audit.py')
 stamp=[(str(p),_stamp(p.stat()))for p in sorted(paths)]
 versions=[str(getattr(sys.modules.get('av'),'__version__','')).split('.')[0]]
 signature=_key([stamp,versions])
 if _CODE is None or _CODE[0]!=signature:_CODE=(signature,_key([recipe(),versions]))
 return _CODE[1]


def source_dependencies(root):
 root=Path(root).absolute()
 refs=json.loads((root/'episode.json').read_text()).get('assets',{})
 return sorted({str(root/ref['path'])for ref in refs.values() if isinstance(ref,dict) and isinstance(ref.get('path'),str)})


def _dependencies(root,reader):
 if reader is None:return []
 result=[]
 for value in reader(root):
  path=Path(value)
  if any(p.is_symlink()for p in (path,*path.parents)):return None
  result.append([str(path),tree_snapshot(path) if path.is_dir() else _stamp(path.stat())])
 return result


def verified(policy, *, dependencies=None, bind_path=False):
 def decorate(function):
  implementation=hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
  @wraps(function)
  def wrapper(root,*args,**kwargs):
   before,stable=_settle(lambda:tree_snapshot(root),lambda value:[row[1][4]for row in (value or [])if row[1]!='directory'])
   dependency_before=_dependencies(root,dependencies)
   scope=_scope();key=_key([policy,implementation,scope,before,dependency_before,str(Path(root).resolve()) if bind_path else None]) if before is not None and dependency_before is not None and stable else None
   cached=_read('packages',key) if key else None
   if isinstance(cached,dict) and 'result' in cached and tree_snapshot(root)==before and _dependencies(root,dependencies)==dependency_before:
    _METRICS['verification_hits']+=1;return deepcopy(cached['result'])
   _METRICS['full_verifications']+=1;result=function(root,*args,**kwargs)
   if before is not None:
    if tree_snapshot(root)!=before or _dependencies(root,dependencies)!=dependency_before:raise ValueError('Verification input changed')
    if _scope()!=scope:raise ValueError('Verification rules changed')
    if key:_write('packages',key,{'result':result})
   return result
  return wrapper
 return decorate


def manifest(root):
 from convest.ingest.inputs import snapshot,require_same
 root=Path(root);before=snapshot(root)
 files=[dict(path=r['path'],size=r['size'],sha256=file_digest(root/r['path']))for r in before if not r['directory']]
 require_same(root,before);return files


def verify_files(root,files,progress=lambda **kw:None):
 from convest.ingest.inputs import snapshot,require_same
 root=Path(root);before=snapshot(root)
 if {r['path']:r['size'] for r in before if not r['directory']}!={r['path']:r['size']for r in files}:raise ValueError('Transfer file inventory differs: '+str(root))
 for row in files:
  if file_digest(root/row['path'])!=row['sha256']:raise ValueError('Transfer read-back hash differs: '+str(root/row['path']))
 require_same(root,before)


def transfer(*args,**kwargs):
 from convest.gui.transport import transfer as send
 return send(*args,**kwargs,reuse_verified=not _forced())


def verify_backup(*args,**kwargs):
 from convest.gui.transport import verify_backup as check
 return check(*args,**kwargs,reuse_verified=not _forced())
