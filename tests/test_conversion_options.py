"""Actual conversion/verification for independently selected modalities."""
import itertools
import json
from pathlib import Path

import pytest
import yaml

from conversion_helpers import make_conversion_bag
from test_mcap_input import to_mcap
from convest.config import WORKSPACE,load_config
from convest.sources.robot_rosbag2 import modalities,CONVERSION_DEFAULTS
from convest import jobs,pipeline


@pytest.mark.parametrize('head,wrist,tactile',list(itertools.product([False,True],repeat=3)))
@pytest.mark.parametrize('fmt',['rosbag','mcap'])
def test_options_drive_required_input_written_schema_and_independent_verification(tmp_path,monkeypatch,head,wrist,tactile,fmt):
    options=dict(zip(CONVERSION_DEFAULTS,(head,wrist,tactile)))
    raw=make_conversion_bag(tmp_path/'input/episode1','sharpa',conversion_config=options)
    if fmt=='mcap':to_mcap(raw,'sharpa',standard=True,video=True,rvl=True)
    cfg=load_config(WORKSPACE/'configs/sharpa.yaml');cfg.update(options,source_root=str(raw.parent))
    monkeypatch.setattr(jobs,'WORKSPACE',tmp_path);monkeypatch.setattr(pipeline,'WORKSPACE',tmp_path)
    out=tmp_path/'outputs/job';assert jobs.run(cfg,out,episodes=['episode1'])==0
    summary=json.loads((out/'summary.json').read_text());assert summary['jobs'][0]['state']=='completed',summary
    dataset=out/'dataset';info=json.loads((dataset/'meta/info.json').read_text())
    sensors={k for k in info['features'] if k.startswith(('observation.depths.','observation.tactile.'))}
    assert sensors==set(modalities('sharpa',cfg))
    assert info['features']['observation.state']['shape']==[116] and info['features']['action']['shape']==[58]
    assert info['fps']==30
    # The verifier must reject a dataset under a different sensor selection.
    wrong=dict(cfg,convert_wrist_depth=not wrist)
    from convest.verify import verify
    manifest=dataset/'conversion/manifest.json';original=manifest.read_text()
    record=json.loads(original);record['config']=wrong;manifest.write_text(json.dumps(record))
    try:assert verify(dataset,compare_source=False,raise_on_error=False)['status']=='failed'
    finally:manifest.write_text(original)
    # Native-training projection is intentionally unaffected by the full archive modalities.
    from convest.training.normal import projection
    training=projection(info,'sharpa')
    assert not any(k.startswith(('observation.depths.','observation.tactile.')) for k in training['features'])


def test_saved_gui_choices_migrate_and_change_runtime_versions(tmp_path,monkeypatch):
    from convest.gui import config
    from convest.capture import config as capture_config
    from convest.gui.manager import Manager
    monkeypatch.setattr(config,'ROOT',tmp_path/'outputs/gui')
    monkeypatch.setattr(capture_config,'WORKSPACE',tmp_path)
    monkeypatch.setattr(capture_config,'load_config',lambda _:load_config(WORKSPACE/'configs/sharpa.yaml'))
    m=Manager();t=m.settings['tasks'][0];assert all(t[k] for k in config.CONVERSION_OPTIONS)
    root,original=config.runtime(m.settings,t)
    assert all(original['capture']['routes'][0]['conversion'][k] for k in config.CONVERSION_OPTIONS)
    t['convert_head_depth']=False;t['convert_hand_tactile']=False
    m.save(m.settings)
    restarted=Manager();saved=restarted.settings['tasks'][0]
    assert [saved[k] for k in config.CONVERSION_OPTIONS]==[False,True,False]
    other,spec=config.runtime(restarted.settings,saved)
    assert other!=root and spec['capture']['fingerprint']!=original['capture']['fingerprint']
    assert [spec['capture']['routes'][0]['conversion'][k] for k in config.CONVERSION_OPTIONS]==[False,True,False]
    for k in config.CONVERSION_OPTIONS:del saved[k]
    migrated=config.validate(restarted.settings)['tasks'][0]
    assert all(migrated[k] for k in config.CONVERSION_OPTIONS)
