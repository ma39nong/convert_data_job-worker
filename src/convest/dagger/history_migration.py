"""Filesystem-only archival transactions; no converters or dependencies on 202.

This module can be sent as a one-shot SSH program. It retains originals until
the caller explicitly retires them after the corresponding delivery checks.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid

def identity(path):
    s=Path(path).stat()
    return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns


def sha(path):
    if __package__:
        from .verification_cache import file_digest
    else:
        file_digest=globals().get('file_digest')
    if file_digest is None:
        before=identity(path);digest=hashlib.sha256()
        with Path(path).open('rb')as stream:
            for block in iter(lambda:stream.read(8*1024*1024),b''):digest.update(block)
        if identity(path)!=before:raise ValueError('读取SHA期间文件发生变化')
        return digest.hexdigest()
    try:return file_digest(path)
    except ValueError as error:
        if 'input changed' in str(error):raise ValueError('读取SHA期间文件发生变化') from None
        raise


def files(root, *, same_as=None):
    """Reuse one guarded digest per physical file version, including hardlinks."""
    root=Path(root)
    if root.is_symlink() or any(p.is_symlink() for p in root.rglob('*')):
        raise ValueError('归档禁止符号链接')
    before=snapshot(root)
    rows=[dict(path=p.relative_to(root).as_posix(),size=p.stat().st_size,sha256=sha(p))
          for p in sorted(root.rglob('*')) if p.is_file()]
    if snapshot(root)!=before:raise ValueError('归档读取期间文件发生变化')
    return rows


def snapshot(root):
    return [(p.relative_to(root).as_posix(),*identity(p))
            for p in sorted(Path(root).rglob('*')) if p.is_file()]


def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name('.'+path.name+'.'+uuid.uuid4().hex+'.tmp')
    with temp.open('w') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    temp.replace(path)
    fd=os.open(path.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def tree_digest(root):
    if Path(root).is_file():return sha(root)
    h=hashlib.sha256()
    for row in files(root):
        h.update(row['path'].encode());h.update(b'\0');h.update(row['sha256'].encode());h.update(b'\n')
    return h.hexdigest()


def copy_verified(source,target):
    """Hash the source while copying; the new stored target is checked separately."""
    if __package__:
        from .verification_cache import remember_file_digest,_settle
    else:
        remember_file_digest=globals().get('remember_file_digest');_settle=globals().get('_settle')
    before,stable=_settle(lambda:list(identity(source)),lambda value:[value[-1]]) if _settle else (list(identity(source)),False)
    digest=hashlib.sha256()
    with source.open('rb') as inp,target.open('wb') as out:
        for block in iter(lambda:inp.read(8*1024*1024),b''):
            digest.update(block);out.write(block)
    if list(identity(source))!=before:raise ValueError('复制期间源文件发生变化')
    shutil.copystat(source,target)
    if stable:remember_file_digest(source,digest.hexdigest(),before)


def clone(source,target):
    """Hardlink immutable bulk payload, copy metadata; never edit a source inode."""
    source,target=Path(source),Path(target)
    target.mkdir(parents=True,exist_ok=True)
    for p in sorted(source.rglob('*')):
        q=target/p.relative_to(source)
        if p.is_symlink():raise ValueError('归档禁止符号链接')
        if p.is_dir():q.mkdir(exist_ok=True);continue
        q.parent.mkdir(parents=True,exist_ok=True)
        if p.suffix=='.mcap':
            try:os.link(p,q)
            except OSError:copy_verified(p,q)
        else:copy_verified(p,q)
        with q.open('rb') as stream:os.fsync(stream.fileno())


def asset_unit(path,history,formal):
    path=Path(path).resolve()
    if not path.is_relative_to(history):raise ValueError('共享资产不在当前历史归档根内')
    relative=path.relative_to(history);parts=relative.parts
    if '_shared' in parts:
        i=parts.index('_shared');tail=parts[i:]
        if len(tail)<2:raise ValueError('共享引用不是内容单元')
        length=3 if tail[1]=='task-cards' else 2
        unit=Path(*path.parts[:len(path.parts)-len(tail)+length])
        return unit,formal/Path(*tail[:length]),formal/Path(*tail)
    for i in range(len(parts)-2):
        if parts[i:i+2]==('assets','models'):
            tail=parts[i:];unit=Path(*path.parts[:len(path.parts)-len(tail)+3])
            return unit,formal/Path(*tail[:3]),formal/Path(*tail)
    raise ValueError('未声明可迁移的共享资产命名空间：'+str(path))


def bind(source,target,history,formal):
    source,target,history,formal=map(lambda p:Path(p).absolute(),(source,target,history,formal))
    if any('..' in p.parts for p in (source,target,history,formal)):
        raise ValueError('迁移路径不能包含上级目录跳转')
    if any(p.is_symlink()for root in (source,target,history,formal)for p in (root,*root.parents)):
        raise ValueError('迁移路径不能经过符号链接')
    if not source.is_relative_to(history) or not target.is_relative_to(formal) or target.is_relative_to(source):
        raise ValueError('迁移源或目标越界')
    # Keep a target exactly date / actual class / original episode name.
    parts=target.relative_to(formal).parts
    source_parts=source.relative_to(history).parts
    if len(source_parts)!=3 or source_parts[0].startswith('.'):
        raise ValueError('仅允许计划内的生产原包迁移')
    if len(parts)!=3 or parts[1]!=source.parent.name or parts[1]not in ('A','B','C','D') or parts[2]!=source.name:
        raise ValueError('正式目标须为日期/实际ABCD/episode编号')
    return source,target,history,formal


def archive(source,target,history,formal,expected_uid,expected_episode_sha,expected_manifest_sha=None):
    source,target,history,formal=bind(source,target,history,formal)
    report_file=formal/'_reports/migrations'/expected_uid/'receipt.json'
    previous=json.loads(report_file.read_text()) if report_file.exists() else None
    if previous and previous.get('status')in ('ARCHIVE_VERIFIED','HISTORY_RETIRED'):
        if previous['source']!=str(source) or previous['target']!=str(target):raise ValueError('已有迁移凭据绑定其他路径')
        if files(target)!=previous['archive_files']:raise ValueError('正式原包变化，停止迁移')
        return previous
    if not source.is_dir() or sha(source/'episode.json')!=expected_episode_sha:
        raise ValueError('历史原包元数据已变化，必须重新核对')
    if expected_manifest_sha and sha(source/'manifest.json')!=expected_manifest_sha:
        raise ValueError('历史原包清单变化，必须重新核对')
    info=json.loads((source/'episode.json').read_text())
    if info.get('episode_uid')!=expected_uid:raise ValueError('原包UID不匹配')
    from datetime import datetime
    from zoneinfo import ZoneInfo
    stamp=info.get('start_time_ns')
    if type(stamp)is not int or stamp<=0 or target.parent.parent.name!=datetime.fromtimestamp(stamp//10**9,ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d'):
        raise ValueError('目标日期与真实录制开始日期不符')
    stage=target.parent/('.'+target.name+'.migration-'+expected_uid)
    existing_stage=stage.exists()
    if not existing_stage:clone(source,stage)
    # Creating an MCAP hardlink changes ctime. Hash only after that operation,
    # so source, stage, publication and retirement share the same file evidence.
    if sha(source/'episode.json')!=expected_episode_sha:raise ValueError('历史原包元数据已变化')
    if expected_manifest_sha and sha(source/'manifest.json')!=expected_manifest_sha:raise ValueError('历史原包清单变化')
    before=snapshot(source);source_files=files(source)
    if snapshot(source)!=before:raise ValueError('原包仍在写入，保留')
    if source.parent.name in ('A','B'):
        declared={r['path']:r for r in json.loads((source/'manifest.json').read_text()).get('files',[])}
        for row in source_files:
            if row['path'].endswith('.mcap') and declared.get(row['path'])!=row:
                raise ValueError('A/B原始MCAP与冻结清单不一致，禁止替换已转换来源')
    if existing_stage and files(stage)!=source_files:raise ValueError('迁移暂存不是原包的完整副本，保留待核对：'+str(stage))
    for name,ref in (info.get('assets')or{}).items():
        if not isinstance(ref,dict) or not ref.get('path'):raise ValueError('无效共享资产引用')
        asset=(source/ref['path']).resolve(strict=True)
        if asset.is_relative_to(source):continue
        unit,dest_unit,dest=asset_unit(asset,history,formal)
        if not dest_unit.exists():
            temporary=dest_unit.with_name('.'+dest_unit.name+'.migration-'+uuid.uuid4().hex)
            clone(unit,temporary)
            expected=files(unit)
            if files(temporary)!=expected or files(unit)!=expected:raise ValueError('共享资产校验失败')
            dest_unit.parent.mkdir(parents=True,exist_ok=True);temporary.rename(dest_unit)
        else:
            expected=files(unit)
            present={r['path']:r for r in files(dest_unit)}
            for row in expected:
                if row['path']in present:
                    if present[row['path']]!=row:raise ValueError('正式共享资产内容冲突：'+str(dest_unit/row['path']))
                    continue
                # A local referenced-asset cache may contain only calibration
                # from this unit so far. Add missing immutable files atomically;
                # never replace a same-name file or merge different contents.
                destination=dest_unit/row['path'];destination.parent.mkdir(parents=True,exist_ok=True)
                temporary=destination.with_name('.'+destination.name+'.migration-'+uuid.uuid4().hex)
                shutil.copy2(unit/row['path'],temporary)
                with temporary.open('rb')as stream:os.fsync(stream.fileno())
                if temporary.stat().st_size!=row['size']or sha(temporary)!=row['sha256']:raise ValueError('补齐共享文件校验失败')
                try:os.link(temporary,destination)
                except FileExistsError:
                    if destination.stat().st_size!=row['size']or sha(destination)!=row['sha256']:raise ValueError('共享文件并发内容冲突')
                temporary.unlink()
        if asset.is_dir():
            if files(asset)!=files(dest):raise ValueError('声明的共享目录内容不一致：'+name)
        elif sha(asset)!=sha(dest):raise ValueError('声明的共享文件内容不一致：'+name)
        if ref.get('sha256') and tree_digest(dest)!=ref['sha256']:raise ValueError('声明的资产SHA不匹配：'+name)
        ref['path']=os.path.relpath(dest,target)
        if name=='task_card_ref':
            for container in (info,info.get('quality')or{}):
                legacy=container.get('task_card_asset')
                if isinstance(legacy,dict)and legacy.get('sha256')==ref.get('sha256'):
                    legacy['path']=ref['path']
    report_file.parent.mkdir(parents=True,exist_ok=True)
    for name in ('episode.json','manifest.json','checksums.sha256'):
        if (source/name).is_file():
            backup=report_file.parent/('original-'+name);shutil.copy2(source/name,backup)
            with backup.open('rb') as stream:os.fsync(stream.fileno())
    atomic(stage/'episode.json',info)
    manifest=json.loads((stage/'manifest.json').read_text())
    manifest['files']=[r for r in files(stage,same_as=(source,source_files)) if r['path']not in ('manifest.json','checksums.sha256')]
    atomic(stage/'manifest.json',manifest)
    (stage/'checksums.sha256').write_text(''.join(r['sha256']+'  '+r['path']+'\n' for r in files(stage,same_as=(source,source_files)) if r['path']!='checksums.sha256'))
    with (stage/'checksums.sha256').open('rb')as stream:os.fsync(stream.fileno())
    archive_files=files(stage,same_as=(source,source_files))
    if snapshot(source)!=before or files(source)!=source_files:raise ValueError('迁移期间原包变化')
    bulk=lambda rows:[r for r in rows if r['path']not in ('episode.json','manifest.json','checksums.sha256')]
    if bulk(source_files)!=bulk(archive_files):raise ValueError('迁移修改了原始载荷')
    backup=None
    if target.exists():
        old=json.loads((target/'episode.json').read_text())
        if old.get('episode_uid')!=expected_uid or bulk(files(target))!=bulk(source_files):
            raise ValueError('正式目录不是已核对的同UID副本，禁止覆盖')
        backup=formal/'_migration-old'/expected_uid
        backup.parent.mkdir(parents=True,exist_ok=True)
        if backup.exists():raise ValueError('旧正式副本隔离目录已存在')
        target.rename(backup)
    target.parent.mkdir(parents=True,exist_ok=True);stage.rename(target)
    for parent in (target,target.parent,target.parent.parent,formal):
        fd=os.open(parent,os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)
    if files(target,same_as=(source,source_files))!=archive_files:raise ValueError('正式归档回读失败，保留所有源及隔离副本')
    receipt=dict(status='ARCHIVE_VERIFIED',episode_uid=expected_uid,source=str(source),target=str(target),
                 source_snapshot=before,source_files=source_files,archive_files=archive_files,
                 previous_target=str(backup)if backup else None)
    atomic(report_file,receipt)
    return receipt


def retire(source,target,history,formal,expected_uid,approval=None):
    source,target,history,formal=bind(source,target,history,formal)
    required='TRAINING_VERIFIED' if source.parent.name in ('A','B') else 'ARCHIVE_AND_SCREEN_RECORDED'
    if not approval or approval.get('episode_uid')!=expected_uid or approval.get('scope')!=required or not approval.get('evidence'):
        raise ValueError('缺少对应录制的交付/筛选核验授权，保留history')
    report_file=formal/'_reports/migrations'/expected_uid/'receipt.json'
    receipt=json.loads(report_file.read_text())
    if receipt['episode_uid']!=expected_uid or receipt['source']!=str(source) or receipt['target']!=str(target):
        raise ValueError('清理凭据与源/目标不匹配')
    current=files(target)
    if current!=receipt['archive_files']:raise ValueError('正式原包校验未通过，保留history')
    if source.exists():
        if files(source,same_as=(target,current))!=receipt['source_files']:raise ValueError('history原包变化，不能删除')
        isolated=history.parent/('.retired-'+expected_uid)
        if isolated.exists():raise ValueError('存在未完成清理隔离目录')
        source.rename(isolated);atomic(report_file,dict(receipt,status='RETIRING',isolated=str(isolated)))
        shutil.rmtree(isolated)
    isolated=receipt.get('isolated')
    if isolated and Path(isolated).exists():
        if Path(isolated)!=history.parent/('.retired-'+expected_uid) or files(isolated)!=receipt['source_files']:
            raise ValueError('隔离目录内容变化')
        shutil.rmtree(isolated)
    backup=receipt.get('previous_target')
    if backup and Path(backup).exists():
        expected=formal/'_migration-old'/expected_uid
        if Path(backup)!=expected:raise ValueError('旧副本隔离路径越界')
        old=files(expected)
        bulk=lambda rows:[r for r in rows if r['path']not in ('episode.json','manifest.json','checksums.sha256')]
        if bulk(old)!=bulk(receipt['source_files']):raise ValueError('旧隔离副本变化')
        shutil.rmtree(expected)
    receipt.update(status='HISTORY_RETIRED',retirement_approval=approval);atomic(report_file,receipt)
    return receipt


def dispatch(request):
    if not __package__:
        os.environ['DAGGER_VERIFICATION_CACHE']=str(Path(request['formal'])/'_reports/hash-cache-v1')
    operation=request.pop('operation')
    if operation=='archive':return archive(**request)
    if operation=='retire':return retire(**request)
    if operation=='finalize':return finalize(**request)
    if operation=='status':
        source,target,history,formal=bind(request['source'],request['target'],request['history'],request['formal'])
        p=formal/'_reports/migrations'/request['expected_uid']/'receipt.json'
        if not p.exists():return dict(status='NOT_ARCHIVED')
        receipt=json.loads(p.read_text())
        if receipt['source']!=str(source)or receipt['target']!=str(target)or receipt['episode_uid']!=request['expected_uid']:
            raise ValueError('已有归档凭据不匹配')
        if files(target)!=receipt['archive_files']:raise ValueError('正式原包变化，拒绝恢复')
        return receipt
    raise ValueError('未支持的迁移操作')


def finalize(history,formal,expected):
    history,formal=Path(history).absolute(),Path(formal).absolute()
    if history==formal or formal.is_relative_to(history):raise ValueError('历史收尾路径无效')
    for row in expected:
        report=formal/'_reports/migrations'/row['uid']/'receipt.json'
        receipt=json.loads(report.read_text())
        if receipt['status']!='HISTORY_RETIRED' or receipt['target']!=row['target'] or receipt['source']!=row['source']:
            raise ValueError('尚有未完成归并的录制，保留history')
        if Path(row['source']).exists() or files(row['target'])!=receipt['archive_files']:
            raise ValueError('原包归并最终核对未通过')
    if history.exists():
        remaining=[p for p in history.glob('*/*/episode*/episode.json') if p.parent.parent.name in ('A','B','C','D')]
        if remaining:raise ValueError('历史目录出现未列入计划的生产录制，停止收尾')
        # Preserve unclassified upload remnants and synthetic verification data,
        # with their relative asset layout. They are excluded from active inputs.
        review=formal/'_legacy_review'
        if review.exists():raise ValueError('待复核目录已存在，禁止覆盖')
        remainder=files(history);history.rename(review)
        if files(review)!=remainder:raise ValueError('待复核残余目录校验失败')
    result=dict(status='FINALIZED',records=len(expected),history_absent=not history.exists(),
                legacy_review=str(formal/'_legacy_review'))
    atomic(formal/'_reports/migrations/finalization.json',result)
    return result


if __name__=='__main__':
    import sys
    print(json.dumps(dispatch(json.load(sys.stdin)),ensure_ascii=False))
