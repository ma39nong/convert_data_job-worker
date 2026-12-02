"""Offline stable windows; coordinates can use future frames, RGB never does."""
import numpy as np

def union(boxes):
    a=np.asarray(boxes,float)
    return np.r_[a[:,:2].min(0),a[:,2:].max(0)]

def plan_windows(tight,width,height, *, minimum=220., maximum=None, context_ratio=1.5):
    """Look ahead offline to pan/zoom before a target transition; contain every box."""
    from scipy.ndimage import gaussian_filter1d
    tight=np.asarray(tight,float)
    if tight.ndim!=2 or tight.shape[1]!=4 or not np.isfinite(tight).all():
        raise ValueError('Finite complete interaction boxes required')
    if np.any(tight[:,2:]<=tight[:,:2]):raise ValueError('Empty interaction box')
    maximum=min(width,height)*.95 if maximum is None else float(maximum)
    if not 0 < minimum <= maximum <= min(width,height):
        raise ValueError('Invalid local window limits')
    if context_ratio < 1:
        raise ValueError('Context ratio must contain the target')
    if np.max(tight[:,2:]-tight[:,:2])>maximum-2:
        raise ValueError('Interaction is too large for local crop limit')
    desired=(tight[:,:2]+tight[:,2:])/2
    center=gaussian_filter1d(desired,15,axis=0,mode='nearest')
    # Feasible centers at the maximum local scale, with a pixel for rounding.
    extent=np.array([width,height])
    # Keep rounding padding inside the image: an annotation touching x=width
    # must be allowed to use a crop ending exactly at width.
    lo=np.maximum(maximum/2,np.minimum(tight[:,2:]+1,extent)-maximum/2)
    hi=np.minimum(extent-maximum/2,np.maximum(tight[:,:2]-1,0)+maximum/2)
    # Propagate future feasible intervals before projecting the center. Merely
    # clipping a smoothed center can jump when a two-hand constraint disappears.
    speed=3.
    for i in range(1,len(lo)):
        lo[i]=np.maximum(lo[i],lo[i-1]-speed)
        hi[i]=np.minimum(hi[i],hi[i-1]+speed)
    for i in range(len(lo)-2,-1,-1):
        lo[i]=np.maximum(lo[i],lo[i+1]-speed)
        hi[i]=np.minimum(hi[i],hi[i+1]+speed)
    if np.any(lo>hi):raise ValueError('No bounded local trajectory contains all annotations')
    forward=np.clip(center,lo,hi)
    for i in range(1,len(center)):
        forward[i]=np.clip(center[i],np.maximum(lo[i],forward[i-1]-speed),np.minimum(hi[i],forward[i-1]+speed))
    backward=np.clip(center,lo,hi)
    for i in range(len(center)-2,-1,-1):
        backward[i]=np.clip(center[i],np.maximum(lo[i],backward[i+1]-speed),np.minimum(hi[i],backward[i+1]+speed))
    center=(forward+backward)/2
    required=np.maximum(minimum,2*np.max(np.maximum(center-tight[:,:2],tight[:,2:]-center),axis=1)+2)
    preferred=np.maximum(required,np.minimum(maximum,context_ratio*np.max(tight[:,2:]-tight[:,:2],axis=1)))
    # A symmetric envelope expands before a transition and contracts afterwards.
    side=preferred.copy()
    decay=np.exp(-.008)
    for i in range(1,len(side)):side[i]=max(side[i],side[i-1]*decay)
    for i in range(len(side)-2,-1,-1):side[i]=max(side[i],side[i+1]*decay)
    side=np.minimum(maximum,np.ceil(side)).astype(int)
    start=np.rint(center-side[:,None]/2).astype(int)
    start=np.maximum(0,np.minimum(start,np.array([width,height])-side[:,None]))
    boxes=np.c_[start,start+side[:,None]]
    contained=np.all(boxes[:,:2]<=tight[:,:2],axis=1)&np.all(boxes[:,2:]>=tight[:,2:],axis=1)
    centers=(boxes[:,:2]+boxes[:,2:])/2
    steps=np.linalg.norm(np.diff(centers,axis=0),axis=1)
    ratios=np.abs(np.diff(side))/side[:-1]
    return boxes,dict(all_boxes_contained=bool(contained.all()),uncovered_frames=np.flatnonzero(~contained).tolist(),
                      max_center_step_px=float(steps.max(initial=0)),center_steps_over_3pct=int((steps>.03*side[:-1]).sum()),
                      max_scale_step_fraction=float(ratios.max(initial=0)),scale_steps_over_2pct=int((ratios>.02).sum()))
