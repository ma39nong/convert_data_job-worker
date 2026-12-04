from pathlib import Path
import pytest

from convest.archive_policy import require_active_path
from convest.dagger import config,source
from convest.dagger.native_loader import NativeLoader
from convest.dagger.export import load_action_chunk,load_training_stats
from convest.gui import config as ordinary


@pytest.mark.parametrize('via_alias',[False,True])
def test_history_and_compatibility_link_are_rejected_at_active_entries(tmp_path,via_alias):
    root=tmp_path/'dagger-history/dagger-data-early';root.mkdir(parents=True)
    alias=tmp_path/'dagger-data-early';alias.symlink_to(root,target_is_directory=True)
    path=alias if via_alias else root
    cfg=config.defaults();cfg['source']=str(path)
    checks=[lambda:require_active_path(path),lambda:config.validate(cfg),
            lambda:list(source.candidates(path)),lambda:NativeLoader(path),
            lambda:load_action_chunk(path,0),lambda:load_training_stats(path)]
    for check in checks:
        with pytest.raises(ValueError,match='历史归档'):check()
    ordinary_cfg=ordinary.defaults();ordinary_cfg['tasks'][0]['source']=str(path)
    with pytest.raises(ValueError,match='历史归档'):ordinary.validate(ordinary_cfg)


@pytest.mark.parametrize('field',['raw_root','lerobot_root','normal_root','bc_root','recap_root'])
def test_history_cannot_be_a_delivery_target(tmp_path,field):
    cfg=config.defaults();cfg[field]=str(tmp_path/'dagger-history'/'new')
    with pytest.raises(ValueError,match='历史归档'):config.validate(cfg)


def test_parent_scan_does_not_descend_into_history_or_links(tmp_path):
    history=tmp_path/'dagger-history/dagger-data-early/A/episode1'
    history.mkdir(parents=True);(history/'episode.json').write_text('{}');(history/'data.mcap').touch()
    (tmp_path/'A').symlink_to(history.parent,target_is_directory=True)
    # An alias used as a category is skipped rather than recursively scanned.
    assert list(source.candidates(tmp_path))==[]
    assert require_active_path(tmp_path/'dagger/20261204/A')==tmp_path/'dagger/20261204/A'
