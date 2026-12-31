"""Real notification and projection workers for locked custody. No order client."""
import asyncio
import contextlib
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
from decimal import Decimal

from strategies.grid.execution import pg_projection as pg
from strategies.grid.execution import notification_worker as nw
from strategies.grid.execution.observer_journal import (
    bind_notices, notice_identity, verify_execution_identity,
)

EXEC = Path('/journal/live.db')
NOTICE = Path('/delivery/live.db')
STATE = Path('/state')
KEY = 'grid_pm_ethusdt_01'
ORDERS = """SELECT account_id,client_order_id,grid_epoch_id,order_id,algo_id,side,
 order_type,quantity,price,commission,status,executed_at,realized_pnl,pnl_source,close_reason
 FROM trading.trade_records WHERE account_id=$1 AND strategy='grid'
 AND symbol='ETHUSDT' AND client_order_id IS NOT NULL"""
FILLS = """SELECT account_id,trade_id,order_id,side,qty,price,quote_qty,commission,
 commission_asset,realized_pnl,trade_time_utc FROM trading.execution_fact_fill
 WHERE account_id=$1 AND symbol='ETHUSDT'"""


def equal(existing, incoming):
    if len(existing) != len(incoming):
        return False
    for a, b in zip(existing, incoming):
        if isinstance(a, Decimal) and isinstance(b, Decimal):
            if a != b.quantize(Decimal('0.00000001')):
                return False
        elif a != b:
            return False
    return True


class CheckedProjection:
    """Skip identical rows. While locked, never rewrite conflicting history."""
    def __init__(self, conn, checking):
        self.conn = conn
        self.checking = checking
        self.changed = 0
        self.matched = 0
        self.fetch = conn.fetch
        self.fetchval = conn.fetchval

    @contextlib.asynccontextmanager
    async def transaction(self):
        async with self.conn.transaction(isolation='repeatable_read', readonly=self.checking):
            self.rows = None
            yield

    async def execute(self, sql, *args):
        if sql not in (pg.ORDER_UPSERT, pg.FILL_UPSERT) or args[0] != KEY+':classic':
            raise PermissionError
        if self.rows is None:
            self.rows = {}
            for key, query in ((pg.ORDER_UPSERT, ORDERS), (pg.FILL_UPSERT, FILLS)):
                rows = await self.conn.fetch(query, args[0])
                self.rows[key] = {r[1]: tuple(r) for r in rows}
                if len(rows) != len(self.rows[key]):
                    raise ValueError('duplicate projection key')
        row = self.rows[sql].get(args[1])
        if row is not None:
            if not equal(row, args):
                raise ValueError('history mismatch columns '+str(
                    [i for i, (a,b) in enumerate(zip(row,args)) if not equal((a,), (b,))]))
            self.matched += 1
            return 'UPDATE 1'
        if self.checking:
            raise ValueError('missing row in preflight')
        # A concurrent key collision aborts instead of overwriting history.
        result = await self.conn.execute(sql.split('ON CONFLICT',1)[0], *args)
        if result != 'INSERT 0 1':
            raise ValueError('insert not confirmed')
        self.changed += 1
        return result


def pulse(role, **fields):
    p = STATE/'pulse'
    tmp = p.with_suffix('.part')
    tmp.write_text(json.dumps(dict(at=int(time.time()), role=role, ok=fields.pop('ok',True),
                                   business=True, **fields)))
    tmp.replace(p)


def readonly(path):
    return sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)


def bindings():
    with contextlib.closing(readonly(EXEC)) as db:
        if db.execute('select state from engine_state where id=1').fetchone()!=('LOCKED',):
            raise ValueError('expected locked custody')
        if db.execute("select 1 from grid_epoch where status!='CLOSED' limit 1").fetchone():
            raise ValueError('active epoch')
        ident = db.execute("select value from schema_meta where key='account_identity'").fetchone()[0]
        fills = set(db.execute('select exchange_order_id,trade_id from fill'))
    with contextlib.closing(readonly(NOTICE)) as n:
        if notice_identity(n)!=ident:
            raise ValueError('notice identity')
        records = set(n.execute('select order_id,trade_id from fact'))
        if not records.issubset(fills):
            raise ValueError('unowned trade')
    return ident


