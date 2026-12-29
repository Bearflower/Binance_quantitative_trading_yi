"""统一发布事务。只依赖标准库，渲染时可嵌入主机脚本。"""
from __future__ import annotations

from contextlib import closing, contextmanager
if __name__ != '__main__':
    if __package__:
        from .release_inputs import restore_inputs, retire_inputs
    else:
        from release_inputs import restore_inputs, retire_inputs
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile

MODES = frozenset({
    'full', 'xau-review', 'calibrated-first-create', 'execution-facts-first-create',
    'allocation-reconcile', 'ledger-risk-remediation', 'strategy-risk-successor',
    'strategy-risk-followup', 'strategy-stop-followup', 'ai-tuner-trial',
    'income-attribution', 'grid-pm-oneway', 'seven-code-gaps', 'dashboard-performance',
    'grid-subaccount-dashboard',
})
ROTATABLE = {'full','calibrated-first-create','execution-facts-first-create','allocation-reconcile'}


class Blocked(RuntimeError):
    """没有可靠执行边界，禁止发起下一次发布。"""


@dataclass(frozen=True)
class Change:
    name: str
    before: str
    after: str


@dataclass(frozen=True)
class Plan:
    mode: str
    commit: str
    deploy_id: str
    funding: str
    changes: tuple[Change, ...]

    def encode(self):
        if (self.mode not in MODES or not re.fullmatch('[0-9a-fA-F]{40}', self.commit)
                or not re.fullmatch('[0-9A-F]{8}', self.deploy_id)
                or self.funding not in ('keep','rotate')
                or self.funding == 'rotate' and self.mode not in ROTATABLE
                or not self.changes or type(self.changes) is not tuple):
            raise Blocked('发布身份或作用域无效')
        seen = set()
        for item in self.changes:
            if (not re.fullmatch('[a-z0-9][a-z0-9_-]*', item.name) or item.name in seen
                    or item.before == item.after
                    or any(not re.fullmatch('[0-9a-f]{64}', sha) for sha in (item.before,item.after))):
                raise Blocked('目标重复、未变更或摘要非法')
            seen.add(item.name)
        return json.dumps(asdict(self), sort_keys=True, separators=(',', ':'))


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(text.encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp,path)
            _sync(path.parent)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def journal(root):
    directory = root/'.release-transactions'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise Blocked('发布目录身份或权限异常')
    _sync(root)
    with (directory/'lock').open('ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Blocked('已有发布正在执行') from exc
        path = directory/'journal.sqlite'
        if path.is_symlink():
            raise Blocked('发布日志路径无效')
        with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('CREATE TABLE IF NOT EXISTS releases('
                       'id TEXT PRIMARY KEY, plan TEXT NOT NULL, phase TEXT NOT NULL, cursor INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS effects('
                       'id TEXT PRIMARY KEY, digest TEXT NOT NULL, finished INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS authority('
                       'id TEXT PRIMARY KEY, pin TEXT, nonce TEXT, started INTEGER)')
            db.execute('CREATE TABLE IF NOT EXISTS resolutions('
                       'id TEXT PRIMARY KEY, envelope BLOB, result TEXT)')
            _sync(directory)
            yield db


def read_policy(raw):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise Blocked('核对策略字段重复')
        return dict(pairs)
    try:
        policy = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as exc:
        raise Blocked('无法读取核对策略') from exc
    if (not isinstance(policy,dict) or set(policy) != {'targets','environment','account','ttl'}
            or not all(isinstance(policy[k],str) and policy[k].strip() for k in ('environment','account'))
            or type(policy['ttl']) is not int or policy['ttl']<=0):
        raise Blocked('核对策略无效')
    targets = policy['targets']
    if (not isinstance(targets,list) or not all(isinstance(t,str) and t.strip() for t in targets)
            or len(targets)!=len(set(targets)) or not {'files','database','roles'}.issubset(targets)
            or not any(t.startswith('image:') and t[6:].strip() for t in targets)):
        raise Blocked('核对范围不完整')
    return policy


def attestors(root):
    """恢复密钥只能来自项目外预置的私有目录，绝不从待发布制品中取。"""
    parent = root.parent/'.release-attestors'
    if not parent.exists() and not parent.is_symlink():
        return None, {}
    def private(path,mode):
        st = path.lstat()
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode)!=mode or path.is_symlink():
            raise Blocked('恢复凭据权限异常')
    private(parent,0o700)
    data = {}
    for label in ('auditor','operator','policy'):
        path = parent/label
        private(path,0o600)
        if not path.is_file() or path.stat().st_nlink!=1:
            raise Blocked('恢复凭据类型异常')
        data[label] = path.read_bytes()
    if min(len(data['auditor']),len(data['operator']))<32 or data['auditor']==data['operator']:
        raise Blocked('核对和批准需要独立凭据')
    read_policy(data["policy"])
    return hashlib.sha256(b''.join(hashlib.sha256(v).digest() for v in data.values())).hexdigest(),data


