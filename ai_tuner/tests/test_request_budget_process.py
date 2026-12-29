"""同机共享 GET 配额，全部离线。"""
import asyncio
import sqlite3
import subprocess
import sys
import time

import pytest

from ai_tuner.engine import request_budget as budget
from ai_tuner.engine import process_budget as shared


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / 'request ?# 中文.sqlite'
    monkeypatch.setattr(shared, '_clock_id', lambda: 'boot-A')
    shared.initialize(path)
    monkeypatch.setenv('AI_GET_BUDGET_DB', str(path))
    return path


def test_second_process_honors_admission_and_longest_cooldown(database):
    with sqlite3.connect(database) as reader:
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM budget').fetchall()
        assert shared.reserve(database) == 0
        assert 0 < shared.reserve(database) <= .25
    reader.close()
    shared.extend(database, time.monotonic() + 100)
    code = """
from ai_tuner.engine import process_budget as mod
import sys, time
from pathlib import Path
mod._clock_id = lambda: 'boot-A'
path = Path(sys.argv[1])
mod.extend(path, time.monotonic()+2)
assert mod.reserve(path) > 80
"""
    subprocess.run([sys.executable, '-c', code, str(database)], check=True, timeout=12)
    assert shared.reserve(database) > 80
    with pytest.raises(FileExistsError):
        shared.initialize(database)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['absent', 'corrupt', 'lock', 'boot', 'empty', 'wrong_type'])
async def test_get_fails_closed_before_transport(database, failure, monkeypatch):
    client = budget.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='local-test')
    async def no_dispatch(*args, **kwargs):
        pytest.fail('unexpected dispatch')
    monkeypatch.setattr(budget.ReadOnlyBinanceClient, '_request_once', no_dispatch)
    conn = sqlite3.connect(database)
    try:
        if failure == 'absent':
            database.unlink()
        elif failure == 'corrupt':
            database.write_bytes(b'bad file')
        elif failure == 'lock':
            conn.execute('BEGIN IMMEDIATE')
        elif failure == 'boot':
            monkeypatch.setattr(shared, '_clock_id', lambda: 'boot-B')
        elif failure == 'empty':
            conn.execute('DELETE FROM budget')
            conn.commit()
        else:
            conn.execute("UPDATE budget SET until_ns='bad'")
            conn.commit()
        with pytest.raises(budget.BudgetYieldError):
            await client._request_once('GET', '/probe')
        if failure == 'absent':
            assert not database.exists()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_cooling_get_yields_without_sending_and_write_not_replayed(database, monkeypatch):
    client = budget.BudgetedBinanceClient('a', 'b')
    calls = []
    async def transport(self, method, *args, **kwargs):
        calls.append(method)
        raise asyncio.TimeoutError()
    monkeypatch.setattr(budget.BinanceClient, '_request_once', transport)
    monkeypatch.setattr(budget.binance_api, 'get_api_retry', lambda: {
        'write': {'retry_after_verify':True}, 'order_verify_max_attempts':1,
        'order_verify_interval_seconds':0})
    shared.extend(database, time.monotonic()+120)
    with pytest.raises(budget.BudgetYieldError):
        await client._request_once('GET', '/probe')
    with pytest.raises(budget.binance_api.UnknownOrderResultError) as caught:
        await client._request_write('POST', '/fapi/v1/order',
                                    {'symbol':'BTCUSDT','newClientOrderId':'local-7'}, True)
    assert calls == ['POST']
    assert caught.value.client_order_id == 'local-7'


@pytest.mark.asyncio
async def test_publish_cooldown_preserves_original_error(database, monkeypatch):
    client = budget.BudgetedBinanceClient('a', 'b')
    async def error(self, *args, **kwargs):
        self.request_budget(self.base_url).observe(429, {'Retry-After':'123'})
        raise budget.BinanceAPIError(-1003, 'exchange')
    monkeypatch.setattr(budget.BinanceClient, '_request_once', error)
    with pytest.raises(budget.BinanceAPIError, match='exchange'):
        await client._request_once('GET', '/probe')
    await drain()
    assert shared.reserve(database) > 120


@pytest.mark.asyncio
async def test_cancel_reserving_read_never_dispatches(database, monkeypatch):
    import threading
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    def reserve(_):
        started.set()
        release.wait(3)
        finished.set()
        return 0
    sends = []
    async def send(*args, **kwargs):
        sends.append(True)
    monkeypatch.setattr(shared, 'reserve', reserve)
    monkeypatch.setattr(budget.BinanceClient, '_request_once', send)
    client = budget.BudgetedBinanceClient('a', 'b')
    task = asyncio.create_task(client._request_once('GET', '/probe'))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 2)
    assert not sends


@pytest.mark.asyncio
async def test_failed_publication_stops_other_local_hosts_without_masking_error(database, monkeypatch):
    client = budget.BudgetedBinanceClient('a', 'b')
    def unavailable(*args):
        raise sqlite3.OperationalError()
    async def error(self, *args, **kwargs):
        self.request_budget(self.base_url).observe(200, {'X-MBX-USED-WEIGHT-1M':'1800'})
        raise budget.BinanceAPIError(-1003, 'original')
    monkeypatch.setattr(shared, 'extend', unavailable)
    monkeypatch.setattr(budget.BinanceClient, '_request_once', error)
    with pytest.raises(budget.BinanceAPIError, match='original'):
        await client._request_once('GET', '/probe')
    await drain()
    with pytest.raises(budget.BudgetYieldError):
        await budget._reserve_shared(database)


@pytest.mark.asyncio
async def test_response_body_cooldown_propagates_even_without_headers(database, monkeypatch):
    client = budget.BudgetedBinanceClient('a', 'b')
    async def error(self, *args, **kwargs):
        monkeypatch.setattr(budget, 'global_cooldown_remaining', lambda: 95)
        raise budget.BinanceAPIError(-1003, 'body')
    monkeypatch.setattr(budget.BinanceClient, '_request_once', error)
    with pytest.raises(budget.BinanceAPIError, match='body'):
        await client._request_once('GET', '/probe')
    await drain()
    assert shared.reserve(database) > 90


@pytest.mark.asyncio
async def test_trace_publishes_before_response_body_but_never_on_write(database):
    from types import SimpleNamespace as Info
    client = budget.BudgetedBinanceClient('a', 'b')
    response = Info(status=429, headers={'Retry-After':'140'})
    await client._observe_response(None, Info(), Info(method='POST', url=client.base_url, response=response))
    assert shared.reserve(database) == 0
    await client._observe_response(None, Info(), Info(method='GET', url=client.base_url, response=response))
    await drain()
    assert shared.reserve(database) > 130


@pytest.mark.asyncio
async def test_cancellation_does_not_wait_for_stuck_publication(database, monkeypatch):
    import threading
    release, started = threading.Event(), asyncio.Event()
    def stuck(*args):
        release.wait(3)
    monkeypatch.setattr(shared, 'extend', stuck)
    client = budget.BudgetedBinanceClient('a', 'b')
    async def read(self, *args, **kwargs):
        self.request_budget(self.base_url).observe(429, {})
        started.set()
        await asyncio.Future()
    monkeypatch.setattr(budget.BinanceClient, '_request_once', read)
    task = asyncio.create_task(client._request_once('GET', '/probe'))
    await asyncio.wait_for(started.wait(), 1)
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, .35)
        with pytest.raises(budget.BudgetYieldError):
            await budget._reserve_shared(database)
    finally:
        release.set()
        await drain()


async def drain():
    await asyncio.gather(*tuple(budget._PUBLICATIONS), return_exceptions=True)
