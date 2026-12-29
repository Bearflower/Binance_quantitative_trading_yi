import asyncio
from pathlib import Path
import pytest
import yaml

from shared import egress_budget as q
from scripts.ops import four_strategy
from ai_tuner.engine import request_budget as b


def test_matching_boot_and_offset_across_linux_time_namespaces(monkeypatch):
    offsets = ['monotonic 0 0\nboottime 0 0\n']
    def read(path):
        if path.name == 'boot_id':
            return 'e9cdaa23-4cc6-49a4-9d15-8285af6b4609'
        assert path.name == 'timens_offsets'
        return offsets[0]
    monkeypatch.setattr(Path, 'read_text', read)
    first = q._clock_id()
    offsets[0] = 'monotonic 1 0\nboottime 0 0'
    assert first != q._clock_id()
    offsets[0] = 'broken'
    with pytest.raises(ValueError):
        q._clock_id()


def test_explicit_compose_shared_directory():
    model = yaml.safe_load(Path('docker-compose.yml').read_text())
    bound = four_strategy.candidate(model, shared_egress=True)['services']
    for name in ('ai-tuner','grid-executor','execution-facts-collector','kline-service',
                 'btc-eth-aggressive-strategy','aggtrade-collector','ai-tuner-funding-schedule'):
        service = bound[name]
        assert q.ENV + '=/run/trading-budget/egress.db' in service['environment']
        mounts = [v for v in service['volumes'] if isinstance(v,dict) and v['target']=='/run/trading-budget']
        assert len(mounts)==1 and mounts[0]['bind']['create_host_path'] is False
        assert mounts[0]['source']=='/var/lib/trading-egress'
    probe = bound['execution-facts-collector']['healthcheck']['test']
    assert probe == ['CMD', 'python', '-ISB', '/app/scripts/execution_facts_health.py']
    assert Path(probe[-1].removeprefix('/app/')).is_file()
    assert 'trading-budget' not in str(bound['postgres'])
    assert 'trading-budget' not in str(four_strategy.candidate(model))
    model['services']['ai-tuner']['environment'].append(q.ENV+'=/other')
    with pytest.raises(ValueError):
        four_strategy.candidate(model, shared_egress=True)


@pytest.mark.asyncio
async def test_four_lanes_cannot_borrow_native_or_cross_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    path = tmp_path/'egress.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q._update(path, 0, False, report=1400)
    with pytest.raises(q.Deferred):
        await q.admit(1)
    with b.attribution_priority('default', deadline=b.time.monotonic()+36):
        assert b.NATIVE_PRIORITY < b._REQUEST_PRIORITY.get() < b.OBSERVATION_PRIORITY
        await asyncio.create_task(q.admit(200))
        with pytest.raises(q.Deferred):
            await q.admit(1)
    assert b._REQUEST_PRIORITY.get() == b.DEFAULT_PRIORITY
    with q.native_sampling():
        await q.admit(161)
        with pytest.raises(q.Deferred):
            await q.admit(40)
    q.observe(429,{'Retry-After':'60'})
    with pytest.raises(q.Deferred):
        await q.admit(1,priority=True)


@pytest.mark.asyncio
async def test_non_main_and_cancelled_attribution_do_not_get_priority(tmp_path,monkeypatch):
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    path = tmp_path/'egress.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q._update(path, 0, False, report=1400)
    with b.attribution_priority('grid',deadline=b.time.monotonic()+36), pytest.raises(q.Deferred):
        await q.admit(1)
    with pytest.raises(asyncio.CancelledError), b.attribution_priority('default',deadline=b.time.monotonic()+36):
        raise asyncio.CancelledError()
    with pytest.raises(q.Deferred):
        await q.admit(1)


