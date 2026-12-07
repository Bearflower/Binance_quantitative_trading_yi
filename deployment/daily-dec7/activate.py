"""精确接替12月7日三个服务，保留真实启动留证和原子回退。"""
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
 if set(images)!={'hrs','market-cap','grid-realtime'}:raise ValueError('exact three-service scope required')
 day5=load('deployment/daily-dec5/activate.py','daily6_guard');d=day5.load_driver()
 plan=json.loads((BUNDLE/'deployment/daily-dec7/plan.json').read_text())
 rules=load('deployment/daily-dec7/business.py','daily7_rules')
 def candidate(body,old,spec,metadata,source):
  rules.verify_mounts(body,spec);return body
 d.prepare_candidate=candidate
 d.PLAN_RELATIVE='deployment/daily-dec7/plan.json';d.STATE_PREFIX='daily-dec7-'
 previous=plan['approved_predecessor']
 d.require(bool(re.fullmatch('[a-f0-9]{40}',previous)),'后继发布来源非法')
 receipt=json.loads((d.ROOT/'.releases/server-inspection'/previous/'activation.json').read_text())
 d.require(receipt.get('source')==previous and receipt.get('status')=='complete','已核验后继发布尚未完成')
 state=d.ROOT/'.releases'/('daily-dec7-'+source)
 original=d.verify_predecessor
 def verify(old,spec):
  day5.check_predecessor(old,spec);original(old,spec)
  if spec.get('guard_files'):d.require(d.sources(old['Id'],spec['guard_files'])==spec['guard_files'],'HRS guard drift')
 d.verify_predecessor=verify
 def before_stop(row):
  if row['spec']['name']=='grid-realtime':
   code="import sqlite3,json;c=sqlite3.connect('file:/app/data/grid_realtime.sqlite3?mode=ro',uri=True);c.row_factory=sqlite3.Row;print(json.dumps(dict(c.execute('SELECT * FROM queue_audit_instance ORDER BY started_at_ms DESC LIMIT 1').fetchone())))"
   proof=json.loads(d.run('docker','exec',row['old']['Id'],'python','-B','-c',code))
   d.require(proof['stopped_at_ms']is None,'旧网格实时实例已停止或身份不明')
   d.write_private(state/'grid-audit-before.json',proof)
 d.before_stop=before_stop
 def business(row,state):
  name=row['spec']['name'];started=datetime.fromisoformat(d.inspect(row['new_id'])['State']['StartedAt'].replace('Z','+00:00'))
  if row['spec'].get('guard_files'):
   d.require(d.sources(row['new_id'],row['spec']['guard_files'])==row['spec']['guard_files'],'preserved runtime guard drift')
  if name=='hrs':
   day5.generation(d,row['new_id'],state)
  elif name=='market-cap':
   probe=plan['market_cap_probe']
   code="""import asyncio,json,sys,time; from shared.market_cap_client import market_cap_from_env,SharedMarketCapClient
async def main():
 symbols=json.load(sys.stdin);client=market_cap_from_env();assert isinstance(client,SharedMarketCapClient)
 try:
  rows=await client.get_batch_market_caps_with_provenance(symbols)
  print(json.dumps(dict(rows={s:vars(p)for s,p in rows.items()},checked_at=time.time())))
 finally:await client.close()
asyncio.run(main())"""
   raw=json.loads(d.run('docker','exec','-i','trading_system-hrs','python','-B','-c',code,input_text=json.dumps(probe['symbols'])))
   registry=json.loads((BUNDLE/'services/market_cap/assets.json').read_text())
   proof=rules.verify_quotes(probe['symbols'],raw['rows'],registry,probe['required'],now=raw['checked_at'],max_age=probe['max_age_seconds'],minimum=probe['minimum'])
   proof.update(checked_at=raw['checked_at'],probe_type='real_public_quotes_through_unchanged_HRS_consumer',natural_hrs_scan=False)
   d.write_private(state/'market-cap-business.json',proof)
  else:
   code="""import sqlite3,json; c=sqlite3.connect('file:/app/data/grid_realtime.sqlite3?mode=ro',uri=True);c.row_factory=sqlite3.Row;r=dict(c.execute('SELECT * FROM queue_audit_instance ORDER BY started_at_ms DESC LIMIT 1').fetchone());r['checkpoints']=c.execute('SELECT count(*) FROM queue_audit_checkpoint WHERE instance_id=? AND audit_ok=1',(r['instance_id'],)).fetchone()[0];print(json.dumps(r))"""
   deadline=time.monotonic()+120
   while True:
    proof=json.loads(d.run('docker','exec',row['new_id'],'python','-B','-c',code))
    if proof['started_at_ms']>=int(started.timestamp()*1000)and proof['stopped_at_ms']is None and proof['checkpoints']>=3:break
    d.require(time.monotonic()<deadline,'新网格真实审计记录尚未推进');time.sleep(3)
   previous=json.loads((state/'grid-audit-before.json').read_text())
   code="import sqlite3,json,sys;c=sqlite3.connect('file:/app/data/grid_realtime.sqlite3?mode=ro',uri=True);r=c.execute('SELECT stopped_at_ms FROM queue_audit_instance WHERE instance_id=?',(json.load(sys.stdin),)).fetchone();print(json.dumps(r[0]if r else None))"
   closed=json.loads(d.run('docker','exec','-i',row['new_id'],'python','-B','-c',code,input_text=json.dumps(previous['instance_id'])))
   d.require(closed is not None,'旧网格未通过真实正常退出留证')
   proof.update(previous_instance_id=previous['instance_id'],previous_stopped_at_ms=closed)
   d.write_private(state/'grid-business.json',proof)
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
 sys.argv=[sys.argv[0],source,images['hrs'],images['hrs'],number,run_id,attempt]
 d.main(images=images)

if __name__=='__main__':main()
