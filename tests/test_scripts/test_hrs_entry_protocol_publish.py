import copy
import json
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
from uuid import UUID
import pytest

ROOT=Path(__file__).resolve().parents[2]

def module():
    path=ROOT/'scripts/hrs_entry_protocol_publish.py'
    assert path.exists(), 'publisher must exist'
    spec=importlib.util.spec_from_file_location('entry_publish',path)
    result=importlib.util.module_from_spec(spec);spec.loader.exec_module(result)
    return result

def fixture():
    spec=importlib.util.spec_from_file_location('protocol_fixture',ROOT/'tests/test_allocation_remediation/test_entry_protocol.py')
    source=importlib.util.module_from_spec(spec);spec.loader.exec_module(source)
    facts,runtime=source.fixture()
    p=facts[0]['payload']; p.update(command=['python','-m','strategies.hrs.main'],working_dir='/app',entrypoint=None)
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash']=profile_digest(p);runtime['admissions'][0]['profile_hash']=p['profile_hash']
    stamp='2026-01-01T00:03:00+00:00'
    d=dict(container_id='f'*64,slot_id=str(UUID(int=2)),account_id='default',credential_fingerprint='a'*64,
        started_at='2026-01-01T00:00:00Z',created_at='2026-01-01T00:00:00Z',finished_at=None,
        running=True,healthy=True,restart_count=0,restart_disabled=False,name='hrs-strategy',image_id='x',
        guard_files=p['guard_files'],host_boot_id=p['host_boot_id'],daemon_epoch=p['daemon_epoch'],observed_at=stamp)
    runtime['admissions'][0]['runtime_metadata']=copy.deepcopy(d)
    runtime['events'][0].update(event_time=stamp,observed_at=stamp)
    return facts,runtime,d

class DB:
    def __init__(self,facts,runtime): self.facts=facts;self.runtime=runtime;self.calls=[];self.tx=0;self.audit=True;self.existing=[];self.now='2026-01-01T00:03:00+00:00';self.active=False
    @contextmanager
    def transaction(self,account,*,try_lock=False):
        self.tx+=1;self.active=True;self.calls.append(('begin',self.tx))
        try:
            yield self
            self.calls.append(('commit',self.tx))
        finally:self.active=False
    def query_json(self,sql):
        self.calls.append(('query',sql))
        if 'hrs:runtime-audit' in sql or 'hrs:capture-audit' in sql:return {'healthy':self.audit}
        if 'hrs:snapshot' in sql or 'hrs:observation-snapshot' in sql:return dict(facts=copy.deepcopy(self.facts),runtime=copy.deepcopy(self.runtime),observed_at=self.now)
        if 'hrs:observation-counts' in sql:return dict(facts=sum(f['kind']=='capture_boundary' and f['account_id']=='default' for f in self.facts),**{k:len(self.runtime[k]) for k in ('admissions','events')})
        if 'hrs:observation-clock' in sql:return {'observed_at':self.now}
        if 'hrs:input-counts' in sql:return dict(facts=len(self.facts),**{k:len(self.runtime[k]) for k in ('admissions','boots','events','transports')})
        if 'hrs:existing-certificate' in sql:return self.existing
        raise AssertionError(sql)
    def copy_json_stream(self, sql):
        """mock COPY TO STDOUT 流式产出，语义等价于原 query_json 返回值。"""
        self.calls.append(('copy', sql))
        # 观察快照：只有 capture_boundary facts，且没有 boots/transports 分支
        is_observation = "entry_protocol_boot_claim" not in sql and "transports" not in sql
        events = self.runtime.get('events', [])
        meta = dict(observed_at=self.now)
        if is_observation:
            latest = {}
            other = []
            for event in events:
                if event['kind'] != 'observed':
                    other.append(event)
                else:
                    key = (event['slot_id'], event['generation'])
                    if key not in latest or (event['event_time'], event['id']) > (latest[key]['event_time'], latest[key]['id']):
                        latest[key] = event
            meta.update(event_count=len(events), non_observed=len(other), observed_groups=len(latest))
            events = other + list(latest.values())
        yield '__meta__', meta
        if is_observation:
            facts_pool = [f for f in self.facts if f['kind'] == 'capture_boundary' and f['account_id'] == 'default']
            for f in facts_pool:
                yield 'facts', copy.deepcopy(f)
            for row in self.runtime.get('admissions', []):
                yield 'admissions', copy.deepcopy(row)
            for row in events:
                yield 'events', copy.deepcopy(row)
        else:
            facts_pool = self.facts
            for f in facts_pool:
                yield 'facts', copy.deepcopy(f)
            for row in self.runtime.get('admissions', []):
                yield 'admissions', copy.deepcopy(row)
            for row in self.runtime.get('boots', []):
                yield 'boots', copy.deepcopy(row)
            for row in events:
                yield 'events', copy.deepcopy(row)
            for row in self.runtime.get('transports', []):
                yield 'transports', copy.deepcopy(row)
    def execute(self,sql):self.calls.append(('execute',sql))

class Host:
    def __init__(self,rows):self.rows=rows
    def inspect_runtimes(self,profile,*,observed_at):return copy.deepcopy(self.rows)


def test_missing_account_mode_is_rejected_before_runtime_observation():
    m=module();facts,runtime,descriptor=fixture();db=DB(facts,runtime)
    facts[0]['payload'].pop('account_mode',None)
    from strategies.hrs.entry_protocol_contract import profile_digest
    facts[0]['payload']['profile_hash']=profile_digest(facts[0]['payload'])
    calls=[]
    class UnusedHost:
        def inspect_runtimes(self,*args,**kwargs):
            calls.append(True)
            return [descriptor]
    result=m.publish(db,UnusedHost(),account_id='default',start_ms=1767225610000,end_ms=1767225650000)
    assert result['status']=='BLOCKED_DATA'
    assert calls==[]

def run(m,db,d,**kwargs):
    return m.publish(db,Host([d]),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc),**kwargs)

def test_publication_uses_three_committed_fences_and_full_prefix():
    m=module();f,r,d=fixture();db=DB(f,r)
    result=run(m,db,d)
    assert result['status']=='PUBLISHED'
    assert db.tx==3
    assert all(('commit',n) in db.calls for n in (1,2,3))
    inserts=[s for kind,s in db.calls if kind=='execute']
    assert any('entry_protocol_runtime_event' in s for s in inserts)
    assert any("'protocol_window'" in s for s in inserts)
    assert not any("'capture_boundary'," in s for s in inserts)

@pytest.mark.parametrize('change',['restart','missing','epoch','gap','unhealthy'])
def test_negative_runtime_commits_denial_without_certificate(change):
    m=module();f,r,d=fixture();db=DB(f,r)
    if change=='restart':d['restart_count']=1
    if change=='missing':d['container_id']='e'*64;d['slot_id']=str(UUID(int=44))
    if change=='epoch':d['daemon_epoch']='9'*64
    if change=='gap':r['events'][0]['event_time']='2026-01-01T00:00:01Z'
    if change=='unhealthy':d['healthy']=False
    result=run(m,db,d)
    assert result['status']=='BLOCKED_DATA' and db.tx==1
    assert ('commit',1) in db.calls
    assert any('entry_protocol_runtime_event' in s for k,s in db.calls if k=='execute')
    assert not any("'protocol_window'" in s for k,s in db.calls if k=='execute')

def test_failed_catalog_audit_prevents_publication():
    m=module();f,r,d=fixture();db=DB(f,r);db.audit=False
    result=run(m,db,d)
    assert result['status']=='BLOCKED_DATA'
    assert not any("'protocol_window'" in s for k,s in db.calls if k=='execute')

