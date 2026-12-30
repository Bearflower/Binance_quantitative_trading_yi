"""共享出口预算让路：启动核验退避重试与回报落库短暂等待。"""
import asyncio
import concurrent.futures
import sqlite3
import threading
import time

import pytest

from shared import egress_budget as q
from shared.binance_account_mode import retry_on_egress_deferred


@pytest.mark.asyncio
async def test_retry_on_egress_deferred_waits_for_budget(monkeypatch):
    calls, slept = [], []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr('shared.binance_account_mode.asyncio.sleep', fake_sleep)

    async def operation():
        calls.append(1)
        if len(calls) < 3:
            raise q._Capacity('共享出口额度不足或仍在冷却')
        return 'ok'

    assert await retry_on_egress_deferred(operation) == 'ok'
    assert len(calls) == 3
    assert len(slept) == 2
    assert all(0 < seconds <= 30 for seconds in slept)


@pytest.mark.asyncio
async def test_retry_on_egress_deferred_propagates_real_errors():
    async def operation():
        raise ValueError('boom')

    with pytest.raises(ValueError, match='boom'):
        await retry_on_egress_deferred(operation)


def test_serialized_admit_waits_for_pending_report(tmp_path, monkeypatch):
    monkeypatch.setattr(q, '_clock_id', lambda: 'linux')
    monkeypatch.setattr(q, '_now', lambda: 1000.0)
    path = tmp_path / 'egress.db'
    q.initialize(path, limit=100, reserve=20)
    future = concurrent.futures.Future()
    q._PENDING[path] = future

    def finish():
        time.sleep(0.05)
        with q._GUARD:
            q._PENDING.pop(path, None)
        future.set_result(None)

    worker = threading.Thread(target=finish)
    worker.start()
    try:
        q._serialized_admit(path, 5, False, False, threading.Event(),
                           time.monotonic() + 1.0)
    finally:
        worker.join()
        q._PENDING.pop(path, None)
        q._LOCAL_UNTIL.pop(path, None)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT sum(cost) FROM usage').fetchone()[0] == 5


def test_serialized_admit_still_rejects_active_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(q, '_clock_id', lambda: 'linux')
    monkeypatch.setattr(q, '_now', lambda: 1000.0)
    path = tmp_path / 'egress.db'
    q.initialize(path, limit=100, reserve=20)
    q._LOCAL_UNTIL[path] = 2000.0
    try:
        with pytest.raises(q.Deferred, match='共享回报未落库'):
            q._serialized_admit(path, 5, False, False, threading.Event(),
                                time.monotonic() + 1.0)
    finally:
        q._LOCAL_UNTIL.pop(path, None)
