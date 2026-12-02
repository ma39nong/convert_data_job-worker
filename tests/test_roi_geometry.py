import numpy as np
import pytest
from convest.roi.geometry import plan_windows

def test_offline_window_anticipates_role_change_without_clipping_or_zoom_jump():
    tight=np.tile([130,180,430,270],(200,1)).astype(float)
    tight[100:]=[330,180,440,270]
    boxes,quality=plan_windows(tight,640,400)
    assert quality['all_boxes_contained']
    assert quality['center_steps_over_3pct']==quality['scale_steps_over_2pct']==0
    assert np.all(boxes[:,2]-boxes[:,0]<=380)
    # Future motion changes earlier coordinates: this is explicitly offline.
    stationary,_=plan_windows(np.tile(tight[0],(200,1)),640,400)
    assert np.any(boxes[85]!=stationary[85])

def test_offline_window_does_not_fabricate_coverage_for_impossible_annotations():
    with pytest.raises(ValueError,match='too large'):
        plan_windows([[0,100,500,300]],640,400)
    with pytest.raises(ValueError,match='Finite'):
        plan_windows([[0,0,float('nan'),30]],640,400)

@pytest.mark.parametrize('tight', [[405,135,640,354], [0,0,200,150], [200,230,360,400]])
def test_offline_window_contains_annotations_at_native_image_edges(tight):
    boxes,quality=plan_windows(np.tile(tight,(90,1)),640,400,minimum=180.,maximum=300.,context_ratio=1.12)
    assert quality['all_boxes_contained']
    assert quality['center_steps_over_3pct']==quality['scale_steps_over_2pct']==0
    assert np.all(boxes[:,:2]>=0) and np.all(boxes[:,2:]<=[640,400])
