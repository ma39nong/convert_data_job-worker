"""Prepare this workstation's GUI settings without starting any data workers."""
import argparse
from pathlib import Path
from convest.gui import config
from convest.ingest.batches import durable_json


def workstation_settings():
    settings = config.defaults()
    task = settings['tasks'][0]
    task.update(
        name='本机 Sharpa 采集',
        source='/home/descfly/franka_teleop_data/bags/gello_sharpa_tactile',
        raw_root='/data/data-fruits/real/harvest-tomato/data/origin-rosbag/sharpa',
        lerobot_root='/data/data-fruits/real/harvest-tomato/data/data-lerobot/sharpa',
        auto_upload_paths=False,
        enabled=False,
        include_existing=False,
        delete_raw=True,
        delete_lerobot=False,
    )
    return config.validate(settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    settings = workstation_settings()
    target = config.ROOT / 'settings.json'
    if args.apply:
        if target.exists():
            raise SystemExit('已有 GUI 设置，保留原文件；请在界面中修改。')
        durable_json(target, settings)
        print(f'已准备本机设置：{target}；任务默认停用，不启动清洗、上传或删除。')
    else:
        import json
        print(json.dumps(settings, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
