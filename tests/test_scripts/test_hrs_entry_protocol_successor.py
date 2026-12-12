"""前瞻配置轮换必须保留全部历史事实。"""
import copy
import hashlib
import json
from pathlib import Path
from uuid import UUID
import pytest
from strategies.hrs.entry_protocol_contract import GUARD_FILES, VERSION, profile_digest


def fixture(tmp_path):
    slot=str(UUID(int=2)); boot=str(UUID(int=3))
    initial=dict(container_id='f'*64,account_id='default',slot_id=slot,credential_fingerprint='a'*64,
        started_at='2026-01-01T00:00:00Z',host_boot_id=boot,daemon_epoch='b'*64)
    baseline=dict(version='hrs_entry_installation_baseline_v2',complete=True,mode='classic_um',
        account_id='default',credential_fingerprint='a'*64,release_sha='c'*40,
        installed_at='2026-01-01T00:00:00Z',guard_files={p:'b'*64 for p in GUARD_FILES},
        ordinary=[],algo=[],runtime_identity=initial)
    path=tmp_path/'baseline.json';path.write_text(json.dumps(baseline));path.chmod(0o600)
    profile=dict(source_version=VERSION,account_id='default',account_mode='classic_um',
        credential_fingerprint='a'*64,guard_files=baseline['guard_files'],release_sha='c'*40,
        installation_baseline_digest=hashlib.sha256(path.read_bytes()).hexdigest(),reviewed_by='installer',
        installed_at=baseline['installed_at'],host_boot_id=boot,daemon_epoch='b'*64)
    profile['profile_hash']=profile_digest(profile)
    boundary=dict(id=1,kind='capture_boundary',account_id='default',created_by='trading_migration_admin',
        observed_at='2026-01-01T00:00:00Z',payload=profile)
    admission=dict(id=1,account_id='default',slot_id=slot,generation=20,container_id='f'*64,
        profile_boundary_id=1,profile_hash=profile['profile_hash'],credential_fingerprint='a'*64,
        producer_started_at=initial['started_at'],admitted_at=initial['started_at'],
        runtime_metadata=initial,created_by='entry_protocol_reviewer')
    stop=dict(account_id='default',slot_id=slot,generation=20,kind='stopped',event_key='e'*64,
        event_time='2026-01-01T00:00:01Z',observed_at='2026-01-01T00:00:01Z',created_by='entry_protocol_reviewer',
        payload=dict(container_id='f'*64,restart_disabled=True,runtime_metadata=dict(initial,
            running=False,restart_disabled=True,finished_at='2026-01-01T00:00:01Z')))
    snapshot=dict(facts=[boundary],runtime=dict(admissions=[admission],boots=[dict(account_id='default',slot_id=slot,
        generation=20,claimed_at=initial['started_at'],credential_fingerprint='a'*64,created_by='trading_user')],events=[stop],transports=[]))
    class Session:
        def __init__(self): self.calls=[];self.snapshot=snapshot;self.inserted=None
        def execute(self,sql): self.calls.append(sql)
        def query_json(self,sql):
            self.calls.append(sql)
            if 'successor:identity' in sql:return dict(current_user='trading_migration_admin',observed_at='2026-01-01T00:00:03Z')
            if 'successor:audit' in sql:return dict(healthy=True)
            if 'hrs:input-counts' in sql:
                return dict(facts=len(self.snapshot['facts']),**{k:len(self.snapshot['runtime'][k]) for k in ('admissions','boots','events','transports')})
            if 'successor:insert' in sql:
                return dict(id=2,observed_at='2026-01-01T00:00:04Z')
            raise AssertionError(sql)
        def copy_json_stream(self, sql):
            self.calls.append(sql)
            meta_obs = (self.snapshot['facts'][0]['observed_at']
                if self.snapshot['facts'] else '2026-01-01T00:00:00Z')
            yield '__meta__', {'observed_at': meta_obs}
            for f in self.snapshot['facts']: yield 'facts', copy.deepcopy(f)
            for row in self.snapshot['runtime']['admissions']: yield 'admissions', copy.deepcopy(row)
            for row in self.snapshot['runtime']['boots']: yield 'boots', copy.deepcopy(row)
            for row in self.snapshot['runtime']['events']: yield 'events', copy.deepcopy(row)
            for row in self.snapshot['runtime']['transports']: yield 'transports', copy.deepcopy(row)
    class Host:
        def prepare(self,**kwargs):
            self.kwargs=kwargs
            return dict(profile,
                installed_at=kwargs['installed_at'],
                guard_files=kwargs['guard_files'],
                release_sha=kwargs['release_sha'],
                runtime_identity=dict(initial, container_id='d'*64, slot_id=slot),
                retired_predecessors=[]), object()
        def verify(self,p):self.profile=p
    kwargs = dict(
        account_id='default', release_sha='d'*40, baseline_path=path,
        guard_files={p:'d'*64 for p in GUARD_FILES},
        expected_boundary_id=1,
        expected_profile_hash=profile['profile_hash'],
        expected_container_id='f'*64,
        expected_slot=slot)
    return Session(),Host(),kwargs


