"""Keep the diagnostic rollout pinned to live predecessors and exact files."""
import importlib.util
from pathlib import Path
import copy
import json
import pytest
ROOT=Path(__file__).resolve().parents[2]

def load():
    s=importlib.util.spec_from_file_location('diagnostic_release_test',ROOT/'scripts/ai_tuner_budget_release.py')
    r=importlib.util.module_from_spec(s);s.loader.exec_module(r);return r

def test_diagnostic_scope_has_pinned_predecessors_and_no_config_changes():
    r=load();assert hasattr(r,'use_collector_diagnostics_plan')
    r.use_collector_diagnostics_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
    assert len(doc['targets'])==20
    assert 'trading_system-hrs-research-observer' not in {x['container'] for x in doc['targets']}
    for row in doc['targets']:
        assert row['environment']=={}
        assert set(row['previous_hashes'])==set(row['files'])
        assert 'shared/utils.py' in row['files']
    bad=copy.deepcopy(doc);bad['targets'][0]['previous_hashes']={}
    with pytest.raises(r.ReleaseError): r.validate_plan(bad)

def test_diagnostic_prepare_checks_base_files_before_overlay(tmp_path,monkeypatch):
    r=load();assert hasattr(r,'use_collector_diagnostics_plan')
    r.use_collector_diagnostics_plan();doc=r.read_plan(ROOT/r.PLAN_PATH);row=doc['targets'][0]
    monkeypatch.setenv('GITHUB_RUN_ID','42')
    folder=tmp_path/'build';r.prepare(row['name'],folder,'a'*40,'00000101')
    dockerfile=(folder/'Dockerfile').read_text()
    assert dockerfile.startswith('FROM '+row['base'])
    for path,sha in row['previous_hashes'].items():
        assert '/app/'+path in dockerfile and sha in dockerfile
    assert dockerfile.index('RUN ')<dockerfile.index('COPY app/')
    receipt=json.loads((folder/'receipt.json').read_text())
    assert receipt['hashes']['shared/utils.py']==r.sha256(ROOT/'shared/utils.py')

def test_existing_uid_and_budget_profiles_are_unchanged():
    r=load(); assert len(r.TARGETS)==2
    r.use_uid_prewarm_plan(); assert len(r.TARGETS)==10

@pytest.mark.parametrize('second,allowed', [(89,False),(120,False),(180,False),(209,False),(210,True),(220,True),(225,True),(226,False),(299,False)])
def test_funding_cutover_waits_for_late_collection_deadline(second,allowed):
    r=load();assert hasattr(r,'funding_cutover_window')
    assert r.funding_cutover_window(1800000000+second) is allowed


def test_funding_cutover_requires_committed_success_and_rechecks_window(monkeypatch):
    r=load();assert hasattr(r,'verify_funding_cutover')
    monkeypatch.setattr(r.time,'time',lambda:1800000220)
    monkeypatch.setattr(r,'run',lambda *a,**k:'f')
    with pytest.raises(r.ReleaseError,match='persisted'):r.verify_funding_cutover()
    seen=[]
    monkeypatch.setattr(r,'run',lambda *a,**k:seen.append(a) or 't')
    r.verify_funding_cutover()
    assert 'SELECT EXISTS' in seen[0][-1] and "status='success'" in seen[0][-1]
    monkeypatch.setattr(r.time,'time',lambda:1800000226)
    with pytest.raises(r.ReleaseError,match='window'):r.verify_funding_cutover()


def test_diagnostic_stage_rejects_unhealthy_predecessor_before_any_replacement(tmp_path,monkeypatch):
    from unittest.mock import Mock
    r=load();r.use_collector_diagnostics_plan()
    row=r.read_plan(ROOT/r.PLAN_PATH)['targets'][0]
    release=object.__new__(r.Release)
    release.rows=[row];release.state=tmp_path;release.source='a'*40
    release.save=Mock();release.audit=Mock()
    monkeypatch.setattr(r,'run',lambda *a,**k:'')
    monkeypatch.setattr(r,'inspect',lambda name:{'Id':row['old_id'],'Image':row['old_image'],
                         'State':{'Running':True,'Health':{'Status':'unhealthy'}}})
    create=Mock();monkeypatch.setattr(r,'create',create)
    with pytest.raises(r.ReleaseError,match='unhealthy'):release.stage()
    create.assert_not_called()


def test_funding_slot_success_arriving_after_window_does_not_authorize_stop(monkeypatch):
    r=load();times=iter([1800000220,1800000226])
    monkeypatch.setattr(r.time,'time',lambda:next(times))
    monkeypatch.setattr(r,'run',lambda *a,**k:'t')
    with pytest.raises(r.ReleaseError,match='expired'):r.verify_funding_cutover()


def test_workflow_authenticates_before_private_base_pull():
    import yaml
    doc=yaml.safe_load((ROOT/'.github/workflows/collector-diagnostics-release.yml').read_text())
    assert doc['jobs']['prepare']['if']=="github.ref == 'refs/heads/main'"
    steps=doc['jobs']['build']['steps']
    login=next(i for i,s in enumerate(steps) if 'docker/login-action@' in s.get('uses',''))
    prepare=next(i for i,s in enumerate(steps) if s.get('name')=='Prepare exact overlay')
    assert login<prepare
    assert '--collector-diagnostics prepare' in steps[prepare]['run']


def test_image_code_check_imports_from_app_even_when_image_workdir_is_nested(tmp_path):
    import hashlib,os,subprocess,sys
    r=load();app=tmp_path/'app';app.mkdir();cwd=tmp_path/'nested';cwd.mkdir()
    module=app/'release_fixture_utils.py';module.write_text('VALUE=1\n')
    (app/'VERSION').write_text('GIT_SHA='+'a'*40+'\nDEPLOY_ID=00000101\n')
    receipt={'hashes':{'release_fixture_utils.py':hashlib.sha256(module.read_bytes()).hexdigest()},
             'source':'a'*40,'deploy_id':'00000101','modules':['release_fixture_utils']}
    code=r.code_check(receipt).replace('/app',str(app))
    env=dict(os.environ);env.pop('PYTHONPATH',None)
    result=subprocess.run([sys.executable,'-B','-c',code],cwd=cwd,env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