def test_future_or_insufficient_lag_never_reads_host():
    m=module();f,r,d=fixture();db=DB(f,r)
    result=m.publish(db,Host([d]),account_id='default',start_ms=1,end_ms=1767225780000,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='BLOCKED_DATA' and db.tx==0

def test_source_failure_is_sanitized_and_durable():
    m=module();f,r,d=fixture();db=DB(f,r)
    class BadHost:
        def inspect_runtimes(self,*args,**kwargs):raise ValueError('secret Env key')
    result=m.publish(db,BadHost(),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='BLOCKED_DATA' and 'secret' not in str(result)
    assert ('commit',1) in db.calls


def test_repeat_window_validates_original_cutoff_and_returns_unchanged():
    m=module();f,r,d=fixture();db=DB(f,r)
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225780000)
    db.existing=[dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=proof)]
    db.facts.extend(db.existing)
    db.now='2026-01-01T00:04:00+00:00'
    assert m.publish(db,Host([d]),account_id='default',start_ms=1767225600001,end_ms=1767225601001,clock=lambda:datetime(2026,1,1,0,4,tzinfo=timezone.utc))['status']=='UNCHANGED'
    assert not any("'protocol_window'" in s for k,s in db.calls if k=='execute')


def test_new_admission_requires_later_committed_boot_before_certification():
    m=module();f,r,d=fixture();r['admissions']=[];r['boots']=[];r['events']=[];db=DB(f,r)
    assert run(m,db,d)['status']=='BLOCKED_DATA'
    assert db.tx==1
    assert any('INSERT INTO trading.entry_protocol_runtime_admission' in s for k,s in db.calls if k=='execute')
    assert not any('INSERT INTO trading.entry_protocol_boot_claim' in s for k,s in db.calls if k=='execute')

def test_stopped_event_uses_verified_docker_finish_time_and_restart_fence():
    m=module();f,r,d=fixture();db=DB(f,r)
    d.update(running=False,restart_disabled=True,finished_at='2026-01-01T00:02:00Z',guard_files=None)
    run(m,db,d)
    stopped=[s for k,s in db.calls if k=='execute' and "E'stopped'" in s]
    assert len(stopped)==1
    assert "E'2026-01-01T00:02:00Z'::timestamptz" in stopped[0]
    assert '"restart_disabled":true' in stopped[0]

def test_auto_starts_at_eligible_anchor_and_stops_at_lagged_database_time():
    m=module();f,r,d=fixture();db=DB(f,r)
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='PUBLISHED'
    assert result['start_ms']==1767225600001
    assert result['end_ms']==1767225660000
    queries=[s for k,s in db.calls if k=='copy' and "TO STDOUT" in s and 'entry_protocol_boot_claim' in s]
    assert queries and all("'intent'" in s and "'legacy_intent'" in s and "'protocol_window'" in s for s in queries)

def test_auto_continues_at_previous_valid_certificate_end():
    m=module();f,r,d=fixture();db=DB(f,r)
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225630000,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=proof))
    now='2026-01-01T01:02:30+00:00'
    db.now=now
    r['events'].append(dict(r['events'][0],id=2,event_key='b'*64,event_time=now,observed_at=now))
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,1,2,30,tzinfo=timezone.utc))
    assert result['status']=='PUBLISHED' and result['start_ms']==proof['end_ms']

def test_auto_waits_for_settlement_without_manufacturing_interval():
    m=module();f,r,d=fixture();db=DB(f,r);r['boots'][0]['claimed_at']='2026-01-01T00:02:00Z'
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='WAITING' and not any("'protocol_window'" in s for k,s in db.calls if k=='execute')

def test_auto_does_not_bridge_runtime_denial():
    m=module();f,r,d=fixture();db=DB(f,r);d['restart_count']=1
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='BLOCKED_DATA' and db.tx==1

def test_auto_new_generation_uses_new_boot_anchor_instead_of_old_window_end():
    m=module();f,r,d=fixture()
    prior=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=prior))
    r['admissions'].append(dict(r['admissions'][0],id=2,generation=2,admitted_at='2026-01-01T00:04:00Z'))
    r['boots'].append(dict(r['boots'][0],generation=2,boot_id=str(UUID(int=4)),claimed_at='2026-01-01T00:04:01Z'))
    start,end=m._auto_bounds(dict(facts=f,runtime=r),f[0],'default',1767226080000)
    assert start==1767225841001 and start>prior['end_ms']


def test_auto_corrupt_existing_certificate_cannot_advance_start():
    m=module();f,r,d=fixture();db=DB(f,r)
    p=dict(version='hrs_entry_protocol_v2',capture_boundary_id=1,start_ms=1767225600001,end_ms=1767225650000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='trading_user',observed_at='2026-01-01T00:03:00Z',payload=p))
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='BLOCKED_DATA'


@pytest.mark.parametrize('elapsed_ms',[30000,60000,3599999])
def test_auto_waits_for_hourly_accumulation_but_commits_runtime_observations(elapsed_ms):
    m=module();f,r,d=fixture();db=DB(f,r)
    previous_end=1767225630000
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=previous_end,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=proof))
    # Current observation is independent of the earlier certificate's immutable cutoff.
    current=datetime.fromtimestamp((previous_end+elapsed_ms+120000)/1000,tz=timezone.utc)
    db.now=current.isoformat()
    if current > datetime(2026,1,1,0,3,tzinfo=timezone.utc):
        r['events'].append(dict(r['events'][0],id=2,event_key='b'*64,event_time=db.now,observed_at=db.now))
    result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:current)
    assert result['status']=='WAITING' and result['reason']=='hourly_certificate_interval_pending'
    assert result['eligible_start_ms']==previous_end and result['settled_end_ms']==previous_end+elapsed_ms
    assert ('commit',1) in db.calls and ('commit',2) in db.calls
    assert any('entry_protocol_runtime_event' in s for k,s in db.calls if k=='execute')
    assert not any("'protocol_window'" in s for k,s in db.calls if k=='execute')


def test_new_generation_first_certificate_does_not_wait_an_hour():
    m=module();f,r,d=fixture();db=DB(f,r)
    old=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225601001,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=old))
    admission=r['admissions'][0];boot=r['boots'][0]
    r['admissions'].append(dict(admission,id=2,generation=2,container_id='9'*64,producer_started_at='2026-01-01T00:04:00Z',admitted_at='2026-01-01T00:04:00Z'))
    r['boots'].append(dict(boot,generation=2,boot_id=str(UUID(int=4)),claimed_at='2026-01-01T00:04:01Z'))
    r['events'].append(dict(r['events'][0],id=2,event_key='b'*64,kind='stopped',event_time='2026-01-01T00:03:30Z',observed_at='2026-01-01T00:03:30Z',payload={'container_id':admission['container_id'],'restart_disabled':True}))
    now='2026-01-01T00:07:00+00:00';db.now=now
    r['events'].append(dict(r['events'][0],id=3,event_key='c'*64,generation=2,event_time=now,observed_at=now))
    old_descriptor=dict(d,running=False,restart_disabled=True,finished_at='2026-01-01T00:03:30Z',guard_files=None)
    new_descriptor=dict(d,container_id='9'*64,started_at='2026-01-01T00:04:00Z')
    result=m.publish(db,Host([old_descriptor,new_descriptor]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,7,tzinfo=timezone.utc))
    assert result['status']=='PUBLISHED'
    assert result['start_ms']==1767225841001 and result['end_ms']==1767225900000


