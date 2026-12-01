import gzip,json
from pathlib import Path
from dagger_fixture import episode
from convest.dagger.legacy_preview import build
from convest.dagger.common import digest


def test_historical_preview_preserves_native_time_without_training_labels(tmp_path):
    raw=episode(tmp_path/'raw',interventions=1);before=digest(raw/'data.mcap');out=tmp_path/'preview'
    report=build(raw,out)
    assert report['status']=='PREVIEW_READY' and report['training_export_allowed'] is False
    assert len(report['videos'])==3 and all(v['frames']==15 for v in report['videos'].values())
    assert all(v['source_time_preserved'] and not v['reencoded'] for v in report['videos'].values())
    timeline=json.loads((out/'timeline.json').read_text());assert timeline['reviewed'] is False
    assert any(r['values']==[2,2,0,0] for r in timeline['ownership'])
    with gzip.open(out/'streams/left_arm_command.jsonl.gz','rt') as stream:
        rows=[json.loads(line) for line in stream]
    assert rows[0]['action_semantics_verified'] is False and len(rows)==151
    assert digest(raw/'data.mcap')==before
    assert build(raw,out)==report
