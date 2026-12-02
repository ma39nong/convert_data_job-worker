from pathlib import Path
import importlib.util
from convest.gui import config


def test_workstation_profile_preserves_production_paths_without_starting(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ROOT', tmp_path / 'gui')
    file = Path(__file__).resolve().parents[1] / 'scripts/prepare_descfly_gui.py'
    spec = importlib.util.spec_from_file_location('prepare_descfly_gui', file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    task = module.workstation_settings()['tasks'][0]
    assert task['enabled'] is False
    assert task['auto_upload_paths'] is False
    assert task['source'] == '/home/descfly/franka_teleop_data/bags/gello_sharpa_tactile'
    assert task['raw_root'] == '/data/data-fruits/real/harvest-tomato/data/origin-rosbag/sharpa'
    assert task['lerobot_root'] == '/data/data-fruits/real/harvest-tomato/data/data-lerobot/sharpa'
    assert task['delete_lerobot'] is False
    assert not (tmp_path / 'gui').exists()
