"""方向影子仅更换日志驱动；原镜像、只读源码、历史日志和账本全部保留。"""
import contextlib,copy,fcntl,hashlib,importlib.util,json,os,re,subprocess,sys,time
from pathlib import Path
BUNDLE=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(BUNDLE))
from scripts.deploy_full_regression import network_config,runtime_fingerprint


def logging_body(old,source):
 body=copy.deepcopy(old['Config']);body.pop('Hostname',None);body.pop('MacAddress',None)
 host=copy.deepcopy(old['HostConfig']);host['LogConfig']=dict(Type='journald',Config={})
 host['RestartPolicy']=dict(Name='no',MaximumRetryCount=0)
 if host.get('OomKillDisable')is None and 'OomKillDisable'in host:host['OomKillDisable']=False
 body.update(Image=old['Image'],HostConfig=host,NetworkingConfig=dict(EndpointsConfig=network_config(old)))
 body['Labels']=dict(body.get('Labels')or{},**{'codex.logging.source':source})
 return body


def readonly_files(old):
 result={}
 for mount in old['Mounts']:
  if mount['RW']:continue
  source=Path(mount['Source'])
  if source.is_symlink():raise ValueError('readonly source symlink')
  paths=[source]if source.is_file()else sorted(source.rglob('*'))
  for p in paths:
   if p.is_symlink():raise ValueError('readonly descendant symlink')
   if p.is_file()and p.suffix!='.pyc':result[str(p)]=hashlib.sha256(p.read_bytes()).hexdigest()
 return result


