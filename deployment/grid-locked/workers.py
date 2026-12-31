import asyncio, os, sys, json, time, fcntl, sqlite3, logging, traceback, shutil
from pathlib import Path
if not __debug__:
    raise RuntimeError('strict checks required')
from decimal import Decimal as D
os.umask(63)
import signal
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
logging.disable(logging.CRITICAL)
out = sys.stdout
sys.stdout = sys.stderr = open(os.devnull, 'w')
role = sys.argv[1]
lock = open('/state/owner', 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
assert os.environ['GRID_EXECUTION_MODE'] == 'off' and os.environ['GRID_AUTO_UNLOCK_RISK_CYCLE'] == 'false'
j = '/frozen/journal.db'
n = '/frozen/notice.db'

def beat(ok, **data):
    s = json.dumps(dict(at=int(time.time()), role=role, ok=bool(ok), **data))
    Path('/state/pulse.tmp').write_text(s)
    os.replace('/state/pulse.tmp', '/state/pulse')

def error(e):
    return [type(e).__name__, [(os.path.basename(x.filename), x.lineno) for x in traceback.extract_tb(e.__traceback__)[-4:]]]

async def notifier():
    from strategies.grid.execution.notification_worker import NotificationWorker
    target = '/state/notice.db'
    if not os.path.exists(target):
        shutil.copyfile(n, target)
    w = NotificationWorker(j, target, None, None)
    while True:
        a = {(x[0], x[1]) for x in w._owned_fills()}
        b = set((tuple(r) for r in w.notices.execute('select order_id,trade_id from fact where sent_at_ms is not null')))
        assert a == b and (not w.notices.execute('select count(*) from fact where sent_at_ms is null').fetchone()[0])
        assert await w.run_once() == 0 and (not w.incomplete)
        beat(True, matched=len(a), sent_now=0, source='snapshot')
        await asyncio.sleep(20)

async def projector():
    from strategies.grid.execution.pg_projection import read_snapshot
    while True:
        o, s, f = read_snapshot(j)
        db = sqlite3.connect('file:' + n + '?mode=ro', uri=True)
        facts = {(a, b): (D(q), D(p)) for a, b, q, p in db.execute('select order_id,trade_id,quantity,price from fact')}
        db.close()
        assert len(facts) == len(f) and all((facts[x['exchange_order_id'], x['trade_id']] == (D(x['quantity']), D(x['price'])) for x in f))
        beat(True, source='snapshot', orders=sum((x['role'] != 'STOP' for x in o)) + len(s), stops=len(s), fills=len(f), pg_writes=0)
        await asyncio.sleep(20)

async def realtime():
    from strategies.grid.realtime.main import _load_cfg, RealtimeService
    from strategies.grid.realtime.reference_store import connect, ensure_schema
    cfg = _load_cfg()
    cfg['mode'] = 'shadow'
    cfg['shadow_research'] = {'enabled': False}
    cfg['storage']['path'] = '/app/data/grid_realtime.sqlite3'
    conn = connect('/app/data/grid_realtime.sqlite3', 1000)
    ensure_schema(conn)
    svc = RealtimeService(cfg, conn=conn, sender=None)
    from reference import InternalReader
    from shared.config_loader import load_strategy_config_with_metadata
    _, meta = load_strategy_config_with_metadata('/app/strategies/grid')
    svc._reader = InternalReader(svc._reader, meta['config_hash'])
    task = asyncio.create_task(svc.run())
    while not task.done():
        await asyncio.sleep(5)
        a = svc._snapshot()
        beat(a['feed_healthy'] and (not a['storage_degraded']) and (len(svc._samples) > 0) and (svc._reader.status in ('VALID', 'NO_ACTIVE_REFERENCE')) and (not a['queue_dropped_total']) and (svc._feed.last_id is not None), reference=svc._reader.status, ticks=bool(getattr(svc._feed, 'last_id', None)), samples=len(svc._samples), ref=bool(a['reference_id']), feed=a['feed_healthy'], drop=a['queue_dropped_total'], health=list(a['health']))
    await task

async def signal():
    from strategies.grid.signal_bot import GridSignalBot, GridCalculator, KLineService, load_strategy_config_with_metadata
    from strategies.grid.execution.request_budget import GridBinanceClient

    class Public(GridBinanceClient):

        async def _request_once(self, method, endpoint, params=None, signed=True):
            if signed or method != 'GET' or endpoint not in ('/fapi/v1/premiumIndex', '/fapi/v1/ticker/price', '/fapi/v1/fundingRate', '/fapi/v1/time', '/fapi/v1/exchangeInfo'):
                raise PermissionError
            return await super()._request_once(method, endpoint, params, signed)
    cfg, _ = load_strategy_config_with_metadata('/app/strategies/grid')
    assert cfg['realtime_alert']['enabled']
    shutil.copyfile(j, '/state/history.db')
    os.environ['GRID_EXECUTION_HANDOFF_DB'] = '/state/history.db'
    svc = KLineService('http://trading_system-kline:8000/api/v1')
    bot = GridSignalBot(Public('public', 'unsigned', use_unified_account=False), svc, object(), GridCalculator(cfg), cfg)
    assert bot.export_store is not None
    assert bot._history_version() == bot._decision_store.conn.execute('select config_hash from decisions order by rowid desc limit 1').fetchone()[0]
    bot._start_export()
    while True:
        x = await bot.run_once('ETHUSDT')
        from reference import publish
        kind = publish(bot, x, int(time.time() * 1000))
        a = x.market_analysis
        beat(not getattr(a, 'history_error', None), history_error=getattr(a, 'history_error', None), reference=kind, published=0, signal=bool(x), market=a.state.name)
        await bot._wait_until_next_run()
try:
    asyncio.run(dict(signal=signal, realtime=realtime, notifier=notifier, projector=projector)[role]())
except Exception as e:
    print(error(e), file=out, flush=True)
    sys.exit(1)
