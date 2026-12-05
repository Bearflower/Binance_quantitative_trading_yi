"""Scoped collector repair with preserved HRS guards and fresh boot identities."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
import time

BUNDLE=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(BUNDLE))
from scripts.deploy_full_regression import runtime_fingerprint


def load_driver():
 spec=importlib.util.spec_from_file_location('daily5_base',BUNDLE/'deployment/ai-tuner-risk-alerts/activate.py')
 driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver);return driver


def check_predecessor(old,spec):
 if old['Id']!=spec['id'] or runtime_fingerprint(old)!=spec['runtime_fingerprint']:
  raise RuntimeError('reviewed predecessor runtime drift')
 for path,sha in spec['readonly_files_sha256'].items():
  p=Path(path)
  if not p.is_file()or p.is_symlink()or hashlib.sha256(p.read_bytes()).hexdigest()!=sha:
   raise RuntimeError('reviewed readonly configuration drift')


def collector_idle(driver,ident):
    # Docker needs the host PID column to map ps output to this container.
    raw=driver.run('docker','top',ident,'-eo','pid,comm,etimes,args')
    fields=[line.split(None,3) for line in raw.splitlines()[1:]]
    rows=[row[1:] for row in fields if len(row)==4 and row[0].isdigit()]
    active=any(len(r)==3 and r[0].startswith('python') and '-m scripts.collect_execution_facts' in r[2] for r in rows)
    # The reviewed shell starts exactly sleep3600 after closing its DB pool.
    # Require at least ten minutes left, far beyond the bounded stop sequence.
    sleepers=[r for r in rows if len(r)==3 and r[0]=='sleep' and r[2].split()==['sleep','3600']]
    driver.require(not active and len(sleepers)==1 and sleepers[0][1].isdigit()
                   and int(sleepers[0][1])<3000,'collector must settle to a safe idle interval before replacement')


def generation(driver,ident,state):
 driver.require(bool(re.fullmatch('[a-f0-9]{64}',ident)),'invalid runtime identity')
 sql="""BEGIN READ ONLY;
 SELECT json_build_object('generation',a.generation,'profile_hash',a.profile_hash,
 'boots',(SELECT count(*) FROM trading.entry_protocol_boot_claim b WHERE b.account_id=a.account_id AND b.slot_id=a.slot_id AND b.generation=a.generation),
 'observed',(SELECT count(*) FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id AND e.slot_id=a.slot_id AND e.generation=a.generation AND kind='observed'),
 'negative',(SELECT count(*) FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id AND e.slot_id=a.slot_id AND e.generation=a.generation AND kind IN('missing','source_denied','continuity_gap')))
 FROM trading.entry_protocol_runtime_admission a WHERE a.container_id='"""+ident+"' AND a.account_id='default'; COMMIT;"
 deadline=time.monotonic()+240
 while True:
  raw=driver.run('docker','exec','-i','trading_system-postgres','psql','-XqAt','-v','ON_ERROR_STOP=1','-U','trading_migration_admin','-d','trading_platform',input_text=sql)
  rows=[json.loads(line)for line in raw.splitlines()if line.startswith('{')]
  if len(rows)==1 and rows[0]['boots']==1 and rows[0]['observed']>=2 and rows[0]['negative']==0:
   driver.write_private(state/('generation-'+ident[:12]+'.json'),rows[0]);return
  driver.require(time.monotonic()<deadline,'new HRS generation/own boot/continuity not proven')
  time.sleep(3)


def wait_restored(driver,ident,old,row,state):
 deadline=time.monotonic()+240
 while True:
  current=driver.inspect(ident)
  driver.require(current['State']['Running'] and not current['State']['OOMKilled'],'rollback runtime failed')
  if current['State'].get('Health',{}).get('Status')=='healthy':break
  driver.require(time.monotonic()<deadline,'rollback health timeout');time.sleep(3)
 driver.require(current['Image']==old['Image'],'rollback image mismatch')
 driver.require(driver.sources(ident,row['spec']['files'])==row['spec']['files'],'rollback source mismatch')
 if row['spec']['name']=='hrs':generation(driver,ident,state)


def rollback(driver,rows,activated,state,source):
 failures=[]
 for row in reversed(rows):
  try:
   old,new,name=row['old'],row['new_id'],row['spec']['container']
   driver.run('docker','update','--restart=no',new)
   if driver.inspect(new)['State']['Running']:driver.run('docker','stop','-t','30',new,timeout=60)
   driver.require(not driver.inspect(new)['State']['Running'],'candidate still running')
   driver.run('docker','rename',new,name+'-failed-daily5-'+source[:8])
   unused=driver.inspect(new)
   zero_time=r'0001-01-01T00:00:00(?:\.0{1,9})?Z'
   if (row['spec']['name']=='hrs' and unused['State'].get('Status')=='created'
       and unused.get('RestartCount')==0 and unused['State'].get('Pid')==0
       and all(re.fullmatch(zero_time,unused['State'].get(k,'')) for k in ('StartedAt','FinishedAt'))):
    # A never-started staging object has no producer/boot history. Retain its
    # exact inspection evidence, then remove ONLY this unused candidate (no
    # volumes), so it cannot poison future raw producer inventory forever.
    driver.write_private(state/('never-started-'+new+'.json'),unused)
    driver.run('docker','rm',new)
    row['removed_unused_candidate']=True
   if row not in activated:continue
   current=driver.inspect(old['Id'])
   if current['State']['Running']:
    # Stop/update may have failed before the old process terminated. Preserve
    # its still-valid boot identity, restoring only its name/restart policy.
    driver.require(driver.sources(old['Id'],row['spec']['files'])==row['spec']['files'],'live predecessor source drift')
    if current['Name']!='/'+name:driver.run('docker','rename',old['Id'],name)
    driver.run('docker','update','--restart='+driver.restart_rule(old),old['Id'])
    wait_restored(driver,old['Id'],old,row,state)
    continue
   driver.require(driver.stopped_sources(old['Id'],row['spec']['files'])==row['spec']['files'],'rollback predecessor source drift')
   if row['spec']['name']=='hrs':
    # An old producer's boot claim belongs to its terminated process. Preserve
    # that immutable history and restore the original image in a NEW identity.
    old_source=old['Config']['Labels']['org.opencontainers.image.revision']
    if current['Name']=='/'+name:
     driver.run('docker','rename',old['Id'],name+'-rollback-retired-daily5-'+source[:8])
    body=driver.build_container_body(old,old['Image'],old_source)
    restored=driver.create_container(name,body)
    row['rollback_replacement']=restored
   else:
    restored=old['Id']
    if current['Name']!='/'+name:driver.run('docker','rename',restored,name)
   driver.run('docker','update','--restart='+driver.restart_rule(old),restored)
   driver.run('docker','start',restored)
   wait_restored(driver,restored,old,row,state)
  except Exception as exc:failures.append(dict(name=row['spec']['container'],error_type=type(exc).__name__,error=str(exc)))
 return failures


