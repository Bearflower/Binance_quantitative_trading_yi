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
FILES = {'scripts/hrs_entry_protocol_host.py', 'ai_tuner/ops/hrs_observation.py', 'deployment/daily-dec7-observation-fix/legacy_report_entry.py'}


def load(name):
    path = RELEASE/(name+'.py')
    assert path.exists(), 'single-HRS observation release is missing'
    spec = importlib.util.spec_from_file_location('observation_fix_'+name, path)
    module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def plan():
    assert (RELEASE/'plan.json').exists(), 'single-HRS release plan is missing'
    return json.loads((RELEASE/'plan.json').read_text())


def test_exact_single_hrs_overlay_and_34_preservation_guards(tmp_path):
    p = plan(); prepare = load('prepare');prepare.validate_plan(p)
    assert [s['name'] for s in p['services']] == ['hrs']
    spec = p['services'][0]
    assert set(spec['files']) == FILES and len(spec['guard_files']) == 34
    for path in FILES:
        target=tmp_path/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_text('pass\n')
    prepare.prepare(tmp_path,tmp_path/'build',p,dict(GITHUB_SHA='a'*40,GITHUB_RUN_ID='1',GITHUB_RUN_NUMBER='1',GITHUB_RUN_ATTEMPT='1'))
    dockerfile=(tmp_path/'build/hrs/Dockerfile').read_text()
    assert [line for line in dockerfile.splitlines() if line.startswith('COPY ')] == ['COPY '+f+' /app/'+f for f in spec['files']] + ['COPY VERSION /app/VERSION']
    assert set(json.loads((tmp_path/'build/hrs/expected.json').read_text())) == FILES
    assert not (tmp_path/'build/market-cap').exists()


@pytest.mark.parametrize('mutation',['extra','overlay','guard','base','readonly','host_scope','protocol_scope'])
def test_scope_and_guard_drift_fail_closed(mutation):
    p=plan()
    if mutation=='extra':p['services'].append(copy.deepcopy(p['services'][0]))
    elif mutation=='overlay':p['services'][0]['files']['strategies/grid/realtime/main.py']='a'*64
    elif mutation=='guard':p['services'][0]['guard_files'].pop('services/market_cap/assets.json')
    elif mutation=='base':p['services'][0]['base_image']='ghcr.io/bearflower/trading-hrs:latest'
    elif mutation=='readonly':p['services'][0]['readonly_files_sha256']={}
    elif mutation=='host_scope':p['host_diagnostics']['files']['scripts/hrs_entry_protocol_publish.py']='a'*64
    else:
        p['protocol']['guard_files'].pop('shared/binance_api.py')
        p['protocol']['guard_files']['ai_tuner/monitor/classic_observation.py']=p['services'][0]['guard_files']['ai_tuner/monitor/classic_observation.py']
    with pytest.raises(ValueError):load('prepare').validate_plan(p)


def test_full_foreign_receipt_is_required_and_blocked_predecessor_forbidden(tmp_path):
    p=plan();folder=tmp_path/'.releases'/p['predecessor_state'];folder.mkdir(parents=True)
    version='\n'.join(k+'='+v for k,v in p['predecessor_ci'].items())
    receipts={}
    for r in p['predecessor_services']:
        row=dict(container_id=r['id'],image=r['image'],started_at=r['started_at'],hashes=r['files'],version=version)
        raw=json.dumps(row).encode();name=r['name']+'-verified.json';(folder/name).write_bytes(raw)
        receipts[name]=hashlib.sha256(raw).hexdigest()
    p['predecessor_consumer_receipts']=receipts
    raw=json.dumps(dict(source_sha=p['predecessor_release'],status='active',state=str(folder),containers=[r['id'] for r in p['predecessor_services']])).encode()
    (folder/'verified.json').write_bytes(raw);p['predecessor_receipt_sha256']=hashlib.sha256(raw).hexdigest()
    write_watermark_receipts(tmp_path,p)
    load('activate').verify_receipt(tmp_path,p)
    for key,value in (('id','b'*64),('base_image','ghcr.io/bearflower/trading-hrs@sha256:'+'b'*64),('started_at','different')):
        drift=copy.deepcopy(p);drift['services'][0][key]=value
        with pytest.raises(RuntimeError):load('activate').verify_receipt(tmp_path,drift)
    (folder/'blocked.json').write_text('{}')
    with pytest.raises(RuntimeError):load('activate').verify_receipt(tmp_path,p)
    (folder/'blocked.json').unlink()
    name=next(iter(p['predecessor_consumer_receipts']));(folder/name).write_text('{}')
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
        assert '--report-start' in code and 'canonical_modes(' in code
        return json.dumps(dict(report='configured_and_official_readonly_mode_reports',daily=dict(mode_count=5,canonical_guard_exercised=True),legacy=dict(mode_count=5,canonical_guard_exercised=True)))
    module.run_observation(SimpleNamespace(run=run,write_private=lambda p,v:proof.append(v)),tmp_path,1)
    assert len(captured)==1 and proof[-1]['report']=='configured_and_official_readonly_mode_reports'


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


