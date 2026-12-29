import sys,os,tempfile,shutil,json,threading,sqlite3,time,resource,hashlib,http.client,runpy
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
mode,rev=sys.argv[1:3]
os.environ.clear()
os.environ.update(ZINIAO_SHOPEE_STORE_ID='112',ZINIAO_SHOPEE_STORE_NAME='test',TZ='Asia/Shanghai')
def audit(event,args):
 if event in ('socket.connect','socket.bind') and args[1][0]!='127.0.0.1':raise RuntimeError('loopback only')
sys.addaudithook(audit)
with tempfile.TemporaryDirectory() as temp:
 root=Path(temp)/'lab'
 shutil.copytree('lab',root)
 if rev=='new':
  shutil.copy('optimized/links15.py',root/'src/adwatch/optimizer/links15.py')
  shutil.copy('optimized/service.py',root)
 db=root/'link-days15.sqlite3'
 shutil.copy('synthetic/'+db.name,db)
 writer=sqlite3.connect(db,timeout=1)
 journal=sys.argv[3] if len(sys.argv)>3 else 'delete'
 assert journal in ('delete','wal')
 assert writer.execute('pragma journal_mode='+journal).fetchone()[0]==journal
 sys.path.insert(0,str(root/'src'))
 if mode=='V10':
  (root/'reports').mkdir()
  for name,obj in [('facts',dict(health=dict(bounds=['2026-11-01','2026-11-30']),groups={},days={},checks={})),('rawTotals',{}),('seasons',dict(events={'f':dict(links=['1','3'])},ads={}))]:
   (root/'reports'/(name+'.json')).write_text(json.dumps({'112':obj}))
  f=root/'finance.py'
  f.write_text(f.read_text().replace("json.loads(Path('settings.json').read_text())","{}").replace('Path("/opt/adwatch-e455/data")','BASE'))
  f=root/'service.py'
  import contextlib
  (root/'settings.json').write_text('{}')
  with contextlib.chdir(root):
   scope={'__file__':str(f)}
   exec(compile(f.read_text().replace('"/opt/adwatch-e455/src"','str(ROOT/"src")').replace('port=28768','port=0').replace('app.serve_forever()',''),str(f),'exec'),scope)
  app=scope['app']
  calls=[]
  orig=scope['render']
  def count():
   calls.append(1)
   return orig()
  scope['render']=count
  paths=['/facts.json','/rawTotals.json','/seasons.json']
 else:
  from adwatch.optimizer import web as w
  from adwatch.optimizer.database import OptimizerDatabase
  from adwatch.optimizer.repository import OptimizerRepository
  from adwatch.optimizer import store_insights
  app=w.create_optimizer_server(OptimizerRepository(OptimizerDatabase(root/'adwatch.sqlite3')),store_id='112',port=0)
  for name in ('load_cost_catalog','read_business_store','read_profit_warehouse','load_funnel_traffic','profit_policy','summarize_funnel'):
   setattr(w,name,lambda *a,**kw:{})
  store_insights.read_channels=lambda *a,**kw:{}
  w.load_link_evidence=lambda *a,**kw:dict(line_identities={},products={})
  w.summarize_link_profit=lambda *a,**kw:kw['period_spend']
  w.render_link_metrics=lambda p,*a:hashlib.sha256(json.dumps(p,default=str).encode()).hexdigest()
  w.render_funnel=lambda *a,**kw:''
  w.render_store_analysis=lambda *a,**kw:kw['ad_summary_content']
  paths=['/store-analysis?start=2026-12-01&end=2026-12-15']*3
 from adwatch.optimizer import links15
 assert Path(links15.__file__).resolve().is_relative_to(root.resolve())
 assert Path(links15.__file__).read_bytes()==Path('optimized' if rev=='new' else '.', 'links15.py').read_bytes()
 event=threading.Event()
 validate=links15.validate
 def seen(*a):
  validate(*a)
  event.set()
 links15.validate=seen
 t=threading.Thread(target=app.serve_forever,daemon=True)
 t.start()
 def req(path,headers=None):
  with closing(http.client.HTTPConnection('127.0.0.1',app.server_port,timeout=12)) as conn:
   conn.request('GET',path,headers=headers or {})
   r=conn.getresponse()
   data=r.read()
   if r.status==200:
    assert len(data)==int(r.getheader('Content-Length')) and r.getheader('Cache-Control')=='no-store'
   return r.status,data
 try:
  assert req(paths[0],{'Host':'invalid'})[0] in (400,403)
  if mode=='E455':assert req('/health')[0]==200
  with ThreadPoolExecutor(3) as pool:
   futures=[pool.submit(req,p) for p in paths]
   assert event.wait(8)
   begin=time.monotonic()
   writer.execute("update days set body=body||' ' where day='2026-12-12'")
   writer.commit()
   latency=round((time.monotonic()-begin)*1000,2)
   results=[f.result() for f in futures]
  assert all(status==200 for status,data in results),[(s,b[:80]) for s,b in results]
  if mode=='V10':
   assert len(calls)==(1 if rev=='new' else 3),calls
   assert all(json.loads(b)['112'] for _,b in results)
  else:
   import re
   assert all(re.search(rb'[0-9a-f]{64}',b) for _,b in results)
   results=[(s,re.search(rb'[0-9a-f]{64}',b)[0]) for s,b in results]
  print(mode,rev,round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576,1),latency,[hashlib.sha256(b).hexdigest()[:14] for s,b in results],flush=True)
  writer.execute("delete from days where day='2026-12-02'")
  writer.commit()
  status,data=req(paths[0])
  assert status==200
  if mode=='V10':assert json.loads(data)['112']['health']['gaps']==['2026-12-02']
  else:assert b'14 / 15' in data
  if mode=='E455':
   writer.execute("update days set sha='broken' where day='2026-12-15'")
   writer.commit()
   assert req(paths[0])[0]==503
  assert writer.execute('pragma integrity_check').fetchone()==('ok',)
  print('PASS',mode,rev)
 finally:
  app.shutdown()
  app.server_close()
  t.join()
  writer.close()
