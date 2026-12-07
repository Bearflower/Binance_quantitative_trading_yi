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


def test_flattening_is_required_only_for_watermark_hrs():
    module=load()
    for row in plan(module)['targets']:
        if row['name']=='hrs':
            with pytest.raises(module.ReleaseError,match='flatten'):
                module.validate_flatten_scope(row)
            row['flatten_proof']={'schema_version':1}
            module.validate_flatten_scope(row)
        else:
            module.validate_flatten_scope(row)
            row['flatten_proof']={'schema_version':1}
            with pytest.raises(module.ReleaseError,match='flatten'):
                module.validate_flatten_scope(row)
    module.use_risk_observation_shadow_plan()
    with pytest.raises(module.ReleaseError,match='flatten'):
        module.validate_flatten_scope({'name':'hrs','flatten_proof':{'schema_version':1}})


def test_flatten_validator_is_shipped_only_in_watermark_bundle():
    module=load()
    assert 'scripts/flatten_release_image.py' in module.BUNDLE_FILES
    module.use_risk_observation_shadow_plan()
    assert 'scripts/flatten_release_image.py' not in module.BUNDLE_FILES


def test_workflow_flattens_only_hrs_and_passes_proof_to_finish_build():
    text=(ROOT/'.github/workflows/risk-watermark.yml').read_text()
    assert "matrix.name == 'hrs'" in text
    assert 'scripts/flatten_release_image.py' in text
    assert '--flatten-proof' in text
    assert '-${{ matrix.name }}-flat' in text


def flattened_row(module):
    row=next(r for r in plan(module)['targets'] if r['name']=='hrs')
    row.update(source='e'*40,deploy_id='00000042',hashes={p:'f'*64 for p in row['files']},
               image=row['repository']+'@sha256:'+'d'*64)
    row['flatten_proof']=dict(schema_version=1,profile='risk-watermark',name='hrs',
        source=row['source'],deploy_id=row['deploy_id'],source_hashes=row['hashes'],
        base_repo_digest=row['base'],base_image_id=row['old_image'],flat_repo_digest=row['image'],
        parent_repo_digest=row['repository']+'@sha256:'+'c'*64)
    return row


@pytest.mark.parametrize('key', ['source','deploy_id','source_hashes','base_repo_digest','base_image_id','flat_repo_digest','parent_repo_digest','profile','name','schema_version'])
def test_flattened_receipt_cannot_change_identity_or_pinned_base(key):
    module=load();row=flattened_row(module)
    assert module.validate_flatten_binding(row)
    row['flatten_proof'][key]='wrong'
    with pytest.raises(module.ReleaseError,match='flatten'):module.validate_flatten_binding(row)


def test_flatten_server_validates_parent_ancestry_before_calling_helper(tmp_path,monkeypatch):
    module=load();row=flattened_row(module)
    base=dict(Id=row['old_image'],RootFS={'Layers':['base-layer']},RepoDigests=[row['base']])
    parent=dict(Id='sha256:'+'1'*64,RootFS={'Layers':['unrelated-layer']},
                RepoDigests=[row['flatten_proof']['parent_repo_digest']],
                Config={'Labels':{'org.opencontainers.image.revision':row['source']}})
    monkeypatch.setattr(module,'run',lambda *args,**kwargs:json.dumps([parent]) if args[:3]==('docker','image','inspect') else '')
    with pytest.raises(module.ReleaseError,match='parent base'):
        module.verify_flatten_image(row,{},base,tmp_path)


def test_flatten_server_invokes_bundled_proof_validator_with_exact_images(tmp_path,monkeypatch):
    module=load();row=flattened_row(module)
    base=dict(Id=row['old_image'],RootFS={'Layers':['base-layer']},RepoDigests=[row['base']])
    parent=dict(Id='sha256:'+'1'*64,RootFS={'Layers':['base-layer','patch-layer']},
                RepoDigests=[row['flatten_proof']['parent_repo_digest']],
                Config={'Labels':{'org.opencontainers.image.revision':row['source']}})
    final=dict(Id='sha256:'+'2'*64)
    helper=tmp_path/'scripts/flatten_release_image.py';helper.parent.mkdir()
    helper.write_text("def validate_flatten_proof(proof,receipt,*,parent_inspect,base_inspect,flat_inspect):\n"
        " assert proof == receipt['flatten_proof']\n"
        " assert parent_inspect['RootFS']['Layers']==['base-layer','patch-layer']\n"
        " assert base_inspect['Id']==receipt['old_image']\n"
        " assert flat_inspect['Id']=='sha256:'+'2'*64\n"
        " raise ValueError('tampered tree proof')\n")
    calls=[]
    def run(*args,**kwargs):
        calls.append(args)
        return json.dumps([parent]) if args[:3]==('docker','image','inspect') else ''
    monkeypatch.setattr(module,'run',run)
    with pytest.raises(module.ReleaseError,match='proof verification failed'):
        module.verify_flatten_image(row,final,base,tmp_path)
    assert ('docker','pull',row['flatten_proof']['parent_repo_digest']) in calls
    assert not any(call[:2]==('docker','run') for call in calls)


