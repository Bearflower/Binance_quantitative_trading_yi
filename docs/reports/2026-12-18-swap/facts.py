import os,sys,resource,asyncio
from pathlib import Path
base=1796000160000
os.environ.update(TRADE_ACCOUNT_ID='default',BINANCE_CLASSIC_CUTOVER_MS=str(base))
sys.path.insert(0,str(Path('../g-1218/combo').resolve()))
from scripts import continuous_execution_facts as m
from shared.database import DatabaseManager
assert callable(DatabaseManager.consume_readonly)
class Replay:
 async def fetch_all(self,*args):
  raise AssertionError('未使用流式读取')
 async def consume_readonly(self,sql,account,cutover,consume):
  for kind,symbol,start in streams:
   for i in range(n):
    consume(dict(source='fapi/income' if kind else 'fapi/userTrades',account_id=account,income_type=kind,symbol=symbol,window_start_ms=start+i*30000,covered_until_ms=start+(i+1)*30000,page_complete=i!=10000,request_status='ok'))
n=int(sys.argv[1])
target=base+n*30000
streams=m._streams(base,target,['X'+str(i) for i in range(13)])
result=asyncio.run(m._frontiers(Replay(),'default',base,target,streams))
assert len(result)==17 and all(v==s[2]+10000*30000 for s,v in result.items())
print(n*len(streams),len(result),round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576,1))
