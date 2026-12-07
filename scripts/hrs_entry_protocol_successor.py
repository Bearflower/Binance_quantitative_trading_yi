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
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from scripts.hrs_entry_protocol_host import PsqlSession, quote, json_literal, _run, inspect_runtime
from scripts.hrs_entry_protocol_install import DockerInstallation, _need, _ms, _reviewed_guards, load_guard_manifest, check_orders
from scripts.hrs_entry_protocol_publish import _snapshot, _profile, CAPTURE_AUDIT_SQL, validated_terminal_stop, _input_counts, _snapshot_counts
from strategies.hrs.entry_protocol_contract import RUNTIME_AUDIT_SQL, VERSION, profile_digest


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


def validate_retirement(snapshot, boundary, *, account_id, cutoff_ms, expected_container_id, expected_slot):
    """全部历史进程需真实终止证明；负面区间和旧 boot 原样保留。"""
    rows=[a for a in snapshot['runtime']['admissions'] if a['account_id']==account_id]
    _need(rows and len({(a['slot_id'],a['generation']) for a in rows})==len(rows),'admission history unproven')
    latest=max(rows,key=lambda a:a['generation'])
    _need(latest['container_id']==expected_container_id and latest['slot_id']==expected_slot
          and str(latest['profile_boundary_id'])==str(boundary['id'])
          and latest['profile_hash']==boundary['payload']['profile_hash'],'predecessor admission changed')
    boots=snapshot['runtime']['boots'];retired=[]
    for a in rows:
        own=_profile(snapshot['facts'],account_id,a['profile_boundary_id'])['payload']
        _need(a['profile_hash']==own['profile_hash'] and a['credential_fingerprint']==own['credential_fingerprint'],'historical admission profile mismatch')
        _need(a['slot_id']==expected_slot,'unexpected historical slot')
        matching=[b for b in boots if b['account_id']==account_id and b['slot_id']==a['slot_id'] and b['generation']==a['generation']]
        _need(len(matching)==1 and matching[0].get('created_by')=='trading_user'
              and matching[0].get('credential_fingerprint')==a['credential_fingerprint'],'committed historical boot required')
        stop=validated_terminal_stop(a,snapshot['runtime']['events'],account_id=account_id,cutoff_ms=cutoff_ms)
        _need(stop is not None and _ms(matching[0]['claimed_at'])<=stop,'terminal predecessor stop required')
        retired.append(a['container_id'])
    return retired