def test_finish_build_attaches_proof_and_runs_only_flat_image(tmp_path,monkeypatch):
    module=load();row=flattened_row(module);proof=row.pop('flatten_proof')
    final=row.pop('image');receipt=tmp_path/'receipt.json';receipt.write_text(json.dumps(row))
    path=tmp_path/'proof.json';path.write_text(json.dumps(proof))
    checked=[];calls=[]
    monkeypatch.setattr(module,'verify_flatten_image',lambda row,*args:checked.append(copy.deepcopy(row)))
    def run(*args,**kwargs):
        calls.append(args)
        return json.dumps([{}]) if args[:3]==('docker','image','inspect') else ''
    monkeypatch.setattr(module,'run',run)
    module.finish_build(receipt,final,path)
    saved=json.loads(receipt.read_text())
    assert saved['flatten_proof']==proof and saved['image']==final
    assert checked[0]==saved
    runs=[r for r in calls if r[:2]==('docker','run')]
    assert len(runs)==1 and final in runs[0]
    assert proof['parent_repo_digest'] not in runs[0]


def test_finish_build_rejects_proof_on_unrelated_target_before_any_docker(tmp_path,monkeypatch):
    module=load();row=next(r for r in plan(module)['targets'] if r['name']=='ai-tuner')
    receipt=tmp_path/'receipt.json';receipt.write_text(json.dumps(row))
    proof=tmp_path/'proof.json';proof.write_text('{}')
    docker=Mock();monkeypatch.setattr(module,'run',docker)
    with pytest.raises(module.ReleaseError,match='flatten'):
        module.finish_build(receipt,row['repository']+'@sha256:'+'d'*64,proof)
    docker.assert_not_called()


@pytest.mark.parametrize('modern_ids', [False,True])
@pytest.mark.parametrize('tamper', [None,'excluded_paths','version_sha256','runtime_config'])
def test_real_flatten_helper_proof_is_checked_by_release_integration(tmp_path,monkeypatch,tamper,modern_ids):
    from tests.test_scripts import test_flatten_release_image as fixture
    from scripts.flatten_release_image import flatten_hrs_image
    module=load();docker=fixture.Docker(tmp_path,modern_ids=modern_ids);row=fixture.receipt()
    proof=flatten_hrs_image(fixture.PARENT,fixture.BASE,fixture.SOURCE,fixture.TAG,
                           tmp_path/'real-proof',build_receipt=row,runner=docker)
    if modern_ids:
        assert proof['parent_image_id'] != 'sha256:'+proof['parent_identity']['config_sha256']
        assert proof['flat_image_id'] != 'sha256:'+proof['config_sha256']
    row.update(old_image=proof['base_image_id'],image=proof['flat_repo_digest'],flatten_proof=proof)
    base=json.loads(docker('docker','image','inspect',fixture.BASE))[0]
    final=json.loads(docker('docker','image','inspect',row['image']))[0]
    if tamper=='excluded_paths':proof['excluded_paths'].append('app/strategies')
    elif tamper=='version_sha256':proof['version_sha256']='missing'
    elif tamper=='runtime_config':final['Config']['User']='root'
    monkeypatch.setattr(module,'run',docker)
    if tamper:
        with pytest.raises(module.ReleaseError,match='flatten proof verification failed'):
            module.verify_flatten_image(row,final,base,ROOT)
    else:
        module.verify_flatten_image(row,final,base,ROOT)


def test_modern_docker_support_never_relaxes_reviewed_base_image_id():
    module=load();row=flattened_row(module)
    # Even a well-formed alternate config/index ID cannot replace the actual
    # production base ID pinned by this release's preflight evidence.
    row['flatten_proof']['base_image_id']='sha256:'+'9'*64
    with pytest.raises(module.ReleaseError,match='base_image_id'):
        module.validate_flatten_binding(row)


@pytest.mark.parametrize('identity', ['parent_identity','flat_identity'])
def test_server_rejects_broken_oci_descriptor_chain_even_with_matching_image_ids(tmp_path,monkeypatch,identity):
    from tests.test_scripts import test_flatten_release_image as fixture
    from scripts.flatten_release_image import flatten_hrs_image
    module=load();docker=fixture.Docker(tmp_path,modern_ids=True);row=fixture.receipt()
    proof=flatten_hrs_image(fixture.PARENT,fixture.BASE,fixture.SOURCE,fixture.TAG,
                           tmp_path/'oci-proof',build_receipt=row,runner=docker)
    row.update(old_image=proof['base_image_id'],image=proof['flat_repo_digest'],flatten_proof=proof)
    base=json.loads(docker('docker','image','inspect',fixture.BASE))[0]
    final=json.loads(docker('docker','image','inspect',row['image']))[0]
    proof[identity]['descriptor_chain'][0]['descriptor']['size'] += 1
    monkeypatch.setattr(module,'run',docker)
    with pytest.raises(module.ReleaseError,match='flatten proof verification failed'):
        module.verify_flatten_image(row,final,base,ROOT)
