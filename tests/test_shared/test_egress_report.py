"""Exercise the actual report worker against an isolated WAL database."""
import asyncio
from contextlib import closing
import logging
import sqlite3
from threading import Event

import pytest

from shared import egress_budget as q


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / 'report.db'
    monkeypatch.setattr(q, '_clock_id', lambda: 'fixture')
    q.initialize_four(path)
    monkeypatch.setenv(q.ENV, str(path))
    yield path
    q._LOCAL_UNTIL.pop(path, None)


@pytest.mark.asyncio
async def test_report_waits_out_write_lock_without_replaying_debit(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=q.__name__)
    await q.admit(7)
    busy = Event()
    original = q._report_busy

    def seen(exc):
        assert original(exc)
        busy.set()
        return True

    monkeypatch.setattr(q, '_report_busy', seen)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            q.observe(200, {'X-MBX-USED-WEIGHT-1M': '312'})
            assert await asyncio.to_thread(busy.wait, 2)
        finally:
            conn.rollback()
            await q.drain()
        assert conn.execute('SELECT sum(cost),max(reported) FROM usage').fetchone() == (7, 312)
    assert db not in q._LOCAL_UNTIL
    assert db not in q._PENDING
    assert '锁等待后写入成功' in caplog.text


@pytest.mark.asyncio
async def test_pending_reports_preserve_max_weight_and_cooldown(db, monkeypatch):
    update = q._update
    args_seen = []

    def intercept(path, cost, priority, report, until):
        args_seen.append((cost, report, until))
        if len(args_seen) == 1:
            q.observe(429, {'Retry-After': '120', 'X-MBX-USED-WEIGHT-1M': '23'})
            q.observe(200, {'X-MBX-USED-WEIGHT-1M': '9'})
            raise sqlite3.OperationalError('database is locked')
        return update(path, cost, priority, report, until)

    monkeypatch.setattr(q, '_update', intercept)
    start = q._now()
    q.observe(200, {'X-MBX-USED-WEIGHT-1M': '35'})
    await q.drain()
    assert args_seen[0] == args_seen[1] == (0, 35, 0)
    assert len(args_seen) == 3 and args_seen[2][1] == 23
    with closing(sqlite3.connect(db)) as c:
        assert c.execute('SELECT max(reported),sum(cost) FROM usage').fetchone() == (35, 0)
        assert c.execute('SELECT blocked FROM policy').fetchone()[0] >= start + 120
    with pytest.raises(q.Deferred):
        await q.admit(1, priority=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('exc,count', [
    (sqlite3.OperationalError('database is locked'), 4),
    (sqlite3.OperationalError('disk I/O error'), 1),
    (sqlite3.DatabaseError('database disk image is malformed'), 1),
    (ValueError('sensitive fixture detail'), 1),
])
async def test_report_failure_bounded_and_redacted(db, monkeypatch, caplog, exc, count):
    calls = []

    def fail(path, cost, *args):
        calls.append(cost)
        raise exc

    monkeypatch.setattr(q, '_update', fail)
    start = q._now()
    q.observe(200, {'X-MBX-USED-WEIGHT-1M': '9'})
    await q.drain()
    assert calls == [0] * count
    assert q._LOCAL_UNTIL[db] >= start + q.WINDOW
    assert db not in q._PENDING
    assert type(exc).__name__ in caplog.text and f'attempts={count}' in caplog.text
    assert str(exc) not in caplog.text
    with pytest.raises(q.Deferred):
        await q.admit(1)


@pytest.mark.asyncio
async def test_failed_report_retains_long_exchange_ban(db, monkeypatch):
    def failed(*args):
        raise OSError('disk')
    monkeypatch.setattr(q, '_update', failed)
    start = q._now()
    q.observe(418, {'Retry-After': '300'})
    await q.drain()
    assert q._LOCAL_UNTIL[db] >= start + 300


@pytest.mark.asyncio
async def test_admission_is_never_replayed(db, monkeypatch):
    costs = []
    def locked(path, cost, *args, **kwargs):
        costs.append(cost)
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(q, '_update', locked)
    with pytest.raises(q.Deferred):
        await q.admit(30)
    assert costs == [30]


def test_preflight_uses_snapshot_and_real_admission_rechecks(db):
    with closing(sqlite3.connect(db)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute('UPDATE policy SET blocked=?', (q._now()+60,))
        q._update(db, 1, False, check_only=True)
        assert writer.execute('SELECT count(*) FROM usage').fetchone()[0] == 0
        writer.commit()
        with pytest.raises(q.Deferred):
            q._update(db, 1, False)


def test_check_filters_expired_lanes_without_deleting(db, monkeypatch):
    monkeypatch.setattr(q, '_now', lambda: 200.75)
    with closing(sqlite3.connect(db)) as c:
        for sec, last in ((100,100.2), (140,140.5)):
            c.execute('INSERT INTO usage VALUES(?,1000,0,?)', (sec,last))
            c.execute('INSERT INTO lanes VALUES(?,500,500)', (sec,))
        c.commit()
        q._update(db, 600, False, check_only=True)
        with pytest.raises(q.Deferred):
            q._update(db, 601, False, check_only=True)
        assert c.execute('SELECT count(*) FROM usage').fetchone()[0] == 2
        assert c.execute('SELECT count(*) FROM lanes').fetchone()[0] == 2
        q._update(db, 600, False)
        assert c.execute('SELECT sum(cost) FROM usage').fetchone()[0] == 600
        assert c.execute('SELECT count(*) FROM lanes').fetchone()[0] == 0