def _save(db,plan,phase,index):
    if db.execute('UPDATE releases SET phase=?,cursor=? WHERE id=?',
                  (phase,index,plan.deploy_id)).rowcount != 1:
        raise Blocked('发布记录缺失')


def _require(actual,expected):
    if actual != expected:
        raise Blocked('运行身份与发布清单不一致')


def _undo(db,plan,runtime,index):
    # 包括有意图但回执未知的当前步。先确定每个目标归属，拒绝覆盖外来版本。
    if db.execute('SELECT 1 FROM effects WHERE id=?',(plan.deploy_id,)).fetchone():
        raise Blocked('外部操作已经开始，结果尚未核对，禁止自动回退')
    if isinstance(runtime,ScriptRuntime) and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone():
        restore_inputs(runtime.root,plan.deploy_id)
    _save(db,plan,'undo',index)
    for i in range(index,-1,-1):
        item = plan.changes[i]
        _save(db,plan,'undo',i)
        current = runtime.read(item)
        if current == item.after:
            runtime.revert(item)
        _require(runtime.read(item),item.before)
    for item in plan.changes:
        _require(runtime.read(item),item.before)
    _save(db,plan,'rolled_back',-1)
    return 'rolled_back'


def run(root,plan,runtime):
    """首次执行、同标识重入、崩溃回退共用一个进程锁和持久化日志。"""
    data = plan.encode()
    with journal(Path(root)) as db:
        if db.execute("SELECT 1 FROM releases WHERE phase NOT IN ('committed','rolled_back') "
                      "AND id<>?", (plan.deploy_id,)).fetchone():
            raise Blocked('存在未核对的发布，禁止交错切换')
        if isinstance(runtime,ScriptRuntime):
            retire_inputs(Path(root),db)
        row = db.execute('SELECT plan,phase,cursor FROM releases WHERE id=?',(plan.deploy_id,)).fetchone()
        if row:
            old,phase,index = row
            _require(old,data)
            if phase in ('committed','rolled_back'):
                if phase == 'committed':
                    for item in plan.changes:
                        _require(runtime.read(item),item.after)
                return phase
            if phase not in ('apply','undo','verify') or not -1 <= index < len(plan.changes):
                raise Blocked('发布状态或游标异常')
            # 专用脚本已通过全部原生门禁并同步完成回执，仅日志终态写入中断。
            if (phase in ('apply','verify') and index == 0 and isinstance(runtime,ScriptRuntime)
                    and db.execute('SELECT digest,finished FROM effects WHERE id=?',
                                   (plan.deploy_id,)).fetchone() == (plan.changes[0].after,1)
                    and runtime.read(plan.changes[0]) == plan.changes[0].after):
                _save(db,plan,'committed',index)
                return 'committed'
            return _undo(db,plan,runtime,index)
        # 预置只允许读取与验证，所有前任和制品通过后才可能发生可见切换。
        for item in plan.changes:
            runtime.prepare(item)
            _require(runtime.read(item),item.before)
        if isinstance(runtime, ScriptRuntime):
            pin,_ = attestors(Path(root))
            db.execute("INSERT OR REPLACE INTO authority VALUES(?,?,lower(hex(randomblob(32))),0)",
                       (plan.deploy_id,pin))
        db.execute("INSERT INTO releases VALUES(?,?,'apply',-1)", (plan.deploy_id,data))
        index = -1
        try:
            for step,item in enumerate(plan.changes):
                _require(runtime.read(item),item.before)
                _save(db,plan,'apply',step)
                index = step
                runtime.activate(item)
                _require(runtime.read(item),item.after)
            _save(db,plan,'verify',index)
            runtime.verify(plan)
            for item in plan.changes:
                _require(runtime.read(item),item.after)
        except Exception as failure:
            _undo(db,plan,runtime,index)
            raise Blocked('发布失败，已核验旧版本') from failure
        _save(db,plan,'committed',index)
        return 'committed'