def test_hourly_cadence_does_not_apply_to_explicit_manual_intervals():
    m=module();f,r,d=fixture();db=DB(f,r)
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225600500,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=proof))
    assert run(m,db,d)['status']=='PUBLISHED'


def stopped_predecessor_fixture():
    from tests.test_allocation_remediation.test_entry_protocol import terminal_stop_fixture
    facts,runtime=terminal_stop_fixture()
    _,_,d=fixture()
    current=runtime['admissions'][1]
    d.update(container_id=current['container_id'],started_at=current['producer_started_at'])
    runtime['admissions'][1]['runtime_metadata']=copy.deepcopy(d)
    runtime['events'][1].update(event_time='2026-01-01T00:03:00Z',observed_at='2026-01-01T00:03:00Z')
    return facts,runtime,d


def test_cleaned_stopped_predecessor_reuses_durable_proof_without_new_missing():
    m=module();f,r,d=stopped_predecessor_fixture();db=DB(f,r)
    result=m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)
    assert result is None
    assert not any("E'missing'" in sql for kind,sql in db.calls if kind=='execute')


def test_deleted_runtime_without_terminal_stop_is_still_denied():
    m=module();f,r,d=stopped_predecessor_fixture();r['events']=r['events'][1:];db=DB(f,r)
    assert m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)=='runtime_continuity_unproven'
    assert any("E'missing'" in sql for kind,sql in db.calls if kind=='execute')


def test_continuity_gap_is_transient_and_next_observation_recovers():
    """一次 continuity_gap 不应永久阻断；gap 事件时间参与 last_seen 计算。"""
    m=module();f,r,d=stopped_predecessor_fixture();db=DB(f,r)
    a=r['admissions'][-1]
    r['events'].append(dict(account_id='default',slot_id=a['slot_id'],generation=a['generation'],
        kind='continuity_gap',event_time=db.now,observed_at=db.now,event_key='e'*64,
        payload=dict(container_id=a['container_id'],runtime_metadata=d,end_ms=m._ms(db.now),start_ms=m._ms(a['admitted_at']))))
    assert m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000) is None
    assert any("E'observed'" in sql for kind,sql in db.calls if kind=='execute')


# --- 受控删除证据例外：publish 侧认可 deleted_predecessors ---


