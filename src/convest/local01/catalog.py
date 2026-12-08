"""Read published native metadata/action clocks into a new Local01 lineage catalog.

Only the new catalog is written. The SSH endpoint is standard-library, read-only;
no environment installation or video transfer is required on the archive server.
"""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import shlex
import subprocess
import tarfile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq


REMOTE = r'''
import io,json,pathlib,sys,tarfile,hashlib
base=pathlib.Path(sys.argv[1]).resolve(strict=True)
planned=json.loads(sys.argv[2])
records=[];streams=[];seen=set()
for f in sorted(base.rglob('native_collection.json')):
 if any(p.startswith('.') for p in f.relative_to(base).parts):continue
 for member in json.loads(f.read_text())['members']:
  root=(f.parent/member['path']).resolve(strict=True)
  if not root.is_relative_to(base):raise ValueError('Native member escapes archive')
  bundle=json.loads((root/'native_bundle.json').read_text())
  index=json.loads((root/'dataset/meta/platform_index.json').read_text())
  plan=json.loads((root/'load_plan.json').read_text())
  lineage=json.loads((root/'dataset/processing/source_lineage.json').read_text())
  for source in lineage:
   uid=source['source_episode_uid']
   if uid in seen:raise ValueError('Duplicate native UID '+uid)
   seen.add(uid)
   raw=pathlib.Path(planned[uid]['target']).resolve(strict=True)
   formal=json.loads((raw/'manifest.json').read_text())
   raw_info=json.loads((raw/'episode.json').read_text())
   if raw_info['episode_uid']!=uid:raise ValueError('Formal raw UID mismatch')
   raw_files={v['path']:v for v in formal['files']}
   for volume in source['source_integrity']['volumes']:
    entry=raw_files[volume['name']]
    if entry['sha256']!=volume['sha256'] or (raw/volume['name']).stat().st_size!=volume['bytes']:
     raise ValueError('Formal/native MCAP identity mismatch '+uid)
   item=dict(episode_uid=uid,native_root=str(root),
    dataset_fingerprint=bundle['dataset_fingerprint'],
    source_manifest_sha256=source['source_manifest_sha256'],
    source_integrity=source['source_integrity'],
    formal_manifest_sha256=hashlib.sha256((raw/'manifest.json').read_bytes()).hexdigest(),
    formal_raw_uid_verified=True,formal_mcap_receipt_hashes_match=True,
    follow_trim_s=plan.get('follow_trim_s'),pre_takeover_s=plan.get('pre_takeover_s'),
    action_max_age_ns=json.loads((root/'dataset/meta/platform_protocol.json').read_text())['load_sampling']['numeric_limits']['action']['max_age_ns'],
    streams={})
   manifest=json.loads((root/'dataset/meta/platform_manifest.json').read_text())
   hashes={v['path']:v['sha256'] for v in manifest['files']}
   for s in index['numeric_streams']:
    if s['source_episode_uid']!=uid or not s['topic'].endswith('/action/command'):continue
    name=uid+'/'+s['stream_id']+'.parquet'
    item['streams'][s['stream_id']]=dict(topic=s['topic'],native_path=str(root/'dataset'/s['path']),
     sha256=hashes[s['path']],sample_count=s['sample_count'],archive_entry=name)
    streams.append((name,root/'dataset'/s['path']))
   records.append(item)
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|') as out:
 raw=json.dumps(dict(schema='local01-native-catalog-v1',records=records)).encode()
 entry=tarfile.TarInfo('catalog.json');entry.size=len(raw);out.addfile(entry,io.BytesIO(raw))
 for name,path in streams:out.add(path,arcname=name,recursive=False)
'''


def collect(host, native_root, raw_plan, output):
    output = Path(output)
    if output.exists():
        raise FileExistsError(output)
    planned = {r['uid']: r for r in json.loads(Path(raw_plan).read_text())['records']}
    plan_refs = {u: {'target': r['target']} for u, r in planned.items() if r['group'] in ('A', 'B')}
    command = shlex.join(['python3', '-u', '-c', REMOTE, str(native_root), json.dumps(plan_refs)])
    process = subprocess.Popen(['ssh', '-o', 'BatchMode=yes', host, command], stdout=subprocess.PIPE)
    catalog = None
    by_entry = {}
    try:
        with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
            for entry in archive:
                if not entry.isfile():
                    raise ValueError('Unexpected catalog archive entry')
                data = archive.extractfile(entry).read()
                if entry.name == 'catalog.json':
                    catalog = json.loads(data)
                    for record in catalog['records']:
                        source = planned[record['episode_uid']]
                        if source['group'] not in ('A', 'B'):
                            raise ValueError('C/D must remain archive-only')
                        record['plan_manifest_sha256'] = source['manifest_sha256']
                        record['manifest_metadata_revision_differs'] = (
                            source['manifest_sha256'] != record['source_manifest_sha256'])
                        if not record['formal_raw_uid_verified'] or not record['formal_mcap_receipt_hashes_match']:
                            raise ValueError('Raw/native MCAP lineage is not bound')
                        record['raw_archive'] = source['target']
                        record['archive_host'] = host
                        for stream in record['streams'].values():
                            by_entry[stream['archive_entry']] = stream
                    continue
                stream = by_entry[entry.name]
                if hashlib.sha256(data).hexdigest() != stream['sha256']:
                    raise ValueError('Native numeric SHA mismatch: ' + entry.name)
                table = pq.read_table(pa.BufferReader(data), columns=['sample_index', 'capture_timestamp_ns'])
                stamps = table['capture_timestamp_ns'].to_numpy()
                indices = table['sample_index'].to_numpy()
                if (len(stamps) != stream['sample_count'] or np.any(np.diff(stamps) <= 0)
                        or not np.array_equal(indices, np.arange(len(indices)))):
                    raise ValueError('Native action clock/index invalid: ' + entry.name)
                stream['capture_timestamp_ns'] = stamps.tolist()
                stream['sample_index'] = indices.tolist()
                stream['numeric_bytes_verified'] = True
    finally:
        if process.stdout:
            process.stdout.close()
        returncode = process.wait()
    if returncode or catalog is None:
        raise RuntimeError('Native catalog SSH failed: ' + str(returncode))
    if any(len(r['streams']) != 4 or not all(s.get('numeric_bytes_verified') for s in r['streams'].values())
           for r in catalog['records']):
        raise ValueError('Incomplete four-part native lineage')
    catalog['raw_plan_sha256'] = hashlib.sha256(Path(raw_plan).read_bytes()).hexdigest()
    catalog['scope'] = 'Existing certified native action clocks; original MCAP integrity receipts inherited, no raw rescan'
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + '.partial')
    with gzip.open(temporary, 'wt') as stream:
        json.dump(catalog, stream, ensure_ascii=False, separators=(',', ':'))
    temporary.replace(output)
    return {'recordings': len(catalog['records']), 'action_streams': len(by_entry), 'output': str(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True)
    parser.add_argument('--native-root', required=True)
    parser.add_argument('--raw-plan', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    print(json.dumps(collect(args.host, args.native_root, args.raw_plan, args.output), ensure_ascii=False))


if __name__ == '__main__':
    main()