def main():
 source=sys.argv[1]
 if not re.fullmatch('[a-f0-9]{40}',source):raise ValueError('invalid source')
 spec=importlib.util.spec_from_file_location('dec6_logging_driver',BUNDLE/'deployment/ai-tuner-risk-alerts/activate.py');d=importlib.util.module_from_spec(spec);spec.loader.exec_module(d)
 plan=json.loads((BUNDLE/'deployment/daily-dec6/plan.json').read_text())
 state=d.ROOT/'.releases'/('daily-dec6-logging-'+source);state.mkdir(mode=0o700,exist_ok=False)
 name='trading_system-mtpcs-direction-shadow';old=None;new=None;activated=False
 paths=['strategies/btc_eth/shadow/entry_ledger.py','strategies/btc_eth/shadow/entry_study.py','shared/utils.py']
 def audit(filename):
  r=json.loads(d.run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod','--manifest',str(d.ROOT/'database/postgres/permissions.json')))
  d.require(r.get('ok')is True and not r['issues'],'permission audit failed');d.write_private(state/filename,r)
 with contextlib.ExitStack()as stack:
  for p in(d.ROOT/'.deploy_tmp/full-regression-driver.lock',d.ROOT/'.deploy_tmp/compose_deploy.lock',d.ROOT/'compose_deploy.lock'):
   f=stack.enter_context(p.open('a'));fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
  d.require((d.ROOT/'.releases'/('daily-dec6-'+source)/'verified.json').is_file(),'four-image rollout not verified')
  audit('permission-before.json')
  old=d.inspect(name);pin=plan['direction']
  d.require(old['Id']==pin['id']and old['Image']==pin['image']and runtime_fingerprint(old)==pin['runtime_fingerprint'],'direction predecessor drift')
  d.require(old['State']['Running']and old['State'].get('Health',{}).get('Status')=='healthy','direction predecessor unhealthy')
  d.write_private(state/'before.json',old);mounts=readonly_files(old);hashes=d.sources(old['Id'],paths)
  protected={n:d.protected_state(d.inspect(n))for n in d.run('docker','ps','--format','{{.Names}}').splitlines()if n!=name}
  d.write_private(state/'protected.json',protected)
  fd=os.open(state/'original-json-file.log',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'w')as out:subprocess.run(['docker','logs','--timestamps',old['Id']],stdout=out,stderr=out,check=True,timeout=60)
  body=logging_body(old,source)
  try:
   new=d.create_container(name+'-logging-ready-'+source[:8],body);d.validate_runtime(d.inspect(new),body)
   d.require(d.inspect(name)['Id']==old['Id']and readonly_files(old)==mounts,'direction identity or readonly source drift')
   activated=True
   d.run('docker','update','--restart=no',old['Id']);d.run('docker','stop','-t','30',old['Id'],timeout=60)
   d.run('docker','rename',old['Id'],name+'-logging-before-'+source[:8]);d.run('docker','rename',new,name);d.run('docker','start',new)
   deadline=time.monotonic()+240
   while True:
    current=d.inspect(new)
    d.require(current['State']['Running']and not current['State']['OOMKilled']and current['RestartCount']==0,'new direction process failed')
    if current['State'].get('Health',{}).get('Status')=='healthy':break
    d.require(time.monotonic()<deadline,'direction health timeout');time.sleep(3)
   d.validate_runtime(current,body)
   d.require(current['Image']==old['Image']and d.sources(new,paths)==hashes and readonly_files(old)==mounts,'direction source or image changed')
   md5=d.run('docker','exec',new,'md5sum',*['/app/'+p for p in paths])
   captured=subprocess.run(['docker','logs','--since',current['State']['StartedAt'],new],capture_output=True,text=True,check=True,timeout=30)
   logs=captured.stdout+'\n'+captured.stderr
   d.require(not re.search(r'ModuleNotFoundError|permission denied|deadlock detected|Traceback',logs,re.I),'direction startup error')
   for n,before in protected.items():d.verify_protected(before,d.inspect(n))
   audit('permission-after.json');d.run('docker','update','--restart='+d.restart_rule(old),new)
   image=json.loads(d.run('docker','image','inspect',old['Image']))[0]
   d.write_private(state/'verified.json',dict(source=source,name=name,new_id=new,old_id=old['Id'],image=current['Image'],image_created=image['Created'],image_unchanged=True,ci_version_layer='not rebuilt; original VERSION retained',version=d.run('docker','exec',new,'cat','/app/VERSION'),files_sha256=hashes,files_md5=md5,readonly_source_sha256=mounts,started_at=current['State']['StartedAt'],driver=current['HostConfig']['LogConfig'],original_logs_sha256=hashlib.sha256((state/'original-json-file.log').read_bytes()).hexdigest()))
   row=dict(old=old,new_id=new,spec=dict(container=name));d.register_retirements([row],state,True)
  except BaseException as error:
   if(state/'verified.json').exists():os.replace(state/'verified.json',state/'pre-rollback-verification.json')
   failures=[]
   if new:
    try:
     d.run('docker','update','--restart=no',new)
     if d.inspect(new)['State']['Running']:d.run('docker','stop','-t','30',new,timeout=60)
     d.require(not d.inspect(new)['State']['Running'],'logging candidate still running')
     d.run('docker','rename',new,name+'-logging-failed-'+source[:8])
     if activated:
      d.require(readonly_files(old)==mounts,'logging rollback source drift')
      if d.inspect(old['Id'])['Name']!='/'+name:d.run('docker','rename',old['Id'],name)
      d.run('docker','update','--restart='+d.restart_rule(old),old['Id'])
      if not d.inspect(old['Id'])['State']['Running']:d.run('docker','start',old['Id'])
      deadline=time.monotonic()+240
      while d.inspect(old['Id'])['State'].get('Health',{}).get('Status')!='healthy':
       d.require(time.monotonic()<deadline,'logging rollback health timeout');time.sleep(3)
    except Exception as exc:failures.append(dict(error_type=type(exc).__name__))
   d.write_private(state/'rollback.json',dict(error_type=type(error).__name__,failures=failures))
   if new and not failures:d.register_retirements([dict(old=old,new_id=new,spec=dict(container=name))],state,False)
   raise

if __name__=='__main__':main()