async def run(role, checking):
    if role not in ('notifier','projector') or os.environ.get('GRID_EXECUTION_MODE')!='off':
        raise PermissionError
    if os.environ.get('GRID_AUTO_UNLOCK_RISK_CYCLE')!='false' or not __debug__:
        raise PermissionError
    if not os.statvfs(EXEC).f_flag & os.ST_RDONLY:
        raise PermissionError
    if role=='projector' and not os.statvfs(NOTICE).f_flag & os.ST_RDONLY:
        raise PermissionError
    owner = open(STATE/'business.owner','a')
    fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
    reader=json.loads(Path('/run/reader.json').read_text())
    conf=json.loads(Path('/run/role.json').read_text())
    exchange=pg.GridExchange.readonly_from_env(dict(
        GRID_SUBACCOUNT_MODE='classic',GRID_SUBACCOUNT_API_KEY=reader['api_key'],
        GRID_SUBACCOUNT_API_SECRET=reader['api_secret']))
    try:
        identity=await exchange.journal_identity()
        verify_execution_identity(EXEC,identity)
        if bindings()!=identity:
            raise ValueError('identity drift')
        if role=='notifier':
            os.environ['FEISHU_WEBHOOK_GRID']=conf['webhook']
            sender=nw.WebhookSingleSender()
            os.environ.pop('FEISHU_WEBHOOK_GRID')
            with contextlib.closing(readonly(NOTICE)) as n:
                if n.execute('select count(*) from fact where sent_at_ms is null').fetchone()[0]:
                    if checking:
                        raise ValueError('pending receipts require review')
            if checking:
                print('notifier verified identity and no pending; no send')
                return
            worker=nw.NotificationWorker(EXEC,NOTICE,exchange,sender)
            bind_notices(worker.notices,identity)
            while True:
                if bindings()!=identity:
                    raise ValueError('binding changed')
                sent=await worker.run_once()
                count,pending=worker.notices.execute(
                    'select count(*),count(*)-count(sent_at_ms) from fact').fetchone()
                pulse(role,matched=count,sent_now=sent,pending=pending,
                      ok=not pending and not worker.incomplete)
                await asyncio.sleep(5)
        else:
            conn=await pg.asyncpg.connect(**conf,command_timeout=30,
                server_settings={'application_name':'grid_locked_projection','lock_timeout':'1500ms'})
            try:
                rights=await conn.fetchval("""SELECT bool_and(has_table_privilege(
                  current_user,t,'INSERT') AND has_table_privilege(current_user,t,'SELECT'))
                  FROM unnest(ARRAY['trading.trade_records','trading.execution_fact_fill']) AS t""")
                if not rights:
                    raise PermissionError
                checked=CheckedProjection(conn,checking)
                projector=pg.GridPgProjector(EXEC,NOTICE,KEY,exchange,checked)
                while True:
                    if bindings()!=identity:
                        raise ValueError('binding changed')
                    orders,fills=await projector.run_once()
                    if checking:
                        print('readback',orders,fills,checked.matched,'writes',checked.changed)
                        return
                    pulse(role,orders=orders,fills=fills,pg_writes=checked.changed,
                          matched=checked.matched)
                    await asyncio.sleep(10)
            finally:
                await conn.close()
    finally:
        await exchange.close()


if __name__=='__main__':
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(sys.argv[1],sys.argv[2:]==['--check']))
    except Exception as exc:
        import traceback
        reason=str(exc) if type(exc) is ValueError and str(exc).startswith('history mismatch columns') else ''
        print(type(exc).__name__,reason,[(Path(x.filename).name,x.lineno)
              for x in traceback.extract_tb(exc.__traceback__)[-4:]],flush=True)
        sys.exit(1)
