"""Cold restart of an unchanged, exchange-protected active ETH grid only."""
import hashlib
import json
import runpy
import time
import urllib.request
from collections import deque
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

from ledger163 import need, fingerprint
from first163 import reconcile

SYMBOL = 'ETHUSDT'
RISK_SHA = '413f1fe5945e210a580777842c1161e0959b564f6212993afc50b06255c7c693'


def rules():
    here = Path(__file__).resolve().parent
    path = here / 'risk164.py'
    if not path.exists() and here.name == 'grid-live':
        path = here.parents[1] / 'strategies/grid/execution/risk.py'
    need(hashlib.sha256(path.read_bytes()).hexdigest() == RISK_SHA, 'risk version')
    return runpy.run_path(str(path))


def has_epoch(r):
    return bool(r.g['read_db'](r.db, 6)['epoch'])


def journal(r):
    db = r.g['read_db'](r.db, 6)
    need(not json.loads(db['meta'].get('grid_read_events','{}')) and
         not json.loads(db['meta'].get('grid_read_hold','null')), 'pending stream recovery')
    who = db['meta']['account_identity']
    need(hashlib.sha256(who.encode()).hexdigest() == r.m['pin']['account'], 'identity')
    need(db['epoch'] == 1 and not db['pending'] and db['cursor'], 'epoch or queue')
    with closing(r.read(r.db)) as c:
        c.execute('begin')
        need(c.execute('pragma foreign_key_check').fetchone() is None, 'foreign keys')
        need(c.execute('select state,lock_reason from engine_state').fetchall() ==
             [('ACTIVE', None)], 'inactive')
        (epoch, lo, hi, begin), = c.execute(
            "select id,stop_loss_low,stop_loss_high,created_at_ms from grid_epoch where status='ACTIVE'")
        need(epoch == r.sql(c, 'select max(id) from grid_epoch') and epoch > 52, 'old epoch')
        cycle, initial, opened = c.execute(
            'select id,initial_peak_equity,opened_at_ms from risk_cycle order by id desc limit 1').fetchone()
        day, base, peak, at, verified, cid = c.execute(
            'select day_beijing,baseline_equity,peak_equity,created_at_ms,baseline_verified,cycle_id '
            'from equity_checkpoint order by id desc limit 1').fetchone()
        need(verified == 1 and cid == cycle and opened <= begin <= at <= r.now(), 'checkpoint')
        peaks = [D(v) for v, in c.execute('select peak_equity from equity_checkpoint where cycle_id=?', (cycle,))]
        need(D(peak) == max([D(initial), D(base)] + peaks), 'cycle peak')
        need(not r.sql(c, "select count(*) from order_intent where status in ('UNKNOWN','SENT','PREPARED')")
             and not r.sql(c, "select count(*) from protection where status in ('UNKNOWN','PREPARED')"), 'unresolved')
        need(not r.sql(c, "select count(*) from order_intent where status in ('NEW','PARTIALLY_FILLED') "
                       "and epoch_id != (select max(id) from grid_epoch)"), 'foreign order')
        fills, amounts, orders, history = {}, {}, {}, {}
        for oid, tid, key, q, price in c.execute(
                'select f.exchange_order_id,f.trade_id,f.client_order_id,f.quantity,f.price from fill f join order_intent i using(client_order_id) where epoch_id=?',
                (epoch,)):
            need(D(q) > 0 and D(price) > 0, 'fill')
            fills[oid, tid] = (key, D(q), D(price))
            amounts[key] = amounts.get(key, D(0)) + D(q)
        # Mirror the engine's full-history quantity check before it can attempt an exit.
        totals = {}
        net = D(0)
        for key, side, oid, actual, q in c.execute(
                'select i.client_order_id,i.side,i.exchange_order_id,f.exchange_order_id,f.quantity '
                'from fill f join order_intent i using(client_order_id)'):
            need(side in ('BUY','SELL') and oid == actual and D(q) > 0, 'historical fill')
            totals[key] = totals.get(key, D(0)) + D(q)
            net += D(q) if side == 'BUY' else -D(q)
        for key, done in c.execute('select client_order_id,executed_qty from order_intent'):
            need(totals.get(key, 0) == D(done), 'unreconciled execution')
        position = D(0)
        for key, oid, side, price, qty, done, status in c.execute(
                'select client_order_id,exchange_order_id,side,price,quantity,executed_qty,status '
                'from order_intent where epoch_id=?', (epoch,)):
            qty, done = D(qty), D(done)
            need(key.startswith('eg-') and oid and oid not in history and side in ('BUY','SELL')
                 and 0 <= done <= qty and qty > 0 and amounts.get(key, 0) == done, 'intent')
            need(status in ('NEW','PARTIALLY_FILLED','FILLED','CANCELED','EXPIRED')
                 and (status != 'NEW' or not done) and (status != 'FILLED' or done == qty)
                 and (status != 'PARTIALLY_FILLED' or 0 < done < qty), 'order state')
            position += done if side == 'BUY' else -done
            history[oid] = (key, side, D(price), qty, done, status)
            if status in ('NEW','PARTIALLY_FILLED'):
                orders[key] = (oid, side, D(price), qty, done)
        need(position and net == position and len(orders) <= 13, 'position or order count')
        (aid, sid, side, trigger, eid), = c.execute(
            "select client_algo_id,exchange_algo_id,side,trigger_price,epoch_id from protection where status='NEW'")
        need(eid == epoch and sid and sid.isdecimal() and side == ('SELL' if position > 0 else 'BUY')
             and D(trigger) == D(lo if position > 0 else hi) and 0 < D(lo) < D(hi), 'stop')
        if r.sql(c, "select count(*) from sqlite_master where name='protection_cleanup'"):
            need(not c.execute('select 1 from protection_cleanup where client_algo_id=?', (aid,)).fetchone(),
                 'stop cancellation')
        # SQLite serializes the transaction snapshot, including committed WAL pages.
        digest = hashlib.sha256(c.serialize()).digest() if hasattr(c, 'serialize') else fingerprint(c)
        # A bounded tail of cumulative hashes proves append-only progress without
        # retaining tens of thousands of historical equity rows in RAM.
        chain = hashlib.sha256()
        checkpoints = deque(maxlen=32)
        for row in c.execute('select * from equity_checkpoint order by id'):
            chain.update(repr(row).encode())
            checkpoints.append((chain.digest(),row))
        core = hashlib.sha256()
        for table in ('decisions','execution_cursor','grid_epoch','risk_cycle','order_intent',
                      'fill','protection','pair','grid_trailing'):
            for row in c.execute('select * from '+table+' order by rowid'):
                core.update(repr((table,row)).encode())
        core.update(repr([db['meta'].get(k) for k in (
            'stop_signal_cutoff_ms','position_recovery_cutoff_ms','risk_cycle_unlock_cutoff_ms')]).encode())
    notice = r.db.with_name(r.db.name.replace('grid_execution_', 'grid_notifications_'))
    with closing(r.read(notice)) as n:
        n.execute('begin')
        need(not r.sql(n, 'select count(*) from fact where sent_at_ms is null'), 'pending receipt')
        sent = list(n.execute('select order_id,trade_id,quantity,price from fact where epoch_id=?', (epoch,)))
        need(len(sent) == len(fills) and {(o,t):(D(q),D(p)) for o,t,q,p in sent}
             == {k:v[1:] for k,v in fills.items()}, 'receipt')
    return dict(who=who, epoch=epoch, begin=begin, position=position, orders=orders, history=history,
                stops={aid:(sid,side,D(trigger))}, fills=fills, cycle=cycle, cursor=db['cursor'],
                checkpoints=checkpoints, core=core.digest(), day=day, base=D(base), peak=D(peak), digest=digest)


