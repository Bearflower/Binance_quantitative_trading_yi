"""精确接替四个巡检修复实例，复用既有 HRS boot 和原子回退门禁。"""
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
 if set(images)!={'hrs','hrs-acceptance','grid-realtime','ai-tuner'}:raise ValueError('exact four-service scope required')
 day5=load('deployment/daily-dec5/activate.py','daily6_guard');d=day5.load_driver()
 plan=json.loads((BUNDLE/'deployment/daily-dec6/plan.json').read_text())
 previous=plan['predecessor_release']
 d.require(bool(re.fullmatch('[a-f0-9]{40}',previous)),'invalid predecessor release')
 receipt=json.loads((d.ROOT/'.releases/server-inspection'/previous/'activation.json').read_text())
 d.require(receipt.get('source')==previous and receipt.get('status')=='complete','predecessor rollout not complete')
 d.PLAN_RELATIVE='deployment/daily-dec6/plan.json';d.STATE_PREFIX='daily-dec6-'
 state=d.ROOT/'.releases'/('daily-dec6-'+source)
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
  elif name=='hrs-acceptance':
   deadline=time.monotonic()+600
   while True:
    report=json.loads(d.run('docker','exec',row['new_id'],'cat','/app/logs/hrs-acceptance.json'))
    if (datetime.fromisoformat(report['generated_at'])>=started and report.get('database_snapshot_coherent')is True
        and not any(report.get(k)for k in ('source_error_type','source_error_code','source_error_phase'))):
     d.require(report['financial']['status']=='READY'and not report['financial']['reasons'],'financial evidence remains unverified')
     d.require(report['performance_accepted']is False,'performance approval changed')
     d.write_private(state/'acceptance-business.json',report);break
    d.require(time.monotonic()<deadline,'new coherent report unavailable');time.sleep(3)
  elif name=='grid-realtime':
   code='''import sqlite3,json,sys; c=sqlite3.connect("file:/app/data/grid_realtime.sqlite3?mode=ro",uri=True);c.row_factory=sqlite3.Row;r=dict(c.execute("SELECT * FROM queue_audit_instance ORDER BY started_at_ms DESC LIMIT 1").fetchone());r['checkpoints']=c.execute("SELECT count(*) FROM queue_audit_checkpoint WHERE instance_id=? AND audit_ok=1",(r['instance_id'],)).fetchone()[0];print(json.dumps(r))'''
   deadline=time.monotonic()+120
   while True:
    proof=json.loads(d.run('docker','exec',row['new_id'],'python','-B','-c',code))
    if proof['started_at_ms']>=int(started.timestamp()*1000)and proof['stopped_at_ms']is None and proof['checkpoints']>=3:break
    d.require(time.monotonic()<deadline,'new grid audit has not advanced');time.sleep(3)
   d.write_private(state/'grid-business.json',proof)
  else:
   sql="SELECT json_build_object('as_of_ms',sample_time_ms,'status',payload->>'status','policy_revision',policy_revision) FROM trading.classic_account_risk_point WHERE account_id='default' AND sample_time_ms>="+str(int(started.timestamp()*1000))+" AND payload->>'status'='VERIFIED_WITH_ACCEPTED_HISTORY' ORDER BY sample_time_ms DESC LIMIT 1"
   deadline=time.monotonic()+240
   while True:
    raw=d.run('docker','exec','trading_system-postgres','psql','-XqAt','-v','ON_ERROR_STOP=1','-U','trading_migration_admin','-d','trading_platform','-c','BEGIN READ ONLY;'+sql+';COMMIT;')
    rows=[json.loads(x)for x in raw.splitlines()if x.startswith('{')]
    if rows and rows[0]['policy_revision']==3:break
    d.require(time.monotonic()<deadline,'new natural classic risk sample unavailable');time.sleep(3)
   d.write_private(state/'ai-business.json',rows[0])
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
 sys.argv=[sys.argv[0],source,images['ai-tuner'],images['hrs'],number,run_id,attempt]
 d.main(images=images)

if __name__=='__main__':main()