@pytest.mark.asyncio
async def test_classic_algo_read_13_symbols_four_windows_cannot_borrow_native(monkeypatch, tmp_path):
    from shared.readonly_client import ReadOnlyBinanceClient
    path = tmp_path/'budget.db'
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q.initialize_four(path)
    client = ReadOnlyBinanceClient('a','b',use_unified_account=False)
    pm = ReadOnlyBinanceClient('a','b',use_unified_account=True)
    q._update(path, 0, False, report=1340)
    with b.attribution_priority('default', deadline=b.time.monotonic()+36):
        for _ in range(13*4):
            await client._admit_egress('/fapi/v1/allAlgoOrders', {'symbol':'ETHUSDT'})
        with pytest.raises(q.Deferred):
            await q.admit(1)
    with q.native_sampling():
        await pm._admit_egress('/fapi/v1/allAlgoOrders', {'symbol':'ETHUSDT'})
        await client._admit_egress('/other/allAlgoOrders', {'symbol':'ETHUSDT'})
        await client._admit_egress('/fapi/v1/allAlgoOrders', {})
        await q.admit(80)
        with pytest.raises(q.Deferred):
            await q.admit(1)


@pytest.mark.asyncio
async def test_real_job_scopes_only_main_attribution(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from ai_tuner.monitor import evidence_jobs as jobs
    from shared.accounting import classic_attribution
    from shared.readonly_client import ReadOnlyBinanceClient
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    path = tmp_path/'budget.db'
    q.initialize_four(path)
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q._update(path, 0, False, report=1400)
    monkeypatch.setattr(jobs,'read_history_acceptance',AsyncMock(return_value=SimpleNamespace(receipt_sha256='proof')))
    async def reconcile(*args,**kwargs):
        assert b._REQUEST_PRIORITY.get() == b.ATTRIBUTION_PRIORITY
        await ReadOnlyBinanceClient('a','b')._admit_egress('/api/v3/account',{})
        await q.admit(195)
        await q.admit(1)
    async def native(*args,**kwargs):
        assert kwargs['attribution']['stage']=='request_budget'
        assert kwargs['attribution']['ready'] is False
        await q.admit(200)
        return {'native':True}
    monkeypatch.setattr(classic_attribution,'reconcile_classic_attribution',reconcile)
    monkeypatch.setattr(jobs,'collect_classic_risk',native)
    result=await jobs.EvidenceJobs._capture_classic_risk(SimpleNamespace(db=None,pm=None,_native_priority=None),{'account_id':'default'})
    assert result['native']


@pytest.mark.asyncio
async def test_window_preflight_no_debit_and_lane_rollover(monkeypatch, tmp_path):
    monkeypatch.setattr(q, '_clock_id', lambda:'linux')
    now = [1000]
    monkeypatch.setattr(q, '_now', lambda:now[0])
    path = tmp_path/'budget.db'
    q.initialize_four(path)
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    await q.admit(600)
    with pytest.raises(q.Deferred):
        await q.admit(1)
    with q.continuous_facts('default'):
        await q.admit(485)
        with pytest.raises(q.Deferred):
            await q.admit(16)
    with q.main_attribution():
        await q.admit(86)
        await q.check_attribution_window(13,4)
        await q.admit(330)
        with pytest.raises(q.Deferred):
            await q.check_attribution_window(13,4)
    with q.continuous_facts('default'):
        await q.admit(15)
    with q.main_attribution():
        await q.admit(84)
    with q.native_sampling():
        await q.admit(200)
    now[0]+=62
    await q.admit(600)
    with pytest.raises(q.Deferred):
        await q.admit(1)


@pytest.mark.parametrize('background', [800, 1200])
def test_rolling_budget_two_fact_cycles_per_minute(tmp_path, monkeypatch, background):
    # Repeated high-rate batches also overlap the final second of the previous minute.
    from contextlib import nullcontext
    monkeypatch.setenv('TRADING_PORTFOLIO', 'four-v1')
    monkeypatch.setattr(q, '_clock_id', lambda: 'synthetic')
    path = tmp_path / 'budget.db'
    q.initialize_four(path)
    events = []
    for minute in range(4):
        start = minute * 60
        for i in range(background // 40):
            events.append((start + 60*i/(background//40), 'aux', 40))
        for offset in (4, 34):
            for i, cost in enumerate([30]*4 + [5]*13):
                events.append((start + offset + i*.2, 'facts', cost))
        for i, cost in enumerate([1,5,40,40,5] + [5]*13 + [5]*52):
            events.append((start + 1 + i*.28, 'attribution', cost))
        for i, cost in enumerate([5,1,5,40,40,5,30,30,5]):
            events.append((start + 23 + i*.3, 'native', cost))
    rejected = set()
    monkeypatch.setattr(q, '_now', lambda: 1000 + when)
    for when, lane, cost in sorted(events):
        scope = {'facts': q.continuous_facts('default'),
                 'attribution': q.main_attribution()}.get(lane, nullcontext())
        with scope:
            try:
                q._update(path, cost, lane == 'native')
            except q.Deferred:
                rejected.add(lane)
    assert rejected == {'aux'}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['ok','cooldown','refill','cancel','facts','short','locked_get','native','ordinary'])
async def test_four_boundary_wait_revalidates_without_holding_slot(tmp_path,monkeypatch,case):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    now=[1000.]
    monkeypatch.setattr(q,'_now',lambda:now[0])
    path=tmp_path/'boundary.db'
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q.initialize_four(path)
    now[0]=1000.999
    q._update(path,1547,True)
    now[0]=1060.25
    sleeps=[]
    async def pause(delay):
        sleeps.append(delay)
        assert 0.75 <= delay < 0.8
        if case=='cancel':
            raise asyncio.CancelledError
        with q.native_sampling():
            await q.admit(1)
        now[0]+=delay
        if case=='cooldown':
            q._update(path,0,False,until=now[0]+60)
        if case=='refill':
            q._update(path,1550,True)
    monkeypatch.setattr(q.asyncio,'sleep',pause)
    if case=='facts':
        with q.continuous_facts('default'):
            await q.admit(185)
            await q.admit(914)
            with pytest.raises(q.Deferred):
                await q.admit(1)
    elif case in ('native','ordinary','locked_get'):
        with {'native':q.native_sampling(),'ordinary':q.continuous_facts('grid'),
              'locked_get':q.main_attribution()}[case], pytest.raises(q.Deferred):
            await q.admit(300)
    else:
        with q.main_attribution():
            if case=='short':
                with pytest.raises(q.Deferred):
                    await q.check_attribution_start(q.time.monotonic()+0.05)
            elif case=='ok':
                await q.check_attribution_start(q.time.monotonic()+36)
                await q.admit(1599)
            else:
                with pytest.raises(asyncio.CancelledError if case=='cancel' else q.Deferred):
                    await q.check_attribution_window(13,4)
    assert len(sleeps)==int(case not in ('short','native','ordinary','locked_get'))


@pytest.mark.asyncio
async def test_start_estimate_cannot_hide_ban_or_storage_failure(tmp_path,monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    path=tmp_path/'four.db'
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    with q.main_attribution():
        with pytest.raises(q.Deferred):
            await q.check_attribution_start(q.time.monotonic()+36)
        q.initialize_four(path)
        q._update(path,0,False,until=q._now()+10)
        with pytest.raises(q.Deferred):
            await q.check_attribution_start(q.time.monotonic()+36)


@pytest.mark.asyncio
async def test_start_bounds_sql_wait_and_never_retries_on_timeout(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setenv(q.ENV,'unused')
    async def stall(*args):
        await asyncio.Event().wait()
    probe=AsyncMock(side_effect=stall)
    monkeypatch.setattr(q,'_admit_once',probe)
    with q.main_attribution(),pytest.raises(q.Deferred,match='超时'):
        await q.check_attribution_start(q.time.monotonic()+.05)
    probe.assert_awaited_once()


@pytest.mark.asyncio
async def test_batched_preflight_retains_all_symbols_and_stops_before_partial_read(monkeypatch,tmp_path):
    from shared.accounting import classic_attribution as a
    from unittest.mock import AsyncMock
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setattr(q,'_now',lambda:100.)
    path=tmp_path/'budget.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    q._update(path,1500,True)
    with q.main_attribution():
        assert await q.plan_attribution_window(13,4)==4
        reader=AsyncMock(side_effect=lambda c,ss,*args:list(ss))
        monkeypatch.setattr(a,'_fetch_links',reader)
        symbols=list('ABCDEFGHIJKLM')
        assert await a._read_link_batches(None,symbols,1,2,4)==symbols
        assert reader.await_count==13
        await q.admit(81)
        with pytest.raises(q.Deferred):
            await a._read_link_batches(None,symbols,1,2,4)
        assert reader.await_count==13
        with pytest.raises(q.Deferred):
            await q.plan_attribution_window(13,4)
        q._update(path,0,False,until=200)
        with pytest.raises(q.Deferred):
            await q.plan_attribution_window(1,4)


@pytest.mark.asyncio
async def test_two_consecutive_expiring_buckets_still_check_positions(monkeypatch,tmp_path):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    now=[1000.]
    monkeypatch.setattr(q,'_now',lambda:now[0])
    path=tmp_path/'budget.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    now[0]=1000.5
    q._update(path,90,True)
    now[0]=1001.0
    q._update(path,1400,True)
    now[0]+=59
    pauses=[]
    async def wait(delay):
        pauses.append(delay)
        now[0]+=delay
    monkeypatch.setattr(q.asyncio,'sleep',wait)
    with q.main_attribution():
        assert await q.plan_attribution_window(13,4)==4
        assert len(pauses)==1
        await q.admit(70)
        with pytest.raises(q.Deferred):
            await q.admit(131)


@pytest.mark.asyncio
async def test_ban_mid_batch_stops_all_later_links(monkeypatch,tmp_path):
    from shared.accounting import classic_attribution as a
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    path=tmp_path/'budget.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    seen=[]
    async def first(client,symbols,*args):
        seen.extend(symbols)
        q._update(path,0,False,until=q._now()+60)
        return ['incomplete']
    monkeypatch.setattr(a,'_fetch_links',first)
    with q.main_attribution(),pytest.raises(q.Deferred):
        await a._read_link_batches(None,['A','B','C'],1,2,4)
    assert seen==['A']


@pytest.mark.parametrize('legacy,reported', [(False,0),(False,100),(True,0)])
def test_local_last_debit_is_not_the_first_debit(tmp_path,monkeypatch,legacy,reported):
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    now=[1000.01]
    monkeypatch.setattr(q,'_now',lambda:now[0])
    path=tmp_path/'exact.db'
    if legacy:
        q.initialize(path,limit=1800,reserve=200,_version=2)
    else:
        q.initialize_four(path)
    q._update(path,600,False)
    now[0]=1000.8
    with q.continuous_facts('default'):
        q._update(path,500,False)
    with q.main_attribution():
        q._update(path,500,False)
    q._update(path,200,True)
    now[0]=1000.9
    q._update(path,0,False,report=reported)
    now[0]=1060.799
    with pytest.raises(q.Deferred):
        q._update(path,1,True)
    now[0]=1060.8
    if reported or legacy:
        with pytest.raises(q.Deferred):
            q._update(path,1,True)
        now[0]=1061.
    q._update(path,600,False)
    with pytest.raises(q.Deferred):
        q._update(path,1,False)


def test_synced_pressure_maintains_hard_cap_for_180_rounds(tmp_path,monkeypatch):
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    path=tmp_path/'pressure.db'
    q.initialize_four(path)
    monkeypatch.setattr(q,'_now',lambda:1000.25+60*i)
    for i in range(180):
        q._update(path,600,False)
        with pytest.raises(q.Deferred):
            q._update(path,600,False)
        with q.main_attribution():
            q._update(path,416,False)
        with q.continuous_facts('default'):
            q._update(path,370,False)
        q._update(path,161,True)
        with pytest.raises(q.Deferred):
            q._update(path,254,True)


def test_v3_invalid_timestamp_and_cooldown_remain_blocked(tmp_path,monkeypatch):
    import sqlite3
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    path=tmp_path/'last.db'
    q.initialize_four(path)
    now=[1000.]
    monkeypatch.setattr(q,'_now',lambda:now[0])
    q._update(path,100,True,until=1100.)
    now[0]=1060.1
    with pytest.raises(q.Deferred):
        q._update(path,1,True)
    with sqlite3.connect(path) as c:
        c.execute('UPDATE usage SET last_charge=999')
    with pytest.raises(ValueError):
        q._update(path,1,True)


@pytest.mark.asyncio
async def test_parallel_local_admissions_never_race_busy_timeout(monkeypatch,tmp_path):
    from threading import Lock
    import time
    monkeypatch.setenv(q.ENV,str(tmp_path/'fixture'))
    entered=Lock()
    calls=[]
    def record(path,cost,priority,**kw):
        assert entered.acquire(False), 'local SQLite admissions collided'
        try:
            time.sleep(.01)
            calls.append(cost)
        finally:
            entered.release()
    monkeypatch.setattr(q,'_update',record)
    await asyncio.gather(*(q.admit(i) for i in range(1,9)))
    assert sorted(calls)==list(range(1,9))


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['cancel','ban','timeout'])
async def test_queued_admission_rechecks_after_wait(tmp_path,monkeypatch,mode):
    from threading import Event
    monkeypatch.setattr(q,'_clock_id',lambda:'linux')
    path=tmp_path/'queue.db'
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV,str(path))
    (tmp_path/'attribution.slot').touch()
    ready=Event()
    original=q._serialized_admit
    def queued(*args):
        ready.set()
        return original(*args)
    monkeypatch.setattr(q,'_serialized_admit',queued)
    if mode=='timeout':
        monkeypatch.setattr(q,'_LOCAL_QUEUE_SECONDS',.03)
    q._ADMIT_LOCK.acquire()
    try:
        call=asyncio.create_task(q.admit(1))
        assert await asyncio.to_thread(ready.wait,1)
        if mode=='cancel':
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        if mode=='ban':
            q.observe(429,{'Retry-After':'90'})
            await q.drain()
        if mode=='timeout':
            with pytest.raises(q.Deferred):
                await call
    finally:
        q._ADMIT_LOCK.release()
    if mode=='ban':
        with pytest.raises(q.Deferred):
            await call
    else:
        await q.admit(600)


def test_v3_independent_processes_share_one_window(tmp_path,monkeypatch):
    import subprocess
    import sys
    import sqlite3
    monkeypatch.setattr(q,'_clock_id',lambda:'fixture')
    path=tmp_path/'multi.db'
    q.initialize_four(path)
    worker="""
from shared import egress_budget as q
from pathlib import Path
import sys
q._clock_id=lambda:'fixture'
q._now=lambda:1000.75
try:
    q._update(Path(sys.argv[1]),100,False)
except q.Deferred:
    print('full')
else:
    print('admitted')
"""
    procs=[subprocess.Popen([sys.executable,'-B','-c',worker,str(path)],
           stdout=subprocess.PIPE,text=True,cwd=Path(__file__).resolve().parents[2]) for _ in range(8)]
    outputs=[proc.communicate(timeout=10)[0].strip() for proc in procs]
    assert all(proc.returncode==0 for proc in procs)
    assert outputs.count('admitted')==6 and outputs.count('full')==2
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT sum(cost), max(last_charge) FROM usage').fetchone()==(600,1000.75)
    monkeypatch.setattr(q,'_now',lambda:1060.749)
    with pytest.raises(q.Deferred):
        q._update(path,1,False)
    monkeypatch.setattr(q,'_now',lambda:1060.75)
    q._update(path,600,False)


@pytest.mark.asyncio
async def test_queue_bound_only_extended_outside_ai_dispatch(monkeypatch,tmp_path):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(tmp_path/'unused'))
    budgets=[]
    def capture(path,cost,priority,check,cancelled,deadline):
        budgets.append(round(deadline-q.time.monotonic(),1))
    monkeypatch.setattr(q,'_serialized_admit',capture)
    await q.admit(5)
    with q.main_attribution():
        await q.admit(5)
        await q.check_attribution_window(13,4)
    with q.continuous_facts('default'):
        await q.admit(5)
        with q.native_sampling():
            await q.admit(5)
    assert budgets==[.5,.5,1.5,1.5,.5]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['positions', 'start', 'banned', 'late', 'replenished', 'locked', 'cancel'])
async def test_four_staggered_rollover(tmp_path, monkeypatch, case):
    """A late prior round leaves a gap before its first expiring charge."""
    monkeypatch.setenv('TRADING_PORTFOLIO', 'four-v1')
    monkeypatch.setattr(q, '_clock_id', lambda: 'linux')
    now = [1002.25]
    monkeypatch.setattr(q, '_now', lambda: now[0])
    path = tmp_path/'staggered.db'
    monkeypatch.setenv(q.ENV, str(path))
    (tmp_path/'attribution.slot').touch()
    q.initialize_four(path)
    q._update(path, 100, True)
    now[0] = 1004.5
    q._update(path, 1410 if case == 'positions' else 1450, True)
    now[0] = 1060.42
    sleeps = []

    async def wait(delay):
        sleeps.append(delay)
        if case == 'cancel':
            raise asyncio.CancelledError
        now[0] += delay
        if case == 'banned':
            q._update(path, 0, False, until=now[0]+60)
        if case == 'replenished':
            q._update(path, 100, True)

    monkeypatch.setattr(q.asyncio, 'sleep', wait)
    deadline = q.time.monotonic() + (.1 if case == 'late' else 36)
    with b.attribution_priority('default', deadline=deadline):
        if case == 'positions':
            await q.admit(86)
            assert await asyncio.create_task(q.plan_attribution_window(13,4)) == 4
            await q.admit(70)
            with pytest.raises(q.Deferred):
                await asyncio.create_task(q.check_link_batch(8))
        elif case == 'start':
            await q.check_attribution_start(deadline)
            await q.admit(86)
        elif case == 'locked':
            with pytest.raises(q.Deferred):
                await q.admit(86)
        else:
            with pytest.raises(asyncio.CancelledError if case == 'cancel' else q.Deferred):
                await q.check_attribution_start(deadline)
                await q.admit(86)
    assert len(sleeps) == (0 if case in ('locked','late') else 1)
    assert sum(sleeps) <= 3


def test_nested_preflight_cannot_reset_wait_or_extend_deadline():
    with q.main_attribution(deadline=10):
        outer = q._PREFLIGHT.get()
        outer.remaining = .25
        with q.main_attribution(deadline=11):
            assert q._PREFLIGHT.get().deadline == 10
            assert q._PREFLIGHT.get().remaining == .25
            q._PREFLIGHT.get().remaining -= .1
        assert outer.remaining == .15
    assert q._PREFLIGHT.get() is None


@pytest.mark.asyncio
async def test_f_preflight_separate_from_default_pool(monkeypatch,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(tmp_path/'unused'))
    seen=[]
    def check(*args):
        seen.append((current_thread().name,q.attribution_active(),args[3]))
    monkeypatch.setattr(q,'_serialized_admit',check)
    loop=asyncio.get_running_loop()
    gate=Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        loop.set_default_executor(pool)
        job=loop.run_in_executor(None,gate.wait,2)
        try:
            stop=q.time.monotonic()+1
            with q.main_attribution(deadline=stop):
                await q.check_attribution_start(stop)
        finally:
            gate.set()
            await job
    assert len(seen)==1 and seen[0][0].startswith('egress-check') and seen[0][1:]==(True,True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['start','batch','ban','always','actual','nested'])
async def test_f_queue_recheck_only_before_sqlite(tmp_path,monkeypatch,case):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,str(tmp_path/'unused'))
    calls=[]
    def check(path,cost,native,only,cancel,stop):
        calls.append((cost,only,stop))
        if len(calls)==1 or case=='always':
            raise q._AdmissionQueueTimeout('test')
        if case=='ban':
            raise q.Deferred('ban')
    monkeypatch.setattr(q,'_serialized_admit',check)
    stop=q.time.monotonic()+10
    with q.main_attribution(deadline=stop):
        if case=='actual':
            with pytest.raises(q.Deferred):await q.admit(5)
            assert len(calls)==1
            return
        if case=='nested':
            with q.main_attribution(deadline=q.time.monotonic()-1):
                with pytest.raises(q.Deferred):await q.check_attribution_start(stop)
            assert not calls
            return
        if case in ('always','ban'):
            with pytest.raises(q.Deferred,match='ban' if case=='ban' else 'test'):
                await q.check_attribution_start(stop)
        elif case=='batch':
            assert await q.plan_attribution_window(13,4)==0
        else:
            await q.check_attribution_start(stop)
        assert len(calls)==2 and all(x[1] for x in calls)
        assert q._PREFLIGHT.get().remaining<=1.5


@pytest.mark.asyncio
async def test_late_estimate_is_not_an_ordinary_capacity_fallback(monkeypatch):
    monkeypatch.setenv(q.ENV,'unused')
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    async def late(*args):
        await asyncio.sleep(.02)
        raise q._Capacity('late')
    monkeypatch.setattr(q,'_admit_once',late)
    with q.main_attribution(deadline=q.time.monotonic()+.01):
        with pytest.raises(q.Deferred,match='已过期'):
            await q.check_attribution_start(q.time.monotonic()+1)


@pytest.mark.asyncio
async def test_g_real_admission_when_default_pool_is_full(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,'unused')
    writes = []
    monkeypatch.setattr(q, '_update', lambda path, cost, native: writes.append(
        (cost, native, q.attribution_active(), current_thread().name)))
    loop = asyncio.get_running_loop()
    gate = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        loop.set_default_executor(pool)
        blocked = loop.run_in_executor(None, gate.wait, 1)
        try:
            with q.main_attribution(deadline=q.time.monotonic()+2):
                await q.admit(86)
                with q.main_attribution(deadline=q.time.monotonic()-1):
                    with pytest.raises(q.Deferred):
                        await q.admit(86)
        finally:
            gate.set()
            await blocked
    assert len(writes)==1 and writes[0][:3]==(86,False,True)
    assert writes[0][3].startswith('egress-admit')


@pytest.mark.asyncio
async def test_g_dispatch_timeout_and_cancel_no_late_charge(monkeypatch):
    from threading import Event
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    monkeypatch.setenv(q.ENV,'unused')
    writes = []
    monkeypatch.setattr(q, '_update', lambda *args: writes.append(args))
    gate = Event()
    blocked = q._DISPATCH.submit(gate.wait, 2)
    try:
        with q.main_attribution(deadline=q.time.monotonic()+.05):
            with pytest.raises(q.Deferred):
                await asyncio.wait_for(q.admit(86), .3)
        with q.main_attribution():
            task = asyncio.create_task(q.admit(86))
            await asyncio.sleep(.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        gate.set()
        blocked.result()
    await asyncio.wrap_future(q._DISPATCH.submit(lambda: None))
    assert not writes
