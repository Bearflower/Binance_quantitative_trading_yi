"""Network-free drills. Real v6 schema, WAL and OS locks. Synthetic venue and role control."""
import fcntl
import hashlib
import runpy
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import recover163 as boot
import position164 as p
from strategies.grid.execution.store import migrate


class Drill(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.now = 1800000000000
        self.g = runpy.run_path(str(HERE.parent/'grid-custody/issue_gate.py'))
        path = root/'grid_execution_test.db'
        lock = root/'lock'
        lock.touch()
        self.r = SimpleNamespace(db=path, g=self.g, now=lambda:self.now, read=boot.r.read,
            sql=boot.r.sql, lock=lock, m=dict(pin=dict(account=hashlib.sha256(b'classic:test').hexdigest(),
            lock=self.g['lock_identity'](lock)), active={k:[k,'name','image','no'] for k in
            ('grid-executor','grid-realtime','grid-strategy')}))
        migrate(path)
        for attr, file in [('c',path),('n',root/'grid_notifications_test.db')]:
            conn = sqlite3.connect(file, isolation_level=None)
            self.addCleanup(conn.close)
            conn.execute('pragma journal_mode=wal')
            setattr(self,attr,conn)
        from strategies.grid.execution.trailing_store import TrailingStore
        TrailingStore(SimpleNamespace(conn=self.c))
        day = p.rules()['beijing_day'](self.now)
        self.c.executescript(f"""
        INSERT INTO schema_meta VALUES('account_identity','classic:test');
        INSERT INTO decisions VALUES('d',1799999990000,'{{}}','c',1799999990000);
        UPDATE execution_cursor SET decision_id='d';
        UPDATE engine_state SET state='ACTIVE';
        INSERT INTO risk_cycle VALUES(1,1799999990000,'100','135','35','risk: drawdown_usdt','d',1799999990000,'{{}}',1799999990000);
        INSERT INTO equity_checkpoint VALUES(1,'{day}','100',1,'100','101','none',1799999999000,1);
        INSERT INTO grid_epoch VALUES(53,'d','hash','[]','90','110','ACTIVE',1799999991000);
        INSERT INTO order_intent VALUES('eg-a',53,1,'GRID','BUY','99','2','PARTIALLY_FILLED','12','1',1799999992000);
        INSERT INTO fill VALUES('12','1','eg-a','1','99',1799999993000);
        INSERT INTO protection VALUES('stop',53,'SELL','90','NEW','13');
        """)
        self.n.executescript("""CREATE TABLE fact(order_id,trade_id,quantity,price,epoch_id,sent_at_ms);
            INSERT INTO fact VALUES('12','1','1','99',53,1799999994000);""")
        row = dict(symbol='ETHUSDT',positionSide='BOTH')
        order = dict(row,type='LIMIT',timeInForce='GTX',reduceOnly=False,clientOrderId='eg-a',orderId=12,side='BUY',price='99',origQty='2',
                     executedQty='1',status='PARTIALLY_FILLED',time=self.now-8000)
        pos = dict(row,positionAmt='1')
        self.responses = {
            'v1/accountConfig':dict(canTrade=True,dualSidePosition=False,multiAssetsMargin=False),
            'v1/symbolConfig':[dict(symbol='ETHUSDT',leverage=5,marginType='CROSSED')],
            'v3/balance':[dict(accountAlias='test',asset='USDT',balance='100')],
            'v3/account':dict(totalWalletBalance='100',totalMarginBalance='101',
                              totalUnrealizedProfit='1',positions=[pos.copy()]),
            'v2/positionRisk':[pos.copy()],'v3/positionRisk':[pos.copy()],
            'v1/openOrders':[order.copy()],'v1/allOrders':[order.copy()],
            'v1/openAlgoOrders':[dict(row,clientAlgoId='stop',algoId=13,side='SELL',algoStatus='NEW',
                orderType='STOP_MARKET',workingType='MARK_PRICE',closePosition=True,triggerPrice='90')],
            'v1/userTrades':[dict(row,id=1,orderId=12,qty='1',price='99',side='BUY',time=self.now-7000)],
            'v1/income':[]}
        self.calls = []

    def inspect(self, r, j):
        return p.inspect_exchange(r,j,lambda path,**kw:self.responses[path],self.now)

    def test_short(self):
        self.c.executescript("UPDATE order_intent SET side='SELL'; UPDATE protection SET side='BUY',trigger_price='110'")
        for key in ('v1/openOrders','v1/allOrders','v1/userTrades'):
            self.responses[key][0]['side']='SELL'
        for key in ('v2/positionRisk','v3/positionRisk'):
            self.responses[key][0]['positionAmt']='-1'
        self.responses['v3/account']['positions'][0]['positionAmt']='-1'
        self.responses['v1/openAlgoOrders'][0].update(side='BUY',triggerPrice='110')
        self.inspect(self.r,p.journal(self.r))

    def test_bad_ledger(self):
        for sql in ("UPDATE engine_state SET state='LOCKED'", "UPDATE order_intent SET status='UNKNOWN'",
                    "UPDATE execution_cursor SET decision_id=NULL", "DELETE FROM fill",
                    "UPDATE equity_checkpoint SET cycle_id=NULL", "UPDATE equity_checkpoint SET baseline_verified=0",
                    "UPDATE protection SET side='BUY'", "UPDATE protection SET status='UNKNOWN'",
                    "UPDATE schema_meta SET value='other' WHERE key='account_identity'"):
            with self.subTest(sql=sql):
                self.c.execute('begin')
                self.c.execute(sql)
                self.c.execute('commit')
                with self.assertRaises(ValueError):
                    p.journal(self.r)
                self.doCleanups()
                self.setUp()
        self.n.execute('UPDATE fact SET sent_at_ms=NULL')
        with self.assertRaises(ValueError):
            p.journal(self.r)

    def test_venue_denials(self):
        j = p.journal(self.r)
        for key, value in [
            ('v1/openOrders',[dict(self.responses['v1/openOrders'][0],reduceOnly=True)]),
            ('v1/openOrders',[]),('v1/openAlgoOrders',[]),('v1/allOrders',[]),('v1/userTrades',[]),
            ('v3/positionRisk',[]),('v2/positionRisk',[dict(symbol='ETHUSDT',positionSide='BOTH',positionAmt='NaN')]),
            ('v1/allOrders',self.responses['v1/allOrders']*1000),
            ('v1/income',[dict(incomeType='TRANSFER',tranId=42,time=self.now)]),
            ('v3/account',dict(self.responses['v3/account'],totalMarginBalance='85',totalUnrealizedProfit='-15')),
            ('v1/openAlgoOrders',[dict(self.responses['v1/openAlgoOrders'][0],closePosition=False)]),
            ('v3/balance',[dict(accountAlias='wrong',asset='USDT',balance='100')])]:
            with self.subTest(key=key), patch.dict(self.responses,{key:value}), self.assertRaises(ValueError):
                self.inspect(self.r,j)

    def simulate(self, fault=''):
        r = self.r
        running = set()
        fd = r.lock.open()
        self.addCleanup(fd.close)
        def start(role):
            self.calls.append(role)
            running.add(role)
            if role == 'grid-executor':
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertFalse(r.g['lock_is_free'](r.lock))
                self.c.execute("INSERT INTO equity_checkpoint SELECT NULL,day_beijing,'100',1,'102','102','none',?,1 "
                               "FROM equity_checkpoint ORDER BY id DESC LIMIT 1",(self.now,))
                if fault=='rewrite':
                    self.c.execute("UPDATE equity_checkpoint SET equity='99' WHERE id=1")
            if fault == role:
                raise ValueError('ambiguous start')
            return 55
        def command(*args):
            self.assertEqual(args[:-1],('docker','stop','-t','8'))
            self.calls.append('rollback '+args[-1])
            running.remove(args[-1])
        r.info=lambda k:dict(State=dict(Running=k in running,Status='running' if k in running else 'exited'),key=k)
        r.identity=lambda a:r.m['active'][a['key']]
        r.cmd=command
        r.report=lambda:None
        b=SimpleNamespace(r=r,start=start,available=lambda:True,arm=lambda:True,
            ready=lambda f,t:p.need(f(),'timeout'),rebind=lambda pid,t:None,acquired=lambda pid:True)
        def sleep(seconds):
            self.now += int(seconds*1000)
            if not running:
                if fault=='drift':self.c.execute("UPDATE engine_state SET updated_at_ms=0")
                if fault=='busy':fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                if fault=='stale':self.now+=11000
            elif fault=='offline fill':
                self.responses['v1/userTrades']=[]
        with patch.object(p,'snapshot',self.inspect), patch.object(p,'owned',return_value=True), \
             patch.object(p.time,'sleep',sleep),patch.object(Path,'read_text',return_value='32 4'):
            p.resume(b)

    def test_engine_reconnect(self):
        import asyncio
        from unittest.mock import AsyncMock
        from strategies.grid.execution.engine import GridEngine
        from strategies.grid.execution.store import DecisionStore
        self.inspect(self.r,p.journal(self.r))
        rows = self.responses
        venue = SimpleNamespace(open_orders=AsyncMock(return_value=rows['v1/openOrders']),
            open_stops=AsyncMock(return_value=rows['v1/openAlgoOrders']),
            query_stop=AsyncMock(return_value=rows['v1/openAlgoOrders'][0]),
            position=AsyncMock(return_value=rows['v2/positionRisk']))
        store = DecisionStore(self.r.db)
        self.addCleanup(store.conn.close)
        self.assertTrue(asyncio.run(GridEngine(store,venue).reconcile()))
        self.assertEqual(store.engine_state()['state'],'ACTIVE')

    def test_rewrite_denied(self):
        with self.assertRaisesRegex(ValueError,'checkpoint rewrite'):
            self.simulate('rewrite')
        self.assertEqual(self.calls,['grid-executor'])

    def test_boot_routes_only_to_active_gate(self):
        self.r.m['boot']='prior'
        self.r.doc=lambda f:dict(boot='prior')
        self.r.pin='test'
        with patch.object(boot,'r',self.r), patch.object(boot,'boot_id',return_value='new'), \
             patch.object(boot,'arm',return_value=True),patch.object(Path,'read_text',return_value='45 1'), \
             patch.object(p,'resume',side_effect=ValueError('position gate')),patch.object(boot,'fresh_pair') as flat:
            with self.assertRaisesRegex(ValueError,'position gate'):
                boot.boot()
            flat.assert_not_called()

    def test_real_scale(self):
        self.c.execute("UPDATE equity_checkpoint SET id=87240")
        self.c.execute("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<87239)
            INSERT INTO equity_checkpoint SELECT i,'2026-12-01','100',1,'100','100','none',
                1799999990000-20000*(87240-i),NULL FROM seq""")
        self.simulate()
        self.assertEqual(len(self.calls),3)

    def test_resume(self):
        self.simulate()
        self.assertEqual(self.calls,['grid-executor','grid-realtime','grid-strategy'])

    def test_conflict(self):
        with self.assertRaises(ValueError):self.simulate('busy')
        self.assertFalse(self.calls)

    def test_stale(self):
        with self.assertRaises(ValueError):self.simulate('stale')
        self.assertFalse(self.calls)

    def test_wal_drift(self):
        with self.assertRaises(ValueError):self.simulate('drift')
        self.assertFalse(self.calls)

    def test_fill_during_restart(self):
        with self.assertRaises(ValueError):self.simulate('offline fill')
        self.assertEqual(self.calls,['grid-executor'])

    def test_publisher_rollback(self):
        with self.assertRaises(ValueError):self.simulate('grid-strategy')
        self.assertEqual(self.calls,['grid-executor','grid-realtime','grid-strategy',
                                     'rollback grid-strategy','rollback grid-realtime'])
        self.assertEqual(self.c.execute('select peak_equity from equity_checkpoint order by id desc').fetchone(),('102',))
        self.assertEqual(self.n.execute('select count(*) from fact').fetchone(),(1,))


if __name__ == '__main__':
    unittest.main()
