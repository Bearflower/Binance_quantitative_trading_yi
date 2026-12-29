import asyncio
import json
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from apscheduler import events
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ai_tuner.monitor.evidence_jobs import EvidenceJobs, register_evidence_jobs
from ai_tuner.monitor.job_runtime import HistoryGate, JobJournal, QueueTimeout, AlreadyWaiting


async def test_only_scheduled_history_serialized(tmp_path):
    jobs = EvidenceJobs(None, None, None, None,
                        {'account_risk': {'budget': {'account_id': 'default'}}}, tmp_path)
    scheduler = AsyncIOScheduler()
    entered = asyncio.Event()

    async def activity():
        entered.set()
        await asyncio.Event().wait()

    jobs.sample_activity = activity
    jobs.run_allocation_shadow = AsyncMock(return_value='shadow')
    jobs.sample_risk = AsyncMock(return_value='risk')
    register_evidence_jobs(scheduler, jobs)
    callbacks = {job.id: job.func for job in scheduler.get_jobs()}
    assert all(job.max_instances == 1 for job in scheduler.get_jobs())
    task = asyncio.create_task(callbacks['entry_activity']())
    await asyncio.wait_for(entered.wait(), 1)
    waiting = asyncio.create_task(callbacks['allocation_shadow']())
    await asyncio.sleep(0)
    jobs.run_allocation_shadow.assert_not_called()
    with pytest.raises(AlreadyWaiting):
        await callbacks['allocation_shadow']()
    assert await callbacks['account_risk']() == 'risk'
    assert await jobs.run_allocation_shadow() == 'shadow'
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.wait_for(waiting, 1) == 'shadow'


async def test_timeout_only_while_waiting_and_cancelled_waiter_removed():
    gate = HistoryGate(wait_seconds=.02)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def work():
        started.set()
        await finish.wait()

    task = asyncio.create_task(gate.run('a', work))
    await started.wait()
    skipped = AsyncMock()
    waiter = asyncio.create_task(gate.run('b', skipped))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    with pytest.raises(QueueTimeout):
        await gate.run('b', skipped)
    skipped.assert_not_called()
    finish.set()
    await task
    await gate.run('b', skipped)
    skipped.assert_awaited_once()


def event(code):
    local = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo('America/New_York'))
    return SimpleNamespace(code=code, job_id='entry_activity', exception=ValueError('secret'),
                           retval='secret', args=['secret'], scheduled_run_time=local,
                           scheduled_run_times=[local, local.replace(fold=1)])


async def test_journal_slots_redaction_and_shutdown(tmp_path):
    path = tmp_path / 'events.log'
    journal = JobJournal(path)
    scheduler = AsyncIOScheduler()
    journal.start(scheduler)
    for code in (events.EVENT_JOB_SUBMITTED, events.EVENT_JOB_MAX_INSTANCES,
                 events.EVENT_JOB_MISSED, events.EVENT_JOB_EXECUTED, events.EVENT_JOB_ERROR):
        scheduler._dispatch_event(event(code))
    await journal.close()
    assert not journal.thread.is_alive()
    assert 'secret' not in path.read_text()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row['status'] for row in rows] == [
        'submitted', 'submitted', 'max_instances', 'max_instances', 'missed', 'completed', 'error']
    assert [row['scheduled_utc'] for row in rows[:2]] == [
        '2026-11-01T05:30:00+00:00', '2026-11-01T06:30:00+00:00']
    assert all(row['generation'] and row['observed_utc'] and 'rss_bytes' in row for row in rows)


async def test_real_scheduler_errors_and_completion(tmp_path):
    path = tmp_path / 'events.log'
    journal = JobJournal(path)
    scheduler = AsyncIOScheduler()
    journal.start(scheduler)
    done = asyncio.Event()
    seen = set()

    def observe(evt):
        seen.add(evt.job_id)
        if len(seen) == 3:
            done.set()

    scheduler.add_listener(observe, events.EVENT_JOB_EXECUTED | events.EVENT_JOB_ERROR)

    async def job(error):
        if error:
            raise error()
        return {'status': 'BLOCKED_DATA'}

    for key, error in [('a', None), ('b', QueueTimeout), ('c', AlreadyWaiting)]:
        scheduler.add_job(job, 'date', id=key, args=[error], run_date=datetime.now(timezone.utc))
    scheduler.start()
    try:
        await asyncio.wait_for(done.wait(), 2)
    finally:
        scheduler.shutdown()
        await journal.close()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert {r['job_id']: r['status'] for r in rows if r['status'] != 'submitted'} == {
        'a': 'completed', 'b': 'queue_timeout', 'c': 'already_waiting'}