def test_old_f7_plan_cannot_activate_without_actual_foreign_successor_snapshot(tmp_path,monkeypatch):
    module=load('activate');old=plan()
    for key in ('active_pin_contract','protocol','risk_state'):old.pop(key,None)
    target=tmp_path/'deployment/daily-dec7-observation-fix/plan.json';target.parent.mkdir(parents=True);target.write_text(json.dumps(old))
    monkeypatch.setattr(module,'BUNDLE',tmp_path)
    monkeypatch.setattr(module.sys,'argv',['activate.py','a'*40,json.dumps({'hrs':'immutable'}),'1','1','1'])
    with pytest.raises(RuntimeError,match='actual foreign successor'):
        module.main()


def test_late_negative_after_certificate_probe_cannot_escape_final_hold_readback(tmp_path,monkeypatch):
    module=load('activate');clock=[0];late=[False];proof=[]
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0],sleep=lambda n:clock.__setitem__(0,clock[0]+n)))
    monkeypatch.setattr(module,'run_observation',lambda *a:None)
    def evidence(*args):
        late[0]=True
        return dict(certificate=dict(generation=22))
    monkeypatch.setattr(module,'generation_evidence',evidence)
    def run(*args,**kwargs):
        return json.dumps(dict(generation=22,profile_hash='fixed',slot='slot',boots=1,observed=2+int(clock[0]/30),event_time='fixed',negative=int(late[0])))
    driver=SimpleNamespace(inspect=lambda ident:dict(Id=ident,RestartCount=0,State=dict(StartedAt='fixed',Running=True,OOMKilled=False,Health=dict(Status='healthy'))),run=run,write_private=lambda *a:proof.append(a))
    with pytest.raises(RuntimeError):module.observe_generation(driver,'a'*64,tmp_path,contract=dict(protocol=dict(profile_hash='fixed',slot='slot')))
    assert not proof


@pytest.mark.parametrize('failure',[False,True])
def test_morning_reporting_lock_wraps_entire_driver_including_rollback(tmp_path,monkeypatch,failure):
    import fcntl
    module=load('activate');lock=tmp_path/'morning.lock';events=[]
    monkeypatch.setattr(module,'REPORTING_LOCK',lock,raising=False)
    p=tmp_path/'deployment/daily-dec7-observation-fix/plan.json';p.parent.mkdir(parents=True)
    p.write_text(json.dumps(dict(active_pin_contract={},protocol={},risk_state={})))
    monkeypatch.setattr(module,'BUNDLE',tmp_path)
    monkeypatch.setattr(module.sys,'argv',['activate.py','a'*40,json.dumps({'hrs':'candidate'}),'1','1','1'])
    def assert_held():
        with lock.open('a') as competing:
            with pytest.raises(BlockingIOError):fcntl.flock(competing,fcntl.LOCK_EX|fcntl.LOCK_NB)
    def main(**kwargs):
        # 报表锁必须先于 driver 内部三把部署锁，沿用晨报 server 分支的顺序。
        assert_held();events.append('before_deployment_locks')
        try:
            events.append('activation')
            if failure:raise RuntimeError('injected activation failure')
        finally:
            assert_held();events.append('rollback_or_final_verification')
    driver=SimpleNamespace(main=main)
    monkeypatch.setattr(module,'configure_driver',lambda *a,**k:driver)
    monkeypatch.setattr(module,'load',lambda path,name:SimpleNamespace(validate_plan=lambda p:None) if path.endswith('prepare.py') else SimpleNamespace(load_driver=lambda:driver))
    if failure:
        with pytest.raises(RuntimeError,match='injected activation failure'):module.main()
    else:module.main()
    assert events==['before_deployment_locks','activation','rollback_or_final_verification']
    with lock.open('a') as competing:fcntl.flock(competing,fcntl.LOCK_EX|fcntl.LOCK_NB)