def test_prospective_successor_preserves_baseline_without_exchange_capture(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path);before=copy.deepcopy(session.snapshot)
    result=succeed(session,host,**kwargs)
    assert result['status']=='INSTALLED'
    assert host.profile['installation_baseline_digest']==before['facts'][0]['payload']['installation_baseline_digest']
    assert host.profile['predecessor_boundary_id']==1
    assert host.profile['profile_hash']==profile_digest(host.profile)
    assert session.snapshot==before
    assert host.kwargs['retired_ids']==['f'*64]
    assert session.calls[-1]=='COMMIT'
    assert len(host.profile['guard_files'])==11
    assert not any('UPDATE ' in s or 'DELETE ' in s or 'boot_claim(' in s for s in session.calls)


@pytest.mark.parametrize('bad',['boundary','hash','container','slot','missing_stop','late_stop','revived','baseline_bytes','baseline_mode','baseline_permissions','credentials','mode','host_epoch','unclaimed','audit','extra_guard'])
def test_successor_rejects_unproven_inputs_without_new_boundary(tmp_path,bad):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    if bad=='boundary':kwargs['expected_boundary_id']=9
    elif bad=='hash':kwargs['expected_profile_hash']='e'*64
    elif bad=='container':kwargs['expected_container_id']='e'*64
    elif bad=='slot':kwargs['expected_slot']=str(UUID(int=8))
    elif bad=='missing_stop':session.snapshot['runtime']['events']=[]
    elif bad=='late_stop':session.snapshot['runtime']['events'][0]['observed_at']='2026-01-02T00:00:00Z'
    elif bad=='revived':session.snapshot['runtime']['events'].append(dict(session.snapshot['runtime']['events'][0],kind='observed',event_time='2026-01-01T00:00:02Z'))
    elif bad=='baseline_bytes':kwargs['baseline_path'].write_text('{}')
    elif bad=='baseline_permissions':kwargs['baseline_path'].chmod(0o644)
    elif bad=='baseline_mode':
        body=json.loads(kwargs['baseline_path'].read_text());body['mode']='portfolio_margin';kwargs['baseline_path'].write_text(json.dumps(body))
        p=session.snapshot['facts'][0]['payload'];p['installation_baseline_digest']=hashlib.sha256(kwargs['baseline_path'].read_bytes()).hexdigest();p['profile_hash']=profile_digest(p);kwargs['expected_profile_hash']=p['profile_hash']
    elif bad=='unclaimed':session.snapshot['runtime']['boots']=[]
    elif bad=='extra_guard':kwargs['guard_files']['extra.py']='e'*64
    elif bad=='audit':
        original=session.query_json
        session.query_json=lambda sql:dict(healthy=False) if 'successor:audit' in sql else original(sql)
    else:
        original=host.prepare
        def prepare(**args):
            p,c=original(**args);p[dict(credentials='credential_fingerprint',mode='account_mode',host_epoch='daemon_epoch')[bad]]='wrong';return p,c
        host.prepare=prepare
    result=succeed(session,host,**kwargs)
    assert result['status']=='BLOCKED_DATA'
    assert not any('successor:insert' in s for s in session.calls)
    assert not any(s.startswith('BEGIN') for s in session.calls) or session.calls[-1]=='ROLLBACK'


