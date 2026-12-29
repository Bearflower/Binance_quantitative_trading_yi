"""外部效果不明时，按预先固定的信任根、完整读回和独立批准核对日志。

本模块不生成签名，不执行发布、数据库修复或容器操作。
"""
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
from pathlib import Path
import re
import time

from scripts.release_transaction import Blocked, _replace, _require, attestors, journal, read_policy
from scripts.release_inputs import _host_path, _prior, _digest


def encode(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()


def _decode(raw):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise Blocked('重复字段')
        return dict(pairs)
    try:
        obj = json.loads(raw,object_pairs_hook=unique)
        encode(obj)
    except (UnicodeError,TypeError,ValueError) as exc:
        raise Blocked('核对材料不可解析') from exc
    return obj


@contextmanager
def _locked(root):
    if root.resolve()!=root:
        raise Blocked('需要真实绝对路径')
    path = _host_path(root,'.deploy_tmp/compose_deploy.lock')
    with path.open('r+b') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Blocked('外部执行仍持锁') from exc
        with journal(root) as db:
            yield db


def _challenge(db,root,deploy_id):
    row = db.execute('SELECT plan, phase, digest, finished, pin, nonce, started FROM releases '
                     'JOIN effects USING(id) JOIN authority USING(id) WHERE id=?',(deploy_id,)).fetchone()
    if not row or row[1] not in ('apply','undo','verify') or row[3]!=0 or not row[4]:
        raise Blocked('没有可核对的外部意图或未预置信任根')
    raw,_,digest,_,pin,nonce,started = row
    current,credentials = attestors(root)
    _require(current,pin)
    policy = read_policy(credentials['policy'])
    plan = _decode(raw)
    [step] = plan['changes']
    _require(step['after'],digest)
    _require(plan['deploy_id'],deploy_id)
    return dict(id=deploy_id,plan=plan,nonce=nonce,started=started,policy=policy),credentials


def challenge(root: Path, deploy_id: str):
    with _locked(root) as db:
        return _challenge(db,root,deploy_id)[0]


def _authenticate(packet,expected,keys):
    _require(set(packet),{'audit','approval','auditor_mac','operator_mac'})
    audit,approval = packet['audit'],packet['approval']
    for key,role,body in [('auditor',b'audit',audit),('operator',b'approve',approval)]:
        mac = hmac.new(keys[key],role+b'\x00'+encode(body),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac,packet[key+'_mac']):
            raise Blocked('读回或审批签名不匹配')
    _require(set(audit),{'challenge','read_at','observed'})
    _require(set(approval),{'proof','approved_at','state','before','after'})
    _require(encode(audit['challenge']),encode(expected))
    _require(approval['proof'],_digest(encode(audit)))
    read,approved,now = audit['read_at'],approval['approved_at'],int(time.time())
    if (type(read) is not int or type(approved) is not int or not expected['started'] <= read <= approved <= now
            or now-read > expected['policy']['ttl']):
        raise Blocked('核验时间无效')
    for results in (approval['before'], approval['after'], audit['observed']):
        _require(set(results),set(expected['policy']['targets']))
        if not all(re.fullmatch('[0-9a-f]{64}',d) for d in results.values()):
            raise Blocked('核验摘要无效')
    outcome = approval['state']
    if outcome not in ('rolled_back','committed') or approval['before']==approval['after']:
        raise Blocked('外部效果不可区分')
    _require(audit['observed'],approval['after' if outcome=='committed' else 'before'])
    return outcome


def resolve(root: Path, deploy_id: str, raw: bytes):
    """在锁内核验两个独立回执。写入定案后才可补记指针，崩溃只重试同一回执。"""
    packet = _decode(raw)
    with _locked(root) as db:
        old = db.execute('SELECT envelope,result FROM resolutions WHERE id=?',(deploy_id,)).fetchone()
        pointer = _host_path(root,'.release-transactions/active')
        if old:
            _require(old[0],encode(packet))
            outcome = old[1]
            if db.execute('SELECT phase FROM releases WHERE id=?',(deploy_id,)).fetchone()==(outcome,):
                return outcome
        expected,credentials = _challenge(db,root,deploy_id)
        change = expected['plan']['changes'][0]
        if not old:
            outcome = _authenticate(packet,expected,credentials)
        target = change['after' if outcome=='committed' else 'before']
        allowed = {'pending-'+change['after'], change['after']}
        if old or outcome == 'rolled_back':
            allowed.add(target)
        if not pointer.is_file() or pointer.read_text() not in allowed:
            raise Blocked('当前指针与事故不符')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone():
            for name,oldhash,mode,newhash,newmode in db.execute(
                    'SELECT name,oldhash,mode,newhash,newmode FROM files WHERE id=?',(deploy_id,)):
                content,current_mode = _prior(_host_path(root,name))
                _require((_digest(content) if content is not None else None,current_mode),
                         (oldhash,mode) if outcome=='rolled_back' else (newhash,newmode))
        if not old:
            db.execute('INSERT INTO resolutions VALUES(?,?,?)',(deploy_id,encode(packet),outcome))
        _replace(pointer,target)
        db.execute('UPDATE releases SET phase=? WHERE id=?',(outcome,deploy_id))
        return outcome
