import pytest
from ai_tuner.ops.grid_execution_check import mounted_path, render_execution, collect_execution

def test_path_uses_actual_mount_and_rejects_unmounted():
 c={'Mounts':[{'Destination':'/app/data','Source':'/host/data'}]}
 assert str(mounted_path(c,'/app/data/grid/a.sqlite'))=='/host/data/grid/a.sqlite'
 with pytest.raises(ValueError):mounted_path(c,'/app/data/../secret')
 with pytest.raises(ValueError):mounted_path(c,'/tmp/x')

def test_render_marks_missing_as_unknown():
 assert '无法核验' in render_execution({'available':False,'failures':['missing']})

def test_render_explains_journal_evidence():
 r=dict(available=True,epoch={'id':22},engine={'state':'ACTIVE','lock_reason':None},position='.016',paired_quantity='.016',protection_status='VERIFIED_RECENT',events=[],failures=[],projector={})
 text=render_execution(r)
 assert '22' in text and '交易所实时查询' not in text and '快照' in text

def test_collect_execution_reads_declared_account_and_heartbeats(tmp_path):
 import json, sqlite3
 from strategies.grid.execution.store import migrate
 db=tmp_path/'grid.sqlite3';migrate(db)
 c=sqlite3.connect(db);c.execute("INSERT INTO schema_meta VALUES('account_identity','pm')");c.commit();c.close()
 (tmp_path/'hb.json').write_text(json.dumps({'updated_at_ms':5000,'account_identity':'pm','state':'FLAT','stream_ready':True,'risk_status':'ALLOW'}))
 (tmp_path/'grid_pg_heartbeat.json').write_text(json.dumps({'status':'ok','updated_at_ms':5000}))
 mounts=[{'Destination':'/app/data','Source':str(tmp_path)}]
 ex={'Name':'/trading_system-grid-executor','Mounts':mounts,'Config':{'Env':[
  'GRID_EXECUTION_DB=/app/data/grid.sqlite3','GRID_EXECUTION_HEARTBEAT=/app/data/hb.json',
  'GRID_SUBACCOUNT_MODE=pm','GRID_ACCOUNT_ID=grid_pm_ethusdt_01']}}
 pg={'Name':'/trading_system-grid-pg-projector','Mounts':mounts,'Config':{'Env':[
  'GRID_ACCOUNT_ID=grid_pm_ethusdt_01','GRID_SUBACCOUNT_MODE=pm']}}
 r=collect_execution([ex,pg],5001)
 assert r.get('failures')==[], r
 assert r['available'] is True and r['account_id']=='grid_pm_ethusdt_01'

def test_collector_script_import_without_pythonpath(tmp_path):
 import os,subprocess,sys
 from pathlib import Path
 root=Path(__file__).resolve().parents[2]
 code='import sys;sys.path[:]=[p for p in sys.path if "grid-risk-evidence" not in p and p];sys.path.insert(0,'+repr(str(root/'ai_tuner/ops'))+');from grid_execution_check import collect_execution;print(collect_execution([],1)["failures"][0])'
 r=subprocess.run([sys.executable,'-c',code],cwd=tmp_path,env={**os.environ,'PYTHONPATH':'','TRADING_ROOT':str(root)},capture_output=True,text=True)
 assert r.returncode==0 and 'KeyError' in r.stdout and 'ModuleNotFoundError' not in r.stdout