def inspect_exchange(r, j, get, now):
    policy = rules()
    conf = get('v1/accountConfig')
    need(conf['canTrade'] is True and conf['dualSidePosition'] is False
         and conf['multiAssetsMargin'] is False, 'mode')
    sy, = get('v1/symbolConfig', symbol=SYMBOL)
    need(sy['symbol'] == SYMBOL and int(sy['leverage']) == 5 and sy['marginType'].lower() == 'crossed', 'symbol')
    usdt, = [a for a in get('v3/balance') if a['asset'] == 'USDT']
    need('classic:' + usdt['accountAlias'] == j['who'], 'alias')
    account = get('v3/account')
    wallet = D(account['totalWalletBalance'])
    equity = D(account['totalMarginBalance'])
    need(wallet == D(usdt['balance']) and wallet+D(account['totalUnrealizedProfit']) == equity, 'wallet')
    for rows in (account['positions'], get('v2/positionRisk'), get('v3/positionRisk')):
        need(isinstance(rows, list), 'positions')
        active = [(a['symbol'], a['positionSide'], r.g['_position_amount'](a))
                  for a in rows if r.g['_position_amount'](a)]
        need(active == [(SYMBOL,'BOTH',j['position'])], 'position')
    orders = get('v1/openOrders')
    stops = get('v1/openAlgoOrders', **r.g['_CONDITIONAL_PARAMS'])
    reconcile(orders, stops, j['position'], j['orders'], j['stops'])
    need(all(x['positionSide'] == 'BOTH' for x in orders+stops), 'hedge')
    need(all(x['type'] == 'LIMIT' and x['timeInForce'] == 'GTX' and x['reduceOnly'] is False
             and 'code' not in x for x in orders), 'order type')
    need(all(x['status'] == j['history'][str(x['orderId'])][-1] for x in orders), 'status')
    start = policy['beijing_day_start_ms'](now)
    need(0 <= now-j['begin'] < 604800000, 'history range')

    def history(path, since, **params):
        rows = get('v1/'+path, startTime=since, endTime=now, limit=1000, **params)
        need(isinstance(rows, list) and len(rows) < 1000
             and all(since <= a['time'] <= now for a in rows), 'history coverage')
        return rows

    rows = history('allOrders', j['begin'], symbol=SYMBOL)
    need(len(rows) == len(j['history']) and all(a['symbol'] == SYMBOL and a['positionSide']=='BOTH' for a in rows)
         and {str(a['orderId']):(a['clientOrderId'],a['side'],D(a['price']),D(a['origQty']),
                                 D(a['executedQty']),a['status']) for a in rows} == j['history'], 'orders')
    trades = history('userTrades', j['begin'], symbol=SYMBOL)
    need(len(trades) == len(j['fills']) and all(a['symbol']==SYMBOL and a['positionSide']=='BOTH' and
         a['side']==j['history'][str(a['orderId'])][1] for a in trades) and
         {(str(a['orderId']),str(a['id'])):(j['history'][str(a['orderId'])][0],D(a['qty']),D(a['price']))
          for a in trades} == j['fills'], 'trades')
    income = history('income', start)
    ids = set()
    for row in income:
        key = row['incomeType'], row['tranId']
        need(key not in ids and key[0] in ('REALIZED_PNL','COMMISSION','FUNDING_FEE')
             and row['asset']=='USDT' and row['symbol']==SYMBOL and D(row['income']).is_finite(), 'income')
        ids.add(key)
    evidence = policy['RiskEvidence'](now,j['day'],j['base'],j['peak'],equity,True,True,0,start,now)
    result = policy['assess_risk'](evidence,policy['RiskLimits'](D(15),D(30)))
    need(result.status.value == 'ALLOW', 'risk')
    return wallet, sorted(json.dumps(a,sort_keys=True) for a in income)


