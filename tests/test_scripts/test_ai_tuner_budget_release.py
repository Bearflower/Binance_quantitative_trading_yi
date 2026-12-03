"""Exact service/source scope and rollback prerequisites for request admission."""
import copy
import json
from pathlib import Path

import pytest
from scripts import ai_tuner_budget_release as release

ROOT = Path(__file__).resolve().parents[2]


def plan():
    return release.read_plan(ROOT / release.PLAN_PATH)


def predecessor(row):
    return dict(Id=row['old_id'], Image=row['old_image'], Name='/'+row['container'],
        State={'Running': True}, Config=dict(Hostname='old', Env=['ACCOUNT_MODE=classic'],
        Cmd=['python','main.py'], Labels={'existing':'keep'}), HostConfig=dict(
        Binds=['/logs:/app/logs:rw'], RestartPolicy={'Name':'unless-stopped'}, OomKillDisable=None),
        Mounts=[dict(Type='bind',Source='/logs',Destination='/app/logs',RW=True)],
        NetworkSettings={'Networks':{'existing':{'Aliases':['service'],'IPAMConfig':None,'DriverOpts':None}}})


def test_only_ai_and_required_hrs_are_allowed():
    p = plan()
    assert {r['container'] for r in p['targets']} == {'ai-tuner','trading_system-hrs'}
    assert all(r['files'] == ['ai_tuner/main.py','ai_tuner/engine/request_budget.py'] for r in p['targets'])
    for field,value in [('base','ghcr.io/bearflower/trading-ai-tuner:latest'),('environment',{'UNLOCK':'true'}),('files',['shared/binance_api.py']),('old_id','wrong')]:
        changed=copy.deepcopy(p);changed['targets'][0][field]=value
        with pytest.raises(release.ReleaseError):release.validate_plan(changed)


def test_clone_preserves_runtime_and_rejects_code_mounts():
    for row in plan()['targets']:
        old=predecessor(row);before=copy.deepcopy(old)
        body=release.clone_body(old,row,'sha256:'+'a'*64,'f'*40)
        assert old==before
        assert body['Env']==old['Config']['Env']
        assert body['Cmd']==old['Config']['Cmd']
        assert body['HostConfig']['Binds']==old['HostConfig']['Binds']
        assert body['HostConfig']['RestartPolicy']['Name']=='no'
        old['Mounts'].append(dict(Type='bind',Source='/code',Destination='/app/ai_tuner',RW=False))
        with pytest.raises(release.ReleaseError):release.clone_body(old,row,'sha256:'+'a'*64,'f'*40)


def test_prepare_uses_exact_live_base_and_fresh_ci_identity(tmp_path,monkeypatch):
    monkeypatch.setenv('GITHUB_RUN_ID','123')
    for row in plan()['targets']:
        out=tmp_path/row['name']
        release.prepare(row['name'],out,'f'*40,'00000101')
        assert (out/'Dockerfile').read_text().startswith('FROM '+row['base']+'\n')
        receipt=json.loads((out/'receipt.json').read_text())
        assert set(receipt['hashes'])==set(row['files'])
        assert 'DEPLOY_ID=00000101' in (out/'app/VERSION').read_text()


def test_protected_services_cannot_restart_during_release():
    protected={'kline':{'id':'a'*64,'started':'old'}}
    release.verify_protected(protected,lambda name:{'Id':'a'*64,'State':{'Running':True,'StartedAt':'old'}})
    with pytest.raises(release.ReleaseError):
        release.verify_protected(protected,lambda name:{'Id':'a'*64,'State':{'Running':True,'StartedAt':'new'}})


def test_hrs_imports_only_available_modules():
    row=next(r for r in plan()['targets'] if r['name']=='hrs')
    assert row['modules']==[]  # HRS compiles/hashes the unused AI files without loading engine/__init__.py