def test_successor_rejects_historical_admission_profile_mismatch(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    session.snapshot['runtime']['admissions'][0]['credential_fingerprint']='e'*64
    assert succeed(session,host,**kwargs)['status']=='BLOCKED_DATA'


def test_retired_selection_includes_only_existing_proven_and_legacy_containers():
    from scripts.hrs_entry_protocol_successor import SuccessorDockerInstallation
    import subprocess
    host=SuccessorDockerInstallation(runner=lambda *a,**k:subprocess.CompletedProcess(a,0,'1'*64+'\n'+'3'*64+'\n',''))
    assert host.existing_retirements(['1'*64,'2'*64], [{'container_id':'3'*64}])==['1'*64,'3'*64]


def test_full_snapshot_precedes_short_writer_fence(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    assert succeed(session,host,**kwargs)['status']=='INSTALLED'
    read=next(i for i,s in enumerate(session.calls) if 'TO STDOUT' in s and 'entry_protocol_boot_claim' in s)
    lock=next(i for i,s in enumerate(session.calls) if '7183' in s)
    assert read<lock


def test_prefix_drift_after_docker_preflight_waits_without_boundary(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path);original=host.prepare
    def prepare(**args):
        result=original(**args)
        session.snapshot['runtime']['events'].append(dict(session.snapshot['runtime']['events'][0],kind='missing'))
        return result
    host.prepare=prepare
    assert succeed(session,host,**kwargs)['status']=='WAITING'
    assert not any('successor:insert' in s for s in session.calls)


# --- rearm 扩展辅助：按需改造 Host.prepare 返回 epoch 已变的 metadata ---


def _make_epoch_changed_prepare(original_prepare, *, new_host_boot_id=None, new_daemon_epoch=None):
    """返回一个 prepare 函数，在原 metadata 基础上改 daemon_epoch / host_boot_id。

    默认两者都改为新值（模拟主机重启），也可只改其一。
    """
    def prepare(**args):
        meta, client = original_prepare(**args)
        meta = copy.deepcopy(meta)
        if new_host_boot_id is not None:
            meta['host_boot_id'] = new_host_boot_id
        if new_daemon_epoch is not None:
            meta['daemon_epoch'] = new_daemon_epoch
        return meta, client
    return prepare


def test_successor_rearm_epoch_change_with_authorization_succeeds(tmp_path):
    """epoch 变 + rearm 授权齐全 → INSTALLED，rearm 证据写入且 profile_hash 自洽。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    boundary_old = session.snapshot['facts'][0]['payload']
    new_boot = str(UUID(int=999))
    new_epoch = 'c' * 64
    host.prepare = _make_epoch_changed_prepare(host.prepare, new_host_boot_id=new_boot, new_daemon_epoch=new_epoch)
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin', rearm_reason='主机重启维护')
    assert result['status'] == 'INSTALLED'
    # rearm 证据写入
    assert host.profile.get('rearm') == dict(
        predecessor_host_boot_id=boundary_old['host_boot_id'],
        predecessor_daemon_epoch=boundary_old['daemon_epoch'],
        authorized_by='admin', reason='主机重启维护')
    # profile_hash 自洽（含 rearm 字段）
    assert host.profile['profile_hash'] == profile_digest(host.profile)


def test_successor_rearm_epoch_change_without_authorization_rejects(tmp_path):
    """epoch 变 + 未传 rearm 参数 → BLOCKED_DATA + reason=rearm_authorization_missing。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    result = succeed(session, host, **kwargs)
    assert result == dict(status='BLOCKED_DATA', reason='rearm_authorization_missing')


def test_successor_rearm_epoch_unchanged_with_rearm_args_rejects(tmp_path):
    """epoch 未变 + 传了 rearm 参数 → BLOCKED_DATA + reason=rearm_not_required。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    # 不改 host.prepare，metadata 的 epoch 与旧边界一致
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin', rearm_reason='主机重启维护')
    assert result == dict(status='BLOCKED_DATA', reason='rearm_not_required')


@pytest.mark.parametrize('partial_arg', [
    dict(rearm_authorized_by='admin'),                       # 只传 authorized_by
    dict(rearm_reason='主机重启维护'),                        # 只传 reason
])
def test_successor_rearm_arg_pairing_rejects(tmp_path, partial_arg):
    """rearm 参数成对性：只传一个 → rearm_authorization_invalid。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    result = succeed(session, host, **kwargs, **partial_arg)
    assert result == dict(status='BLOCKED_DATA', reason='rearm_authorization_invalid')


@pytest.mark.parametrize('bad_args', [
    # authorized_by 超长（65 字符，上限 64）
    dict(rearm_authorized_by='a' * 65, rearm_reason='ok'),
    # reason 超长（257 字符，上限 256）
    dict(rearm_authorized_by='admin', rearm_reason='r' * 257),
    # 含换行
    dict(rearm_authorized_by='admin\n', rearm_reason='ok'),
    dict(rearm_authorized_by='admin', rearm_reason='host\nreboot'),
    # 含制表
    dict(rearm_authorized_by='\tadmin', rearm_reason='ok'),
    # 含控制字符（0x00）
    dict(rearm_authorized_by='admin\x00', rearm_reason='ok'),
    # 空串
    dict(rearm_authorized_by='', rearm_reason='ok'),
    dict(rearm_authorized_by='admin', rearm_reason=''),
    # 首尾空白（strip 后为空）
    dict(rearm_authorized_by='  ', rearm_reason='ok'),
])
def test_successor_rearm_arg_length_and_charset_rejects(tmp_path, bad_args):
    """rearm 参数长度/字符集边界 → rearm_authorization_invalid。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    result = succeed(session, host, **kwargs, **bad_args)
    assert result == dict(status='BLOCKED_DATA', reason='rearm_authorization_invalid')


def test_successor_rearm_chinese_reason_accepted(tmp_path):
    """中文 reason（可打印 Unicode）可通过字符集校验。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin',
                     rearm_reason='主机重启维护，系统恢复正常运行')
    assert result['status'] == 'INSTALLED'
    assert host.profile['rearm']['reason'] == '主机重启维护，系统恢复正常运行'


def test_successor_rearm_preserves_account_mode_equality(tmp_path):
    """epoch 变 + 授权齐全，但 account_mode 被改 → 仍 BLOCKED_DATA（INV-1 #1 不放松）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    original = host.prepare
    def prepare(**args):
        meta, client = original(**args)
        meta = copy.deepcopy(meta)
        meta['host_boot_id'] = str(UUID(int=999))
        meta['daemon_epoch'] = 'c' * 64
        meta['account_mode'] = 'portfolio_margin'      # 旧边界是 classic_um
        return meta, client
    host.prepare = prepare
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin', rearm_reason='ok')
    assert result == dict(status='BLOCKED_DATA', reason='successor_inputs_or_storage_unproven')


def test_successor_rearm_preserves_credential_equality(tmp_path):
    """epoch 变 + 授权齐全，但 credential_fingerprint 被改 → 仍 BLOCKED_DATA（INV-1 #2 不放松）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    original = host.prepare
    def prepare(**args):
        meta, client = original(**args)
        meta = copy.deepcopy(meta)
        meta['host_boot_id'] = str(UUID(int=999))
        meta['daemon_epoch'] = 'c' * 64
        meta['credential_fingerprint'] = 'z' * 64
        return meta, client
    host.prepare = prepare
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin', rearm_reason='ok')
    assert result == dict(status='BLOCKED_DATA', reason='successor_inputs_or_storage_unproven')


def test_successor_rearm_still_requires_terminal_stop(tmp_path):
    """epoch 变 + 授权齐全，但移除 stop 事件 → 仍 BLOCKED_DATA（INV-1 #7 不放松）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    session.snapshot['runtime']['events'] = []            # 移除 stop 事件
    result = succeed(session, host, **kwargs, rearm_authorized_by='admin', rearm_reason='ok')
    assert result == dict(status='BLOCKED_DATA', reason='successor_inputs_or_storage_unproven')


def test_commit_failure_rolls_back_and_blocks(tmp_path):
    """锁内 INSERT 抛异常 → 辅助函数回滚并 raise，顶层返回 BLOCKED_DATA。

    覆盖 _commit_boundary_under_fence 的异常回滚分支：
    内部 ROLLBACK → raise → succeed catch-all → BLOCKED_DATA；
    session.calls 应含 BEGIN、ROLLBACK 且无 COMMIT。
    """
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    original_query_json = session.query_json

    def query_json(sql):
        session.calls.append(sql)
        if 'successor:insert' in sql:
            raise RuntimeError('boom')
        return original_query_json(sql)
    session.query_json = query_json

    result = succeed(session, host, **kwargs)
    assert result == dict(status='BLOCKED_DATA',
                          reason='successor_inputs_or_storage_unproven')
    assert any(c.startswith('BEGIN ISOLATION LEVEL READ COMMITTED')
               for c in session.calls)
    assert session.calls[-1] == 'ROLLBACK'
    assert 'COMMIT' not in session.calls
    # insert 尝试过（被 raise），但未 COMMIT
    assert any('successor:insert' in c for c in session.calls)


# --- 受控删除证据例外（INV-3 / FR-6 / FR-7）测试 ---


def test_accept_deleted_boot_claimed_at_after_cutoff_rejects(tmp_path):
    """无 stopped + 开关 + container_absent=True + 授权齐全，但 boot claimed_at 晚于 cutoff → BLOCKED。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    # 强制走删除证据分支 + 让 boot claimed_at 晚于 cutoff_ms（boundary observed_at = 2026-01-01T00:00:00Z）
    session.snapshot['runtime']['boots'][0]['claimed_at'] = '2026-01-02T00:00:00Z'
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    host.container_absent = lambda cid: True
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='主机消失',
                     rearm_accept_deleted=True)
    assert result == dict(status='BLOCKED_DATA',
                          reason='successor_inputs_or_storage_unproven')


