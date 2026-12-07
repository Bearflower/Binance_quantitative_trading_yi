"""只发布 HRS，并在发布事务内真实复验现有 observer 只读报告路径。"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT/'deployment/daily-dec7-observation-fix'
FILES = {'scripts/hrs_entry_protocol_host.py', 'ai_tuner/ops/hrs_observation.py'}


def load(name):
    path = RELEASE/(name+'.py')
    assert path.exists(), 'single-HRS observation release is missing'
    spec = importlib.util.spec_from_file_location('observation_fix_'+name, path)
    module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def plan():
    assert (RELEASE/'plan.json').exists(), 'single-HRS release plan is missing'
    return json.loads((RELEASE/'plan.json').read_text())


def test_exact_single_hrs_overlay_and_29_preservation_guards(tmp_path):
    p = plan(); prepare = load('prepare');prepare.validate_plan(p)
    assert [s['name'] for s in p['services']] == ['hrs']
    spec = p['services'][0]
    assert set(spec['files']) == FILES and len(spec['guard_files']) == 29
    for path in FILES:
        target=tmp_path/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_text('pass\n')
    prepare.prepare(tmp_path,tmp_path/'build',p,dict(GITHUB_SHA='a'*40,GITHUB_RUN_ID='1',GITHUB_RUN_NUMBER='1',GITHUB_RUN_ATTEMPT='1'))
    dockerfile=(tmp_path/'build/hrs/Dockerfile').read_text()
    assert [line for line in dockerfile.splitlines() if line.startswith('COPY ')] == ['COPY '+f+' /app/'+f for f in spec['files']] + ['COPY VERSION /app/VERSION']
    assert set(json.loads((tmp_path/'build/hrs/expected.json').read_text())) == FILES
    assert not (tmp_path/'build/market-cap').exists()


@pytest.mark.parametrize('mutation',['extra','overlay','guard','base','readonly','host_scope'])
def test_scope_and_guard_drift_fail_closed(mutation):
    p=plan()
    if mutation=='extra':p['services'].append(copy.deepcopy(p['services'][0]))
    elif mutation=='overlay':p['services'][0]['files']['strategies/grid/realtime/main.py']='a'*64
    elif mutation=='guard':p['services'][0]['guard_files'].pop('services/market_cap/assets.json')
    elif mutation=='base':p['services'][0]['base_image']='ghcr.io/bearflower/trading-hrs:latest'
    elif mutation=='readonly':p['services'][0]['readonly_files_sha256']={}
    else:p['host_diagnostics']['files']['scripts/hrs_entry_protocol_publish.py']='a'*64
    with pytest.raises(ValueError):load('prepare').validate_plan(p)


def test_full_f7_receipt_is_required_and_rollback_forbidden(tmp_path):
    p=plan();folder=tmp_path/'.releases'/('daily-dec7-cap-followup-'+p['predecessor_release']);folder.mkdir(parents=True)
    rows=[]
    for s in p['predecessor_services']:
        rows.append(dict(name=s['name'],new_id=s['id'],image=s['image'],started_at=s['started_at'],files=s['files']))
    raw=json.dumps(dict(source=p['predecessor_release'],services=rows)).encode();(folder/'verified.json').write_bytes(raw)
    p['predecessor_receipt_sha256']=hashlib.sha256(raw).hexdigest()
    load('activate').verify_receipt(tmp_path,p)
    for key, value in (('id','b'*64), ('base_image','ghcr.io/bearflower/trading-hrs@sha256:'+'b'*64), ('started_at','different')):
        drift=copy.deepcopy(p);drift['services'][0][key]=value
        with pytest.raises(RuntimeError):load('activate').verify_receipt(tmp_path,drift)
    (folder/'rollback.json').write_text('{}')
    with pytest.raises(RuntimeError):load('activate').verify_receipt(tmp_path,p)


@pytest.mark.parametrize('negative_at',[None,360])
def test_hold_runs_real_report_twice_and_keeps_negative_events_fatal(tmp_path,monkeypatch,negative_at):
    module=load('activate');clock=[0];reports=[];proof=[]
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0],sleep=lambda n:clock.__setitem__(0,clock[0]+n)))
    monkeypatch.setattr(module,'run_observation',lambda driver,state,index:reports.append(clock[0]))
    def run(*args,**kwargs):
        assert 'BEGIN READ ONLY' in kwargs['input_text']
        return json.dumps(dict(generation=22,profile_hash='fixed',boots=1,observed=2+int(clock[0]/30),
            event_time='2026-12-07T04:00:00Z',negative=int(negative_at is not None and clock[0]>=negative_at)))
    driver=SimpleNamespace(inspect=lambda ident:dict(Id=ident,RestartCount=0,State=dict(StartedAt='fixed',Running=True,OOMKilled=False,Health=dict(Status='healthy'))),run=run,write_private=lambda p,v:proof.append(v))
    if negative_at:
        with pytest.raises(RuntimeError):module.observe_generation(driver,'a'*64,tmp_path)
        assert clock[0]==negative_at and len(reports)==2
    else:
        module.observe_generation(driver,'a'*64,tmp_path)
        assert reports==[0,300] and clock[0]==600 and proof[-1]['observation_reports']==2


def test_configured_report_calls_readonly_dto_and_never_digest_or_financial_output(tmp_path):
    module=load('activate');captured=[];proof=[]
    def run(*args,**kwargs):
        captured.append(args)
        assert args[:3]==('python3','-B','-c')
        code=args[3]
        assert "configure_observation('hrs_observation')" in code and '.read_mode_report(' in code
        assert 'prepare_digest' not in code and 'send' not in code and "'modes'" in code
        return json.dumps(dict(ok=True,mode_count=5,report='configured_readonly_mode_report'))
    module.run_observation(SimpleNamespace(run=run,write_private=lambda p,v:proof.append(v)),tmp_path,1)
    assert len(captured)==1 and proof[-1]==dict(ok=True,mode_count=5,report='configured_readonly_mode_report')


def test_activation_rejects_cap_or_grid_before_driver_loading(monkeypatch):
    module=load('activate');monkeypatch.setattr(module.sys,'argv',['activate.py','a'*40,json.dumps({'hrs':'x','market-cap':'y'}),'1','1','1'])
    with pytest.raises(RuntimeError,match='single HRS'):module.main()


def test_workflow_rebuilds_only_hrs_and_runs_new_tests_and_real_prefix_database():
    import yaml
    workflow=ROOT/'.github/workflows/daily-dec7-observation-fix.yml'
    assert workflow.exists(), 'single HRS CI workflow is missing'
    text=workflow.read_text(); value=yaml.safe_load(text)
    assert value['jobs']['build']['strategy']['matrix']['include']==[dict(name='hrs',repository='trading-hrs')]
    assert 'CREATE DATABASE hrs_publisher_race_tests' in text
    assert value['jobs']['verify']['env']['HRS_PUBLISHER_TEST_DSN'].endswith('/hrs_publisher_race_tests')
    for name in ('test_daily_dec7_observation_fix.py','test_daily_dec7_observation_host_install.py',
                 'test_hrs_mode_report_existing_observer.py','test_hrs_daily_observation.py',
                 'test_daily_reporting_remediation.py','test_hrs_publisher_prefix_races.py'):
        assert name in text


def test_first_report_duration_does_not_count_as_stalled_progress(tmp_path, monkeypatch):
    module=load('activate'); clock=[0]; proofs=[]
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0],sleep=lambda n:clock.__setitem__(0,clock[0]+n)))
    monkeypatch.setattr(module,'run_observation',lambda *a:clock.__setitem__(0,clock[0]+55))
    def run(*args,**kwargs):
        return json.dumps(dict(generation=22,profile_hash='fixed',boots=1,observed=2 if clock[0]<145 else 3+int(clock[0]/30),event_time='fixed',negative=0))
    driver=SimpleNamespace(inspect=lambda ident:dict(Id=ident,RestartCount=0,State=dict(StartedAt='fixed',Running=True,OOMKilled=False,Health=dict(Status='healthy'))),run=run,write_private=lambda *a:proofs.append(a))
    module.observe_generation(driver,'a'*64,tmp_path)
    assert proofs and clock[0]>=600
