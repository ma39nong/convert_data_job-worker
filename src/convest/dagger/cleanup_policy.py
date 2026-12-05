"""Explicit retention changes bound to an existing immutable task specification."""
from copy import deepcopy
import json
from pathlib import Path
from .common import digest


def load(root):
    root=Path(root);file=root/'cleanup-policy.json'
    if not file.exists():return None
    try:
        value=json.loads(file.read_text())
        if not isinstance(value,dict):raise ValueError('invalid policy')
        if (value.get('schema')!='dagger.cleanup.v1' or type(value.get('delete_downloaded_inputs'))is not bool
                or type(value.get('resume_current_queue'))is not bool
                or type(value.get('defer_cleanup',False))is not bool
                or value.get('spec_sha256')!=digest(root/'spec.json')):
            raise ValueError('invalid binding')
        return value
    except (OSError,ValueError,TypeError)as error:
        raise ValueError('清理策略未绑定当前任务规格，保留本机数据')from error


def same_processing(left,right):
    def normalize(value):
        value=deepcopy(value)
        for p in (value.get('group_policies')or{}).values():p['delete_raw']=False
        return value
    return normalize(left)==normalize(right)
