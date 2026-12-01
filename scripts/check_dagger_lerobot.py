"""Developer integration check with an existing LeRobot v2.1 interpreter.

Operator conversion and validation are available in the GUI; this is a regression
check for training-reader compatibility, not a training entry point.
"""
import argparse
import json
import os
from pathlib import Path
import sys

root=Path(__file__).resolve().parents[1];sys.path.insert(0,str(root/'src'))
os.environ['HF_HUB_OFFLINE']='1';os.environ['HF_DATASETS_CACHE']=str(root/'outputs/dagger-loader-cache')


def main():
    p=argparse.ArgumentParser();p.add_argument('package',type=Path);p.add_argument('--out',type=Path,required=True);args=p.parse_args()
    package=args.package.resolve()
    if args.out.resolve().is_relative_to(package):raise ValueError('报告放在成品外，不改变校验清单')
    import numpy as np
    import pyarrow.parquet as pq
    from lerobot.common.datasets.lerobot_dataset import LeRobotDataset
    from convest.dagger.export import load_action_chunk,load_training_stats
    from convest.dagger.common import write_json
    d=LeRobotDataset('local/dagger-verification',root=package,video_backend='pyav',delta_timestamps={'action':[i/30 for i in range(50)]})
    info=json.loads((package/'meta/info.json').read_text());checked=[]
    stats=load_training_stats(package);assert stats['action']['mean'].shape==(58,)
    for ep in range(d.meta.total_episodes):
        start=int(d.episode_data_index['from'][ep]);end=int(d.episode_data_index['to'][ep])
        table=pq.read_table(package/info['data_path'].format(episode_chunk=ep//1000,episode_index=ep))
        for index in sorted({start,(start+end)//2,end-1}):
            local=index-start;row=d[index];chunk=load_action_chunk(package,local,episode_index=ep)
            assert row['action'].shape==(50,58);assert row['dagger.action_mask'].shape==(58,)
            for key,feature in info['features'].items():
                if feature['dtype']=='video':assert list(row[key].shape)==[3,*feature['shape'][:2]]
            assert row['coarse_stage_index'].item()==table['coarse_stage_index'][local].as_py()
            assert row['task']==d.meta.tasks[table['task_index'][local].as_py()]
            horizon=np.repeat(np.asarray(table['dagger.max_horizon'][local].as_py()),[7,22,7,22])
            assert not chunk['action_mask'][np.arange(len(chunk['action']))[:,None]>=horizon].any()
            checked.append(index)
    write_json(args.out,dict(status='PASSED',loader='installed LeRobot v2.1',episodes=d.meta.total_episodes,frames=len(d),
        views=len(d.meta.video_keys),sampled_indices=checked,action_horizon=50,masked_chunk_readback=True,
        masked_stats_source='meta/stats.json',training_performed=False))
    print(args.out.read_text())


if __name__=='__main__':main()
