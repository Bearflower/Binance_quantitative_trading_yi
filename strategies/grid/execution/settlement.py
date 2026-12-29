"""Read-only proof for an unambiguous single-source terminal exit."""
from decimal import Decimal
import sqlite3


def settled_source(db, epoch):
    # No inference from FLAT alone. A failed proof leaves the raw obligations intact.
    try:
        return _prove(db, epoch)
    except (sqlite3.Error, ArithmeticError, TypeError, ValueError, KeyError, IndexError):
        return None


def _prove(db, epoch):
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    if not cur.execute("SELECT 1 FROM grid_epoch WHERE id=? AND status='CLOSED'", (epoch,)).fetchone():
        return None
    if not cur.execute("SELECT 1 FROM schema_meta WHERE key='account_identity' AND length(trim(value))>0").fetchone():
        return None
    orders = cur.execute("SELECT * FROM order_intent WHERE epoch_id=?", (epoch,)).fetchall()
    if any(not o['exchange_order_id'] or not o['client_order_id'] or
           o['side'] not in ('BUY','SELL') or o['role'] not in ('ENTRY','REVERSE','EXIT')
           or o['status'] not in ('CANCELED','FILLED') or not Decimal(o['quantity']).is_finite()
           or Decimal(o['quantity']) <= 0 or (o['status']=='CANCELED' and Decimal(o['executed_qty']))
           for o in orders):
        return None
    if len({o['exchange_order_id'] for o in orders}) != len(orders):
        return None
    entry, = [o for o in orders if o['role']=='ENTRY' and o['status']=='FILLED']
    reverse, = [o for o in orders if o['role']=='REVERSE']
    close, = [o for o in orders if o['role']=='EXIT']
    qty = Decimal(entry['quantity'])
    key = entry['client_order_id']
    if (reverse['status']!='CANCELED' or close['status']!='FILLED'
            or entry['side']==close['side'] or reverse['side']!=close['side']
            or any(Decimal(o['quantity'])!=qty for o in (reverse,close))
            or any(Decimal(o['executed_qty'])!=qty for o in (entry,close))):
        return None
    pair, = cur.execute("""SELECT * FROM pair WHERE epoch_id=? OR source_client_order_id IN
        (SELECT client_order_id FROM order_intent WHERE epoch_id=?) OR reverse_client_order_id IN
        (SELECT client_order_id FROM order_intent WHERE epoch_id=?)""", (epoch,)*3).fetchall()
    if (pair['epoch_id']!=epoch or pair['source_client_order_id']!=key
            or pair['reverse_client_order_id']!=reverse['client_order_id']
            or pair['status']!='PREPARED' or Decimal(pair['quantity'])!=qty):
        return None
    stop, = cur.execute("""SELECT p.*,c.last_error,c.started_at_ms FROM protection p LEFT JOIN protection_cleanup c
        USING(client_algo_id) WHERE epoch_id=?""", (epoch,)).fetchall()
    if (not stop['started_at_ms'] or stop['status']!='CANCELED' or stop['side']!=close['side']
            or not stop['exchange_algo_id'] or stop['last_error']):
        return None
    if cur.execute("""SELECT 1 FROM order_intent o JOIN schema_meta m
        ON m.key IN ('grid_paused_pair:'||o.client_order_id,'grid_active_chain:'||o.client_order_id)
        WHERE o.epoch_id=?""", (epoch,)).fetchone():
        return None
    first,last = cur.execute("""SELECT * FROM fill WHERE client_order_id IN
        (SELECT client_order_id FROM order_intent WHERE epoch_id=?) OR exchange_order_id IN
        (SELECT exchange_order_id FROM order_intent WHERE epoch_id=?) ORDER BY created_at_ms""",
        (epoch,epoch)).fetchall()
    if first['created_at_ms']>=last['created_at_ms'] or first['trade_id']==last['trade_id']:
        return None
    for f,o in ((first,entry),(last,close)):
        if (not f['trade_id'] or f['client_order_id']!=o['client_order_id']
                or f['exchange_order_id']!=o['exchange_order_id'] or Decimal(f['quantity'])!=qty
                or not Decimal(f['price']).is_finite() or Decimal(f['price'])<=0):
            return None
    return key


def terminal_sources(db, epoch):
    """Return a reason for each discharged source, never a synthetic fill."""
    key = settled_source(db, epoch)
    if key is not None:
        return {key: 'exit'}
    try:
        return _cycles_then_exit(db, epoch)
    except (sqlite3.Error, ArithmeticError, TypeError, ValueError, KeyError, IndexError):
        return {}


