"""历史进程异常不得污染分钟采样或触发原进程回退。"""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_tuner.monitor import history_process as hp
from ai_tuner.monitor import evidence_jobs as jobs

LIMITS = dict(timeout_seconds=20, reserve_mib=100, max_worker_mib=500, poll_ms=50)
DB = SimpleNamespace(host="127.0.0.1", user="tester", port=1, database="dummy", _password="never-echo")
WINDOW = dict(account_id="default", start_ms=10, end_ms=30, strategies=["hrs"])


@pytest.mark.asyncio
async def test_worker_readonly_snapshot_and_minimum_result(monkeypatch):
    conn = AsyncMock()
    transactions = []
    def begin(**kw):
        transactions.append(kw)
        return AsyncMock()
    conn.transaction = begin
    conn.fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(hp.asyncpg, 'connect', AsyncMock(return_value=conn))
    async def read(db, account, start, end, strategies):
        assert not hasattr(db, 'execute')
        assert await db.fetch_all("SELECT 1") == []
        return {'hrs': dict(account_id=account, start_ms=start, end_ms=end, coverage_complete=True,
                            source_id='fact', owned_entry_fills=2, average_capital_usdt='200', raw='private')}
    reply = await hp.read_once({}, WINDOW, read, read)
    assert 'private' not in json.dumps(reply)
    assert reply['capital']['hrs']['average_capital_usdt'] == '200'
    assert reply['activity']['hrs']['owned_entry_fills'] == 2
    assert 'owned_entry_fills' not in reply['capital']['hrs']
    conn.close.assert_awaited_once()
    assert transactions == [{'readonly': True, 'isolation': 'repeatable_read'}, {}, {}]


@pytest.mark.asyncio
async def test_real_child_refused_database_does_not_leak_password(monkeypatch):
    monkeypatch.setattr(hp, '_pressure', lambda *a: False)
    with pytest.raises(hp.WorkerFailed) as err:
        await hp.run_worker(DB, WINDOW, LIMITS)
    assert DB._password not in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['timeout', 'cancel', 'oversize', 'pressure'])
async def test_bounded_process_is_reaped(monkeypatch, reason):
    created = []
    spawn = asyncio.create_subprocess_exec
    async def fake(*args, **kwargs):
        assert DB._password not in repr((args, kwargs))
        assert "BINANCE_API_KEY" not in kwargs['env']
        cmd = "import time,sys;sys.stdin.read();"
        cmd += "print('x'*1000000,flush=True);" if reason == 'oversize' else ''
        child = await spawn(args[0], '-I', '-c', cmd+"time.sleep(30)", **kwargs)
        created.append(child)
        return child
    monkeypatch.setattr(hp.asyncio, 'create_subprocess_exec', fake)
    monkeypatch.setattr(hp, '_pressure', lambda pid,*a: bool(pid) and reason == 'pressure')
    monkeypatch.setenv("BINANCE_API_KEY", "do-not-forward")
    config = dict(LIMITS, timeout_seconds=1 if reason=='timeout' else 5)
    task = asyncio.create_task(hp.run_worker(DB, WINDOW, config))
    while not created and not task.done():
        await asyncio.sleep(.01)
    if reason == 'cancel':
        task.cancel()
    with pytest.raises(asyncio.CancelledError if reason=='cancel' else hp.WorkerFailed):
        await asyncio.wait_for(task, timeout=3)
    assert len(created) == 1 and created[0].returncode is not None


