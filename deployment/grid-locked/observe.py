import asyncio,os,sys,json,time,fcntl,sqlite3,logging,traceback,shutil
from pathlib import Path
from decimal import Decimal as D
os.umask(0o077)
logging.disable(logging.CRITICAL)
out=sys.stdout
sys.stdout=sys.stderr=open(os.devnull,'w')
role=sys.argv[1]
lock=open('/state/owner','a')
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
assert os.environ['GRID_EXECUTION_MODE']=='off' and os.environ['GRID_AUTO_UNLOCK_RISK_CYCLE']=='false'
j='/frozen/journal.db'
n='/frozen/notice.db'
def beat(ok,**data):
 s=json.dumps(dict(at=int(time.time()),role=role,ok=bool(ok),**data))
 Path('/state/pulse.tmp').write_text(s)
 os.replace('/state/pulse.tmp','/state/pulse')
def error(e):
 return [type(e).__name__,[(os.path.basename(x.filename),x.lineno) for x in traceback.extract_tb(e.__traceback__)[-4:]]]
async def executor():
 import aiohttp
 from strategies.grid.execution.stream import UserStream
 from strategies.grid.execution.exchange import ClassicGridExchange
 from strategies.grid.execution.request_budget import GridBinanceClient
 from shared import egress_budget as budget
 cred=json.load(open('/run/reader.json'))
 os.mkfifo('/tmp/session',0o600)
 with open('/tmp/session') as f: public=f.read().strip()
 assert public and public!=cred['api_key']
 class Client(GridBinanceClient):
  async def _request_once(self,method,endpoint,params=None,signed=True):
   if method in ('POST','PUT') and endpoint=='/fapi/v1/listenKey' and not signed and not params:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
     await budget.admit(budget.weight('listenKey',endpoint=endpoint))
     async with client.request(method,'https://fapi.binance.com'+endpoint,headers={'X-MBX-APIKEY':public},allow_redirects=False) as r:
      budget.observe(r.status,r.headers)
      if r.status!=200: raise ValueError('listen')
      return await r.json()
   if method!='GET' or endpoint not in {'/fapi/v3/balance','/fapi/v2/positionRisk','/fapi/v3/positionRisk','/fapi/v1/openAlgoOrders','/fapi/v1/openOrders','/fapi/v1/time'}:raise PermissionError
   return await super()._request_once(method,endpoint,params,signed)
 c=Client(cred['api_key'],cred['api_secret'],testnet=False,use_unified_account=False)
 ex=ClassicGridExchange(c)
 state=dict(events=0,reconciled=0,renewed=False,drops=0)
 async def check():
  db=sqlite3.connect('file:'+n+'?mode=ro',uri=True)
  assert await ex.journal_identity()==db.execute('select identity from grid_account_binding where id=1').fetchone()[0]
  db.close()
  for path in ['/fapi/v2/positionRisk','/fapi/v3/positionRisk']:
   a=await c._request_once('GET',path)
   assert isinstance(a,list) and (a or 'v3' in path) and all(D(x['positionAmt'])==0 for x in a)
  assert await ex.open_orders()==[] and await ex.open_stops()==[]
  state.update(reconciled=state['reconciled']+1,last=int(time.time()))
 async def event(e):state.update(events=state['events']+1)
 async def down():
  state.update(drops=state['drops']+1,stage=s.disconnect_stage)
  beat(False,**state)
 async def idle():
  if time.time()-state['last']>=295:await check()
 s=UserStream(ex,'live',event,check,down,idle,pm=False)
 task=asyncio.create_task(s.run_forever())
 await asyncio.wait_for(s.startup_done.wait(),40)
 for i in range(400):
  if task.done() or state['drops']>=2: raise RuntimeError
  if s.ready:break
  await asyncio.sleep(.2)
 assert s.ready
 await ex.keepalive_user_stream()
 state.update(renewed=True)
 while not task.done():
  beat(s.ready and s.collecting and time.time()-state['last']<400,**state)
  if state['drops']>=3:raise RuntimeError
  await asyncio.sleep(5)
 await task
