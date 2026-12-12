#!/usr/bin/env python3
"""只追加前瞻 HRS 执行配置；复用原始私有基线，绝不读取交易所或创建订单。"""
import argparse
import fcntl
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from scripts.hrs_entry_protocol_host import PsqlSession, quote, json_literal, _run, inspect_runtime
from scripts.hrs_entry_protocol_install import DockerInstallation, _need, _ms, _reviewed_guards, load_guard_manifest, check_orders
from scripts.hrs_entry_protocol_publish import _snapshot, _profile, CAPTURE_AUDIT_SQL, validated_terminal_stop, _input_counts, _snapshot_counts, validate_rearm_args
from strategies.hrs.entry_protocol_contract import RUNTIME_AUDIT_SQL, VERSION, profile_digest


# 协议 reason 枚举固定（不进配置文件）；长度边界/字符集校验由 publish.validate_rearm_args 提供
_REARM_REASON_INVALID = 'rearm_authorization_invalid'
_REARM_REASON_MISSING = 'rearm_authorization_missing'
_REARM_REASON_NOT_REQUIRED = 'rearm_not_required'


class SuccessorBlocked(RuntimeError):
    """只携带 sanitized 固定 reason，不携带运行时 payload / 异常细节。"""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _epoch_changed(old, metadata):
    """(host_boot_id, daemon_epoch) 任一不同即视为 epoch 变更。"""
    return (old.get('host_boot_id') != metadata.get('host_boot_id')
            or old.get('daemon_epoch') != metadata.get('daemon_epoch'))


def _resolve_rearm(old, metadata, authorized_by, reason, accept_deleted=False):
    """三分支判定；epoch 未变 + accept_deleted 允许"仅授权"rearm（不含 predecessor epoch）。"""
    if (authorized_by is None) != (reason is None):
        raise SuccessorBlocked(_REARM_REASON_INVALID)
    provided = authorized_by is not None
    if provided and not validate_rearm_args(authorized_by, reason):
        raise SuccessorBlocked(_REARM_REASON_INVALID)
    changed = _epoch_changed(old, metadata)
    if changed:
        if not provided:
            raise SuccessorBlocked(_REARM_REASON_MISSING)
        return dict(predecessor_host_boot_id=old['host_boot_id'],
                    predecessor_daemon_epoch=old['daemon_epoch'],
                    authorized_by=authorized_by, reason=reason)
    if accept_deleted:
        if not provided:
            raise SuccessorBlocked(_REARM_REASON_MISSING)
        return dict(authorized_by=authorized_by, reason=reason)
    if provided:
        raise SuccessorBlocked(_REARM_REASON_NOT_REQUIRED)
    return None


class SuccessorDockerInstallation(DockerInstallation):
    def verify_fence(self,profile):
        """写锁内只读取当前容器元数据；完整源码和主机清单已在锁外核验。"""
        result=self.runner(['docker','inspect',self._runtime_id],capture_output=True,text=True,timeout=2,check=False)
        _need(result.returncode==0,'runtime fence inspect unavailable')
        raw,=json.loads(result.stdout)
        current=inspect_runtime(raw,profile,observed_at=profile['installed_at'],source_hashes=profile['guard_files'],
            epoch={k:profile[k] for k in ('host_boot_id','daemon_epoch')})
        _need(current['running'] and current['healthy'] and all(current[k]==self._initial_runtime[k] for k in
            ('container_id','started_at','restart_count','credential_fingerprint','account_mode','image_id','slot_id')),'runtime changed before commit')

    def existing_retirements(self, proven, legacy):
        """已删除的历史生产者用不可变终止证明；仍存在的旧容器继续逐个核验。"""
        existing=set(_run(self.runner,['docker','ps','-aq','--no-trunc']).split())
        return sorted(existing & (set(proven)|{r['container_id'] for r in legacy}))

    def container_absent(self, container_id):
        """受控删除证据：docker inspect 明确返回不存在才认为容器已删；其他任何情况视为仍存在。

        仅当 returncode 非 0 且输出含 'no such object' 或 'no such container' → True。
        （设计要求的 fail-closed 原则：网络/权限/超时/其他错误一律当作容器仍存在。）
        """
        try:
            result = subprocess.run(
                ['docker', 'inspect', container_id],
                capture_output=True, text=True, check=False, timeout=2)
        except Exception:
            return False
        if result.returncode == 0:
            return False
        combined = (result.stdout + result.stderr).lower()
        return ('no such object' in combined) or ('no such container' in combined)


