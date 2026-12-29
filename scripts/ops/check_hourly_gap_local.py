"""仅供 test_refactor_local.sh 在一次性本机数据库中验证小时行情写入和截止查询。"""
import asyncio
import os
from pathlib import Path
import socket
import sys
import time
from unittest.mock import patch


async def run_integration(db, router):
    """只在随机回环端口启动真实读取路由，行情由隔离测试库生成。"""
    from fastapi import FastAPI
    import uvicorn
    from core.hourly_gap import utc

    now = int(time.time() * 1000)
    for symbol in ('btc', 'eth', 'bnb', 'sol', 'xrp', 'trx'):
        for frame, hours in (('1h', 1), ('4h', 4), ('1d', 24)):
            period = hours * 3600000
            table = f'kline_{symbol}usdt_{frame}'
            if table == 'kline_btcusdt_1h':
                await db.execute('ALTER TABLE kline_btcusdt_1h RENAME TO conflict_fixture')
            await db.execute(f'CREATE TABLE {table} (LIKE conflict_fixture INCLUDING ALL)')
            await db.execute(f"""INSERT INTO {table}
                SELECT t, t + interval '{hours} hours -1 millisecond', 12,
                       price, price+2, price-2, price+1, 5, 5*price, 2, 2*price
                FROM (SELECT CAST(:boundary AS timestamp) - i*interval '{hours} hours' t,
                             200 + i%7 + i/10.0 price FROM generate_series(1,100) AS i) a""",
                             dict(boundary=utc(now//period*period)))

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    server = uvicorn.Server(uvicorn.Config(app, lifespan='off', log_level='error'))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError('本机行情服务启动失败')
                await asyncio.sleep(.01)
            env = dict(os.environ, PYTHONPATH='.', KLINE_SERVICE_URL=f'http://127.0.0.1:{port}/api/v1')
            env['KLINE_INTEGRATION_URL'] = env['KLINE_SERVICE_URL']
            env.pop('DATABASE_URL', None)
            child = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'pytest', '-q', '--tb=short', 'tests/integration/test_kline_integration.py',
                'tests/test_shared/test_kline_service.py::TestIntegration::test_real_get_klines',
                cwd=Path(__file__).resolve().parents[2], env=env)
            if await child.wait():
                raise RuntimeError('本机行情集成测试未通过')
        finally:
            server.should_exit = True
            await task


async def main():
    if os.getenv('DATABASE_URL') != 'postgresql://tester@127.0.0.1:55432/kline_repair_tests':
        raise RuntimeError("仅允许本机隔离测试库")
    from api import routes
    from core.hourly_gap import HOUR, eligible, find_gap, insert_missing, utc
    from shared.core.database import db_manager

    assert eligible('BTCUSDT', '1h', 120)
    end = 1796860800000
    table = "kline_btcusdt_1h"
    routes.db = db_manager
    await db_manager.connect()
    try:
        async with db_manager.get_connection() as db:
            await db.execute(f"""CREATE TABLE {table} (
                open_time timestamp primary key, close_time timestamp, trade_count int,
                open_price numeric, high_price numeric, low_price numeric, close_price numeric,
                volume numeric, quote_volume numeric, taker_buy_volume numeric, taker_buy_quote_volume numeric)""")
            await db.execute(f"""INSERT INTO {table}
                SELECT t, t + interval '1 hour -1 millisecond', 12, 10, 11, 9, 10, 5, 50, 2, 20
                FROM generate_series(timestamp '2026-12-05 20:00', timestamp '2026-12-10 01:00',
                                     interval '1 hour') AS t WHERE t <> timestamp '2026-12-09 18:00'""")
        t = await find_gap(db_manager, 'BTCUSDT', end, end-2*HOUR)
        assert t == end-6*HOUR
        row = [t, '10', '12', '9', '11', '5', t+HOUR-1, '50', 15, '2', '20']
        assert await insert_missing(db_manager, 'BTCUSDT', t, [row]) == 1
        row[4] = '12'
        assert await insert_missing(db_manager, 'BTCUSDT', t, [row]) == 0
        assert await find_gap(db_manager, 'BTCUSDT', end, end-2*HOUR) is None
        with patch.object(routes, 'time', type('Clock', (), {'time': lambda: end/1000+1,
                                                             'monotonic': lambda: 1})):
            result = await routes.get_latest_klines('BTCUSDT', '1h', 100, closed_before_ms=end)
        bars = sorted(result['data'], key=lambda r: r['open_time'])
        assert len(bars) == 100 and bars[-1]['close_time'] == end-1
        assert bars[-6]['open_time'] == t and float(bars[-6]['close_price']) == 11
        print("历史补点、冲突保护和截止读取通过", utc(t))
        if os.environ.get("FULL_MATRIX") == "1":
            async with db_manager.get_connection() as db:
                await run_integration(db, routes.router)
    finally:
        await db_manager.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