def test_occupied_morning_reporting_lock_blocks_before_any_deployment_lock_or_action(tmp_path,monkeypatch):
    import fcntl
    module=load('activate');lock=tmp_path/'morning.lock';calls=[]
    monkeypatch.setattr(module,'REPORTING_LOCK',lock,raising=False)
    p=tmp_path/'deployment/daily-dec7-observation-fix/plan.json';p.parent.mkdir(parents=True)
    p.write_text(json.dumps(dict(active_pin_contract={},protocol={},risk_state={})))
    monkeypatch.setattr(module,'BUNDLE',tmp_path)
    monkeypatch.setattr(module.sys,'argv',['activate.py','a'*40,json.dumps({'hrs':'candidate'}),'1','1','1'])
    driver=SimpleNamespace(main=lambda **k:calls.append('must_not_enter'))
    monkeypatch.setattr(module,'configure_driver',lambda *a,**k:driver)
    monkeypatch.setattr(module,'load',lambda path,name:SimpleNamespace(validate_plan=lambda p:None) if path.endswith('prepare.py') else SimpleNamespace(load_driver=lambda:driver))
    with lock.open('a') as owner:
        fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):module.main()
    assert calls==[]


def test_foreign_actual_complete_predecessor_and_independent_host_target_are_frozen():
    p=plan()
    assert p['predecessor_release']=='cd34e3cb82b752a4acfc8dac76966fc508d0cf6f'
    assert p['predecessor_state'].endswith('-forward-3')
    assert len(p['predecessor_consumer_receipts'])==20
    assert len(p['protocol']['guard_files'])==11
    assert p['host_diagnostics']['expected_target'].endswith('diagnostics-f7e3196cc31a79341f06b7f55a6f2e621c1618cd')
    assert 'hrs-drawdown-budget-active.json' in p['active_pin_contract']['active_pin_hashes']
    assert p['risk_state']['allowed'] is False and p['risk_state']['rolling_latched'] is True