def test_accept_deleted_epoch_change_with_authorization_and_container_absent_succeeds(tmp_path):
    """无 stopped 事件 + accept_deleted=True + container_absent=True + epoch 变 + 授权齐全 → INSTALLED。

    同时验证：host.profile['deleted_predecessors'] 含旧 container_id，且 profile_hash 自洽。
    """
    from strategies.hrs.entry_protocol_contract import profile_digest
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    boundary_old = session.snapshot['facts'][0]['payload']
    old_cid = boundary_old['credential_fingerprint']  # 旧 admission credential
    # 先取 admission container_id（被当作"已删除"的那个）
    admission_cid = session.snapshot['runtime']['admissions'][-1]['container_id']
    # 移除 stop 事件（强制走删除证据分支）
    session.snapshot['runtime']['events'] = []
    # epoch 变 + container_absent 报告 True
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    host.container_absent = lambda cid: True
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='主机消失，受控重部署',
                     rearm_accept_deleted=True)
    assert result['status'] == 'INSTALLED'
    assert host.profile['deleted_predecessors'] == sorted(set([admission_cid]))
    assert host.profile['profile_hash'] == profile_digest(host.profile)


def test_accept_deleted_container_present_fails(tmp_path):
    """accept_deleted + container_absent=False（容器仍存在）→ 按原逻辑拒绝。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    host.container_absent = lambda cid: False
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='主机消失',
                     rearm_accept_deleted=True)
    assert result['status'] == 'BLOCKED_DATA'
    assert result['reason'] == 'successor_inputs_or_storage_unproven'


def test_accept_deleted_container_absent_raises_fails_closed(tmp_path):
    """accept_deleted + container_absent 抛异常 → catch-all，fail-closed。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    def boom(cid):
        raise RuntimeError('docker inspect timeout')
    host.container_absent = boom
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='主机消失',
                     rearm_accept_deleted=True)
    assert result['status'] == 'BLOCKED_DATA'


