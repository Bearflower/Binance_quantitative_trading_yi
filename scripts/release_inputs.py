"""宿主文件安装。发布前只暂存。所有写入在外层发布锁内执行。"""
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from contextlib import closing


COMMON = ('docker-compose.yml','docker-compose.logging.yml',
          'scripts/archive_container_logs.sh','scripts/cleanup_compose_created.py',
          'scripts/capture_deploy_receipt.py','scripts/capture_xau_runtime.py',
          'deployment/grid-custody/issue_gate.py',
          'deployment/grid-custody/restore-custody.sh',
          'deployment/systemd/grid-custody-restore.service',
          'deployment/systemd/grid-custody-restore.env',
          'deployment/sampler-id17/idlaunch.py',
          'deployment/host-inspection/server_check.sh',
          'deployment/host-inspection/send_feishu_report.py',
          'deployment/host-inspection/four-labs.json',
          'deployment/host-inspection/activate.py',
          'deployment/funding-restore/funding-schedule-restore.sh',
          'deployment/systemd/trading-funding-schedule-restore.service')
# 仅用于核对旧版安装日志并回收已结束的暂存目录。
LEGACY_TIMERS = ('ai_tuner/ops/hrs_observation.py','ai_tuner/ops/log_retention_check.py')
SQL_DIR = 'database/postgres/init-scripts'
GENERIC = ('full','allocation-reconcile','calibrated-first-create','execution-facts-first-create')


def _host_path(root,name):
    path = Path(root)/name
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('宿主文件路径不是独立真实路径')
    return path


def _content(path):
    fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o7000:
            raise ValueError('发布只接受普通文件')
        return stream.read(),stat.S_IMODE(info.st_mode)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root, mode):
    if mode not in GENERIC:
        return {}
    names = list(COMMON)
    if mode == 'full':
        sql = sorted(p.name for p in _host_path(root,SQL_DIR).iterdir())
        if not sql or any(not re.fullmatch(r'[0-9][A-Za-z0-9_.-]*[.]sql',name) for name in sql):
            raise ValueError('初始化文件清单为空或包含不受管脚本')
        names.extend(SQL_DIR+'/'+name for name in sql)
    return {name:_digest(_content(_host_path(root,name))[0]) for name in names}