def authenticated_baseline(path, origin):
    """字节摘要与原始管理员锚点绑定，不能把当前账户状态冒充初始证据。"""
    path=Path(path);info=path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_uid in (0,os.geteuid())
          and info.st_mode & 0o077==0,'private original baseline required')
    raw=path.read_bytes();p=origin['payload']
    _need(hashlib.sha256(raw).hexdigest()==p['installation_baseline_digest'],'original baseline digest mismatch')
    baseline=json.loads(raw)
    _need(baseline.get('version')=='hrs_entry_installation_baseline_v2' and baseline.get('complete') is True
          and baseline.get('account_id')==p['account_id'] and baseline.get('mode')==p['account_mode']
          and baseline.get('credential_fingerprint')==p['credential_fingerprint']
          and baseline.get('release_sha')==p['release_sha'] and baseline.get('guard_files')==p['guard_files']
          and _ms(baseline['installed_at'])==_ms(p['installed_at']), 'original baseline binding mismatch')
    check_orders(baseline['ordinary']);check_orders(baseline['algo'])
    return p['installation_baseline_digest']


def _terminal_evidence(a, boots, snapshot, *, account_id, cutoff_ms, host, accept_deleted):
    """单个 admission 的终止判定：优先用 terminal stop；若无 stop 且 accept_deleted，则走删除证据分支。

    返回 (stop_ms_or_None, is_deleted)；校验 boot claim（恰好 1 条、trading_user、<= cutoff_ms）。
    终止证明缺失时：若 accept_deleted 且 host.container_absent(a['container_id']) 为 True → (claimed_at, True)；
    其他所有情况 → 抛异常。
    """
    matching = [b for b in boots if b['account_id'] == account_id
                and b['slot_id'] == a['slot_id'] and b['generation'] == a['generation']]
    _need(len(matching) == 1 and matching[0].get('created_by') == 'trading_user'
          and matching[0].get('credential_fingerprint') == a['credential_fingerprint'],
          'committed historical boot required')
    claimed_at = _ms(matching[0]['claimed_at'])
    stop = validated_terminal_stop(a, snapshot['runtime']['events'],
                                  account_id=account_id, cutoff_ms=cutoff_ms)
    if stop is not None:
        _need(claimed_at <= stop, 'terminal predecessor stop required')
        return stop, False
    # 无 stopped 事件 → 受控删除证据分支（同样要求 boot claim 不晚于 cutoff）
    if (accept_deleted and host is not None
            and host.container_absent(a['container_id'])):
        _need(claimed_at <= cutoff_ms, 'deleted predecessor claim after cutoff')
        return claimed_at, True
    _need(False, 'terminal predecessor stop required')


def validate_retirement(snapshot, boundary, host=None, *, account_id, cutoff_ms,
                        expected_container_id, expected_slot, accept_deleted=False):
    """全部历史进程需真实终止证明；负面区间和旧 boot 原样保留。

    返回 (retired, deleted)：retired 含所有有 stopped 证明的 container_id；
    deleted 只含走删除证据分支的 container_id，绝不加入 retired_ids。
    """
    rows = [a for a in snapshot['runtime']['admissions'] if a['account_id'] == account_id]
    _need(rows and len({(a['slot_id'], a['generation']) for a in rows}) == len(rows),
          'admission history unproven')
    latest = max(rows, key=lambda a: a['generation'])
    _need(latest['container_id'] == expected_container_id and latest['slot_id'] == expected_slot
          and str(latest['profile_boundary_id']) == str(boundary['id'])
          and latest['profile_hash'] == boundary['payload']['profile_hash'],
          'predecessor admission changed')
    boots = snapshot['runtime']['boots']
    retired, deleted = [], []
    for a in rows:
        own = _profile(snapshot['facts'], account_id, a['profile_boundary_id'])['payload']
        _need(a['profile_hash'] == own['profile_hash']
              and a['credential_fingerprint'] == own['credential_fingerprint'],
              'historical admission profile mismatch')
        _need(a['slot_id'] == expected_slot, 'unexpected historical slot')
        stop_ms, is_deleted = _terminal_evidence(
            a, boots, snapshot, account_id=account_id, cutoff_ms=cutoff_ms,
            host=host, accept_deleted=accept_deleted)
        if is_deleted:
            deleted.append(a['container_id'])
        else:
            retired.append(a['container_id'])
    return retired, deleted