def test_accept_deleted_epoch_change_without_authorization_rejects(tmp_path):
    """accept_deleted + epoch 变 + 未传 rearm → rearm_authorization_missing。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    host.prepare = _make_epoch_changed_prepare(host.prepare,
        new_host_boot_id=str(UUID(int=999)), new_daemon_epoch='c' * 64)
    host.container_absent = lambda cid: True
    result = succeed(session, host, **kwargs, rearm_accept_deleted=True)
    assert result == dict(status='BLOCKED_DATA', reason='rearm_authorization_missing')


def test_accept_deleted_epoch_unchanged_without_authorization_rejects(tmp_path):
    """accept_deleted + epoch 未变 + 未传 rearm → rearm_authorization_missing（新 _resolve_rearm 处理）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    host.container_absent = lambda cid: True
    result = succeed(session, host, **kwargs, rearm_accept_deleted=True)
    assert result == dict(status='BLOCKED_DATA', reason='rearm_authorization_missing')


def test_accept_deleted_epoch_unchanged_with_authorization_succeeds(tmp_path, monkeypatch):
    """accept_deleted + epoch 未变 + 显式授权 → INSTALLED；rearm 不含 predecessor epoch；deleted_predecessors 存在。"""
    from scripts.hrs_entry_protocol_successor import succeed
    import scripts.hrs_entry_protocol_successor as module
    from strategies.hrs.entry_protocol_contract import profile_digest
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    admission_cid = session.snapshot['runtime']['admissions'][-1]['container_id']
    host.container_absent = lambda cid: True
    captured = {}
    original = module._commit_boundary_under_fence
    def capture(session, host, profile, **kw):
        captured['profile'] = profile
        return original(session, host, profile, **kw)
    monkeypatch.setattr(module, '_commit_boundary_under_fence', capture)
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='CI recreate 后 admission 记录丢失',
                     rearm_accept_deleted=True)
    assert result['status'] == 'INSTALLED'
    # rearm 只含授权对（epoch 未变路径）
    assert captured['profile'].get('rearm') == dict(authorized_by='admin', reason='CI recreate 后 admission 记录丢失')
    # deleted_predecessors 存在
    assert admission_cid in captured['profile']['deleted_predecessors']
    # profile_hash 自洽
    assert captured['profile']['profile_hash'] == profile_digest(captured['profile'])