class DirectoryRuntime:
    """本地内容寻址制品。live 中每个服务只存一个摘要，不执行其中的程序。"""
    def __init__(self,root):
        self.root = Path(root)
        for name in ('objects','live'):
            folder = self.root/name
            if folder.is_symlink() or not folder.is_dir():
                raise Blocked('制品目录无效')

    def _check(self,digest):
        if not re.fullmatch('[a-f0-9]{64}',digest):
            raise Blocked('制品身份无效')
        path = self.root/'objects'/digest
        if path.is_symlink() or not path.is_file():
            raise Blocked('缺少不可变制品')
        h = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b''):
                h.update(chunk)
        _require(h.hexdigest(),digest)

    def prepare(self,item):
        self._check(item.before)
        self._check(item.after)

    def read(self,item):
        pointer = self.root/'live'/item.name
        if pointer.is_symlink() or not pointer.is_file() or pointer.stat().st_size != 64:
            raise Blocked('服务指针无效')
        digest = pointer.read_text()
        self._check(digest)
        return digest

    def activate(self,item):
        self._check(item.after)
        _require(self.read(item),item.before)
        _replace(self.root/'live'/item.name,item.after)

    def revert(self,item):
        self._check(item.before)
        _require(self.read(item),item.after)
        _replace(self.root/'live'/item.name,item.before)

    def verify(self,plan):
        for item in plan.changes:
            _require(self.read(item),item.after)


_EFFECT_BARRIER = """
from pathlib import Path
import os, sqlite3, sys, tempfile
old, new, release_id = sys.argv[1:]
pointer = Path('.release-transactions/active')
if pointer.is_symlink() or pointer.read_text() != old:
    raise SystemExit(1)
with sqlite3.connect('file:.release-transactions/journal.sqlite?mode=rw', uri=True) as db:
    db.execute('PRAGMA synchronous=FULL')
    db.execute('INSERT INTO effects VALUES(?,?,0)', (release_id,new))
    if db.execute("UPDATE authority SET started=strftime('%s','now') WHERE id=?", (release_id,)).rowcount!=1:
        raise SystemExit(1)
db.close()
with tempfile.NamedTemporaryFile(dir=pointer.parent, delete=False) as f:
    f.write(('pending-'+new).encode())
    f.flush()
    os.fsync(f.fileno())
os.replace(f.name,pointer)
fd = os.open(pointer.parent,os.O_RDONLY | os.O_DIRECTORY)
os.fsync(fd)
os.close(fd)
"""


