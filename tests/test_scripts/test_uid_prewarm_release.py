"""发布只插入冷连接预热，不覆盖生产已有会计修复。"""
import importlib.util
from pathlib import Path
import subprocess
import hashlib
import pytest

ROOT=Path(__file__).resolve().parents[2]

def load():
 s=importlib.util.spec_from_file_location('uid_release_test',ROOT/'scripts/ai_tuner_budget_release.py');m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m


def test_patch_preserves_accounting_variant_and_cannot_apply_twice():
 r=load();assert hasattr(r,'patch_uid_source'), '必须仅变换UID签名前的连接步骤'
 base=subprocess.check_output(['git','show','HEAD:shared/accounting/equity_bridge.py'],cwd=ROOT,text=True)
 variant=base+'\nclass PreservedLiveAccountingFix(ValueError):\n    pass\n'
 result=r.patch_uid_source(variant)
 assert 'class PreservedLiveAccountingFix' in result
 assert result.replace(r.uid_warm_fragment(),'')==variant
 with pytest.raises(r.ReleaseError):r.patch_uid_source(result)


def test_uid_profile_has_exact_trading_and_collector_scope():
 r=load();assert hasattr(r,'use_uid_prewarm_plan')
 r.use_uid_prewarm_plan();p=r.read_plan(ROOT/r.PLAN_PATH)
 assert len(p['targets'])==10
 assert {row['container'] for row in p['targets']}==set(r.UID_CONTAINERS)
 assert all(row['files']==['shared/accounting/equity_bridge.py'] and row['environment']=={} for row in p['targets'])
 assert not any('funding-schedule' in row['container'] for row in p['targets'])


def test_uid_prepare_preserves_exact_base_and_binds_output_hash(tmp_path,monkeypatch):
 import copy
 r=load();r.use_uid_prewarm_plan();p=copy.deepcopy(r.read_plan(ROOT/r.PLAN_PATH))
 row=p['targets'][0]
 base=subprocess.check_output(['git','show','HEAD:shared/accounting/equity_bridge.py'],cwd=ROOT,text=True)
 base+='\nclass LiveOnlyAccountingFix(ValueError):\n    pass\n'
 row['previous_sha256']=hashlib.sha256(base.encode()).hexdigest()
 row['expected_sha256']=hashlib.sha256(r.patch_uid_source(base).encode()).hexdigest()
 monkeypatch.setattr(r,'read_plan',lambda path:p)
 monkeypatch.setattr(r,'run',lambda *args,**kw: '' if args[1]=='pull' else base.rstrip())
 monkeypatch.setenv('GITHUB_RUN_ID','42')
 out=tmp_path/'build';r.prepare(row['name'],out,'a'*40,'00000101')
 built=(out/'app'/r.UID_FILE).read_text()
 assert 'class LiveOnlyAccountingFix' in built
 assert hashlib.sha256(built.encode()).hexdigest()==row['expected_sha256']
 assert (out/'Dockerfile').read_text().startswith('FROM '+row['base'])
 row['previous_sha256']='0'*64
 with pytest.raises(r.ReleaseError,match='drift'):r.prepare(row['name'],tmp_path/'bad','a'*40,'00000101')


def test_uid_bundle_only_copies_control_files_without_docker(tmp_path,monkeypatch):
 import json
 r=load();r.use_uid_prewarm_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
 receipts=tmp_path/'receipts';receipts.mkdir()
 for row in doc['targets']:
  folder=receipts/row['name'];folder.mkdir()
  value=dict(row,source='a'*40,deploy_id='00000101',hashes={r.UID_FILE:row['expected_sha256']},image=row['repository']+'@sha256:'+'b'*64)
  (folder/'receipt.json').write_text(json.dumps(value))
 def forbidden(*a,**k):raise AssertionError('bundle must not run Docker or patch control files')
 monkeypatch.setattr(r,'run',forbidden)
 out=tmp_path/'bundle';r.bundle(receipts,out,'a'*40)
 record=json.loads((out/'release.json').read_text())
 assert set(record['files'])==set(r.BUNDLE_FILES)
 for path,sha in record['files'].items():assert hashlib.sha256((ROOT/path).read_bytes()).hexdigest()==sha


def test_private_base_is_authenticated_before_prepare_pull():
 import yaml
 workflow=yaml.safe_load((ROOT/'.github/workflows/uid-prewarm-release.yml').read_text())
 steps=workflow['jobs']['build']['steps']
 login=next(i for i,s in enumerate(steps) if 'docker/login-action@' in s.get('uses',''))
 prepare=next(i for i,s in enumerate(steps) if s.get('name')=='Prepare exact overlay')
 assert login<prepare