def test_epoch_unchanged_with_authorization_without_accept_deleted_still_rejects(tmp_path):
    """epoch 未变 + 传授权但未 accept_deleted → rearm_not_required（不变）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    result = succeed(session, host, **kwargs,
                     rearm_authorized_by='admin', rearm_reason='主机消失')
    assert result == dict(status='BLOCKED_DATA', reason='rearm_not_required')


def test_without_accept_deleted_missing_stop_still_rejects(tmp_path):
    """开关关 + 无 stop 事件（现有 missing_stop 用例语义保持不变）。"""
    from scripts.hrs_entry_protocol_successor import succeed
    session, host, kwargs = fixture(tmp_path)
    session.snapshot['runtime']['events'] = []
    # 无 accept_deleted + 无授权 → 原 missing_stop 行为
    result = succeed(session, host, **kwargs)
    assert result == dict(status='BLOCKED_DATA', reason='successor_inputs_or_storage_unproven')


# --- SuccessorDockerInstallation.container_absent 单元测试 ---


class TestContainerAbsent:
    """伪 runner + subprocess mock 测 container_absent 的判定矩阵。"""

    def _dummy_docker_install(self, runner=lambda *a, **kw: None):
        from scripts.hrs_entry_protocol_successor import SuccessorDockerInstallation
        # 构造实例：只需要 container_absent（直接用 subprocess.run）
        inst = SuccessorDockerInstallation.__new__(SuccessorDockerInstallation)
        inst._runtime_id = 'faked'
        return inst

    def test_no_such_object_stdout(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            return subprocess.CompletedProcess(args=['docker', 'inspect', 'x'],
                                               returncode=1, stdout='',
                                               stderr='Error: No such object: x')
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is True
        finally:
            subprocess.run = original

    def test_no_such_container_stderr(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            return subprocess.CompletedProcess(args=['docker', 'inspect', 'x'],
                                               returncode=1, stdout='',
                                               stderr='Error: No such container: x')
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is True
        finally:
            subprocess.run = original

    def test_permission_denied_returns_false(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            return subprocess.CompletedProcess(args=['docker', 'inspect', 'x'],
                                               returncode=1, stdout='',
                                               stderr='Error: permission denied')
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is False
        finally:
            subprocess.run = original

    def test_returncode_zero_returns_false(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            return subprocess.CompletedProcess(args=['docker', 'inspect', 'x'],
                                               returncode=0, stdout='[{...}]', stderr='')
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is False
        finally:
            subprocess.run = original

    def test_timeout_returns_false(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            raise subprocess.TimeoutExpired(cmd=['docker', 'inspect', 'x'], timeout=2)
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is False
        finally:
            subprocess.run = original

    def test_generic_exception_returns_false(self):
        import subprocess
        inst = self._dummy_docker_install()
        original = subprocess.run
        def fake_run(*a, **kw):
            raise RuntimeError('network broken')
        subprocess.run = fake_run
        try:
            assert inst.container_absent('x') is False
        finally:
            subprocess.run = original
