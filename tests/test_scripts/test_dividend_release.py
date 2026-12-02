"""Protect service scope, configuration mounts and failed-candidate retirement."""
import copy
import json
from pathlib import Path
import pytest
from scripts import dividend_release as release

ROOT=Path(__file__).resolve().parents[2]


def plan():return json.loads((ROOT/'deployment/dividend-funding/plan.json').read_text())


def test_plan_covers_every_financial_dependency_without_touching_other_services():
    value=plan();before=copy.deepcopy(value)
    release.validate_plan(value)
    assert {x['container'] for x in value['services']}==release.TARGETS
    assert value==before


@pytest.mark.parametrize('change',['service','duplicate','repository','file','unreferenced'])
def test_unknown_target_image_or_configuration_copy_blocks(change):
    value=plan()
    if change=='service':value['services'][0]['container']='trading_system-postgres'
    if change=='duplicate':value['services'].append(copy.deepcopy(value['services'][0]))
    if change=='repository':value['images'][0]['repository']='ghcr.io/unknown/trading'
    if change=='file':value['images'][0]['files']['strategies/hrs/config.yaml']='a'*64
    if change=='unreferenced':value['services'][0]['build']='unknown'
    with pytest.raises(RuntimeError):release.validate_plan(value)


def test_source_parent_bind_cannot_mask_new_financial_code():
    old={'Name':'/trading_system-grid','Config':{'Env':[]},'HostConfig':{'Binds':['/data:/app/data:rw','/old:/app/shared:ro']},'NetworkSettings':{'Networks':{}}}
    with pytest.raises(RuntimeError):release.candidate_body(old,'sha256:'+'a'*64,'b'*40,{'shared/accounting/economic_ledger.py':'c'*64})
    old['HostConfig']['Binds'].pop();before=copy.deepcopy(old)
    body=release.candidate_body(old,'sha256:'+'a'*64,'b'*40,{'shared/accounting/economic_ledger.py':'c'*64})
    assert body['HostConfig']['Binds']==['/data:/app/data:rw'] and old==before


@pytest.mark.parametrize('running',[True,False])
def test_failed_candidate_always_loses_restart_before_stopping_or_retirement(monkeypatch,running):
    calls=[];new='a'*64
    monkeypatch.setattr(release,'inspect',lambda _:dict(Id=new,Image='sha256:'+'b'*64,Name='/trading_system-hrs',State={'Running':running}))
    monkeypatch.setattr(release,'run',lambda *a,**kw:calls.append(a) or '')
    release.retire_failed_candidate(dict(new_id=new,image_id='sha256:'+'b'*64,name='trading_system-hrs'),'c'*40)
    assert calls[0]==('docker','update','--restart=no',new)
    assert any(c[:2]==('docker','stop') for c in calls)==running


def test_prepare_pins_predecessors_and_never_copies_configuration(tmp_path):
    value=plan();env=dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='3',GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='42')
    release.prepare(value,tmp_path/'build',env)
    for image in value['images']:
        directory=tmp_path/'build'/image['name']
        dockerfile=(directory/'Dockerfile').read_text()
        assert dockerfile.startswith('FROM '+image['base_image']+'\n')
        assert 'DEPLOY_ID=00000301' in (directory/'VERSION').read_text()
        assert set(json.loads((directory/'expected.json').read_text()))==set(image['files'])
        for path,old in image['files'].items():
            assert ('RUN test ! -e /app/'+path if old is None else old) in dockerfile


def test_archive_helper_keeps_existing_credentials_and_originals_readonly():
    import importlib.util
    spec=importlib.util.spec_from_file_location('dividend_archive',ROOT/'deployment/dividend-funding/archive_helper.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    old={'Name':'/trading_system-execution-facts','Config':{'Env':['DATABASE_USER=trading_user','BINANCE_API_KEY=test-key'],'Entrypoint':['old'],'Cmd':['old']},'HostConfig':{'Binds':['/budget:/app/config/budget.json:ro'],'PortBindings':{'80/tcp':[{'HostPort':'80'}]}},'NetworkSettings':{'Networks':{'trading':{'Aliases':['production-collector']}}}}
    before=copy.deepcopy(old)
    body=module.helper_body(old,'sha256:'+'a'*64,'b'*40,Path('/private/originals'),'c'*64,False)
    assert old==before
    assert set(old['Config']['Env'])<=set(body['Env']) and body['HostConfig']['ReadonlyRootfs'] is True
    assert body['HostConfig']['RestartPolicy']['Name']=='no' and body['HostConfig']['PortBindings']=={}
    assert body['HostConfig']['Binds'][-1]=='/private/originals:/run/pm-archive-proof:ro'
    assert '--apply' not in body['Cmd'] and body['NetworkingConfig']['EndpointsConfig']['trading']['Aliases']==[]


def test_grid_probe_reads_final_proof_after_normal_client_startup_log(tmp_path,monkeypatch):
    import importlib.util
    spec=importlib.util.spec_from_file_location('dividend_activate',ROOT/'deployment/dividend-funding/activate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    proof=dict(read_only=True,live_journal_untouched=True,snapshot_stable=True,heartbeat_fresh=True)
    monkeypatch.setattr(module,'run',lambda *a,**kw:'normal client initialization\n'+json.dumps(proof))
    module.grid_probe(tmp_path,'proof.json')
    assert json.loads((tmp_path/'proof.json').read_text())==proof


def test_archive_result_survives_database_shutdown_logs_and_rejects_ambiguity():
    row=dict(manifest_sha256='a'*64,source='verified_historical_fapi',dry_run=True,new_income=1)
    logs='client started\n'+json.dumps(row)+'\ndatabase connection closed'
    assert release.result_from_logs(logs,dict(source='verified_historical_fapi',dry_run=True))==row
    with pytest.raises(RuntimeError):release.result_from_logs(logs+'\n'+json.dumps(row),dict(source='verified_historical_fapi'))
    with pytest.raises(RuntimeError):release.result_from_logs(logs,dict(dry_run=False))
