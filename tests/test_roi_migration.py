import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from convest.roi import pipeline


def test_cli_requires_explicit_weights_and_lists_both_profiles(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr('sys.argv', ['roi-four-view', 'process', '--source', str(tmp_path), '--output', str(tmp_path/'out')])
    with pytest.raises(SystemExit) as exc:
        pipeline.main()
    assert exc.value.code == 2
    assert 'requires --model' in capsys.readouterr().err
    monkeypatch.setattr('sys.argv', ['roi-four-view', '--help'])
    with pytest.raises(SystemExit):
        pipeline.main()
    help_text = capsys.readouterr().out
    assert 'baseline' in help_text and pipeline.CLARITY_PROFILE in help_text
    assert '--primary-model' in help_text and '--shared-group' in help_text


def test_portable_parent_override_checks_sha_before_loading(monkeypatch, tmp_path):
    import hashlib
    from convest.roi import repair
    root = tmp_path/'repair'; root.mkdir()
    primary = tmp_path/'relocated-primary'; primary.mkdir()
    weight = primary/'model.pt'; weight.write_bytes(b'fixture-weights')
    (root/'receipt.json').write_text(json.dumps(dict(parent_model_root='/absent/old-machine',parent_model_sha256=hashlib.sha256(weight.read_bytes()).hexdigest())))
    calls=[]
    monkeypatch.setattr(repair, 'OriginalLocator', lambda path,device: calls.append((path,device)))
    repair.RgbLocator(root, 'cpu', primary_root=primary)
    assert calls == [(primary,'cpu'),(root,'cpu')]
    weight.write_bytes(b'changed')
    with pytest.raises(ValueError,match='Changed original-model'):
        repair.RgbLocator(root, 'cpu', primary_root=primary)


def test_real_three_to_four_view_package_and_raw_permissions_unchanged(tmp_path):
    import av
    import grp
    import pyarrow as pa
    import pyarrow.parquet as pq
    from fractions import Fraction
    base=tmp_path/'datasets';raw=base/'normal/full-block-more/B/example';meta=raw/'meta';meta.mkdir(parents=True)
    n=12
    keys=[f'observation.images.cam{i}' for i in range(3)]
    info=dict(total_episodes=1,total_frames=n,total_videos=3,chunks_size=1000,fps=30,
              video_path='videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4',
              features={k:dict(dtype='video',shape=[400,640,3],info={'video.width':640,'video.height':400}) for k in keys})
    (meta/'info.json').write_text(json.dumps(info));(meta/'episodes.jsonl').write_text(json.dumps(dict(episode_index=0,length=n))+'\n')
    for key in keys:
        p=raw/info['video_path'].format(episode_chunk=0,episode_index=0,video_key=key);p.parent.mkdir(parents=True,exist_ok=True)
        with av.open(str(p),'w') as h:
            s=h.add_stream('libx264',rate=30);s.width,s.height=640,400;s.pix_fmt='yuv420p'
            for i in range(n):
                rgb=np.full((400,640,3),40+i*10,np.uint8);f=av.VideoFrame.from_ndarray(rgb,format='rgb24');f.pts=i;f.time_base=Fraction(1,30)
                for packet in s.encode(f):h.mux(packet)
            for packet in s.encode():h.mux(packet)
    data=raw/'data/chunk-000/episode_000000.parquet';data.parent.mkdir(parents=True)
    pq.write_table(pa.table({'timestamp':np.arange(n)/30,'observation.state':[[0.]*116]*n,'action':[[0.]*58]*n}),data)
    originals={p: (pipeline.sha(p),p.stat().st_mode) for p in raw.rglob('*') if p.is_file()}
    frozen=tmp_path/'freeze.json';pipeline.freeze(base,frozen,['example']);row=pipeline.inventory(base)[0]
    detection=dict(frames=n,source_sha256=pipeline.sha(base/row['video']),samples=[dict(frame=i,interaction=dict(box=[330,180,420,260])) for i in (0,n-1)])
    receipt=pipeline.export(row,base,base,detection,pipeline.CLARITY_PROFILE)
    dest=base/'normal/full-block-more/subtask-roi/B/example'
    (dest/'visual_review.json').write_text(json.dumps(dict(reviewer='synthetic_test_fixture',episodes=[dict(episode=0,output_sha256=receipt['output_sha256'])])))
    group=grp.getgrgid(os.getgid()).gr_name
    args=SimpleNamespace(source=base,output=base,freeze=frozen,datasets=['example'],shared_group=group)
    pipeline.publish(args)
    assert all((pipeline.sha(p),p.stat().st_mode)==old for p,old in originals.items())
    output=json.loads((dest/'meta/info.json').read_text())
    assert output['total_videos']==4 and len(output['features'])==4
    assert len(list(dest.glob('videos/**/*.mp4')))==4
    assert pq.read_table(dest/data.relative_to(raw)).equals(pq.read_table(data))
    assert (dest/data.relative_to(raw)).stat().st_ino != data.stat().st_ino
    for p in [dest,*dest.rglob('*')]:
        assert p.stat().st_gid==os.getgid()
        assert p.stat().st_mode & 0o7777 == (0o2775 if p.is_dir() else 0o664)
    before=pipeline.sha(dest/'roi_manifest.json')
    pipeline.publish(args)
    assert pipeline.sha(dest/'roi_manifest.json')==before
