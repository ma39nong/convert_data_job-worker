"""Local historical-campaign planning and guarded per-record cleanup.

Accepted UIDs are immutable exclusions. Pilot verification is a prerequisite for
admitting the remaining A/B sources; C/D take the independent archive/screen path.
"""
import json
from pathlib import Path

from .common import write_json, recipe
from .source import signature


def prepare(records, accepted_uids):
    accepted=set(accepted_uids);seen=set();targets=set();rows=[]
    for value in records:
        row=dict(value);uid=row.get('uid');group=row.get('group');target=row.get('target')
        if not uid or uid in seen or group not in ('A','B','C','D') or not target or target in targets:
            raise ValueError('历史计划必须具有唯一UID、实际ABCD分类和不冲突的目标')
        seen.add(uid);targets.add(target)
        row['action']='reuse' if uid in accepted else 'convert' if group in ('A','B') else 'archive_screen'
        rows.append(row)
    if accepted-seen:
        raise ValueError('已验收UID不在计划内，拒绝静默忽略')
    return rows


def admit(row, accepted_uids, *, pilot=False, pilot_report=None):
    if row['uid'] in set(accepted_uids):
        raise ValueError('已验收录制禁止重复转换：'+row['uid'])
    if row['group'] not in ('A','B'):
        raise ValueError('C/D仅归档和独立BC筛选，不能进入full/RECAP转换')
    if not pilot:
        if (not pilot_report or pilot_report.get('status')!='PASSED'
                or pilot_report.get('recipe')!=recipe()
                or not pilot_report.get('source_uids')
                or not pilot_report.get('verified_deliveries')):
            raise ValueError('当前程序的小批交付验收未通过，禁止启动剩余数据')


def verify_deliveries(proofs, verify):
    if not proofs:
        raise ValueError('缺少对应上传凭据，保留本地数据')
    receipts=[]
    for proof in proofs:
        receipt=verify(proof['server'],Path(proof['destination']),proof['files'],proof['identity'])
        if not isinstance(receipt,dict)or receipt.get('status')not in ('completed','verified'):
            raise ValueError('远端没有返回校验通过结论，保留数据')
        receipts.append(receipt)
    return receipts


def release_download(source, expected_snapshot, proofs, verify, report_file):
    """Delete only the downloaded local copy, after fresh verification and journaling."""
    import shutil
    source=Path(source).resolve();report_file=Path(report_file).resolve()
    if report_file.is_relative_to(source):
        raise ValueError('清理报告不能位于将被清理的目录内')
    if signature(source)[1]!=expected_snapshot:
        raise ValueError('下载副本发生变化，保留数据')
    receipts=verify_deliveries(proofs,verify)
    # Recheck after the potentially long remote verification, before removal.
    if signature(source)[1]!=expected_snapshot:
        raise ValueError('校验期间下载副本发生变化，保留数据')
    write_json(report_file,dict(status='VERIFIED_BEFORE_LOCAL_RELEASE',source=str(source),
        snapshot=expected_snapshot,proofs=proofs,verification=receipts))
    shutil.rmtree(source)
    value=json.loads(report_file.read_text());value['status']='RELEASED';write_json(report_file,value)


def pilot_acceptance(source_uids, deliveries, verify, destination):
    receipts=verify_deliveries(deliveries,verify)
    report=dict(status='PASSED',recipe=recipe(),source_uids=sorted(set(source_uids)),
                verified_deliveries=deliveries,verification=receipts)
    write_json(destination,report)
    return report


def migration_call(server, request):
    """One-shot file transaction over SSH, never installs or runs a converter on 202."""
    import shlex
    import subprocess
    from . import history_migration,verification_cache
    from convest.gui.transport import ssh_args
    code=Path(verification_cache.__file__).read_text()+'\n'+Path(history_migration.__file__).read_text()
    result=subprocess.run([*ssh_args(server),server['host'],shlex.join(['python3','-c',code])],
        input=json.dumps(request),capture_output=True,text=True,timeout=3600)
    if result.returncode:
        raise OSError(result.stderr[-3000:])
    return json.loads(result.stdout)


def retire_history(server,row,history,formal,*,proofs=None,verify=None,screen_report=None,call=migration_call):
    if row['group'] in ('A','B'):
        verified=verify_deliveries(proofs,verify)
        approval=dict(episode_uid=row['uid'],scope='TRAINING_VERIFIED',
                      evidence=dict(proofs=proofs,verification=verified))
    else:
        if (not screen_report or screen_report.get('episode_uid')!=row['uid']
                or screen_report.get('group')!=row['group'] or screen_report.get('training_exported')is not False):
            raise ValueError('C/D缺少单独筛选报告，保留history')
        approval=dict(episode_uid=row['uid'],scope='ARCHIVE_AND_SCREEN_RECORDED',evidence=screen_report)
    return call(server,dict(operation='retire',source=row['source'],target=row['target'],
        history=str(history),formal=str(formal),expected_uid=row['uid'],approval=approval))
