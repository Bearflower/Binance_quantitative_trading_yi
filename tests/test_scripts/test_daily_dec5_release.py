import importlib.util
from pathlib import Path
from types import SimpleNamespace
import pytest
ROOT=Path(__file__).resolve().parents[2]
def module():
 spec=importlib.util.spec_from_file_location('daily5',ROOT/'deployment/daily-dec5/activate.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def test_runtime_drift_rejected(monkeypatch):
 m=module();monkeypatch.setattr(m,'runtime_fingerprint',lambda _: 'different')
 with pytest.raises(RuntimeError,match='runtime drift'):m.check_predecessor({'Id':'old'},dict(id='old',runtime_fingerprint='expected',readonly_files_sha256={}))

def test_hrs_rollback_uses_new_process_identity(monkeypatch,tmp_path):
 m=module();calls=[];old=dict(Id='a'*64,Image='sha256:'+'b'*64,Config=dict(Labels={'org.opencontainers.image.revision':'c'*40}))
 row=dict(old=old,new_id='d'*64,spec=dict(name='hrs',container='trading_system-hrs',files={}))
 d=SimpleNamespace(run=lambda *a,**k:calls.append(a)or'',inspect=lambda _:dict(Name='/trading_system-hrs-before',State=dict(Running=False)),
   require=lambda condition,msg:None if condition else (_ for _ in ()).throw(RuntimeError(msg)),
   stopped_sources=lambda *a:{},create_container=lambda *a:'e'*64,build_container_body=lambda *a:{},restart_rule=lambda _:'unless-stopped')
 monkeypatch.setattr(m,'wait_restored',lambda *a:None)
 assert not m.rollback(d,[row],[row],tmp_path,'f'*40)
 assert ('docker','start',old['Id'])not in calls and ('docker','start','e'*64)in calls
 assert row['rollback_replacement']=='e'*64

@pytest.mark.parametrize('running',[True,False])
def test_partial_hrs_activation_restores_live_process_or_frees_stopped_name(monkeypatch,tmp_path,running):
 m=module();calls=[];old=dict(Id='a'*64,Image='sha256:'+'b'*64,Config=dict(Labels={'org.opencontainers.image.revision':'c'*40}))
 row=dict(old=old,new_id='d'*64,spec=dict(name='hrs',container='trading_system-hrs',files={}))
 def inspect(ident):return dict(Name='/trading_system-hrs',State=dict(Running=running if ident==old['Id']else False))
 def create(name,body):
  assert any(c[:3]==('docker','rename',old['Id'])for c in calls)
  return 'e'*64
 d=SimpleNamespace(run=lambda *a,**k:calls.append(a)or'',inspect=inspect,sources=lambda *a:{},stopped_sources=lambda *a:{},
   require=lambda c,msg:None if c else (_ for _ in ()).throw(RuntimeError(msg)),create_container=create,
   build_container_body=lambda *a:{},restart_rule=lambda _:'unless-stopped')
 monkeypatch.setattr(m,'wait_restored',lambda *a:None)
 assert not m.rollback(d,[row],[row],tmp_path,'f'*40)
 assert ('docker','start',old['Id'])not in calls
 assert bool(row.get('rollback_replacement'))is(not running)

@pytest.mark.parametrize('top,allowed',[
 ('PID COMMAND ELAPSED COMMAND\n11 sh 100 /bin/sh -c loop\n12 sleep 100 sleep 3600\n',True),
 ('PID COMMAND ELAPSED COMMAND\n12 sleep 3500 sleep 3600\n',False),
 ('PID COMMAND ELAPSED COMMAND\n13 python 1 python -m scripts.collect_execution_facts --days 2\n',False),
 ('PID COMMAND ELAPSED COMMAND\n11 sh 1 /bin/sh\n',False)])
def test_collector_settlement_requires_sufficient_real_sleep_margin(top,allowed):
 m=module();d=SimpleNamespace(run=lambda *a:top,require=lambda c,msg:None if c else (_ for _ in ()).throw(RuntimeError(msg)))
 if allowed:m.collector_idle(d,'id')
 else:
  with pytest.raises(RuntimeError,match='safe idle'):m.collector_idle(d,'id')

def test_stopped_collector_with_canonical_name_can_be_restarted(monkeypatch,tmp_path):
 m=module();calls=[];old=dict(Id='a'*64,Image='sha256:'+'b'*64)
 row=dict(old=old,new_id='d'*64,spec=dict(name='execution-facts',container='trading_system-execution-facts',files={}))
 def run(*args,**kwargs):
  assert args!=('docker','rename',old['Id'],'trading_system-execution-facts')
  calls.append(args);return ''
 d=SimpleNamespace(run=run,inspect=lambda _:dict(Name='/trading_system-execution-facts',State=dict(Running=False)),
  require=lambda c,msg:None if c else (_ for _ in ()).throw(RuntimeError(msg)),stopped_sources=lambda *a:{},restart_rule=lambda _:'unless-stopped')
 monkeypatch.setattr(m,'wait_restored',lambda *a:None)
 assert not m.rollback(d,[row],[row],tmp_path,'f'*40)
 assert ('docker','start',old['Id'])in calls

def test_never_started_hrs_candidate_has_evidence_and_is_removed_without_volumes(monkeypatch,tmp_path):
 m=module();calls=[];proof=[];old=dict(Id='a'*64,Image='sha256:'+'b'*64)
 row=dict(old=old,new_id='d'*64,spec=dict(name='hrs',container='trading_system-hrs',files={}))
 def inspect(ident):
  return dict(Id=ident,RestartCount=0,Name='/trading_system-hrs',State=dict(Pid=0,StartedAt='0001-01-01T00:00:00Z',FinishedAt='0001-01-01T00:00:00Z',Running=ident==old['Id'],Status='running'if ident==old['Id']else'created'))
 d=SimpleNamespace(run=lambda *a,**k:calls.append(a)or'',inspect=inspect,sources=lambda *a:{},
  write_private=lambda p,v:proof.append((p,v)),require=lambda c,msg:None if c else (_ for _ in ()).throw(RuntimeError(msg)),restart_rule=lambda _:'unless-stopped')
 monkeypatch.setattr(m,'wait_restored',lambda *a:None)
 assert not m.rollback(d,[row],[row],tmp_path,'f'*40)
 assert row['removed_unused_candidate']and proof[0][1]['Id']==row['new_id']
 assert ('docker','rm',row['new_id'])in calls and not any('-v'in c for c in calls)
 assert not any(c[:2]==('docker','start')for c in calls)