def test_deleted_predecessors_allows_old_admission_without_stopped_in_observation():
    """边界 deleted_predecessors 含旧容器 + 旧 admission 无 descriptor 无 stopped → 不写 missing。

    旧 admission 因 deleted_predecessors 放行；Host 里 orphan descriptor 触发插入 admission；
    _observe 插入后会强制 denied=True（设计行为：boot claim 由独立动作认证）。
    boundary id 必须 > previous.profile_boundary_id（DB 触发器一致）。
    """
    m=module();f,r,d=stopped_predecessor_fixture()
    old_container = r['admissions'][0]['container_id']
    r['admissions']=r['admissions'][:1]
    r['boots']=r['boots'][:1]
    r['events']=[]
    # boundary id 改为 > previous.profile_boundary_id=1
    f[0]['id'] = 5
    p = f[0]['payload']
    p['deleted_predecessors'] = [old_container]
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    orphan=copy.deepcopy(d); orphan['container_id'] = 'z'*64
    m._observe(db, Host([orphan]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    # 不应写 missing 事件
    assert not any("E'missing'" in sql for kind, sql in db.calls if kind=='execute')
    # orphan 作为新容器，插入 admission（deleted 放行 + 时间单调满足 + boundary id 后序满足）
    assert any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind, sql in db.calls if kind=='execute')


def test_deleted_predecessors_allows_new_container_rearm_when_time_monotonic():
    """旧 admission 无 stopped + deleted 含旧容器 + admitted_at<=started_at → 新容器被插入 admission。

    Host 返回一个全新 descriptor（container_id 不在 admissions 里），
    让 descriptors 循环处理它；previous 是最新 admission，其 container_id 在 deleted 中。
    boundary id 必须 > previous.profile_boundary_id（DB 触发器一致）。
    """
    m=module();f,r,d=stopped_predecessor_fixture()
    # 我们只需要 gen1 admission 作为 previous（latest=gen1），Host 返回一个全新 descriptor
    old_container = r['admissions'][0]['container_id']
    r['admissions']=r['admissions'][:1]
    r['boots']=r['boots'][:1]
    r['events']=[]
    # boundary id 改为 > previous.profile_boundary_id=1
    f[0]['id'] = 5
    # boundary 加 deleted_predecessors
    p = f[0]['payload']
    p['deleted_predecessors'] = [old_container]
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    # Host 里全新 descriptor（container_id 不在 admissions 里，same slot）
    brand_new=copy.deepcopy(d)
    brand_new.update(container_id='z'*64,
                     slot_id=r['admissions'][0]['slot_id'],  # 同 slot
                     started_at='2026-01-01T00:00:03Z',    # 晚于 gen1 admitted_at
                     host_boot_id=p['host_boot_id'], daemon_epoch=p['daemon_epoch'],
                     restart_count=0, running=True, healthy=True, restart_disabled=False)
    # 时间单调：gen1 admitted_at <= 新容器 started_at
    assert m._ms(r['admissions'][0]['admitted_at']) <= m._ms(brand_new['started_at'])
    result = m._observe(db, Host([brand_new]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    # 新容器应该能被插入（previous=gen1 无 stopped，依赖 deleted_predecessors 放行）
    assert any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind,sql in db.calls if kind=='execute')


def test_deleted_predecessors_not_in_list_still_denies():
    """deleted_predecessors 不含旧容器 → 旧 admission 无 descriptor 仍 denied。"""
    m=module();f,r,d=stopped_predecessor_fixture()
    r['admissions']=r['admissions'][:1]
    r['boots']=r['boots'][:1]
    r['events']=[]
    p = f[0]['payload']
    p['deleted_predecessors'] = ['e'*64]
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    orphan=copy.deepcopy(d)
    orphan['container_id'] = 'z'*64
    result = m._observe(db, Host([orphan]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    assert result == 'runtime_continuity_unproven'
    assert any("E'missing'" in sql for kind, sql in db.calls if kind=='execute')


@pytest.mark.parametrize('bad', [None, 'not-a-list', ['f'*64, 123], ''])
def test_deleted_predecessors_fail_closed_on_non_list_or_non_str(bad):
    """deleted_predecessors 非 list 或含非 str → 视为空集，旧 admission 无 descriptor 仍 denied。"""
    m=module();f,r,d=stopped_predecessor_fixture()
    r['admissions']=r['admissions'][:1]
    r['boots']=r['boots'][:1]
    r['events']=[]
    p = f[0]['payload']
    p['deleted_predecessors'] = bad
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    orphan=copy.deepcopy(d)
    orphan['container_id'] = 'z'*64
    result = m._observe(db, Host([orphan]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    assert result == 'runtime_continuity_unproven'
    assert any("E'missing'" in sql for kind, sql in db.calls if kind=='execute')


def test_deleted_predecessors_does_not_override_running_descriptor():
    """deleted 含「仍在运行 descriptor」的容器 → 不走删除放行；应该因 continuity 逻辑处理。

    构造：admission[0] 有 running descriptor 且 container_id 在 deleted 中，但 Host 返回的 descriptor
    显示 running=True → deleted 不应让它被当作终止（observed 逻辑不影响 admission 遍历，这里只测
    admission 遍历时 running descriptor 不在 descriptors dict → 走 d is None 分支，deleted 放行
    后不会因 running 被拒绝；但 descriptor 里 running=True + 仍有 admission 说明它其实活着，
    不应该被 deleted 放行成"不需要 terminal stop"。

    简化：用新容器 admission 分支测：previous（有 stopped 但 stopped_at 晚于 started_at）
    的 container_id 在 deleted 中 → 删除放行条件是 finish is None，若有 stopped 则走原
    finish > started_at 拒绝。deleted 不应覆盖 stopped 分支。
    """
    m=module();f,r,d=stopped_predecessor_fixture()
    old_container = r['admissions'][0]['container_id']
    # 保留 stopped 事件；把 stopped_at 改晚于新容器 started_at（正常应该 deny）
    r['events'][0]['event_time']='2026-01-01T00:01:00Z'  # 晚于 producer_started_at=00:00:02Z
    p = f[0]['payload']
    p['deleted_predecessors'] = [old_container]
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    # Host 返回 gen2 descriptor（正常 running）
    current=copy.deepcopy(d);current.update(container_id=r['admissions'][1]['container_id'], started_at=r['admissions'][1]['producer_started_at'])
    result = m._observe(db, Host([current]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    # stopped is not None，finish=00:01:00 > started_at=00:00:02 → deny；deleted 不应覆盖
    assert result == 'runtime_continuity_unproven' or not any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind,sql in db.calls if kind=='execute')


def test_deleted_predecessors_rejects_when_predecessor_admitted_after_new_started():
    """deleted 含 previous + admitted_at > 新容器 started_at（时间不单调）→ deny。"""
    m=module();f,r,d=stopped_predecessor_fixture()
    old_container = r['admissions'][0]['container_id']
    r['admissions']=r['admissions'][:2]
    r['boots']=r['boots'][:2]
    r['events']=[]
    # 反转时间：让 previous.admitted_at > 新容器 started_at
    r['admissions'][0]['admitted_at']='2026-01-01T00:00:05Z'  # 晚于 00:00:02
    p = f[0]['payload']; p['deleted_predecessors'] = [old_container]
    from strategies.hrs.entry_protocol_contract import profile_digest
    p['profile_hash'] = profile_digest(p)
    db=DB(f,r)
    brand_new=copy.deepcopy(d)
    brand_new.update(container_id='z'*64, slot_id=r['admissions'][0]['slot_id'],
                     started_at='2026-01-01T00:00:02Z', host_boot_id=p['host_boot_id'],
                     daemon_epoch=p['daemon_epoch'], restart_count=0, running=True, healthy=True, restart_disabled=False)
    result = m._observe(db, Host([brand_new]), dict(runtime=r, observed_at=db.now), f[0], 'default', 120000)
    assert not any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind,sql in db.calls if kind=='execute')


def test_absent_stopped_predecessor_can_rearm_only_after_its_proven_finish():
    m=module();f,r,d=stopped_predecessor_fixture();r['admissions']=r['admissions'][:1];r['boots']=r['boots'][:1];r['events']=r['events'][:1];db=DB(f,r)
    m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)
    assert any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind,sql in db.calls if kind=='execute')


def test_observer_timer_uses_30_second_cadence_without_relaxing_proof_horizon():
    text=(ROOT/'deployment/hrs-entry-protocol/hrs-entry-protocol.timer').read_text()
    assert 'OnUnitActiveSec=30' in text and 'OnBootSec=30' in text


def test_healthy_120112ms_observation_gap_remains_a_real_continuity_denial():
    m=module();f,r,d=fixture();db=DB(f,r)
    r['events'][0].update(event_time='2026-01-01T00:00:59.888Z',observed_at='2026-01-01T00:00:59.888Z')
    assert m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)=='runtime_continuity_unproven'
    assert any("E'continuity_gap'" in sql for kind,sql in db.calls if kind=='execute')


@pytest.mark.parametrize('bad',['creator','container','restart','finish','start','host'])
def test_deleted_predecessor_cannot_rearm_using_forged_terminal_proof(bad):
    m=module();f,r,d=stopped_predecessor_fixture()
    r['admissions']=r['admissions'][:1];r['boots']=r['boots'][:1];r['events']=r['events'][:1]
    stop=r['events'][0];actual=stop['payload']['runtime_metadata']
    if bad=='creator':stop['created_by']='trading_user'
    elif bad=='container':actual['container_id']='b'*64
    elif bad=='restart':actual['restart_disabled']=False
    elif bad=='finish':actual['finished_at']='2026-01-01T00:00:02Z'
    elif bad=='start':actual['started_at']='2026-01-01T00:00:01Z'
    elif bad=='host':actual['host_boot_id']=str(UUID(int=99))
    db=DB(f,r)
    assert m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)=='runtime_continuity_unproven'
    assert not any('INSERT INTO trading.entry_protocol_runtime_admission' in sql for kind,sql in db.calls if kind=='execute')


def test_missing_retired_container_with_later_live_negative_cannot_reuse_stop():
    m=module();f,r,d=stopped_predecessor_fixture();stop=r['events'][0];admission=r['admissions'][0]
    r['events'].append(dict(stop,id=3,kind='continuity_gap',event_time='2026-01-01T00:00:02Z',
        observed_at='2026-01-01T00:00:02Z',event_key='e'*64,payload=dict(container_id=admission['container_id'],
        runtime_metadata=dict(admission['runtime_metadata'],running=True,restart_disabled=False))))
    db=DB(f,r)
    assert m._observe(db,Host([d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)=='runtime_continuity_unproven'
    assert any("E'missing'" in sql for kind,sql in db.calls if kind=='execute')


def test_observation_fence_does_not_load_unrelated_intents_or_certificate_prefix():
    m=module();f,r,d=fixture();db=DB(f,r)
    assert run(m,db,d)['status']=='PUBLISHED'
    copies=[sql for kind,sql in db.calls if kind=='copy']
    # 观察快照：只有 capture_boundary facts，不含 boot/transport 分支
    observation=[sql for sql in copies if "TO STDOUT" in sql and 'entry_protocol_boot_claim' not in sql]
    assert len(observation)==1
    assert "kind='capture_boundary'" in observation[0]
    for unused in ("'intent'","'legacy_intent'","'intent_state'","'protocol_window'",'entry_protocol_boot_claim','entry_protocol_transport_receipt'):
        assert unused not in observation[0]
    # 停机与间断原行全部保留，存活按事件时刻取每代最新一条，原始总数仍受围栏保护。
    assert 'entry_protocol_runtime_event' in observation[0]
    assert 'LIMIT' not in observation[0] and "kind <> 'observed'" in observation[0]
    assert 'DISTINCT ON (slot_id,generation)' in observation[0] and 'event_time DESC,id DESC' in observation[0]
    # 输入快照：5 类 facts 白名单 + boots + transports
    snapshot=[sql for sql in copies if "TO STDOUT" in sql and 'entry_protocol_boot_claim' in sql]
    assert len(snapshot)==1


def test_repeated_identical_validated_stopped_descriptor_does_not_append_again():
    m=module();f,r,d=stopped_predecessor_fixture();db=DB(f,r)
    old=copy.deepcopy(r['events'][0]['payload']['runtime_metadata'])
    old['observed_at']=db.now
    original=copy.deepcopy(r['events'])
    assert m._observe(db,Host([old,d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000) is None
    assert not any("E'stopped'" in sql for k,sql in db.calls if k=='execute')
    assert r['events']==original


@pytest.mark.parametrize('change',['restart_count','started_at','finished_at','host_boot_id','daemon_epoch'])
def test_changed_stopped_descriptor_is_never_deduplicated(change):
    m=module();f,r,d=stopped_predecessor_fixture();db=DB(f,r)
    old=copy.deepcopy(r['events'][0]['payload']['runtime_metadata']);old['observed_at']=db.now
    if change=='restart_count':old[change]=1
    if change=='started_at':old[change]='2026-01-01T00:00:00.5Z'
    if change=='finished_at':old[change]='2026-01-01T00:00:02Z'
    if change=='host_boot_id':old[change]=str(UUID(int=99))
    if change=='daemon_epoch':old[change]='a'*64
    m._observe(db,Host([old,d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)
    assert any("E'stopped'" in sql for k,sql in db.calls if k=='execute')


def test_stopped_dedupe_preserves_later_contrary_live_proof_denial():
    m=module();f,r,d=stopped_predecessor_fixture();stop=r['events'][0];a=r['admissions'][0];db=DB(f,r)
    old=copy.deepcopy(stop['payload']['runtime_metadata']);old['observed_at']=db.now
    r['events'].append(dict(stop,id=3,kind='continuity_gap',event_time='2026-01-01T00:00:02Z',
        observed_at='2026-01-01T00:00:02Z',event_key='e'*64,payload=dict(container_id=a['container_id'],
        runtime_metadata=dict(a['runtime_metadata'],running=True,restart_disabled=False))))
    assert m.validated_terminal_stop(a,r['events'],account_id='default',cutoff_ms=m._ms(db.now)) is None
    m._observe(db,Host([old,d]),dict(runtime=r,observed_at=db.now),f[0],'default',120000)
    assert any("E'stopped'" in sql for k,sql in db.calls if k=='execute')
    assert m.validated_terminal_stop(a,r['events'],account_id='default',cutoff_ms=m._ms(db.now)) is None


def test_certificate_python_runs_only_after_snapshot_commit_and_insert_is_fenced(monkeypatch):
    m=module();f,r,d=fixture();db=DB(f,r);seen=[]
    original=m.build_certificate
    def build(*args,**kwargs):
        assert not db.active and ('commit',2) in db.calls
        seen.append('offlock');return original(*args,**kwargs)
    execute=db.execute
    def checked(sql):
        if "'protocol_window'" in sql:assert db.active and db.tx==3
        execute(sql)
    monkeypatch.setattr(m,'build_certificate',build);db.execute=checked
    assert run(m,db,d)['status']=='PUBLISHED' and seen==['offlock']
    audits=[s for k,s in db.calls if k=='query' and '-audit' in s]
    assert sum('runtime-audit' in sql for sql in audits)==3
    assert sum('capture-audit' in sql for sql in audits)==3


@pytest.mark.parametrize('table',['facts','admissions','boots','events','transports'])
def test_any_immutable_append_during_offlock_computation_defers_without_certificate(monkeypatch,table):
    m=module();f,r,d=fixture();db=DB(f,r)
    original=m.build_certificate
    def build(*args,**kwargs):
        proof=original(*args,**kwargs)
        if table=='facts':f.append(dict(f[0],id=999))
        else:r[table].append({'late_append':True})
        return proof
    monkeypatch.setattr(m,'build_certificate',build)
    result=run(m,db,d)
    assert result['status']=='WAITING' and result['reason']=='certificate_prefix_changed'
    assert db.tx==3 and not any("'protocol_window'" in sql for k,sql in db.calls if k=='execute')


def test_final_immutable_catalog_failure_blocks_even_when_row_counts_match():
    m=module();f,r,d=fixture()
    class Drift(DB):
        def query_json(self,sql):
            if self.tx==3 and '-audit' in sql:return {'healthy':False}
            return super().query_json(sql)
    db=Drift(f,r)
    assert run(m,db,d)['status']=='BLOCKED_DATA'
    assert not any("'protocol_window'" in sql for k,sql in db.calls if k=='execute')


def test_counts_query_covers_all_input_rows_and_never_uses_max_identity():
    m=module();f,r,_=fixture();db=DB(f,r)
    m._input_counts(db,"a'quote")
    sql=db.calls[-1][1]
    assert 'MAX(' not in sql.upper() and 'LIMIT' not in sql.upper()
    assert "kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window')" in sql
    for table in ('entry_activity_source_fact','entry_protocol_runtime_admission','entry_protocol_boot_claim','entry_protocol_runtime_event','entry_protocol_transport_receipt'):assert table in sql
    assert 'cutoff' not in sql and 'event_time' not in sql


def test_previous_certificate_validation_on_hourly_wait_is_off_fence_and_never_cached(monkeypatch):
    m=module();f,r,d=fixture();db=DB(f,r)
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225630000,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at=db.now,payload=proof))
    original=m._certificate.validate_certificate;calls=[]
    def checked(*args,**kwargs):
        assert not db.active and ('commit',2) in db.calls
        calls.append(True);return original(*args,**kwargs)
    monkeypatch.setattr(m._certificate,'validate_certificate',checked)
    for _ in range(2):
        db.tx=0;db.calls=[]
        result=m.publish(db,Host([d]),account_id='default',auto=True,clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
        assert result['status']=='WAITING' and result['reason']=='hourly_certificate_interval_pending'
        assert db.tx==2
    assert len(calls)==2


@pytest.mark.parametrize('marker',['hrs:observation-snapshot','hrs:snapshot'])
def test_full_json_reads_are_outside_fence(marker):
    m=module();f,r,d=fixture()
    class Checked(DB):
        def query_json(self,sql):
            if marker in sql:
                assert not self.active, 'heavy JSON read holds account writer fence'
            return super().query_json(sql)
    db=Checked(f,r)
    assert run(m,db,d)['status']=='PUBLISHED'


@pytest.mark.parametrize('table',['facts','admissions','events'])
@pytest.mark.parametrize('low_id',[False,True])
def test_observation_input_append_defers_before_docker_or_events(table,low_id):
    m=module();f,r,d=fixture();host_calls=[]
    class Drift(DB):
        @contextmanager
        def transaction(self,account,*,try_lock=False):
            if self.tx==0:
                row=dict(f[0] if table=='facts' else r[table][0],id=0 if low_id else 999)
                (f if table=='facts' else r[table]).append(row)
            with super().transaction(account,try_lock=try_lock):yield self
    class CheckedHost(Host):
        def inspect_runtimes(self,*args,**kwargs):
            host_calls.append(True);return super().inspect_runtimes(*args,**kwargs)
    db=Drift(f,r)
    result=m.publish(db,CheckedHost([d]),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result==dict(status='WAITING',reason='observation_prefix_changed')
    assert host_calls==[] and not any(k=='execute' for k,_ in db.calls)


def test_observation_uses_fresh_fenced_database_clock():
    m=module();f,r,d=fixture();seen=[]
    class Fresh(DB):
        def query_json(self,sql):
            if 'hrs:observation-snapshot' in sql:
                result=super().query_json(sql);result['observed_at']='2026-01-01T00:02:59Z';return result
            if 'hrs:observation-clock' in sql:
                assert self.active and self.tx==1
                return {'observed_at':self.now}
            return super().query_json(sql)
    class CheckedHost(Host):
        def inspect_runtimes(self,profile,*,observed_at):
            seen.append(observed_at);return super().inspect_runtimes(profile,observed_at=observed_at)
    db=Fresh(f,r)
    result=m.publish(db,CheckedHost([d]),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result['status']=='PUBLISHED' and seen==[db.now]


@pytest.mark.parametrize('old_count',[1,100])
def test_auto_only_validates_latest_cursor_and_preserves_old_reader_rejection(monkeypatch,old_count):
    m=module();f,r,d=fixture()
    old=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225610000,cutoff_ms=1767225780000)
    latest=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225610000,end_ms=1767225630000,cutoff_ms=1767225780000)
    windows=[dict(id=i+2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=p) for i,p in enumerate((old,latest))]
    f.extend(windows)
    for identity in range(4,4+old_count-1):
        f.append(dict(windows[0],id=identity))
    # A late raw denial invalidates only the old interval, after its cutoff.
    r['events'].append(dict(r['events'][0],id=2,event_key='b'*64,kind='continuity_gap',
        event_time='2026-01-01T00:00:05Z',observed_at='2026-01-01T00:04:00Z',
        payload=dict(start_ms=1767225600001,end_ms=1767225605000)))
    assert m._certificate.validate_certificate(windows[0],f,r,'default') is None
    assert m._certificate.validate_certificate(windows[1],f,r,'default') is not None
    original=m._certificate.validate_certificate;calls=[]
    def checked(fact,*args,**kwargs):
        calls.append(fact['id']);return original(fact,*args,**kwargs)
    monkeypatch.setattr(m._certificate,'validate_certificate',checked)
    assert m._auto_bounds(dict(facts=f,runtime=r),f[0],'default',1767229380000)==(latest['end_ms'],1767229260000)
    assert calls==[3]
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=latest['end_ms'],end_ms=1767225660000,cutoff_ms=1767225780000)
    assert proof['start_ms']==latest['end_ms']
    assert original(windows[0],f,r,'default') is None
    import ai_tuner.allocation.activity_evidence as reader
    assert reader._approved_protocols(f,'default',r,start_ms=old['start_ms'],end_ms=old['end_ms'])==[]


def test_auto_rejects_conflicting_maximum_cursor_before_validation(monkeypatch):
    m=module();f,r,d=fixture()
    p=dict(version='hrs_entry_protocol_v2',capture_boundary_id=1,start_ms=1767225600001,end_ms=1767225630000)
    f.extend(dict(id=i,account_id='default',kind='protocol_window',payload=dict(p,source_id=str(i))) for i in (2,3))
    calls=[]
    monkeypatch.setattr(m._certificate,'validate_certificate',lambda *a: calls.append(True) or {})
    with pytest.raises(ValueError,match='previous_certificate_drift'):
        m._auto_bounds(dict(facts=f,runtime=r),f[0],'default',1767229380000)
    assert not calls


@pytest.mark.parametrize('audit_phase',[1,2,3])
def test_each_fence_audit_failure_prevents_certificate(audit_phase):
    m=module();f,r,d=fixture();host_calls=[]
    class Failed(DB):
        def query_json(self,sql):
            if self.tx==audit_phase and '-audit' in sql:return {'healthy':False}
            return super().query_json(sql)
    class CheckedHost(Host):
        def inspect_runtimes(self,*args,**kwargs):
            host_calls.append(True);return super().inspect_runtimes(*args,**kwargs)
    db=Failed(f,r)
    result=m.publish(db,CheckedHost([d]),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result==dict(status='BLOCKED_DATA',reason='catalog_audit_failed')
    assert not any("'protocol_window'" in sql for k,sql in db.calls if k=='execute')
    if audit_phase==1:assert not host_calls


def test_observation_counts_cover_exact_all_time_scope_and_quote_account():
    m=module();f,r,_=fixture();db=DB(f,r)
    m._observation_counts(db,"a'quote")
    sql=db.calls[-1][1]
    assert sql.count('count(*)')==3 and "kind='capture_boundary'" in sql
    for table in ('entry_activity_source_fact','entry_protocol_runtime_admission','entry_protocol_runtime_event'):
        assert table in sql
    assert "E'a''quote'" in sql
    assert not any(term in sql.lower() for term in ('max(', 'limit', 'cutoff', 'event_time', 'observed_at', 'admitted_at'))


def test_invalid_latest_cursor_never_falls_back_to_older_valid_window(monkeypatch):
    m=module();f,r,d=fixture()
    proof=m.build_certificate(f,r,account_id='default',boundary_id=1,start_ms=1767225600001,end_ms=1767225610000,cutoff_ms=1767225780000)
    f.append(dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-01-01T00:03:00Z',payload=proof))
    f.append(dict(f[-1],id=3,payload=dict(proof,end_ms=1767225630000)))
    original=m._certificate.validate_certificate;calls=[]
    def checked(fact,*args):
        calls.append(fact['id']);return original(fact,*args)
    monkeypatch.setattr(m._certificate,'validate_certificate',checked)
    with pytest.raises(ValueError,match='previous_certificate_drift'):
        m._auto_bounds(dict(facts=f,runtime=r),f[0],'default',1767229380000)
    assert calls==[3]


def test_source_denied_reports_safe_phase_without_changing_durable_denial(capsys):
    m=module();f,r,d=fixture();db=DB(f,r)
    class BadHost:
        def inspect_runtimes(self,*args,**kwargs):
            raise m.HostAdapterError('do not log secret payload',phase='inventory_inspect',code='command_failed',error_class='command_exit',returncode=1)
    result=m.publish(db,BadHost(),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result==dict(status='BLOCKED_DATA',reason='runtime_source_denied')
    assert ('commit',1)in db.calls
    assert any("E'source_denied'"in sql for kind,sql in db.calls if kind=='execute')
    assert not any("'protocol_window'"in sql for kind,sql in db.calls if kind=='execute')
    raw=capsys.readouterr().err
    assert json.loads(raw)==dict(event='hrs_host_source_denied',phase='inventory_inspect',code='command_failed',error_class='command_exit',returncode=1)
    assert 'secret'not in raw


def test_broken_diagnostic_sink_does_not_prevent_durable_source_denial(monkeypatch):
    m=module();f,r,d=fixture();db=DB(f,r)
    class BadHost:
        def inspect_runtimes(self,*args,**kwargs):raise OSError('secret')
    class BrokenSink:
        def write(self,*args):raise OSError('log sink unavailable')
    monkeypatch.setattr(m.sys,'stderr',BrokenSink())
    result=m.publish(db,BadHost(),account_id='default',start_ms=1767225600001,end_ms=1767225601001,
        clock=lambda:datetime(2026,1,1,0,3,tzinfo=timezone.utc))
    assert result==dict(status='BLOCKED_DATA',reason='runtime_source_denied')
    assert ('commit',1)in db.calls
    assert any("E'source_denied'"in sql for kind,sql in db.calls if kind=='execute')


# --- _collect_copy_rows 错误分支单元测试 ---


def test_collect_copy_rows_rejects_unknown_marker_in_snapshot():
    """snapshot 的 copy_json_stream 产出未知 marker → HostAdapterError(unexpected marker)。

    覆盖：_collect_copy_rows（生产 L89-90）的 else 分支。
    """
    m = module()
    class BadSession:
        def copy_json_stream(self, sql):
            yield '__meta__', {'observed_at': '2026-12-10T00:00:00+00:00'}
            yield 'bogus', {'x': 1}  # 未知 marker，不在预期 keys 中
    with pytest.raises(m.HostAdapterError) as exc:
        m._snapshot(BadSession(), 'default')
    assert 'unexpected marker' in str(exc.value)
    assert 'bogus' in str(exc.value)


def test_collect_copy_rows_rejects_missing_meta_in_snapshot():
    """snapshot 的 copy_json_stream 未产出 __meta__ 哨兵行 → HostAdapterError(missing __meta__ observed_at)。

    覆盖：_collect_copy_rows（生产 L91-92）的 observed_at is None 分支。
    """
    m = module()
    class BadSession:
        def copy_json_stream(self, sql):
            yield 'facts', {'id': 1}    # 只有数据行，没有 __meta__
            yield 'events', {'id': 10}
    with pytest.raises(m.HostAdapterError) as exc:
        m._snapshot(BadSession(), 'default')
    assert 'missing __meta__ observed_at' in str(exc.value)


def test_collect_copy_rows_rejects_missing_meta_in_observation_snapshot():
    """observation snapshot 同理：copy_json_stream 未产出 __meta__ → HostAdapterError。

    覆盖：同一生产代码路径 L91-92，通过 _observation_snapshot 入口再次触发。
    """
    m = module()
    class BadSession:
        def copy_json_stream(self, sql):
            yield 'facts', {'id': 1}
            yield 'events', {'id': 10}
    with pytest.raises(m.HostAdapterError) as exc:
        m._observation_snapshot(BadSession(), 'default')
    assert 'missing __meta__ observed_at' in str(exc.value)


# --- COPY SQL 括号形态结构性守护（回归 PostgreSQL 语法 bug） ---


@pytest.mark.parametrize('sql_name', ['snapshot', 'observation'])
def test_copy_sql_union_branches_are_parenthesized(sql_name):
    """每个 UNION ALL 分支（含 __meta__ 哨兵）必须各自加括号。

    PostgreSQL 语法硬要求：含 ORDER BY 的 UNION ALL 各分支必须加括号，
    否则顶层 ORDER BY 后接 UNION 会触发语法错误。
    正确形态：COPY ((SELECT ... ORDER BY ...) UNION ALL (SELECT ...)) TO STDOUT

    验证点：
    - SQL 以 COPY ((SELECT 开头
    - 所有 UNION ALL 后的分支 strip 后以 (SELECT 开头
    - SQL 以 TO STDOUT 结尾
    """
    m = module()
    sql = m._snapshot_copy_sql('default') if sql_name == 'snapshot' \
        else m._observation_snapshot_copy_sql('default')
    # 外层包裹：以 COPY ((SELECT 开头（注意内部双括号）
    assert sql.strip().startswith('COPY ((SELECT'), f'外层括号缺失：{sql[:60]}...'
    # 所有 UNION ALL 分支各自加括号
    branches = sql.split('UNION ALL')[1:]  # 跳过第一个分支（已含在开头）
    assert len(branches) >= 2, '至少应拆出 2 个 UNION ALL 分支'
    for i, branch in enumerate(branches):
        stripped = branch.strip()
        # 每个分支 strip 后以 (SELECT 开头
        assert stripped.startswith('(SELECT'), \
            f'UNION ALL 分支 #{i+1} 未加括号：{stripped[:60]}...'
    # 保持 TO STDOUT 结尾（host 会追加 WITH (FORMAT csv)）
    assert sql.rstrip().endswith('TO STDOUT'), '不得破坏 TO STDOUT 结尾'


# --- _check_rearm_consistency 自洽校验测试 ---


def _make_boundary(boundary_id, predecessor, *, new_host_boot_id=None, new_daemon_epoch=None,
                    add_rearm=True, rearm_override=None):
    """构造一个合法的 capture_boundary fact，其 payload 基于 predecessor 复制，可改 epoch、加 rearm。

    predecessor 可以是 fact dict 或 payload dict；若前者取其 payload。
    返回完整的 fact dict（含 id/kind/account_id/created_by/observed_at/payload）。
    """
    from strategies.hrs.entry_protocol_contract import profile_digest
    pred_p = predecessor['payload'] if 'payload' in predecessor else predecessor
    new_p = copy.deepcopy(pred_p)
    new_p['predecessor_boundary_id'] = boundary_id - 1 if isinstance(boundary_id, int) else None
    # predecessor_profile_hash 链绑定（与 predecessor 的 profile_hash 精确一致）
    if new_p['predecessor_boundary_id'] is not None:
        new_p['predecessor_profile_hash'] = pred_p['profile_hash']
    # 调整 epoch
    if new_host_boot_id is not None:
        new_p['host_boot_id'] = new_host_boot_id
    if new_daemon_epoch is not None:
        new_p['daemon_epoch'] = new_daemon_epoch
    # rearm 证据
    if new_p.get('predecessor_boundary_id') is not None:
        if add_rearm:
            new_p['rearm'] = rearm_override if rearm_override is not None else dict(
                predecessor_host_boot_id=pred_p['host_boot_id'],
                predecessor_daemon_epoch=pred_p['daemon_epoch'],
                authorized_by='admin', reason='主机重启维护')
        else:
            new_p.pop('rearm', None)
    # 重算 profile_hash（确保自洽）
    new_p.pop('profile_hash', None)
    new_p['profile_hash'] = profile_digest(new_p)
    return dict(
        id=boundary_id, kind='capture_boundary', account_id='default',
        created_by='trading_migration_admin',
        observed_at='2026-01-01T00:05:00Z', payload=new_p)


def _build_boundary_chain():
    """构造边界链：首装（id=1，无 predecessor）+ 后继（id=2，带 predecessor_boundary_id，epoch 变+rearm 合法）。"""
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64,
                            add_rearm=True)
    return [first, second]


def test_profile_rearm_epoch_change_with_matching_rearm_passes():
    """epoch 变 + rearm 匹配 predecessor → _profile 通过。"""
    m = module()
    chain = _build_boundary_chain()
    result = m._profile(chain, 'default', 2)
    assert result['id'] == 2
    assert result['payload']['rearm']['predecessor_host_boot_id'] == chain[0]['payload']['host_boot_id']


def test_profile_rearm_epoch_change_without_rearm_is_invalid():
    """epoch 变 + 无 rearm 字典 → profile_invalid。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64,
                            add_rearm=False)
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


def test_profile_rearm_epoch_change_with_mismatched_rearm_is_invalid():
    """epoch 变 + rearm 的 predecessor_epoch 与 predecessor 不符 → profile_invalid。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64,
                            add_rearm=True,
                            rearm_override=dict(
                                predecessor_host_boot_id='wrong-boot-id',
                                predecessor_daemon_epoch='wrong-epoch',
                                authorized_by='admin', reason='ok'))
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


def test_profile_rearm_epoch_unchanged_skips_rearm():
    """epoch 相同 + 无 rearm → _profile 通过（自洽校验跳过 rearm 检查）。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first, new_host_boot_id=None, new_daemon_epoch=None, add_rearm=False)
    result = m._profile([first, second], 'default', 2)
    assert result['id'] == 2


def test_profile_first_boundary_without_predecessor_skips():
    """首装边界（无 predecessor_boundary_id）→ 自洽校验跳过，通过。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    assert first['payload'].get('predecessor_boundary_id') is None
    result = m._profile([first], 'default', 1)
    assert result['id'] == 1


def test_profile_rearm_missing_predecessor_fails_closed():
    """有 predecessor_boundary_id 但候选列表里找不到该 id → profile_invalid（fail-closed）。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64,
                            add_rearm=True)
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([second], 'default', 2)


def test_profile_rearm_malformed_rearm_not_dict_is_invalid():
    """epoch 变 + rearm 非 dict（如字符串）→ profile_invalid。"""
    from strategies.hrs.entry_protocol_contract import profile_digest
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64,
                            add_rearm=True)
    second['payload']['rearm'] = 'this-is-not-a-dict'
    second['payload'].pop('profile_hash', None)
    second['payload']['profile_hash'] = profile_digest(second['payload'])
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


# --- _check_rearm_consistency 链绑定加固测试 ---


def test_profile_rearm_self_reference_is_invalid():
    """predecessor_boundary_id == 自身 id（自引用）→ profile_invalid。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64, add_rearm=True)
    second['payload']['predecessor_boundary_id'] = 2   # 指向自己
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


def test_profile_rearm_larger_pred_id_is_invalid():
    """predecessor_boundary_id > 当前 id（造环）→ profile_invalid。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64, add_rearm=True)
    second['payload']['predecessor_boundary_id'] = 99   # 比 2 大
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


def test_profile_rearm_pred_profile_hash_mismatch_is_invalid():
    """predecessor_profile_hash 与 predecessor 的 profile_hash 不符 → profile_invalid。"""
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64, add_rearm=True)
    second['payload']['predecessor_profile_hash'] = 'x' * 64   # 篡改
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


@pytest.mark.parametrize('rearm_tweak', [
    # 缺 authorized_by 键 → 键集合校验失败
    lambda r: {'predecessor_host_boot_id': r['predecessor_host_boot_id'],
               'predecessor_daemon_epoch': r['predecessor_daemon_epoch'],
               'reason': r['reason']},                            # 缺 authorized_by
    # authorized_by 为空串 → validate_rearm_args 返回 False
    lambda r: {**r, 'authorized_by': ''},
    # reason 含换行 → validate_rearm_args 返回 False
    lambda r: {**r, 'reason': '主机\n重启'},
    # reason 超长 257 → validate_rearm_args 返回 False
    lambda r: {**r, 'reason': 'r' * 257},
    # rearm 多一个未知键 → 键集合校验失败
    lambda r: {**r, 'extra': 'unknown'},
])
def test_profile_rearm_chain_evidence_illegal_is_invalid(rearm_tweak):
    """rearm 证据链异常（缺键/空串/换行/超长/多余键）→ profile_invalid。"""
    from strategies.hrs.entry_protocol_contract import profile_digest
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    second = _make_boundary(2, first,
                            new_host_boot_id=str(UUID(int=99)),
                            new_daemon_epoch='f' * 64, add_rearm=True)
    second['payload']['rearm'] = rearm_tweak(second['payload']['rearm'])
    second['payload'].pop('profile_hash', None)
    second['payload']['profile_hash'] = profile_digest(second['payload'])
    with pytest.raises(ValueError, match='profile_invalid'):
        m._profile([first, second], 'default', 2)


def test_profile_rearm_cross_version_predecessor_with_same_epoch_passes():
    """predecessor 属不同 source_version，但同账户、epoch 相同、链绑定完整 → 通过。

    验证跨版本定位放宽：自洽校验用全量 facts 而非 source_version==VERSION 的子集。
    second 自身仍是 VERSION 才能通过 _profile 的 candidates 过滤。
    """
    from strategies.hrs.entry_protocol_contract import VERSION, profile_digest
    m = module()
    facts, runtime, d = fixture()
    first = facts[0]
    cross_pred_payload = copy.deepcopy(first['payload'])
    cross_pred_payload['source_version'] = 'old-version'
    cross_pred = dict(
        id=5, kind='capture_boundary', account_id='default',
        created_by='trading_migration_admin',
        observed_at='2026-01-01T00:00:00Z', payload=cross_pred_payload)
    second = _make_boundary(10, cross_pred,
                            new_host_boot_id=None, new_daemon_epoch=None, add_rearm=False)
    # 覆盖 predecessor_boundary_id 指向 cross_pred(id=5)，而非默认 10-1=9
    second['payload']['predecessor_boundary_id'] = 5
    second['payload']['predecessor_profile_hash'] = cross_pred['payload']['profile_hash']
    second['payload']['source_version'] = VERSION
    second['payload'].pop('profile_hash', None)
    second['payload']['profile_hash'] = profile_digest(second['payload'])
    result = m._profile([cross_pred, second], 'default', 10)
    assert result['id'] == 10


def test_release_observation_before_full_snapshot_and_block_on_limit(monkeypatch):
    import weakref
    m = module()
    f, r, d = fixture()
    db = DB(f, r)
    original = m._observation_snapshot
    refs = []
    class Rows(list):
        pass
    def observation(*args):
        first = original(*args)
        first['facts'] = Rows(first['facts'])
        refs.append(weakref.ref(first['facts']))
        return first
    def full(*args):
        assert refs[0]() is None
        raise m.CopyLimitError('copy rows limit exceeded')
    monkeypatch.setattr(m, '_observation_snapshot', observation)
    monkeypatch.setattr(m, '_snapshot', full)
    assert run(m, db, d) == dict(status='BLOCKED_DATA', reason='snapshot_input_limit_exceeded')
    assert not any(k == 'execute' and "'protocol_window'" in sql for k, sql in db.calls)


@pytest.mark.parametrize('change',[dict(healthy=False),dict(guard_files={}),dict(running=False)])
def test_bad_gap_remains_negative_through_first_good_observation(monkeypatch,change):
    m=module()
    facts,runtime,desc=fixture()
    db=DB(facts,runtime)
    def record(session,account,a,kind,now,*,start_ms=None,runtime=None):
        payload=dict(container_id=a['container_id'],runtime_metadata=runtime)
        if start_ms is not None:
            payload.update(start_ms=start_ms,end_ms=m._ms(now))
        events=session.runtime['events']
        events.append(dict(events[0],id=len(events)+1,kind=kind,event_time=now,observed_at=now,
                           payload=payload,event_key=f'{len(events)+1:064x}'))
    monkeypatch.setattr(m,'_event',record)
    for minute in (4,5,6):
        db.now=f'2026-01-01T00:0{minute}:00+00:00'
        probe=dict(desc,observed_at=db.now)
        if minute==4:
            probe.update(change)
        m._observe(db,Host([probe]),dict(runtime=runtime,observed_at=db.now),facts[0],'default',120000)
    db.now='2026-01-01T00:07:00+00:00'
    def publish(start,end):
        return m.publish(db,Host([desc]),account_id='default',start_ms=start,end_ms=end,
                         clock=lambda:datetime.fromisoformat(db.now))
    # 失败点后一毫秒至首次恢复前一毫秒，不能得到显式窗口证书。
    assert publish(1767225840001,1767225899999)['status']=='BLOCKED_DATA'
    assert [e['kind'] for e in runtime['events'][1:4]]==['continuity_gap','continuity_gap','observed']
    assert runtime['events'][2]['payload']['end_ms']==1767225900000
    db.now='2026-01-01T00:08:00+00:00'
    assert publish(1767225900001,1767225959999)['status']=='PUBLISHED'


@pytest.mark.parametrize('drift',['missing','duplicate','negative','boolean','observed','gap','same_id'])
def test_compact_observation_rejects_missing_or_duplicated_inputs(drift):
    m=module()
    meta=dict(observed_at='2026-01-01T00:00:00Z',event_count=100,non_observed=1,observed_groups=1)
    if drift=='missing':del meta['event_count']
    if drift=='boolean':meta['observed_groups']=True
    if drift=='negative':meta['event_count']=-1
    class Source:
        def copy_json_stream(self,sql):
            yield '__meta__',meta
            if drift=='duplicate':yield '__meta__',meta
            if drift!='observed':yield 'events',dict(id=1,account_id='default',kind='observed',slot_id='a',generation=1)
            if drift!='gap':yield 'events',dict(id=1 if drift=='same_id' else 2,account_id='default',kind='continuity_gap')
    with pytest.raises(m.HostAdapterError):
        m._observation_snapshot(Source(),'default')
