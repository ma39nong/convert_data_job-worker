"""Exact existing scalar merge rule from openpi.training.recap.global_feedback."""
import numpy as np


def global_feedback(conditions, known):
    """Collapse existing slots to one label; Unknown/conflicts have zero loss mask.

    No vote counting: repeated source labels do not increase sample weight.
    Unknown is NaN internally, Arrow null on disk, never negative class zero.
    """
    condition = np.asarray(conditions, dtype=np.float64)
    known = np.asarray(known)
    if condition.ndim != 2 or condition.shape != known.shape or known.dtype != np.bool_:
        raise ValueError("Expected matching condition and boolean known matrices")
    if np.any(known != np.isfinite(condition)) or np.any(known & ~np.isin(condition, [0, 1])):
        raise ValueError("Known labels must be 0/1; Unknown must be null")
    negative = np.any(known & (condition == 0), axis=1)
    positive = np.any(known & (condition == 1), axis=1)
    conflict = negative & positive
    valid = (negative | positive) & ~conflict
    labels = np.where(valid, positive.astype(np.float32), np.nan).astype(np.float32)
    return labels, valid, conflict
