"""Historical DAgger archives are inspectable but excluded from active jobs."""
from pathlib import Path


def require_active_path(value):
    path = Path(value).expanduser().resolve()
    if 'dagger-history' in path.parts:
        raise ValueError('dagger-history 是历史归档，暂不接入清洗或训练流程：' + str(path))
    return path