@pytest.mark.asyncio
async def test_failed_process_does_not_fall_back_or_hold_old_approval(tmp_path, monkeypatch):
    cfg = dict(account_risk=dict(budget=dict(account_id='default', budget_id='b')),
               capital_allocation=dict(reserve_ratio=.1, rank_ratios=[.9],
                    participating_strategies=['hrs'], history_worker=LIMITS))
    obj = jobs.EvidenceJobs(DB, SimpleNamespace(use_unified_account=False), None, AsyncMock(), cfg, tmp_path)
    obj._classic_policy = SimpleNamespace(revision=3, receipt_sha256='a'*64, automatic_allocation=True)
    monkeypatch.setattr(jobs, 'read_history_acceptance', AsyncMock(return_value=None))
    monkeypatch.setattr(hp, 'run_worker', AsyncMock(side_effect=hp.WorkerFailed("timeout")))
    report = await obj.run_allocation_shadow()
    assert report['status']=='BLOCKED_DATA' and not report['classic_live_allocation']['approved']
    assert report['allocation'] is None and report['live_activation_eligible'] is False
    assert 'timeout' in str(report['reasons'])

@pytest.mark.asyncio
async def test_publisher_keeps_only_preview_fields_and_rechecks_identity(monkeypatch):
    from shared.accounting import published_report as pr
    pool = AsyncMock()
    factory = AsyncMock(return_value=pool)
    monkeypatch.setattr(hp.asyncpg, 'create_pool', factory)
    report = dict(account_id='default', start_ms=10, end_ms=30, requested_end_ms=30,
                  window_key='monthly:10', report_version=pr.REPORT_VERSION+'-derived-v1',
                  publication_status='published', refresh_error=None, report_id='a'*64,
                  account_coverage_complete=True, strategy_attribution_complete=False,
                  by_strategy={'hrs':dict(net_usdt='5', secret='private'), 'other':dict(net_usdt='private')},
                  raw='private')
    reader = AsyncMock(return_value=report)
    monkeypatch.setattr(pr, 'read_published_report', reader)
    reply = await hp.publish_once({}, WINDOW)
    pool.close.assert_awaited_once()
    assert factory.await_args.kwargs['min_size'] == factory.await_args.kwargs['max_size'] == 1
    assert reader.await_args.args[1:] == ('default', 10, 30, 'monthly:10')
    assert reader.await_args.kwargs == dict(current=False, include_derived_attribution=True)
    assert 'private' not in json.dumps(reply)
    assert hp.verify_report(reply, WINDOW)['strategy_attribution_complete'] is False
    for key, bad in [('window_key', 'other'), ('account_id', 'other'), ('end_ms', 31),
                     ('report_version', pr.REPORT_VERSION), ('publication_status','stale'),
                     ('refresh_error','timeout'), ('account_coverage_complete',1), ('report_id','')]:
        with pytest.raises(hp.WorkerFailed):
            hp.verify_report(dict(reply, report=dict(reply['report'], **{key: bad})), WINDOW)


@pytest.mark.asyncio
async def test_no_legacy_fallback_or_retry_on_missing_reply(monkeypatch):
    fake = AsyncMock(side_effect=hp.WorkerFailed('process_exit'))
    monkeypatch.setattr(hp, 'run_worker', fake)
    with pytest.raises(hp.WorkerFailed, match='configuration'):
        await hp.monthly_inputs(DB, WINDOW, None)
    fake.assert_not_called()
    with pytest.raises(hp.WorkerFailed, match='publication_unknown'):
        await hp.monthly_inputs(DB, WINDOW, LIMITS)
    fake.assert_awaited_once()

@pytest.mark.asyncio
async def test_parent_slot_blocks_cross_process_overlap_and_releases_after_cancellation(monkeypatch):
    from ai_tuner.allocation import activity_evidence as ae
    ready = asyncio.Event()
    async def child(*a, **kw):
        ready.set()
        await asyncio.Event().wait()
    worker = AsyncMock(side_effect=child)
    monkeypatch.setattr(hp, 'run_worker', worker)
    monkeypatch.setattr(ae, '_READER_WAIT_SECONDS', 0)
    with ae._READER_SLOT:
        with pytest.raises(hp.WorkerFailed, match='activity_reader_busy'):
            await asyncio.wait_for(hp.monthly_inputs(DB, WINDOW, LIMITS), timeout=1)
        worker.assert_not_called()
    task = asyncio.create_task(hp.monthly_inputs(DB, WINDOW, LIMITS))
    await asyncio.wait_for(ready.wait(), timeout=1)
    try:
        assert ae._READER_SLOT.locked()
        result = await ae.read_activity_evidence(None, 'default', 1, 2, ['hrs'])
        assert 'activity_reader_busy' in result['hrs']['reasons']
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not ae._READER_SLOT.locked()

