"""Sampler-only entry point. Read the pinned observer in-process, never log secrets."""
import os,stat,hashlib,json,sys
from pathlib import Path
def need(ok):
 if not ok:raise RuntimeError('identity refused')
def pairs(seq):
 need(len(dict(seq))==len(seq))
 return dict(seq)
def read(p):
 fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
 with os.fdopen(fd,'rb') as f:
  s=os.fstat(fd)
  need(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==0 and stat.S_IMODE(s.st_mode) in (0o400,0o600) and 0<s.st_size<4096)
  b=f.read(4096)
  need(s.st_size==len(b) and os.path.samestat(s,p.lstat()) and s.st_mtime_ns==p.lstat().st_mtime_ns)
  return json.loads(b,object_pairs_hook=pairs)
def bound(root,env):
 need(root.is_absolute() and root.resolve()==root and root.is_dir())
 need(env.get('AI_RISK_OWNER')=='worker' and env.get('TRADE_ACCOUNT_ID')=='default' and env.get('TRADING_PORTFOLIO')=='four-v1' and env.get('BINANCE_TESTNET','false').lower()=='false')
 need(not {'BINANCE_API_KEY','BINANCE_API_SECRET','MAIN_OBSERVER_KEY_SHA256','MAIN_OBSERVER_UID_SHA256'}.intersection(env))
 auth=read(root/'credentials.json');pins=read(root/'reader112.json')
 need(set(auth)=={'api_key','api_secret'} and all(type(v)==str and v and v.isascii() and v.isalnum() for v in auth.values()))
 need(set(pins)=={'MAIN_OBSERVER_KEY_SHA256','MAIN_OBSERVER_UID_SHA256'})
 need(all(type(v)==str and len(v)==64 and all(a in '0123456789abcdef' for a in v) for v in pins.values()))
 need(hashlib.sha256(auth['api_key'].encode()).hexdigest()==pins['MAIN_OBSERVER_KEY_SHA256'])
 need(pins['MAIN_OBSERVER_UID_SHA256']==env['SAMPLER_EXPECTED_UID_SHA256'])
 return dict(env,BINANCE_API_KEY=auth['api_key'],BINANCE_API_SECRET=auth['api_secret'])
if __name__=='__main__':
 try:
  need(sys.argv[1:]==['-m','ai_tuner.monitor.sampler'] and os.geteuid()==0)
  root=Path('/run/sampler-observer')
  need(all(os.statvfs(root/k).f_flag & os.ST_RDONLY for k in ('credentials.json','reader112.json')))
  env=bound(root,os.environ)
 except Exception:raise SystemExit('observer verification failed')
 os.execve(sys.executable,[sys.executable,*sys.argv[1:]],env)