def snapshot(r, j):
    g = r.g
    keys = g['observer_credentials'](Path(r.env['GRID_OBSERVER_DIR']), j['who'])
    base = g['FAPI_BASE_URL_DEFAULT']
    def get(path, **params):
        return g['_signed_get'](base, keys['api_key'], keys['api_secret'], '/fapi/'+path, params)[0]
    start = r.now()
    with urllib.request.urlopen(base+'/fapi/v1/time', timeout=4) as res:
        need(abs(json.load(res)['serverTime']-start) < 2000, 'clock')
    result = inspect_exchange(r, j, get, start)
    need(0 <= r.now()-start < 8000, 'slow read')
    return result


def paired(b, running=False):
    r = b.r
    b.ready(b.available, 60)
    j = journal(r)
    need(b.available(), 'budget')
    first = snapshot(r, j)
    at = r.now()
    time.sleep(20.1)
    need(b.available(), 'budget')
    second = snapshot(r, j)
    need(first == second and 20000 <= r.now()-at < 30000, 'exchange drift')
    stable(j, journal(r), running)
    return j, at, second


def stable(before, after, running):
    # The live owner appends checkpoints. Never grant this exception before start.
    if running:
        need(after['peak'] >= before['peak'], 'peak regression')
        old = before['checkpoints']
        new = after['checkpoints']
        need(old[-1] in new, 'checkpoint rewrite')
        prior = old[-1][1]
        for _,row in list(new)[new.index(old[-1])+1:]:
            need(row[0] > prior[0] and row[1] == before['day'] and D(row[2]) == before['base']
                 and row[3] == 1 and row[8] == before['cycle'] and row[7] > prior[7]
                 and D(row[5]) >= D(prior[5]) and D(row[4]) > 0, 'invalid append')
            prior = row
        before = dict(before, checkpoints=new, peak=after['peak'], digest=after['digest'])
    need(before == after, 'journal drift')