def test_prepare_direct_ci_script_resolves_repository_contract(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    module = load('prepare')
    files = set(module.FILES) | {
        'deployment/daily-dec7-observation-fix/prepare.py',
        'deployment/daily-dec7-observation-fix/plan.json',
        'deployment/daily-dec7-cap-followup/plan.json',
        'strategies/hrs/entry_protocol_contract.py',
    }
    for name in files:
        target = tmp_path/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(module.BUNDLE/name, target)
    env = {k:v for k,v in os.environ.items() if k not in ('PYTHONPATH', 'PYTHONHOME')}
    env.update(GITHUB_SHA='a'*40, GITHUB_RUN_NUMBER='1', GITHUB_RUN_ID='local', GITHUB_RUN_ATTEMPT='1')
    result = subprocess.run([sys.executable, str(tmp_path/'deployment/daily-dec7-observation-fix/prepare.py')],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path/'.daily-dec7-observation-fix-build/hrs/Dockerfile').is_file()


def test_completed_watermark_successor_is_current_hrs_base_and_preserves_34_guards():
    p=plan();s=p['services'][0]
    assert s['id']=='7467d0572a99ff8d361435145c5bf344a25d2b7f080a24c7f886a83fe673429b'
    assert len(s['guard_files'])==34
    assert p['watermark_successor']['source']=='d12753c21828c5c45aa52f69fbf59639dae6c283'
    assert set(p['watermark_changed_files'])=={'ai_tuner/monitor/evidence_jobs.py','ai_tuner/monitor/risk_incidents.py','scripts/collect_execution_facts.py','scripts/continuous_execution_facts.py'}
    assert len(p['predecessor_services'])==20 and p['protocol']['predecessor_generation']==25


def write_watermark_receipts(root,p,mutate=None):
    contract=p['watermark_successor']
    prior=next(r for r in p['predecessor_services']if r['name']=='trading_system-hrs')
    activation=dict(source=contract['source'],status='complete',targets=[])
    release=dict(source=contract['source'],deploy_id=contract['ci']['DEPLOY_ID'],targets=[])
    for row in contract['targets']:
        activation['targets'].append(dict(name=row['name'],new_id=row['id'],old_id=row['old_id'],image=row['image_id'],started=row['started_at'],phase='healthy'))
        release['targets'].append(dict(name=row['name'],container=row['container'],image=row['image'],old_id=row['old_id'],hashes=copy.deepcopy(row['hashes']),source=contract['source'],deploy_id=contract['ci']['DEPLOY_ID'],base=prior['image']if row['name']=='hrs'else 'unused'))
    if mutate:mutate(activation,release)
    for name,value in [('activation',activation),('release',release)]:
        path=root/contract[name+'_path'];path.parent.mkdir(parents=True,exist_ok=True);raw=json.dumps(value).encode();path.write_bytes(raw)
        contract[name+'_sha256']=hashlib.sha256(raw).hexdigest()
    return prior


@pytest.mark.parametrize('fault',['incomplete','phase','old_id','source','missing_target','file','base','image','digest','symlink'])
def test_watermark_successor_cannot_waive_historical_or_actual_identity(tmp_path,fault):
    p=plan()
    def mutate(a,r):
        if fault=='incomplete':a['status']='activating'
        elif fault=='phase':a['targets'][0]['phase']='stopped'
        elif fault=='old_id':a['targets'][0]['old_id']='f'*64
        elif fault=='source':r['source']='f'*40
        elif fault=='missing_target':a['targets'].pop()
        elif fault=='file':next(t for t in r['targets']if t['name']=='hrs')['hashes']['scripts/continuous_execution_facts.py']='f'*64
        elif fault=='base':next(t for t in r['targets']if t['name']=='hrs')['base']='wrong'
        elif fault=='image':next(t for t in r['targets']if t['name']=='hrs')['image']='wrong'
    prior=write_watermark_receipts(tmp_path,p,mutate)
    if fault=='digest':(tmp_path/p['watermark_successor']['activation_path']).write_text('{}')
    if fault=='symlink':
        path=tmp_path/p['watermark_successor']['activation_path'];original=path.with_suffix('.saved');path.rename(original);path.symlink_to(original)
    with pytest.raises(RuntimeError):load('activate').verify_watermark_receipt(tmp_path,p,prior)


@pytest.mark.parametrize('fault',['old_base','old_runtime','missing_file','extra_file','old_ci'])
def test_prepare_rejects_stale_watermark_successor_contract(fault):
    p=plan();s=p['services'][0]
    if fault=='old_base':s['base_image']=next(r['image']for r in p['predecessor_services']if r['name']=='trading_system-hrs')
    elif fault=='old_runtime':s['id']=next(r['id']for r in p['predecessor_services']if r['name']=='trading_system-hrs')
    elif fault=='missing_file':p['watermark_changed_files'].pop('scripts/continuous_execution_facts.py')
    elif fault=='extra_file':p['watermark_changed_files']['strategies/grid/realtime/main.py']='f'*64
    else:p['watermark_successor']['ci']=p['predecessor_ci']
    with pytest.raises(ValueError):load('prepare').validate_plan(p)


@pytest.mark.parametrize('fault',[None,'id','image','started','restart','health','fingerprint','files','version'])
def test_all_three_successor_runtimes_must_match_before_host_or_stop(monkeypatch,fault):
    from scripts import deploy_full_regression as runtime
    p=plan();targets=p['watermark_successor']['targets'];rows={}
    for t in targets:
        rows[t['container']]=dict(Id=t['id'],Image=t['image_id'],fingerprint=t['runtime_fingerprint'],RestartCount=0,
            State=dict(StartedAt=t['started_at'],Running=True,Health=dict(Status='healthy')))
    row=rows[targets[0]['container']]
    if fault=='id':row['Id']='f'*64
    elif fault=='image':row['Image']='sha256:'+'f'*64
    elif fault=='started':row['State']['StartedAt']='changed'
    elif fault=='restart':row['RestartCount']=1
    elif fault=='health':row['State']['Health']['Status']='unhealthy'
    elif fault=='fingerprint':row['fingerprint']='f'*64
    monkeypatch.setattr(runtime,'runtime_fingerprint',lambda r:r['fingerprint'])
    calls=[]
    def sources(ident,hashes):
        calls.append(ident)
        return {}if fault=='files'else hashes
    version=copy.deepcopy(p['watermark_successor']['ci'])
    if fault=='version':version['DEPLOY_ID']='wrong'
    driver=SimpleNamespace(inspect=lambda name:rows[name],sources=sources,run=lambda *a:'\n'.join(k+'='+v for k,v in version.items()))
    if fault:
        with pytest.raises(RuntimeError):load('activate').verify_successor_runtimes(driver,p)
    else:
        load('activate').verify_successor_runtimes(driver,p)
        assert set(calls)=={t['id']for t in targets}