async def notifier():
 from strategies.grid.execution.notification_worker import NotificationWorker
 target='/state/notice.db'
 if not os.path.exists(target):shutil.copyfile(n,target)
 w=NotificationWorker(j,target,None,None)
 while True:
  a={(x[0],x[1]) for x in w._owned_fills()}
  b=set(tuple(r) for r in w.notices.execute('select order_id,trade_id from fact where sent_at_ms is not null'))
  assert a==b and not w.notices.execute('select count(*) from fact where sent_at_ms is null').fetchone()[0]
  assert await w.run_once()==0 and not w.incomplete
  beat(True,matched=len(a),sent_now=0,source='snapshot')
  await asyncio.sleep(20)
async def projector():
 from strategies.grid.execution.pg_projection import read_snapshot
 while True:
  o,s,f=read_snapshot(j)
  db=sqlite3.connect('file:'+n+'?mode=ro',uri=True)
  facts={(a,b):(D(q),D(p)) for a,b,q,p in db.execute('select order_id,trade_id,quantity,price from fact')}
  db.close()
  assert len(facts)==len(f) and all(facts[x['exchange_order_id'],x['trade_id']]==(D(x['quantity']),D(x['price'])) for x in f)
  beat(True,source='snapshot',orders=sum(x['role']!='STOP' for x in o)+len(s),stops=len(s),fills=len(f),pg_writes=0)
  await asyncio.sleep(20)
async def realtime():
 from strategies.grid.realtime.main import _load_cfg,RealtimeService
 from strategies.grid.realtime.reference_store import connect,ensure_schema
 cfg=_load_cfg()
 cfg['mode']='shadow'
 cfg['shadow_research']={'enabled':False}
 cfg['storage']['path']='/state/rt.db'
 conn=connect('/state/rt.db',1000);ensure_schema(conn)
 svc=RealtimeService(cfg,conn=conn,sender=None)
 task=asyncio.create_task(svc.run())
 while not task.done():
  await asyncio.sleep(5)
  a=svc._snapshot()
  beat(a['feed_healthy'] and not a['storage_degraded'] and len(svc._samples)>0,samples=len(svc._samples),ref=bool(a['reference_id']),feed=a['feed_healthy'],drop=a['queue_dropped_total'],health=list(a['health']))
 await task
async def signal():
 from strategies.grid.signal_bot import GridSignalBot,GridCalculator,KLineService,load_strategy_config_with_metadata
 from strategies.grid.execution.request_budget import GridBinanceClient
 class Public(GridBinanceClient):
  async def _request_once(self,method,endpoint,params=None,signed=True):
   if signed or method!='GET' or endpoint not in ('/fapi/v1/premiumIndex','/fapi/v1/ticker/price','/fapi/v1/fundingRate','/fapi/v1/time','/fapi/v1/exchangeInfo'): raise PermissionError
   return await super()._request_once(method,endpoint,params,signed)
 cfg,_=load_strategy_config_with_metadata('/app/strategies/grid')
 cfg['realtime_alert']['enabled']=False
 shutil.copyfile(j,'/state/history.db')
 os.environ['GRID_EXECUTION_HANDOFF_DB']='/state/history.db'
 svc=KLineService('http://trading_system-kline:8000/api/v1')
 bot=GridSignalBot(Public('public','unsigned',use_unified_account=False),svc,object(),GridCalculator(cfg),cfg)
 while True:
  x=await bot.run_once('ETHUSDT')
  a=x.market_analysis
  beat(not getattr(a,'history_error',None),history_error=bool(getattr(a,'history_error',None)),published=0,signal=bool(x),market=a.state.name)
  await bot._wait_until_next_run()
try:asyncio.run(dict(signal=signal,realtime=realtime,notifier=notifier,projector=projector,executor=executor)[role]())
except Exception as e:
 print(error(e),file=out,flush=True)
 sys.exit(1)
