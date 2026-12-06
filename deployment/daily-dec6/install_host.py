"""在已验收镜像之后原子安装两份宿主巡检代码；失败只恢复本次字节。"""
import contextlib,fcntl,hashlib,json,os,tempfile,sys
from pathlib import Path
BUNDLE=Path(__file__).resolve().parents[2]
ROOT=Path('/root/trading_system')
EXPECTED={'scripts/capture_xau_runtime.py','ai_tuner/ops/btc_xau_inspection.py'}

def replace(path,data,mode):
 fd,tmp=tempfile.mkstemp(prefix='.daily-dec6-',dir=path.parent)
 try:
  with os.fdopen(fd,'wb')as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.chmod(tmp,mode);os.replace(tmp,path)
 finally:
  if os.path.exists(tmp):os.unlink(tmp)


def install(root,bundle,state,plan):
 if set(plan['host_files'])!=EXPECTED:raise ValueError('exact two host files required')
 if not(state/'verified.json').is_file()or(state/'rollback.json').exists():raise ValueError('image rollout not verified')
 backups={};changed=[]
 for relative,sha in plan['host_files'].items():
  path=root/relative
  if path.is_symlink()or not path.is_file():raise ValueError('host source type drift')
  old=path.read_bytes()
  if hashlib.sha256(old).hexdigest()!=sha:raise ValueError('host source drift')
  new=(bundle/relative).read_bytes();compile(new,relative,'exec')
  backups[relative]=dict(old=old,new=new,mode=path.stat().st_mode&0o777,before=sha,after=hashlib.sha256(new).hexdigest())
 for relative,item in backups.items():
  backup=state/((Path(relative).name)+'.before')
  fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'wb')as f:f.write(item['old']);f.flush();os.fsync(f.fileno())
 proof={p:{k:v[k]for k in('before','after','mode')}for p,v in backups.items()}
 try:
  for relative,item in backups.items():
   if hashlib.sha256((root/relative).read_bytes()).hexdigest()!=item['before']:raise ValueError('concurrent host source drift')
   replace(root/relative,item['new'],item['mode']);changed.append(relative)
  if not all(hashlib.sha256((root/p).read_bytes()).hexdigest()==v['after']for p,v in backups.items()):raise ValueError('host source readback failed')
  replace(state/'host-install.json',json.dumps(proof,indent=2).encode(),0o600)
 except BaseException:
  for relative in changed:
   item=backups[relative]
   if hashlib.sha256((root/relative).read_bytes()).hexdigest()!=item['after']:raise ValueError('concurrent rollback host source drift')
   replace(root/relative,item['old'],item['mode'])
  raise
 return proof


def main():
 source=sys.argv[1]
 import re
 if not re.fullmatch('[a-f0-9]{40}',source):raise ValueError('invalid source')
 state=ROOT/'.releases'/('daily-dec6-'+source)
 with contextlib.ExitStack()as stack:
  for path in(ROOT/'.deploy_tmp/full-regression-driver.lock',ROOT/'.deploy_tmp/compose_deploy.lock',ROOT/'compose_deploy.lock',Path('/run/lock/trading-morning-reporting.lock')):
   f=stack.enter_context(path.open('a'));fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
  print(json.dumps(install(ROOT,BUNDLE,state,json.loads((BUNDLE/'deployment/daily-dec6/plan.json').read_text()))))

if __name__=='__main__':main()
