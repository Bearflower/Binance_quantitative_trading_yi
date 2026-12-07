"""Only the pinned collector command/health may change in watermark rollout."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
NEW = 'scripts/continuous_execution_facts.py'
AI = ('ai_tuner/monitor/evidence_jobs.py', 'ai_tuner/monitor/risk_incidents.py')
COLLECTOR = ('scripts/collect_execution_facts.py', NEW)


def load():
    spec=importlib.util.spec_from_file_location('risk_watermark_release_test',ROOT/'scripts/ai_tuner_budget_release.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.use_risk_watermark_plan()
    return module


def plan(module):
    rows=[]
    for name,(container,paths,repository) in module.TARGETS.items():
        row=dict(name=name,container=container,files=list(paths),repository=repository,
            old_id='a'*64,old_image='sha256:'+'b'*64,base=repository+'@sha256:'+'b'*64,
            environment={},modules=(['ai_tuner.monitor.risk_incidents'] if name=='hrs'
                else [p[:-3].replace('/','.') for p in paths]),
            previous_hashes={p:None if p==NEW else 'c'*64 for p in paths})
        if name=='execution-facts':row['runtime_override']=copy.deepcopy(module.WATERMARK_RUNTIME_OVERRIDE)
        rows.append(row)
    return dict(version=1,targets=rows)


def old_container(row,module):
    return dict(Id=row['old_id'],Image=row['old_image'],Name='/'+row['container'],RestartCount=0,
        State=dict(Running=True,StartedAt='before'),
        Config=dict(Hostname='old',Cmd=copy.deepcopy(module.WATERMARK_OLD_CMD),
            Healthcheck=copy.deepcopy(module.WATERMARK_OLD_HEALTHCHECK),Entrypoint=None,
            Env=['BINANCE_ACCOUNT_MODE=classic'],Labels={'existing':'keep'}),
        HostConfig=dict(Binds=['/logs:/app/logs:rw'],RestartPolicy={'Name':'unless-stopped','MaximumRetryCount':0}),
        Mounts=[dict(Type='bind',Source='/logs',Destination='/app/logs',RW=True)],
        NetworkSettings={'Networks':{'existing':{'Aliases':['service'],'IPAMConfig':None,'DriverOpts':None}}})


def test_three_exact_overlays_keep_diagnostic_hrs_guards():
    module=load();doc=plan(module)
    assert module.DIAGNOSTIC_PROFILE
    assert str(module.PLAN_PATH)=='deployment/risk-watermark/plan.json'
    assert {r['name']:r['files'] for r in doc['targets']}=={
        'ai-tuner':list(AI),'execution-facts':list(COLLECTOR),'hrs':list(AI+COLLECTOR)}
    assert module.validate_plan(doc)==doc
    assert module.allowed_absent_predecessor(NEW,None)
    for path in AI+COLLECTOR[:-1]:assert not module.allowed_absent_predecessor(path,None)


@pytest.mark.parametrize('change',['extra_file','missing_pin','unknown_row_field','cmd','health','expected_cmd','expected_health','extra_runtime','wrong_target','missing_override'])
def test_unreviewed_scope_or_runtime_is_rejected(change):
    module=load();doc=plan(module);row=next(r for r in doc['targets'] if r['name']=='execution-facts')
    if change=='extra_file':row['files'].append('shared/binance_api.py')
    elif change=='missing_pin':row['previous_hashes']['scripts/collect_execution_facts.py']=None
    elif change=='unknown_row_field':row['command']=['sh']
    elif change=='cmd':row['runtime_override']['replacement']['Cmd'].append('--unsafe')
    elif change=='health':row['runtime_override']['replacement']['Healthcheck']['Test']=['NONE']
    elif change=='expected_cmd':row['runtime_override']['expected']['Cmd']=['sh']
    elif change=='expected_health':row['runtime_override']['expected']['Healthcheck']['Retries']=99
    elif change=='extra_runtime':row['runtime_override']['replacement']['Entrypoint']=['sh']
    elif change=='wrong_target':doc['targets'][0]['runtime_override']=copy.deepcopy(module.WATERMARK_RUNTIME_OVERRIDE)
    else:row.pop('runtime_override')
    with pytest.raises(module.ReleaseError):module.validate_plan(doc)


def test_clone_changes_only_approved_command_health_and_never_old_config():
    module=load()
    for row in plan(module)['targets']:
        old=old_container(row,module);before=copy.deepcopy(old)
        body=module.clone_body(old,row,'sha256:'+'d'*64,'e'*40)
        assert old==before
        for key in ('Cmd','Healthcheck'):
            expected=(module.WATERMARK_RUNTIME_OVERRIDE['replacement'][key]
                      if row['name']=='execution-facts' else old['Config'][key])
            assert body[key]==expected
        assert body['Entrypoint']==old['Config']['Entrypoint']
        assert body['Env']==old['Config']['Env']
        assert body['HostConfig']['Binds']==old['HostConfig']['Binds']
        if row['name']=='execution-facts':
            old['Config']['Cmd']=['sh','-c','unknown']
            with pytest.raises(module.ReleaseError,match='runtime'):module.clone_body(old,row,'sha256:'+'d'*64,'e'*40)


def test_other_profiles_never_allow_runtime_override():
    module=load();module.use_risk_evidence_plan();doc=plan(module)
    doc['targets'][0]['runtime_override']=copy.deepcopy(module.WATERMARK_RUNTIME_OVERRIDE)
    with pytest.raises(module.ReleaseError):module.validate_plan(doc)
    assert not module.allowed_absent_predecessor(NEW,None)


def test_rollback_restores_exact_old_command_health_without_override(tmp_path,monkeypatch):
    module=load();row=next(r for r in plan(module)['targets'] if r['name']=='execution-facts')
    old=old_container(row,module);baseline=copy.deepcopy(old)
    baseline['State']['Running']=False;baseline['Name']='/retired'
    new=dict(Id='f'*64,Name='/'+row['container'],State={'Running':True})
    calls=[]
    def inspect(identifier):return copy.deepcopy(baseline if identifier==old['Id'] else new)
    def run(*args,**kwargs):
        calls.append(args)
        if args[:2]==('docker','stop'):new['State']['Running']=False
        if args[:2]==('docker','start'):baseline['State']['Running']=True
        if args[:2]==('docker','rename'):
            (baseline if args[2]==old['Id'] else new)['Name']='/'+args[3]
        return ''
    monkeypatch.setattr(module,'inspect',inspect);monkeypatch.setattr(module,'run',run)
    release=object.__new__(module.Release);release.source='e'*40;release.state=tmp_path;release.save=Mock()
    release.healthy_predecessor=lambda baseline:baseline
    module.Release.rollback(release,row,old,new['Id'])
    assert baseline['Config']['Cmd']==module.WATERMARK_OLD_CMD
    assert baseline['Config']['Healthcheck']==module.WATERMARK_OLD_HEALTHCHECK
    assert any(c[:2]==('docker','start') and c[2]==old['Id'] for c in calls)


def test_hrs_still_delegates_fresh_identity_rollback(tmp_path):
    module=load();row=next(r for r in plan(module)['targets'] if r['name']=='hrs')
    release=object.__new__(module.Release);release.source='e'*40;release.state=tmp_path;release.save=Mock()
    def rollback(driver,rows,activated,state,source):
        assert rows[0]['spec']['files'][NEW] is None
        rows[0]['rollback_replacement']='f'*64
        return []
    release.hrs_support=lambda:(SimpleNamespace(rollback=rollback),object())
    release.rollback(row,{'Id':'a'*64},'d'*64)
    assert release.save.call_args.args[1]['restored_id']=='f'*64


def test_collector_idle_rejects_concurrent_monthly_writer():
    module=load();row=next(r for r in plan(module)['targets'] if r['name']=='execution-facts')
    release=object.__new__(module.Release)
    driver=SimpleNamespace(run=Mock(return_value='PID COMMAND ELAPSED COMMAND\n12 python 10 python -m scripts.reconcile_income_attribution --current-month --apply\n'))
    base=SimpleNamespace(collector_idle=Mock())
    release.hrs_support=lambda:(base,driver)
    with pytest.raises(module.ReleaseError,match='writer'):release.collector_idle(row,'a'*64)
    base.collector_idle.assert_called_once_with(driver,'a'*64)


def test_workflow_dispatches_only_three_profile_images():
    text=(ROOT/'.github/workflows/risk-watermark.yml').read_text()
    assert '--risk-watermark matrix' in text
    assert '--risk-watermark prepare' in text and '--risk-watermark finish-build' in text
    assert '--risk-watermark bundle' in text
    assert 'test_risk_watermark_release.py' in text
    assert 'risk-observation-shadow' not in text


def test_prepare_compiles_all_four_hrs_files_and_checks_absent_new_file(tmp_path,monkeypatch):
    module=load();doc=plan(module)
    monkeypatch.setattr(module,'read_plan',lambda _:module.validate_plan(doc))
    monkeypatch.setenv('GITHUB_RUN_ID','42')
    output=tmp_path/'hrs';module.prepare('hrs',output,'d'*40,'00000042')
    dockerfile=(output/'Dockerfile').read_text()
    assert 'RUN test ! -e /app/'+NEW+' && test ! -L /app/'+NEW in dockerfile
    assert dockerfile.index('test ! -e')<dockerfile.index('COPY app/')
    receipt=json.loads((output/'receipt.json').read_text())
    assert set(receipt['hashes'])==set(AI+COLLECTOR)
    assert receipt['modules']==['ai_tuner.monitor.risk_incidents']
    assert 'compile(' in module.code_check(receipt)


def test_hrs_imports_only_reviewed_dependency_sets():
    module=load();doc=plan(module);row=next(r for r in doc['targets'] if r['name']=='hrs')
    row['modules']=['ai_tuner.monitor.risk_incidents','scripts.collect_execution_facts','scripts.continuous_execution_facts']
    module.validate_plan(doc)
    row['modules'].append('ai_tuner.monitor.evidence_jobs')
    with pytest.raises(module.ReleaseError):module.validate_plan(doc)


def test_collector_idle_keeps_existing_idle_guard_before_checking_external_writer():
    module=load();row=next(r for r in plan(module)['targets'] if r['name']=='execution-facts')
    release=object.__new__(module.Release)
    driver=SimpleNamespace(run=Mock(return_value='PID COMMAND ELAPSED COMMAND\n12 sleep 10 sleep 3600\n'))
    base=SimpleNamespace(collector_idle=Mock())
    release.hrs_support=lambda:(base,driver)
    release.collector_idle(row,'a'*64)
    base.collector_idle.assert_called_once_with(driver,'a'*64)
    base.collector_idle.side_effect=module.ReleaseError('collector not idle')
    with pytest.raises(module.ReleaseError):release.collector_idle(row,'a'*64)


def test_profile_does_not_accept_unknown_top_level_changes():
    module=load();doc=plan(module);doc['runtime_override']={'privileged':True}
    with pytest.raises(module.ReleaseError):module.validate_plan(doc)


def test_watermark_collector_uses_exact_current_hrs_repository_without_relaxing_base():
    module=load()
    assert module.TARGETS['execution-facts'][2]=='ghcr.io/bearflower/trading-hrs'
    assert module.DIAGNOSTIC_SCOPE['execution-facts'][2]=='ghcr.io/bearflower/trading-execution-facts'
    doc=plan(module);row=next(r for r in doc['targets'] if r['name']=='execution-facts')
    module.validate_plan(doc)
    row['base']='ghcr.io/bearflower/trading-execution-facts@'+row['old_image']
    with pytest.raises(module.ReleaseError,match='base'):module.validate_plan(doc)
    row['repository']='ghcr.io/bearflower/trading-execution-facts'
    with pytest.raises(module.ReleaseError,match='source scope'):module.validate_plan(doc)
    module.use_collector_diagnostics_plan()
    assert module.TARGETS['execution-facts'][2]=='ghcr.io/bearflower/trading-execution-facts'