def _prepare_succeed_inputs(session, host, *, account_id, release_sha, baseline_path,
                             guard_files, expected_boundary_id, expected_profile_hash,
                             expected_container_id, expected_slot, accept_deleted=False):
    """锁外准备段：identity/审计/快照/边界定位/退休证明/基线认证/host.prepare。

    返回 (metadata, old, boundary, retired, deleted, origin, baseline_digest, guards, snapshot)。
    所有输入不变量在此先行校验，失败抛异常由 succeed 的 catch-all 兜住。
    """
    _need(re.fullmatch('[a-f0-9]{40}', release_sha) and re.fullmatch('[a-f0-9]{64}', expected_container_id),
          'invalid successor identity')
    guards = _reviewed_guards(guard_files)
    identity = session.query_json(
        "/* successor:identity */ SELECT jsonb_build_object('current_user',current_user,"
        "'observed_at',clock_timestamp())")
    _need(identity['current_user'] in ('postgres', 'trading_migration_admin'),
          'privileged successor required')
    at = identity['observed_at']; cutoff = _ms(at)
    for sql in (RUNTIME_AUDIT_SQL, CAPTURE_AUDIT_SQL):
        audit = session.query_json('/* successor:audit */ SELECT row_to_json(a) FROM (' + sql + ') a')
        _need(audit.get('healthy') is True, 'catalog audit failed')
    snapshot = _snapshot(session, account_id)
    boundary = _profile(snapshot['facts'], account_id, None)
    old = boundary['payload']
    _need(boundary['id'] == expected_boundary_id and old['profile_hash'] == expected_profile_hash,
          'predecessor profile changed')
    retired, deleted = validate_retirement(
        snapshot, boundary, host, account_id=account_id, cutoff_ms=cutoff,
        expected_container_id=expected_container_id, expected_slot=expected_slot,
        accept_deleted=accept_deleted)
    origins = [f for f in snapshot['facts'] if f['kind'] == 'capture_boundary' and f['account_id'] == account_id
               and f['payload'].get('source_version') == VERSION
               and f['payload'].get('installation_baseline_digest') == old['installation_baseline_digest']]
    origin = min(origins, key=lambda f: int(f['id']))
    baseline_digest = authenticated_baseline(baseline_path, origin)
    if hasattr(host, 'existing_retirements'):
        retired = host.existing_retirements(retired, old.get('retired_predecessors', []))
    metadata, _unused_client = host.prepare(account_id=account_id, release_sha=release_sha,
                                            guard_files=guards, installed_at=at, retired_ids=retired)
    return metadata, old, boundary, retired, deleted, origin, baseline_digest, guards, snapshot


def _commit_boundary_under_fence(session, host, profile, *, account_id, boundary, expected_counts,
                                 baseline_digest):
    """锁内提交段：fence 开启 → 审计复检 → 计数 CAS/WAITING → verify_fence → INSERT → COMMIT。

    内部管理局部 begun；异常时先 ROLLBACK 再 raise，由 succeed 顶层 catch-all 兜住。
    """
    begun = False
    try:
        session.execute('BEGIN ISOLATION LEVEL READ COMMITTED'); begun = True
        session.execute("SET LOCAL lock_timeout='5s'")
        session.execute("SET LOCAL statement_timeout='5s'")
        session.execute('SELECT pg_advisory_xact_lock(hashtextextended(' + quote(account_id) + ',7183))')
        fenced_at = time.monotonic()
        for sql in (RUNTIME_AUDIT_SQL, CAPTURE_AUDIT_SQL):
            audit = session.query_json(
                '/* successor:audit */ SELECT row_to_json(a) FROM (' + sql + ') a')
            _need(audit.get('healthy') is True, 'catalog audit changed')
        if _input_counts(session, account_id) != expected_counts:
            session.execute('ROLLBACK'); begun = False
            return dict(status='WAITING', reason='successor_prefix_changed')
        identity = session.query_json(
            "/* successor:identity */ SELECT jsonb_build_object('current_user',current_user,"
            "'observed_at',clock_timestamp())")
        _need(identity['current_user'] in ('postgres', 'trading_migration_admin'),
              'privileged successor required')
        cutoff = _ms(identity['observed_at'])
        if hasattr(host, 'verify_fence'): host.verify_fence(profile)
        else: host.verify(profile)
        _need(time.monotonic() - fenced_at < 5, 'successor fence budget exceeded')
        row = session.query_json(
            '/* successor:insert */ INSERT INTO trading.entry_activity_source_fact('
            'account_id,kind,payload) VALUES (' +
            quote(account_id) + ",'capture_boundary'," + json_literal(profile) + ')'
            " RETURNING jsonb_build_object('id',id,'observed_at',observed_at)")
        _need(type(row.get('id')) is int and row['id'] > boundary['id']
              and _ms(row['observed_at']) >= cutoff, 'prospective anchor unproven')
        session.execute('COMMIT'); begun = False
        return dict(status='INSTALLED', capture_boundary_id=row['id'],
                    profile_hash=profile['profile_hash'], baseline_digest=baseline_digest,
                    writer_fence_ms=round((time.monotonic() - fenced_at) * 1000))
    except Exception:
        if begun:
            try: session.execute('ROLLBACK')
            except Exception: pass
        raise