@pytest.mark.asyncio
async def test_cancel_during_spawn_cannot_orphan_or_start_database_work(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    attached, release = asyncio.Event(), asyncio.Event()
    children = []
    async def delayed(*args, **kwargs):
        proc = await spawn(args[0], '-I', '-c', 'import time; time.sleep(25)', **kwargs)
        children.append(proc)
        attached.set()
        await release.wait()
        return proc
    exchange = AsyncMock()
    monkeypatch.setattr(hp, '_exchange', exchange)
    monkeypatch.setattr(hp.asyncio, 'create_subprocess_exec', delayed)
    task = asyncio.create_task(hp.run_worker(DB, WINDOW, LIMITS))
    try:
        await asyncio.wait_for(attached.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        assert children[0].returncode is not None
        exchange.assert_not_awaited()
    finally:
        for proc in children:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


def test_address_budget_reserves_sampler_and_never_raises_inherited_limits(tmp_path):
    mib = 1024**2
    assert hp._address_budget(LIMITS, (-1, -1), tmp_path) == 500*mib
    (tmp_path/'memory.max').write_text(str(768*mib))
    (tmp_path/'memory.current').write_text(str(400*mib))
    assert hp._address_budget(LIMITS, (-1, -1), tmp_path) == 268*mib
    assert hp._address_budget(LIMITS, (200*mib, 300*mib), tmp_path) == 200*mib
    for current in ('-1', 'broken', str(668*mib), str(800*mib)):
        (tmp_path/'memory.current').write_text(current)
        with pytest.raises((hp.WorkerFailed, ValueError)):
            hp._address_budget(LIMITS, (-1, -1), tmp_path)
    (tmp_path/'memory.max').write_text('max')
    assert hp._address_budget(LIMITS, (-1, 42), tmp_path) == 42
    with pytest.raises(hp.WorkerFailed):
        hp._address_budget(LIMITS, (0, -1), tmp_path)


def test_worker_applies_cap_in_linux_child(monkeypatch, tmp_path):
    import resource
    captured = []
    monkeypatch.setattr(hp, '_GROUP', tmp_path)
    monkeypatch.setattr(hp.sys, 'platform', 'linux')
    monkeypatch.setattr(resource, 'getrlimit', lambda key: (-1, -1))
    monkeypatch.setattr(resource, 'setrlimit', lambda key, val: captured.append((key, val)))
    hp._limit_child(LIMITS)
    assert captured == [(resource.RLIMIT_AS, (500*1024**2,)*2)]


def test_swapped_pages_do_not_create_worker_headroom(tmp_path, monkeypatch):
    mib = 1024**2
    monkeypatch.setattr(hp, '_GROUP', tmp_path)
    (tmp_path/'memory.max').write_text(str(768*mib))
    (tmp_path/'memory.current').write_text(str(400*mib))
    swap = tmp_path/'memory.swap.current'
    swap.write_text(str(160*mib))
    assert hp._address_budget(LIMITS, (-1, -1), tmp_path) == 108*mib
    assert not hp._pressure(None, LIMITS)
    for value in (str(268*mib), '-1', 'bad'):
        swap.write_text(value)
        assert hp._pressure(None, LIMITS)
        with pytest.raises(hp.WorkerFailed):
            hp._address_budget(LIMITS, (-1, -1), tmp_path)
    swap.unlink()
    assert not hp._pressure(None, LIMITS)