def succeed(session,host,*,account_id,release_sha,baseline_path,guard_files,expected_boundary_id,
            expected_profile_hash,expected_container_id,expected_slot):
    """部署锁由调用者持有；此事务再用账户 writer fence 做不可变前任 CAS。"""
    begun=False
    try:
        _need(re.fullmatch('[a-f0-9]{40}',release_sha) and re.fullmatch('[a-f0-9]{64}',expected_container_id),'invalid successor identity')
        guards=_reviewed_guards(guard_files)
        identity=session.query_json("/* successor:identity */ SELECT jsonb_build_object('current_user',current_user,'observed_at',clock_timestamp())")
        _need(identity['current_user'] in ('postgres','trading_migration_admin'),'privileged successor required')
        at=identity['observed_at'];cutoff=_ms(at)
        for sql in (RUNTIME_AUDIT_SQL,CAPTURE_AUDIT_SQL):
            audit=session.query_json('/* successor:audit */ SELECT row_to_json(a) FROM ('+sql+') a')
            _need(audit.get('healthy') is True,'catalog audit failed')
        snapshot=_snapshot(session,account_id)
        boundary=_profile(snapshot['facts'],account_id,None)
        old=boundary['payload']
        _need(boundary['id']==expected_boundary_id and old['profile_hash']==expected_profile_hash,'predecessor profile changed')
        retired=validate_retirement(snapshot,boundary,account_id=account_id,cutoff_ms=cutoff,
            expected_container_id=expected_container_id,expected_slot=expected_slot)
        origins=[f for f in snapshot['facts'] if f['kind']=='capture_boundary' and f['account_id']==account_id
                 and f['payload'].get('source_version')==VERSION
                 and f['payload'].get('installation_baseline_digest')==old['installation_baseline_digest']]
        origin=min(origins,key=lambda f:int(f['id']))
        baseline_digest=authenticated_baseline(baseline_path,origin)
        if hasattr(host,'existing_retirements'):
            retired=host.existing_retirements(retired,old.get('retired_predecessors',[]))
        metadata,_unused_client=host.prepare(account_id=account_id,release_sha=release_sha,
            guard_files=guards,installed_at=at,retired_ids=retired)
        for k in ('account_mode','credential_fingerprint','host_boot_id','daemon_epoch'):
            _need(metadata.get(k)==old[k],'successor execution binding changed')
        current=metadata.get('runtime_identity') or {}
        _need(current.get('slot_id')==expected_slot and current.get('container_id') not in retired,'new runtime identity required')
        profile=dict(metadata,source_version=VERSION,account_id=account_id,guard_files=guards,release_sha=release_sha,
            installation_baseline_digest=baseline_digest,reviewed_by='host-entry-protocol-successor-v2',
            predecessor_boundary_id=boundary['id'],predecessor_profile_hash=old['profile_hash'],
            installation_baseline_boundary_id=origin['id'])
        profile.pop('profile_hash',None);profile['profile_hash']=profile_digest(profile)
        host.verify(profile)
        expected_counts=_snapshot_counts(snapshot)
        session.execute('BEGIN ISOLATION LEVEL READ COMMITTED');begun=True
        session.execute("SET LOCAL lock_timeout='5s'")
        session.execute("SET LOCAL statement_timeout='5s'")
        session.execute('SELECT pg_advisory_xact_lock(hashtextextended('+quote(account_id)+',7183))')
        fenced_at=time.monotonic()
        for sql in (RUNTIME_AUDIT_SQL,CAPTURE_AUDIT_SQL):
            audit=session.query_json('/* successor:audit */ SELECT row_to_json(a) FROM ('+sql+') a')
            _need(audit.get('healthy') is True,'catalog audit changed')
        if _input_counts(session,account_id)!=expected_counts:
            session.execute('ROLLBACK');begun=False
            return dict(status='WAITING',reason='successor_prefix_changed')
        identity=session.query_json("/* successor:identity */ SELECT jsonb_build_object('current_user',current_user,'observed_at',clock_timestamp())")
        _need(identity['current_user'] in ('postgres','trading_migration_admin'),'privileged successor required')
        cutoff=_ms(identity['observed_at'])
        if hasattr(host,'verify_fence'):host.verify_fence(profile)
        else:host.verify(profile)
        _need(time.monotonic()-fenced_at<5,'successor fence budget exceeded')
        row=session.query_json('/* successor:insert */ INSERT INTO trading.entry_activity_source_fact(account_id,kind,payload) VALUES ('+
            quote(account_id)+",'capture_boundary',"+json_literal(profile)+") RETURNING jsonb_build_object('id',id,'observed_at',observed_at)")
        _need(type(row.get('id')) is int and row['id']>boundary['id'] and _ms(row['observed_at'])>=cutoff,'prospective anchor unproven')
        session.execute('COMMIT');begun=False
        return dict(status='INSTALLED',capture_boundary_id=row['id'],profile_hash=profile['profile_hash'],baseline_digest=baseline_digest,writer_fence_ms=round((time.monotonic()-fenced_at)*1000))
    except Exception:
        if begun:
            try:session.execute('ROLLBACK')
            except Exception:pass
        return dict(status='BLOCKED_DATA',reason='successor_inputs_or_storage_unproven')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('release-sha','baseline-path','guard-manifest','expected-profile-hash','expected-container-id','expected-slot'):
        parser.add_argument('--'+key,required=True)
    parser.add_argument('--expected-boundary-id',type=int,required=True)
    parser.add_argument('--account',default='default');parser.add_argument('--container',default='trading_system-hrs')
    parser.add_argument('--project',type=Path,default=Path('/root/trading_system'))
    args=parser.parse_args(argv)
    with ExitStack() as stack:
        for path in (args.project/'.deploy_tmp/full-regression-driver.lock',args.project/'.deploy_tmp/compose_deploy.lock',args.project/'compose_deploy.lock'):
            handle=stack.enter_context(path.open('a'));fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        session=stack.enter_context(PsqlSession())
        result=succeed(session,SuccessorDockerInstallation(container=args.container),account_id=args.account,
            release_sha=args.release_sha,baseline_path=args.baseline_path,guard_files=load_guard_manifest(args.guard_manifest),
            expected_boundary_id=args.expected_boundary_id,expected_profile_hash=args.expected_profile_hash,
            expected_container_id=args.expected_container_id,expected_slot=args.expected_slot)
    print(json.dumps(result,sort_keys=True));return 0 if result['status']=='INSTALLED' else 2


if __name__=='__main__':raise SystemExit(main())