def succeed(session, host, *, account_id, release_sha, baseline_path, guard_files,
            expected_boundary_id, expected_profile_hash, expected_container_id, expected_slot,
            rearm_authorized_by=None, rearm_reason=None, rearm_accept_deleted=False):
    """部署锁由调用者持有；此事务再用账户 writer fence 做不可变前任 CAS。"""
    try:
        metadata, old, boundary, retired, deleted, origin, baseline_digest, guards, snapshot = \
            _prepare_succeed_inputs(session, host, account_id=account_id, release_sha=release_sha,
                                     baseline_path=baseline_path, guard_files=guard_files,
                                     expected_boundary_id=expected_boundary_id,
                                     expected_profile_hash=expected_profile_hash,
                                     expected_container_id=expected_container_id,
                                     expected_slot=expected_slot,
                                     accept_deleted=rearm_accept_deleted)
        for k in ('account_mode', 'credential_fingerprint'):
            _need(metadata.get(k) == old[k], 'successor execution binding changed')
        rearm = _resolve_rearm(old, metadata, rearm_authorized_by, rearm_reason,
                               accept_deleted=rearm_accept_deleted)
        current = metadata.get('runtime_identity') or {}
        _need(current.get('slot_id') == expected_slot
              and current.get('container_id') not in retired, 'new runtime identity required')
        profile = dict(metadata, source_version=VERSION, account_id=account_id, guard_files=guards,
                       release_sha=release_sha, installation_baseline_digest=baseline_digest,
                       reviewed_by='host-entry-protocol-successor-v2',
                       predecessor_boundary_id=boundary['id'],
                       predecessor_profile_hash=old['profile_hash'],
                       installation_baseline_boundary_id=origin['id'])
        if rearm is not None:
            profile['rearm'] = rearm
        if deleted:
            profile['deleted_predecessors'] = sorted(set(deleted))
        profile.pop('profile_hash', None); profile['profile_hash'] = profile_digest(profile)
        host.verify(profile)
        expected_counts = _snapshot_counts(snapshot)
        return _commit_boundary_under_fence(session, host, profile, account_id=account_id,
                                            boundary=boundary, expected_counts=expected_counts,
                                            baseline_digest=baseline_digest)
    except SuccessorBlocked as blocked:
        return dict(status='BLOCKED_DATA', reason=blocked.reason)
    except Exception:
        return dict(status='BLOCKED_DATA', reason='successor_inputs_or_storage_unproven')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('release-sha','baseline-path','guard-manifest','expected-profile-hash','expected-container-id','expected-slot'):
        parser.add_argument('--'+key,required=True)
    parser.add_argument('--expected-boundary-id',type=int,required=True)
    parser.add_argument('--account',default='default');parser.add_argument('--container',default='trading_system-hrs')
    parser.add_argument('--project',type=Path,default=Path('/root/trading_system'))
    parser.add_argument('--rearm-authorized-by',default=None)
    parser.add_argument('--rearm-reason',default=None)
    parser.add_argument('--rearm-accept-deleted',action='store_true')
    args=parser.parse_args(argv)
    with ExitStack() as stack:
        for path in (args.project/'.deploy_tmp/full-regression-driver.lock',args.project/'.deploy_tmp/compose_deploy.lock',args.project/'compose_deploy.lock'):
            handle=stack.enter_context(path.open('a'));fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        session=stack.enter_context(PsqlSession())
        result=succeed(session,SuccessorDockerInstallation(container=args.container),account_id=args.account,
            release_sha=args.release_sha,baseline_path=args.baseline_path,guard_files=load_guard_manifest(args.guard_manifest),
            expected_boundary_id=args.expected_boundary_id,expected_profile_hash=args.expected_profile_hash,
            expected_container_id=args.expected_container_id,expected_slot=args.expected_slot,
            rearm_authorized_by=args.rearm_authorized_by,rearm_reason=args.rearm_reason,
            rearm_accept_deleted=args.rearm_accept_deleted)
    print(json.dumps(result,sort_keys=True));return 0 if result['status']=='INSTALLED' else 2


if __name__=='__main__':raise SystemExit(main())
