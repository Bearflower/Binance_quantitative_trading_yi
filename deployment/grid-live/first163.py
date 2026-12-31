"""Short-lived, local-first read-only evidence capture. No outbound notification."""
from pathlib import Path
import sys,time,hashlib,json
from decimal import Decimal as D
from contextlib import closing
sys.path.insert(0,str(Path(__file__).resolve().parent))
from recover163 import r,need
import tempfile,sqlite3,runpy,os

def available():
    path=Path('/opt/grid-live163/egress163.py')
    need(hashlib.sha256(path.read_bytes()).hexdigest()=='5c9ba4e6776c2bfe9782aa6a2fda9cbedaa9d692ff7d660dcc259d3a0d233809','budget code')
    os.environ['TRADING_PORTFOLIO']='four-v1'
    update=runpy.run_path(str(path))['_update']
    with tempfile.TemporaryDirectory() as d:
        tmp=Path(d)/'private.db'
        with closing(r.read(Path('/root/trading_system/data/egress123/egress.db'))) as live,closing(sqlite3.connect(tmp)) as copy:
            live.backup(copy)
        for weight,priority in ((250,True),(160,False)):
            update(tmp,weight,priority,check_only=True)
    return True

def reconcile(orders,stops,position,expected,protect):
    need(isinstance(orders,list) and isinstance(stops,list),'arrays')
    need(len(orders)==len(expected) and len(stops)==len(protect),'count')
    for row in orders:
        key=row['clientOrderId']
        oid,side,price,qty,done=expected[key]
        need(row['symbol']=='ETHUSDT' and str(row['orderId'])==oid and row['side']==side and
             row['status'] in ('NEW','PARTIALLY_FILLED') and D(row['price'])==D(price) and
             D(row['origQty'])==D(qty) and D(row['executedQty'])==D(done),'order')
    need(set(expected)=={v['clientOrderId'] for v in orders},'duplicate order')
    for row in stops:
        oid,side,price=protect[row['clientAlgoId']]
        need(row['symbol']=='ETHUSDT' and str(row['algoId'])==oid and row['side']==side and
             row['algoStatus']=='NEW' and row['orderType']=='STOP_MARKET' and row['workingType']=='MARK_PRICE'
             and row['closePosition'] is True and D(row['triggerPrice'])==D(price),'protect')
    need(set(protect)=={v['clientAlgoId'] for v in stops},'duplicate stop')
    if position:
        need(any(v['side']==('SELL' if position>0 else 'BUY') for v in stops),'missing stop')

def local():
    with closing(r.read(r.db)) as c:
        c.execute('begin')
        state=r.sql(c,'select state from engine_state')
        cycles=r.sql(c,'select count(*) from risk_cycle')
        epoch=r.sql(c,'select max(id) from grid_epoch')
        decision=json.loads(r.sql(c,'select payload_json from decisions order by rowid desc limit 1'))['state']
        orders={k:v for k,*v in c.execute("select client_order_id,exchange_order_id,side,price,quantity,executed_qty from order_intent where status in ('NEW','PARTIALLY_FILLED')")}
        stops={k:v for k,*v in c.execute("select client_algo_id,exchange_algo_id,side,trigger_price from protection where status='NEW'")}
        need(not r.sql(c,"select count(*) from order_intent where status in ('UNKNOWN','PREPARED','SENT')") and not r.sql(c,"select count(*) from protection where status in ('UNKNOWN','PREPARED')"),'in flight')
        fills={(o,t):(D(q),D(p)) for o,t,q,p in c.execute('select f.exchange_order_id,f.trade_id,f.quantity,f.price from fill f join order_intent i using(client_order_id) where i.epoch_id>52')}
    with closing(r.read(r.db.with_name(r.db.name.replace('grid_execution_','grid_notifications_')))) as c:
        sent={(o,t):(D(q),D(p)) for o,t,q,p in c.execute('select order_id,trade_id,quantity,price from fact where epoch_id>52 and sent_at_ms is not null')}
    return state,cycles,epoch,decision,orders,stops,fills,sent

def check(v):
    state,cycles,epoch,decision,orders,stops,fills,sent=v
    need(available(),'budget')
    g=r.g
    with closing(r.read(r.db)) as c:
        identity=r.sql(c,"select value from schema_meta where key='account_identity'")
    need(hashlib.sha256(identity.encode()).hexdigest()==r.m['pin']['account'],'account')
    keys=g['observer_credentials'](Path(r.env['GRID_OBSERVER_DIR']),identity)
    def get(path,**params):
        value=g['_signed_get'](g['FAPI_BASE_URL_DEFAULT'],keys['api_key'],keys['api_secret'],path,params)[0]
        need(isinstance(value,list),'format')
        return value
    alias,=[a['accountAlias'] for a in get('/fapi/v3/balance') if a['asset']=='USDT']
    need('classic:'+alias==identity,'alias')
    pos=[a for a in get(g['_POSITION_ENDPOINT']) if g['_position_amount'](a)]
    need(len(pos)<=1 and all(a['symbol']=='ETHUSDT' and a['positionSide']=='BOTH' for a in pos),'position')
    amt=g['_position_amount'](pos[0]) if pos else D(0)
    reconcile(get(g['_OPEN_ORDERS_ENDPOINT']),get(g['_OPEN_ALGO_ORDERS_ENDPOINT'],**g['_CONDITIONAL_PARAMS']),amt,orders,stops)
    rows=get('/fapi/v1/userTrades',symbol='ETHUSDT',startTime=int((r.base/'window/release-start').read_text()),endTime=r.now(),limit=1000)
    need(len(rows)<1000 and len(rows)==len(fills) and {(str(a['orderId']),str(a['id'])):(D(a['qty']),D(a['price'])) for a in rows}==fills,'fills')
    need(local()==v,'changed')
    print('matched',r.now(),'position',bool(amt),'orders',len(orders),'stops',len(stops),'fills',len(fills),'notified',len(sent),'receipt_match',sent==fills,flush=True)
    return bool(cycles and epoch>52 and amt and stops and fills and fills==sent)

def observe():
    r.init()
    try:print('budget probe',available(),flush=True)
    except Exception as e:
        if type(e).__name__ not in ('_Capacity','_Boundary','Deferred'):raise
        print('budget deferred',flush=True)
    last=None;checked=None;next_read=0;attempts=0
    end=time.monotonic()+86400
    while time.monotonic()<end:
        try:
            v=local()
            if v!=last:
                print('local',r.now(),*v[:4],*[len(x) for x in v[4:]],flush=True);last=v
            if (v[1] or v[2]>52) and checked!=v and time.monotonic()>=next_read and attempts<36:
                next_read=time.monotonic()+120;attempts+=1
                if check(v):return
                checked=v
        except Exception as e:
            msg=str(e) if type(e)==ValueError and str(e) in ('position','order','protect','missing stop','fills','budget','count','in flight','changed') else type(e).__name__
            print('unverified',r.now(),msg,flush=True)
        time.sleep(15)
if __name__=='__main__':observe()
