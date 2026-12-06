"""Pinned risk shadow overlays permit exactly one explicitly absent predecessor."""
import copy
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
NEW = 'ai_tuner/monitor/classic_observation.py'


def load():
    spec = importlib.util.spec_from_file_location('risk_observation_release_test', ROOT/'scripts/ai_tuner_budget_release.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan(module):
    rows=[]
    for name,(container,paths,repository) in module.TARGETS.items():
        rows.append(dict(name=name,container=container,files=list(paths),repository=repository,
            old_id='a'*64,old_image='sha256:'+'b'*64,base=repository+'@sha256:'+'b'*64,
            environment={},modules=(['ai_tuner.monitor.risk_incidents'] if name=='hrs'
                else [path[:-3].replace('/','.') for path in paths]),
            previous_hashes={path:None if path==NEW else 'c'*64 for path in paths}))
    return dict(version=1,targets=rows)


def test_shadow_scope_and_absent_predecessor_are_exact():
    module=load();module.use_risk_observation_shadow_plan()
    assert module.DIAGNOSTIC_PROFILE
    assert str(module.PLAN_PATH)=='deployment/risk-observation-shadow/plan.json'
    doc=plan(module);assert module.validate_plan(doc)==doc
    assert len(doc['targets'])==2
    assert set(doc['targets'][0]['files'])=={'ai_tuner/monitor/evidence_jobs.py',
        'ai_tuner/monitor/risk_incidents.py','ai_tuner/monitor/classic_account_risk.py',NEW,
        'ai_tuner/engine/request_budget.py'}
    bad=copy.deepcopy(doc);bad['targets'][0]['previous_hashes']['ai_tuner/monitor/risk_incidents.py']=None
    with pytest.raises(module.ReleaseError):module.validate_plan(bad)
    module.use_risk_evidence_plan();old=plan(module)
    old['targets'][0]['previous_hashes']['ai_tuner/monitor/risk_incidents.py']=None
    with pytest.raises(module.ReleaseError):module.validate_plan(old)


def test_prepare_checks_absence_before_copy_and_hrs_imports_only_pure_module(tmp_path,monkeypatch):
    module=load();module.use_risk_observation_shadow_plan();doc=plan(module)
    monkeypatch.setattr(module,'read_plan',lambda _:module.validate_plan(doc))
    monkeypatch.setenv('GITHUB_RUN_ID','42')
    output=tmp_path/'build';module.prepare('hrs',output,'d'*40,'00000042')
    dockerfile=(output/'Dockerfile').read_text()
    assert 'RUN test ! -e /app/'+NEW+' && test ! -L /app/'+NEW in dockerfile
    assert dockerfile.index('test ! -e')<dockerfile.index('COPY app/')
    receipt=json.loads((output/'receipt.json').read_text())
    assert receipt['modules']==['ai_tuner.monitor.risk_incidents']
    assert set(receipt['hashes'])==set(doc['targets'][0]['files'])
    assert 'compile(' in module.code_check(receipt)


def test_live_stage_absence_check_must_succeed(monkeypatch):
    module=load();module.use_risk_observation_shadow_plan();row=plan(module)['targets'][0]
    calls=[]
    def run(*args,**kwargs):
        calls.append(args)
        return 'c'*64+'  path'
    monkeypatch.setattr(module,'run',run)
    module.verify_previous_sources(row)
    absent=[call for call in calls if NEW in ' '.join(call)]
    assert len(absent)==1 and 'test ! -e' in absent[0][-1] and 'test ! -L' in absent[0][-1]
    def fail(*args,**kwargs):
        if NEW in ' '.join(args):raise module.ReleaseError('exists')
        return 'c'*64+'  path'
    monkeypatch.setattr(module,'run',fail)
    with pytest.raises(module.ReleaseError,match='exists'):module.verify_previous_sources(row)


def test_hrs_rollback_receives_absent_pin_and_uses_existing_source_helpers(tmp_path,monkeypatch):
    module=load();module.use_risk_observation_shadow_plan()
    row=next(row for row in plan(module)['targets'] if row['name']=='hrs')
    release=object.__new__(module.Release)
    release.state=tmp_path;release.source='d'*40;release.save=Mock()
    from types import SimpleNamespace
    calls=[]
    def rollback(driver,rows,activated,state,source):
        calls.append(rows[0]['spec']['files'])
        rows[0]['rollback_replacement']='e'*64
        return []
    release.hrs_support=lambda:(SimpleNamespace(rollback=rollback),object())
    release.rollback(row,{'Id':'a'*64},'f'*64)
    assert calls[0][NEW] is None
    assert release.save.call_args.args[1]['restored_id']=='e'*64

    driver_spec=importlib.util.spec_from_file_location('risk_shadow_source_driver',ROOT/'deployment/ai-tuner-risk-alerts/activate.py')
    driver=importlib.util.module_from_spec(driver_spec);driver_spec.loader.exec_module(driver)
    # The existing archive helper already represents exact missing files as None.
    connection=Mock()
    response=SimpleNamespace(status=404,read=lambda _:b'')
    connection.getresponse.return_value=response
    monkeypatch.setattr(driver,'DockerConnection',lambda *a,**k:connection)
    assert driver.stopped_sources('old',{NEW:None})=={NEW:None}
    connection.close.assert_called_once()
