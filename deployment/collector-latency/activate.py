"""精确接替行情采集器与 HRS 镜像，复用既有 HRS boot 和原子回退门禁。"""
import importlib.util,json,re,sys,time
from pathlib import Path
from datetime import datetime
BUNDLE=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(BUNDLE))

def load(path,name):
 spec=importlib.util.spec_from_file_location(name,BUNDLE/path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def main():
 source,images_json,number,run_id,attempt=sys.argv[1:]
 images=json.loads(images_json)
 if set(images)!={'hrs','aggtrade-collector'}:raise ValueError('exact two-service scope required')
 day5=load('deployment/daily-dec5/activate.py','daily6_guard');d=day5.load_driver()
 plan=json.loads((BUNDLE/'deployment/collector-latency/plan.json').read_text())
 d.PLAN_RELATIVE='deployment/collector-latency/plan.json';d.STATE_PREFIX='collector-latency-'
 state=d.ROOT/'.releases'/('collector-latency-'+source)
 original=d.verify_predecessor
 def verify(old,spec):
  day5.check_predecessor(old,spec);original(old,spec)
  if spec.get('guard_files'):d.require(d.sources(old['Id'],spec['guard_files'])==spec['guard_files'],'HRS guard drift')
 d.verify_predecessor=verify
 def business(row,state):
  name=row['spec']['name'];started=datetime.fromisoformat(d.inspect(row['new_id'])['State']['StartedAt'].replace('Z','+00:00'))
  if row['spec'].get('guard_files'):
   d.require(d.sources(row['new_id'],row['spec']['guard_files'])==row['spec']['guard_files'],'preserved runtime guard drift')
  if name=='hrs':
   day5.generation(d,row['new_id'],state)
  else:
   code="""import sqlite3,json,time; c=sqlite3.connect('file:/app/data/aggtrades/ethusdt_aggtrades.sqlite?mode=ro',uri=True);r=c.execute("SELECT sample_ms,materialized_at_ms FROM price_samples_1s WHERE symbol='ETHUSDT' ORDER BY sample_ms DESC LIMIT 1").fetchone();print(json.dumps(dict(sample_ms=r[0],materialized_at_ms=r[1],checked_at_ms=int(time.time()*1000))))"""
   deadline=time.monotonic()+240
   while True:
    proof=json.loads(d.run('docker','exec',row['new_id'],'python','-B','-c',code))
    if (proof['materialized_at_ms']>=int(started.timestamp()*1000) and 0<=proof['checked_at_ms']-proof['sample_ms']<=60000):break
    d.require(time.monotonic()<deadline,'new collector has not advanced fresh real seconds');time.sleep(3)
   d.write_private(state/'collector-business.json',proof)
 d.verify_business=business
 original_registry=d.registry_check
 def registry(value):
  for row in getattr(d,'_rollback_rows',[]):
   if row.get('rollback_replacement')and not any(e['id']==row['old']['Id']for e in value['entries']):
    sys.path.insert(0,'/root/inspection');from inspection_container_inventory import lifecycle_entry
    value['entries'].append(lifecycle_entry(d.inspect(row['old']['Id']),successor=row['spec']['container'],lifecycle='retired',reason='原镜像已由新启动身份恢复，原 boot 历史保留',evidence=str(state/'rollback.json')))
  return original_registry(value)
 d.registry_check=registry
 retire=d.register_retirements
 d.register_retirements=lambda rows,state,success:retire(rows if success else[r for r in rows if not r.get('removed_unused_candidate')],state,success)
 def rollback(rows,activated,state,source):
  d._rollback_rows=rows;return day5.rollback(d,rows,activated,state,source)
 d.rollback_targets=rollback
 sys.argv=[sys.argv[0],source,images['aggtrade-collector'],images['hrs'],number,run_id,attempt]
 d.main(images=images)

if __name__=='__main__':main()