async def test_bounded_queue_and_rotation(tmp_path, monkeypatch):
    journal = JobJournal(tmp_path / 'events.log', max_bytes=1024, capacity=30)
    blocked, release = Event(), Event()
    original = journal._write_loop

    def slow():
        blocked.set()
        release.wait(2)
        original()

    monkeypatch.setattr(journal, '_write_loop', slow)
    scheduler = AsyncIOScheduler()
    journal.start(scheduler)
    assert await asyncio.to_thread(blocked.wait, 1)
    for _ in range(100):
        scheduler._dispatch_event(event(events.EVENT_JOB_ERROR))
    assert journal.dropped == 70
    release.set()
    await journal.close()
    files = list(tmp_path.iterdir())
    assert len(files) == 4 and all(p.stat().st_size <= 1024 for p in files)


@pytest.mark.parametrize('failure', ['directory', 'listener', 'constructor'])
async def test_journal_failure_does_not_stop_scheduled_risk(tmp_path, monkeypatch, failure):
    from ai_tuner import main

    app = main.StratTuneAI()
    app.scheduler = AsyncIOScheduler()
    ready = asyncio.Event()

    async def risk():
        ready.set()

    app.scheduler.add_job(risk, 'date', id='account_risk')
    invalid = tmp_path / 'file'
    invalid.touch()
    journal = JobJournal(invalid / 'events.log')

    def unavailable(*args):
        raise OSError('secret')

    if failure == 'listener':
        monkeypatch.setattr(app.scheduler, 'add_listener', unavailable)
    monkeypatch.setattr(main, 'JobJournal', unavailable if failure == 'constructor' else lambda path: journal)
    serving = asyncio.create_task(app.start())
    try:
        await asyncio.wait_for(ready.wait(), 1)
    finally:
        await app.shutdown()
        serving.cancel()
        await serving
    if failure != 'constructor':
        assert not journal.thread.is_alive()


def test_reanchor_after_catchup_does_not_defer_risk():
    from ai_tuner.monitor.job_runtime import phase_entry_activity
    from datetime import timedelta
    scheduler = AsyncIOScheduler()
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for name in ('entry_activity', 'account_risk', 'allocation_shadow'):
        scheduler.add_job(lambda: None, 'interval', minutes=1, id=name, next_run_time=old)
    now = old + timedelta(seconds=125)
    phase_entry_activity(scheduler, now)
    jobs = {j.id:j for j in scheduler.get_jobs()}
    assert jobs['account_risk'].next_run_time == now
    assert jobs['entry_activity'].next_run_time == now + timedelta(seconds=10)
    assert jobs['allocation_shadow'].next_run_time == old
    for j in jobs.values():
        assert j.trigger.interval == timedelta(minutes=1)


def test_pressure_diagnostics_are_numeric_and_optional(tmp_path):
    from shared.job_journal import _pressure_sample
    assert _pressure_sample(tmp_path) is None
    (tmp_path/'memory.max').write_text('100')
    (tmp_path/'memory.current').write_text('79')
    assert _pressure_sample(tmp_path) is None
    (tmp_path/'memory.current').write_text('80')
    (tmp_path/'memory.swap.current').write_text('13')
    (tmp_path/'memory.peak').write_text('private')
    row = _pressure_sample(tmp_path)
    assert row['status']=='memory_pressure' and row['swap_bytes']==13
    assert row['cgroup_bytes']==80 and 'private' not in str(row)
    (tmp_path/'memory.max').write_text('max')
    assert _pressure_sample(tmp_path) is None


def test_four_slow_start_reanchors_auxiliary_jobs(monkeypatch):
    from ai_tuner.monitor.job_runtime import phase_entry_activity
    from datetime import timedelta
    monkeypatch.setenv('TRADING_PORTFOLIO', 'four-v1')
    scheduler = AsyncIOScheduler()
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    offsets = {'entry_activity':10, 'account_risk':0, 'classic_observation_shadow':15,
               'classic_equity_valuation':50, 'entry_expiry':30}
    for name in offsets:
        scheduler.add_job(lambda: None, 'interval', minutes=1, id=name, next_run_time=old)
    now = old + timedelta(seconds=187)
    phase_entry_activity(scheduler, now)
    for job in scheduler.get_jobs():
        assert job.next_run_time == now + timedelta(seconds=offsets[job.id])
