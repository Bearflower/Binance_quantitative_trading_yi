"""三条行情通道共用出口禁令。仅请求回环地址上的测试服务。"""
import asyncio
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

from aiohttp import web
import pytest

from services.aggtrade_collector.rest_client import AggTradesRESTClient, RESTClientError
from shared import egress_budget
from strategies.grid.realtime.feed import TradeFeed


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['agg', 'feed', 'kline'])
@pytest.mark.parametrize('status,code', [(200, '-1003'), (400, -1003)])
async def test_market_clients_observe_body_limits(source, status, code, tmp_path, monkeypatch):
    db = tmp_path / 'market.sqlite'
    monkeypatch.setenv(egress_budget.ENV, str(db))
    monkeypatch.setattr(egress_budget, '_clock_id', lambda: 'loopback')
    egress_budget.initialize(db, limit=500, reserve=50)
    requests = []

    async def handler(request):
        requests.append(request.path)
        return web.json_response({'code': code}, status=status, headers={'Retry-After':'120'})

    app = web.Application()
    app.router.add_get('/{path:.*}', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        url = f'http://127.0.0.1:{runner.addresses[0][1]}'
        if source == 'agg':
            async with AggTradesRESTClient(SimpleNamespace(timeout_seconds=3)) as client:
                with pytest.raises(RESTClientError) as error:
                    await client._get_once(url+'/aggTrades', {})
                assert error.value.status == status
        elif source == 'feed':
            monkeypatch.setenv('BINANCE_REST_BASE_URL', url)
            cfg = {'symbol':'ETHUSDT', 'transport':{'reconnect_initial_seconds':1}}
            assert await TradeFeed(cfg)._default_rest_fetch() == []
        else:
            # 服务使用自己的 shared 命名空间，须从独立工作目录启动进程。
            script = """
import asyncio
import importlib.util
import sys
import types
if importlib.util.find_spec('databases') is None:
    # 未装数据库依赖时仅跳过 core 包入口加载的采集器，仍导入同一份真实 HTTP 客户端与预算模块。
    sys.modules['core'] = types.ModuleType('core')
    sys.modules['core'].__path__ = ['core']
from core import egress_budget
from core.binance_client import BinanceClient
egress_budget._clock_id = lambda: 'loopback'
# Python 3.9 on macOS measures monotonic time from process startup. The
# shared fixture clock must start on the parent's axis even after a long suite.
clock = egress_budget._now
offset = float(sys.argv[2]) - clock()
egress_budget._now = lambda: clock() + offset
async def run():
    client = BinanceClient(sys.argv[1])
    await client.connect()
    try:
        assert await client._request('GET', '/klines', retry=1) is None
    finally:
        await client.disconnect()
        await egress_budget.drain()
asyncio.run(run())
"""
            root = Path(__file__).resolve().parents[2]
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(('.', os.getenv('KLINE_TEST_DEPS', '.'))))
            proc = await asyncio.create_subprocess_exec(
                sys.executable, '-c', script, url, str(egress_budget._now()), cwd=root/'services/kline_service', env=env)
            assert await asyncio.wait_for(proc.wait(), 15) == 0
    finally:
        await runner.cleanup()
        await egress_budget.drain()
    assert len(requests) == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT blocked FROM policy').fetchone()[0] > egress_budget._now()+100