class ScriptRuntime:
    """兼容已有全量和专用脚本。脚本内部仍执行其专属权限、镜像和业务闸门。

    外部数据库及交易写入不是本地指针。脚本中断时必须保留不确定状态，
    不能猜测专用脚本回滚成功，不能用重跑或替换镜像冒充恢复。
    """
    def __init__(self,root,body,digest,deploy_id):
        self.deploy_id = deploy_id
        self.root = root
        self.body = body
        self.digest = digest
        self.status = None
        self.pointer = root/'.release-transactions'/'active'
        self.initial = hashlib.sha256(b'initial').hexdigest()

    def prepare(self,item):
        _require(hashlib.sha256(self.body).hexdigest(),self.digest)
        subprocess.run(['bash','-n'],input=self.body,check=True)

    def read(self,item):
        if self.pointer.is_symlink():
            raise Blocked('回执不能是链接')
        if not self.pointer.is_file():
            raise Blocked('外部发布回执缺失')
        return self.pointer.read_text()

    def activate(self,item):
        _require(self.read(item),item.before)
        marker = b'# RELEASE EFFECTS\n'
        if self.body.count(marker) > 1:
            raise Blocked('多个变更边界')
        # 只读预检失败不触发外部写入。原命令和所有 heredoc 保留在同一 shell。
        before, _, after = self.body.partition(marker)
        if not after:
            before, after = b'', self.body
        barrier = (f"python3 -I - {item.before} {item.after} {self.deploy_id} <<'PY_BEGIN_EFFECTS' || exit 1\n"
                   + _EFFECT_BARRIER + "\nPY_BEGIN_EFFECTS\n").encode()
        command = b'set -e\n'+before+barrier+after
        # 沿用外层 flock 的文件描述符，即使父进程退出也不会与另一发布交错。
        self.status = subprocess.run(['bash','-c',command],pass_fds=(9,)).returncode
        if self.status != 0:
            raise Blocked('专用脚本返回失败，保留待核验状态')
        _require(self.read(item),'pending-'+item.after)
        _replace(self.pointer,item.after)
        with closing(sqlite3.connect((self.pointer.parent/'journal.sqlite').as_uri()+'?mode=rw',
                                     uri=True)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            _require(db.execute('UPDATE effects SET finished=1 WHERE id=? AND digest=? AND finished=0',
                                (self.deploy_id,item.after)).rowcount,1)

    def verify(self,plan):
        _require(self.status,0)

    def revert(self,item):
        raise Blocked('涉及外部写入，须按实际服务和数据库回执核对，禁止自动重放')


def dispatch(script, digest, mode, commit, deploy_id, funding):
    """渲染器入口。子脚本只执行验证过的同一份字节，不二次读取磁盘。"""
    marker = b'\n# === RELEASE PAYLOAD ===\n'
    raw = Path(script).read_bytes()
    if raw.count(marker) != 1:
        raise Blocked('无法定位受控脚本')
    body = raw.split(marker)[1]
    _require(hashlib.sha256(body).hexdigest(),digest)
    root = Path.cwd()
    runtime = ScriptRuntime(root,body,digest,deploy_id)
    # 先取上次已确认的发布回执，run 持锁后再次核对前任。首次运行没有历史回执。
    with journal(root) as db:
        if not runtime.pointer.exists() and not db.execute('SELECT 1 FROM releases').fetchone():
            if runtime.pointer.is_symlink():
                raise Blocked('初始回执路径异常')
            _replace(runtime.pointer,runtime.initial)
        existing = db.execute('SELECT plan FROM releases WHERE id=?',(deploy_id,)).fetchone()
        last = db.execute("SELECT plan FROM releases WHERE phase='committed' ORDER BY rowid DESC LIMIT 1").fetchone()
        if existing:
            before = json.loads(existing[0])['changes'][0]['before']
        elif last:
            before = json.loads(last[0])['changes'][0]['after']
        else:
            before = runtime.initial
    plan = Plan(mode,commit,deploy_id,funding,(Change(mode,before,digest),))
    try:
        phase = run(root,plan,runtime)
    except Blocked:
        if runtime.status:
            return runtime.status if runtime.status > 0 else 128-runtime.status
        raise
    return 0 if phase == 'committed' else 1
