import sys,hashlib,json,sqlite3,resource,threading,time,importlib.util
from datetime import date,datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor,Future
root=Path(sys.argv[1])
folder=Path('synthetic')
folder.mkdir(exist_ok=True)
spec=importlib.util.spec_from_file_location('live',root/'links15.py')
live=importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)
k='112'
start=live.START
end=start+timedelta(days=14)
def db():
 return sqlite3.connect(folder/live.FILE)
if sys.argv[2]=='create':
 with db() as c:
  c.execute('CREATE TABLE days(shop TEXT, day TEXT, sha TEXT, body TEXT, PRIMARY KEY(shop,day))')
  for i in range(15):
   day=str(start+timedelta(days=i))
   items={str(x+1):[1,1,x+i,x,1] for x in range(4500)}
   total=live.total(items.values())
   g=dict(id='1',kind='gmv',name='测试',count=len(items),items=items,total=total)
   p=dict(version=15,store=k,day=day,expected=['1'],groups=[g],home=total)
   c.execute('insert into days values(?,?,?,?)',(k,day,live.digest(p),live.encode(p)))
 sys.exit()
def read(name):
 return {k:{'facts.json':dict(health=dict(bounds=['2026-11-01','2026-11-30']),groups={},days={},checks={}),'rawTotals.json':{},'seasons.json':dict(events={'f':dict(links=['1','3'])},ads={})}[name]}
def digest(x):
 return hashlib.sha256(json.dumps(x,default=str,ensure_ascii=False).encode()).hexdigest()[:18]
V=folder
source=(root/'service.py').read_text()
exec(source[source.index('from concurrent.futures' if 'def snapshot(' in source else 'def render():'):source.index('app=w.create')])
def overlay(last):
 return live.overlay(V,k,SimpleNamespace(start=start,end=last),{},{},datetime.now(live.ZONE))
if sys.argv[2]=='overlay':
 hashes=[digest(overlay(d)) for d in (end,end+timedelta(days=1))]
elif sys.argv[2]=='reports':
 paths=['/facts.json','/rawTotals.json','/seasons.json']
 barrier=threading.Barrier(3)
 actual=render
 calls=[]
 def render():
  calls.append(1)
  return actual()
 def get(path):
  barrier.wait()
  obj=snapshot(path) if 'snapshot' in globals() else render()[path]
  return digest(obj)
 with ThreadPoolExecutor(3) as pool: hashes=list(pool.map(get,paths))
 print('calls',len(calls))
 if 'snapshot' in globals():
  assert len(calls)==1 and _pending is None
  assert digest(snapshot(paths[0]))==hashes[0] and len(calls)==2
else:
 import tempfile
 with tempfile.TemporaryDirectory() as tmp:
  V=Path(tmp)
  with db() as c, sqlite3.connect(V/live.FILE) as out:
   c.backup(out)
   out.execute("delete from days where day='2026-12-02'")
  hashes=[digest(render()),digest(overlay(end))]
  with sqlite3.connect(V/live.FILE) as out:
   out.execute("update days set sha='bad' where day='2026-12-15'")
  for fn in [render,lambda:overlay(end)]:
   try:fn()
   except ValueError:pass
   else:raise AssertionError('未拒绝损坏日报')
  if 'snapshot' in globals():
   try:snapshot('/facts.json')
   except ValueError:pass
   assert _pending is None
print(root,sys.argv[2],*hashes,'peak',round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576,1))
