"""DAgger adapter for the exact ordinary dual-arm idle rule."""
import numpy as np
from bag_worker.idle_detection import IdleConfig,inspect_streams


def inspect(arms,origin_ns,*,include_edges=False):
    cfg=IdleConfig(left_topic='/devices/fr3_left/state/joints',right_topic='/devices/fr3_right/state/joints',preserve_recording_edges=not include_edges)
    report=inspect_streams(arms,origin_ns,cfg)
    report.update(time_basis='recorded_source_publish_time',shared_implementation='bag_worker.idle_detection',
                  condition='both_measured_arms_stationary; no hand or control-owner condition')
    return report


def select(stamps,report):
    stamps=np.asarray(stamps,dtype=np.int64);keep=np.ones(len(stamps),dtype=bool)
    for run in report['runs']:
        keep&=~((stamps>=int(run['start_ns']))&(stamps<int(run['end_ns'])))
    return keep