def _host_sync(folder):
    fd = os.open(folder,os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace_file(path,content,mode):
    path.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp = Path(f.name)
        try:
            os.fchmod(f.fileno(),mode)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp,path)
            _host_sync(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def _prior(path):
    if not path.exists():
        return None,None
    return _content(path)


def _backup(root):
    folder = _host_path(root,'.release-transactions')
    folder.mkdir(mode=0o700,exist_ok=True)
    if folder.stat().st_uid!=os.geteuid() or stat.S_IMODE(folder.stat().st_mode)!=0o700:
        raise ValueError('备份目录权限异常')
    path = _host_path(folder,'journal.sqlite')
    db = sqlite3.connect(path,isolation_level=None)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('CREATE TABLE IF NOT EXISTS files(id TEXT, name TEXT, old BLOB, mode INTEGER, '
               'newhash TEXT, newmode INTEGER, oldhash TEXT, PRIMARY KEY(id,name))')
    _host_sync(folder)
    return db


def restore_inputs(root,release_id):
    """只恢复已有写入意图、当前仍等于本次新版本的文件。"""
    with closing(_backup(root)) as db:
        for name,old,mode,newhash,newmode,oldhash in db.execute(
                'SELECT name,old,mode,newhash,newmode,oldhash FROM files WHERE id=? ORDER BY rowid DESC',(release_id,)):
            if oldhash == newhash and mode == newmode:
                # 未替换的文件只留摘要，回退时同样不能掩盖漂移。
                content,current_mode = _content(_host_path(root,name))
                if (_digest(content),current_mode) != (oldhash,mode):
                    raise ValueError('未变更文件已漂移')
                continue
            if (_digest(old) if old is not None else None) != oldhash:
                raise ValueError('回退备份摘要不符')
            path = _host_path(root,name)
            current,permissions = _prior(path)
            if (current,permissions)==(old,mode):
                continue
            if current is None or _digest(current)!=newhash or permissions!=newmode:
                raise ValueError('出现第三方版本，保留现场')
            if old is None:
                path.unlink()
                _host_sync(path.parent)
            else:
                replace_file(path,old,mode)
            if _prior(path)!=(old,mode):
                raise ValueError('回退核对失败')


def check_inputs(root,release_id,manifest):
    if not re.fullmatch('[0-9A-F]{8}',release_id):
        raise ValueError('非法发布标识')
    if (root/'.deploy_tmp/ledger-risk-active.json').exists():
        raise ValueError('已有独立发布锁')
    stage = _host_path(root,'.deploy_tmp/inputs-'+release_id)
    if stage.stat().st_uid!=os.geteuid() or stat.S_IMODE(stage.stat().st_mode)!=0o700:
        raise ValueError('输入目录身份不符')
    if not set(COMMON).issubset(manifest):
        raise ValueError('通用输入缺失')
    sql = set(manifest)-set(COMMON)
    if sql:
        if any(not re.fullmatch(SQL_DIR+r'/[0-9][A-Za-z0-9_.-]*[.]sql',name) for name in sql):
            raise ValueError('脚本范围不符')
        live = _host_path(root,SQL_DIR)
        if live.exists() and any(SQL_DIR+'/'+p.name not in sql for p in live.iterdir()):
            raise ValueError('存在清单外的初始化文件')
    targets = []
    for name,digest in manifest.items():
        data,_ = _content(_host_path(stage,name))
        if _digest(data)!=digest:
            raise ValueError('暂存文件摘要不匹配')
        path = _host_path(root,name)
        old,mode = _prior(path)
        targets.append((name,path,old,mode,data,digest))
    return targets


def install(root,release_id,manifest):
    targets = check_inputs(root,release_id,manifest)
    try:
        with closing(_backup(root)) as db:
            for name,path,old,mode,data,digest in targets:
                if _prior(path)!=(old,mode):
                    raise ValueError('宿主前任已变更')
                if old==data:
                    db.execute('INSERT INTO files VALUES(?,?,NULL,?,?,?,?)',
                               (release_id,name,mode,digest,mode,digest))
                    continue
                newmode = mode if mode is not None else (0o755 if name.endswith('.sh') else 0o644)
                db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?)',
                           (release_id,name,old,mode,digest,newmode,_digest(old) if old is not None else None))
                replace_file(path,data,newmode)
                if _content(path)!=(data,newmode):
                    raise ValueError('安装回读不符')
            for name,path,_,_,_,digest in targets:
                if _digest(_content(path)[0])!=digest:
                    raise ValueError('宿主发布终态错误')
    except Exception:
        restore_inputs(root,release_id)
        raise


def _retire_stage(root,release_id,rows):
    if not re.fullmatch('[0-9A-F]{8}',release_id):
        raise ValueError('发布标识异常')
    stage = _host_path(root,'.deploy_tmp/inputs-'+release_id)
    if not stage.exists():
        return
    info = stage.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o700:
        raise ValueError('暂存目录身份异常')
    paths = []
    parents = {stage}
    for name,digest in rows:
        if name not in COMMON + LEGACY_TIMERS and not re.fullmatch(SQL_DIR+r'/[0-9][A-Za-z0-9_.-]*[.]sql',name):
            raise ValueError('不可回收清单外路径')
        path = _host_path(stage,name)
        parents.update(p for p in path.parents if stage in p.parents)
        if path.exists():
            if _digest(_content(path)[0])!=digest:
                raise ValueError('暂存文件已漂移')
            paths.append(path)
    for path in paths:
        path.unlink()
    for folder in sorted(parents,key=lambda p:len(p.parts),reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def retire_inputs(root,db):
    """持有发布锁时回收终态的冗余副本。只按日志筛选，不扫描或递归删除目录。"""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone():
        return
    db.execute('CREATE TABLE IF NOT EXISTS retired_inputs(id TEXT PRIMARY KEY)')
    expired = db.execute("""
        SELECT id FROM (
            SELECT id,rowid AS seq FROM releases WHERE phase IN ('committed','rolled_back')
            AND EXISTS (SELECT 1 FROM files WHERE files.id=releases.id)
            ORDER BY rowid DESC LIMIT -1 OFFSET 2
        ) WHERE id NOT IN (SELECT id FROM retired_inputs) ORDER BY seq DESC LIMIT 16
    """).fetchall()
    for (release_id,) in expired:
        rows = db.execute('SELECT name,newhash FROM files WHERE id=?',(release_id,)).fetchall()
        try:
            _retire_stage(root,release_id,rows)
        except (OSError,ValueError):
            # 保留漂移现场以及其备份，不能影响本次发布。
            continue
        db.execute('UPDATE files SET old=NULL WHERE id=?',(release_id,))
        db.execute('INSERT INTO retired_inputs VALUES(?)',(release_id,))