def main():
 source,images_json,number,run_id,attempt=sys.argv[1:]
 images=json.loads(images_json);plan=json.loads((BUNDLE/'deployment/daily-dec5/plan.json').read_text())
 driver=load_driver();driver.require(set(images)=={'execution-facts','hrs','hrs-acceptance'},'exact three-service scope required')
 driver.PLAN_RELATIVE='deployment/daily-dec5/plan.json';driver.STATE_PREFIX='daily-dec5-'
 state=driver.ROOT/'.releases'/('daily-dec5-'+source)
 predecessor=driver.verify_predecessor
 def verify(old,spec):
  check_predecessor(old,spec);predecessor(old,spec)
  if spec.get('guard_files'):
   driver.require(driver.sources(old['Id'],spec['guard_files'])==spec['guard_files'],'HRS guard drift')
  if spec['name']=='execution-facts':
   collector_idle(driver,old['Id'])
 driver.verify_predecessor=verify
 driver.before_stop=lambda row:collector_idle(driver,row['old']['Id']) if row['spec']['name']=='execution-facts' else None
 def business(row,state):
  if row['spec']['name']=='hrs':
   driver.require(driver.sources(row['new_id'],row['spec']['guard_files'])==row['spec']['guard_files'],'new HRS guard drift')
   generation(driver,row['new_id'],state)
  elif row['spec']['name']=='hrs-acceptance':
   from datetime import datetime
   started=datetime.fromisoformat(driver.inspect(row['new_id'])['State']['StartedAt'].replace('Z','+00:00'))
   deadline=time.monotonic()+600
   while True:
    report=json.loads(driver.run('docker','exec',row['new_id'],'cat','/app/logs/hrs-acceptance.json'))
    if (datetime.fromisoformat(report['generated_at'])>=started and report.get('database_snapshot_coherent')is True
        and not any(report.get(k)for k in('source_error_type','source_error_code','source_error_phase'))):
     driver.require(report['financial']['status']=='READY'and not report['financial']['reasons'],'financial evidence remains unverified')
     driver.require(report['performance_accepted']is False,'performance approval changed')
     driver.write_private(state/'acceptance-business.json',report);break
    driver.require(time.monotonic()<deadline,'fresh coherent acceptance report unavailable')
    time.sleep(3)
  else:
   code='import json,pathlib,time; p=pathlib.Path("/tmp/execution-facts-last-success"); print(json.dumps(dict(success_at=p.stat().st_mtime if p.exists() else 0)))'
   proof=json.loads(driver.run('docker','exec',row['new_id'],'python','-B','-c',code))
   from datetime import datetime
   started=datetime.fromisoformat(driver.inspect(row['new_id'])['State']['StartedAt'].replace('Z','+00:00')).timestamp()
   driver.require(proof['success_at']>=started,'new collector has not completed a live collection')
   driver.write_private(state/'collector-business.json',proof)
 driver.verify_business=business
 # Enrich the same atomic retirement update when rollback restores an HRS image
 # in a fresh process rather than restarting an already-claimed boot identity.
 original_registry=driver.registry_check
 def registry(value):
  for row in getattr(driver,'_rollback_rows',[]):
   if row.get('rollback_replacement') and not any(e['id']==row['old']['Id']for e in value['entries']):
    sys.path.insert(0,'/root/inspection')
    from inspection_container_inventory import lifecycle_entry
    value['entries'].append(lifecycle_entry(driver.inspect(row['old']['Id']),successor=row['spec']['container'],lifecycle='retired',reason='原镜像已由新启动身份恢复，原 boot 历史保留',evidence=str(state/'rollback.json')))
  return original_registry(value)
 driver.registry_check=registry
 original_retirements=driver.register_retirements
 driver.register_retirements=lambda rows,state,success:original_retirements(
     rows if success else [r for r in rows if not r.get('removed_unused_candidate')],state,success)
 def rollback_hook(rows,activated,state,source):
  driver._rollback_rows=rows
  return rollback(driver,rows,activated,state,source)
 driver.rollback_targets=rollback_hook
 sys.argv=[sys.argv[0],source,images['execution-facts'],images['hrs'],number,run_id,attempt]
 driver.main(images=images)


if __name__=='__main__':main()