def owned(b, pid):
    r = b.r
    r.check_services()
    roles = r.inventory()
    r.business(roles)
    return b.acquired(pid) and r.owner(roles)['state'] == 'ACTIVE'


def rollback(r, started):
    # Only our publishers. Never stop the executor, notifier or the exchange stop.
    for role in reversed(started):
        need(role in ('grid-realtime','grid-strategy'), 'rollback target')
        pin = r.m['active'][role]
        info = r.info(pin[0])
        need(r.identity(info) == pin and pin[3] == 'no', 'rollback identity')
        if info['State']['Running']:
            r.cmd('docker','stop','-t','8',pin[0])
        need(r.info(pin[0])['State']['Status'] == 'exited', 'rollback incomplete')


def resume(b):
    r = b.r
    before, at, account = paired(b)
    need(b.arm() and b.available(), 'arm')
    stable(before, journal(r), False)
    need(r.g['lock_identity'](r.lock) == r.m['pin']['lock'] and r.g['lock_is_free'](r.lock),
         'lock changed')
    since = r.now()
    need(20000 <= since-at < 30000 and 0 < float(Path('/proc/uptime').read_text().split()[0]) < 900,
         'expired boot proof')
    pid = b.start('grid-executor')
    b.ready(lambda: b.acquired(pid), 15)
    b.rebind(pid, since)
    b.ready(lambda: owned(b,pid), 120)
    after, at, current = paired(b, True)
    need(account == current, 'account changed during restart')
    stable(before, after, True)
    publishers = []
    try:
        for role in ('grid-realtime','grid-strategy'):
            need(owned(b,pid) and b.available(), 'owner')
            if role == 'grid-strategy':
                need(r.info(r.m['active']['grid-realtime'][0])['State']['Running'], 'feed')
            stable(after, journal(r), True)
            need(20000 <= r.now()-at < 30000, 'expired publisher proof')
            publishers.append(role)
            b.start(role)
            time.sleep(2)
        b.ready(lambda: r.report() is None, 60)
        need(owned(b,pid), 'final owner')
    except BaseException:
        rollback(r,publishers)
        raise