def _cycles_then_exit(db, epoch):
    # Only a complete prefix of matched entry/reverse trades returning to flat,
    # followed by ONE unrelated entry and its direct exit, is unambiguous.
    cur = db.cursor()
    cur.row_factory = sqlite3.Row
    if not cur.execute("SELECT 1 FROM grid_epoch WHERE id=? AND status='CLOSED'", (epoch,)).fetchone():
        return {}
    if not cur.execute("SELECT 1 FROM schema_meta WHERE key='account_identity' AND length(trim(value))>0").fetchone():
        return {}
    orders = {o['client_order_id']: o for o in cur.execute(
        "SELECT * FROM order_intent WHERE epoch_id=?", (epoch,))}
    if not orders or len({o['exchange_order_id'] for o in orders.values()}) != len(orders):
        return {}
    markers = dict(cur.execute("SELECT key,value FROM schema_meta WHERE key LIKE 'grid_paused_pair:%' OR key LIKE 'grid_active_chain:%'"))
    for key, o in orders.items():
        q = Decimal(o['quantity'])
        if (not key or not o['exchange_order_id'] or not q.is_finite() or q <= 0
                or o['role'] not in ('ENTRY','REVERSE','EXIT') or o['side'] not in ('BUY','SELL')
                or o['status'] not in ('CANCELED','FILLED')
                or Decimal(o['executed_qty']) != (q if o['status']=='FILLED' else 0)
                or 'grid_paused_pair:'+key in markers or 'grid_active_chain:'+key in markers):
            return {}
    fills = cur.execute("""SELECT * FROM fill WHERE client_order_id IN
        (SELECT client_order_id FROM order_intent WHERE epoch_id=?) OR exchange_order_id IN
        (SELECT exchange_order_id FROM order_intent WHERE epoch_id=?) ORDER BY created_at_ms""",
        (epoch,epoch)).fetchall()
    ids = [f['client_order_id'] for f in fills]
    if (len(ids)<4 or len(set(ids))!=len(ids) or len({f['trade_id'] for f in fills})!=len(ids)
            or set(ids)!={k for k,o in orders.items() if o['status']=='FILLED'}
            or any(a['created_at_ms']>=b['created_at_ms'] for a,b in zip(fills,fills[1:]))):
        return {}
    for key,f in zip(ids,fills):
        if (not f['trade_id'] or f['exchange_order_id']!=orders[key]['exchange_order_id']
                or Decimal(f['quantity'])!=Decimal(orders[key]['quantity'])
                or not Decimal(f['price']).is_finite() or Decimal(f['price'])<=0):
            return {}
    last,exit_key = ids[-2:]
    final = orders[exit_key]
    if ([k for k,o in orders.items() if o['role']=='EXIT'] != [exit_key]
            or final['level_index']>=0 or orders[last]['role']!='ENTRY'
            or final['side']==orders[last]['side']
            or Decimal(final['quantity'])!=Decimal(orders[last]['quantity'])):
        return {}
    children = {}
    for pair in cur.execute("""SELECT * FROM pair WHERE epoch_id=? OR source_client_order_id IN
            (SELECT client_order_id FROM order_intent WHERE epoch_id=?) OR reverse_client_order_id IN
            (SELECT client_order_id FROM order_intent WHERE epoch_id=?)""", (epoch,)*3):
        parent, child = pair['source_client_order_id'], pair['reverse_client_order_id']
        a,b = orders[parent],orders[child]
        if (pair['epoch_id']!=epoch or pair['status']!='PREPARED' or parent in children
                or child in children.values() or a['side']==b['side'] or b['role']!='REVERSE'
                or Decimal(pair['quantity'])!=Decimal(a['quantity'])
                or Decimal(a['quantity'])!=Decimal(b['quantity'])):
            return {}
        children[parent] = child
    if (set(children)!=set(ids[:-1]) or set(children.values())!={k for k,o in orders.items() if o['role']=='REVERSE'}
            or orders[children[last]]['status']!='CANCELED'):
        return {}
    result = {last: 'exit'}
    paired = set()
    for key in ids[:-2]:
        if orders[key]['role']=='ENTRY':
            reverse = children[key]
            if (reverse not in ids[:-2] or ids.index(reverse)<=ids.index(key)
                    or orders[children[reverse]]['status']!='CANCELED'):
                return {}
            paired.add(reverse)
            result[reverse] = 'closed_cycle'
    if not paired or paired != {k for k in ids[:-2] if orders[k]['role']=='REVERSE'}:
        return {}
    # A superseded opposite-side stop is canceled directly by fills.ensure.
    # Terminal stop cleanup must have its own durable, successful record.
    stops = cur.execute("""SELECT p.*,c.started_at_ms,c.last_error FROM protection p
        LEFT JOIN protection_cleanup c USING(client_algo_id) WHERE epoch_id=?""",(epoch,)).fetchall()
    if (len(stops)!=2 or {p['side'] for p in stops}!={'BUY','SELL'}
            or len({p['exchange_algo_id'] for p in stops})!=2
            or any(p['status']!='CANCELED' or not p['exchange_algo_id'] or p['last_error']
                   or (p['side']==final['side'] and not p['started_at_ms']) for p in stops)):
        return {}
    return result
