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


def test_staged_readonly_shared_mount_preserves_every_other_file(tmp_path):
    r=load();assert hasattr(r.Release,'prepare_mount')
    original=tmp_path/'original';original.mkdir()
    (original/'utils.py').write_text('old diagnostics')
    (original/'preserved_fix.py').write_text('LIVE_ACCOUNTING_FIX=True\n')
    row={'name':'mtpcs-direction-shadow','files':['shared/utils.py'],
         'mount_override':{'source':str(original),'target':'/app/shared','tree_sha256':r.tree_digest(original)}}
    release=object.__new__(r.Release);release.state=tmp_path/'state';release.state.mkdir()
    release.bundle=tmp_path/'bundle';(release.bundle/'shared').mkdir(parents=True)
    (release.bundle/'shared/utils.py').write_text('new diagnostics')
    mapping=release.prepare_mount(row)
    destination=Path(mapping[str(original)])
    assert (destination/'utils.py').read_text()=='new diagnostics'
    assert (destination/'preserved_fix.py').read_bytes()==(original/'preserved_fix.py').read_bytes()
    assert (original/'utils.py').read_text()=='old diagnostics'
    (original/'preserved_fix.py').write_text('DRIFT')
    with pytest.raises(r.ReleaseError,match='drift'):release.prepare_mount(row)


@pytest.mark.parametrize('structured', [False, True])
def test_clone_retargets_only_approved_readonly_mount_and_preserves_modes(structured):
    r=load();r.use_collector_diagnostics_plan()
    row=next(x for x in r.read_plan(ROOT/r.PLAN_PATH)['targets'] if x['name']=='mtpcs-direction-shadow')
    spec=row['mount_override'];old=dict(Id=row['old_id'],Image=row['old_image'],Name='/'+row['container'],
        State={'Running':True},Config={'Env':['MODE=shadow'],'Cmd':['python','observer.py'],'Labels':{}},
        HostConfig={'Binds':[spec['source']+':/app/shared:ro','/data:/app/data:rw'],'RestartPolicy':{'Name':'unless-stopped'}},
        Mounts=[{'Type':'bind','Source':spec['source'],'Destination':'/app/shared','RW':False},
                {'Type':'bind','Source':'/data','Destination':'/app/data','RW':True}],
        NetworkSettings={'Networks':{'net':{'Aliases':['shadow'],'IPAMConfig':None,'DriverOpts':None}}})
    if structured:
        old['HostConfig']['Binds']=None
        old['HostConfig']['Mounts']=[{'Type':'bind','Source':spec['source'],'Target':'/app/shared','ReadOnly':True},
                                    {'Type':'bind','Source':'/data','Target':'/app/data','ReadOnly':False}]
    before=copy.deepcopy(old);new='/root/staged/shared'
    body=r.clone_body(old,row,'sha256:'+'c'*64,'a'*40,{spec['source']:new})
    assert old==before and body['Env']==old['Config']['Env'] and body['Cmd']==old['Config']['Cmd']
    if structured:
        assert body['HostConfig']['Mounts'][0]=={'Type':'bind','Source':new,'Target':'/app/shared','ReadOnly':True}
        assert body['HostConfig']['Mounts'][1]==old['HostConfig']['Mounts'][1]
    else:
        assert body['HostConfig']['Binds']==[new+':/app/shared:ro','/data:/app/data:rw']
    assert ('bind',new,'/app/shared',False) in r.expected_mount_signature(old,body)
    old['Mounts'][0]['RW']=True
    with pytest.raises(r.ReleaseError,match='provenance'):r.clone_body(old,row,'sha256:'+'c'*64,'a'*40,{spec['source']:new})


def test_code_mount_tree_rejects_symlinks(tmp_path):
    r=load();assert hasattr(r,'tree_digest')
    root=tmp_path/'tree';root.mkdir();(root/'link').symlink_to('/etc/passwd')
    with pytest.raises(r.ReleaseError,match='symlink'):r.tree_digest(root)


@pytest.mark.parametrize('structured', [False, True])
def test_staged_mount_drift_cannot_pass_activation_or_final_verification(tmp_path,structured):
    r=load();assert hasattr(r.Release,'verify_mount')
    original=tmp_path/'original';original.mkdir()
    (original/'utils.py').write_text('old');(original/'business.py').write_text('preserved')
    row={'name':'mtpcs-direction-shadow','files':['shared/utils.py'],
         'mount_override':{'source':str(original),'target':'/app/shared','tree_sha256':r.tree_digest(original)}}
    release=object.__new__(r.Release);release.state=tmp_path/'state';release.state.mkdir()
    release.bundle=tmp_path/'bundle';(release.bundle/'shared').mkdir(parents=True)
    (release.bundle/'shared/utils.py').write_text('new')
    mapping=release.prepare_mount(row);destination=Path(mapping[str(original)])
    body={'HostConfig':{'Binds':[str(destination)+':/app/shared:ro']}}
    if structured:
        body={'HostConfig':{'Mounts':[{'Type':'bind','Source':str(destination),'Target':'/app/shared','ReadOnly':True}]}}
    release.verify_mount(row,body)
    (destination/'business.py').write_text('DRIFT')
    with pytest.raises(r.ReleaseError,match='staged code mount drift'):release.verify_mount(row,body)


def test_hrs_rollback_delegates_fresh_identity_and_previous_source_checks(tmp_path,monkeypatch):
    from types import SimpleNamespace
    r=load();r.use_collector_diagnostics_plan()
    release=object.__new__(r.Release);release.state=tmp_path;release.source='a'*40
    old={'Id':'b'*64};row={'name':'hrs','container':'trading_system-hrs','previous_hashes':{'shared/utils.py':'old-sha'}}
    seen=[]
    def rollback(driver,rows,activated,state,source):
        seen.extend(rows); rows[0]['rollback_replacement']='c'*64;return []
    module=SimpleNamespace(rollback=rollback)
    release.hrs_support=lambda:(module,object())
    monkeypatch.setattr(r,'inspect',lambda _:dict(Id='c'*64,Image='old-image'))
    release.rollback(row,old,'d'*64)
    assert seen[0]['spec']['files']==row['previous_hashes']
    assert json.loads((tmp_path/'hrs-rollback.json').read_text())['restored_id']=='c'*64


def test_protocol_support_is_bundled_and_guard_is_not_just_container_health():
    r=load();assert hasattr(r.Release,'verify_hrs')
    r.use_collector_diagnostics_plan()
    assert 'deployment/daily-dec5/activate.py' in r.BUNDLE_FILES
    assert 'deployment/ai-tuner-risk-alerts/activate.py' in r.BUNDLE_FILES


def test_hrs_generation_guard_is_mandatory_even_if_container_healthy(tmp_path):
    from types import SimpleNamespace
    r=load();release=object.__new__(r.Release);release.state=tmp_path
    def denied(*args):raise r.ReleaseError('boot identity not verified')
    release.hrs_support=lambda:(SimpleNamespace(generation=denied),object())
    with pytest.raises(r.ReleaseError,match='boot identity'):release.verify_hrs('a'*64)


@pytest.mark.parametrize('restart_count,allowed',[(0,True),(1,False)])
def test_failed_rollout_only_cleans_never_started_own_candidates(tmp_path,monkeypatch,restart_count,allowed):
    r=load();release=object.__new__(r.Release);release.state=tmp_path;release.source='f'*40
    candidate={'Id':'a'*64,'RestartCount':restart_count,'State':{'Status':'created','Running':False,'Pid':0,
        'StartedAt':'0001-01-01T00:00:00Z','FinishedAt':'0001-01-01T00:00:00Z'},
        'Config':{'Labels':{'codex.server-inspection.source':release.source}}}
    calls=[]
    def run(*args,**kw):
        calls.append(args)
        if args[1]=='ps':return candidate['Id']
        if args[1]=='inspect':return json.dumps([candidate])
        return ''
    monkeypatch.setattr(r,'run',run)
    if allowed:release.reconcile_rollback({'targets':[{'new_id':candidate['Id']}]},['other failure'])
    else:
        with pytest.raises(r.ReleaseError,match='provenance'):release.reconcile_rollback({'targets':[{'new_id':candidate['Id']}]},['other failure'])
    assert (('docker','rm',candidate['Id']) in calls) is allowed


def test_forward_hrs_metadata_tracks_new_image_but_business_environment_is_preserved():
    r=load();r.use_collector_diagnostics_plan()
    row=next(x for x in r.read_plan(ROOT/r.PLAN_PATH)['targets'] if x['name']=='hrs')
    old={'Id':row['old_id'],'Image':row['old_image'],'Name':'/'+row['container'],'State':{'Running':True},
         'Config':{'Env':['HRS_IMAGE_REVISION='+'b'*40,'HRS_RELEASE_SHA='+'b'*40,'LOSS_CAP=6'],'Cmd':['python','main.py'],'Labels':{}},
         'HostConfig':{'RestartPolicy':{'Name':'unless-stopped'},'Binds':[]},'Mounts':[],
         'NetworkSettings':{'Networks':{}}}
    body=r.clone_body(old,row,'sha256:'+'a'*64,'c'*40)
    env=dict(v.split('=',1) for v in body['Env'])
    assert env=={'HRS_IMAGE_REVISION':'c'*40,'HRS_RELEASE_SHA':'c'*40,'LOSS_CAP':'6'}


def test_protocol_support_loads_from_complete_release_bundle_without_checkout(tmp_path):
    import os,shutil,subprocess,sys
    r=load();r.use_collector_diagnostics_plan()
    bundle=tmp_path/'bundle'
    for relative in r.BUNDLE_FILES:
        target=bundle/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/relative,target)
    code="import importlib.util;from pathlib import Path;s=importlib.util.spec_from_file_location('release',"+repr(str(bundle/'scripts/ai_tuner_budget_release.py'))+");r=importlib.util.module_from_spec(s);s.loader.exec_module(r);o=object.__new__(r.Release);o.bundle=Path("+repr(str(bundle))+");m,d=o.hrs_support();assert callable(m.generation) and callable(m.rollback) and callable(d.stopped_sources)"
    env=dict(os.environ);env.pop('PYTHONPATH',None)
    result=subprocess.run([sys.executable,'-I','-B','-c',code],cwd=tmp_path,env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_rollback_inventory_hash_is_checked_before_loading_code(tmp_path,monkeypatch):
    from unittest.mock import Mock
    r=load();release=object.__new__(r.Release);release.bundle=tmp_path;release.rows=[]
    monkeypatch.setattr(r,'run',lambda *a,**kw:'a'*64 if a[1]=='ps' else json.dumps([{'Id':'a'*64}]))
    monkeypatch.setattr(r,'read_plan',lambda p:{'inventory_sha256':'b'*64})
    monkeypatch.setattr(r,'sha256',lambda p:'c'*64)
    loader=Mock(side_effect=AssertionError('drifted inventory must not execute'))
    monkeypatch.setattr(r.importlib.util,'spec_from_file_location',loader)
    with pytest.raises(r.ReleaseError,match='inventory drift'):release.reconcile_rollback({'targets':[]},[])
    loader.assert_not_called()


@pytest.mark.parametrize('change,valid', [({},True),({'database_snapshot_coherent':False},False),
 ({'financial':{'status':'BLOCKED','reasons':['missing']}},False),({'source_error_code':'STALE'},False),
 ({'performance_accepted':True},False),({'generated_at':'2026-12-05T11:59:00+00:00'},False),
 ({'generated_at':'2026-12-05T12:01:00'},False)])
def test_file_based_acceptance_proof_cannot_bypass_freshness_financial_or_performance(change,valid):
    r=load();assert hasattr(r,'acceptance_report_verified')
    report={'generated_at':'2026-12-05T12:01:00+00:00','database_snapshot_coherent':True,
            'financial':{'status':'READY','reasons':[]},'performance_accepted':False}
    report.update(change)
    assert r.acceptance_report_verified(report,'2026-12-05T12:00:00Z') is valid


@pytest.mark.parametrize('health,gate', [('healthy',True),('unhealthy',False),('starting',None)])
def test_funding_rollback_protects_healthy_capture_without_blocking_known_failure(monkeypatch,health,gate):
    r=load();r.use_collector_diagnostics_plan();release=object.__new__(r.Release);release.source='f'*40
    row={'name':'ai-tuner-funding-schedule','container':'ai-tuner-funding-schedule'}
    old={'Id':'a'*64,'Image':'sha256:'+'b'*64,'Name':'/old','State':{'Running':False},
         'HostConfig':{'RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':0}}}
    new={'Id':'c'*64,'Name':'/'+row['container'],'State':{'Running':True,'Health':{'Status':health}}}
    row.update(old_id=old['Id'],old_image=old['Image'])
    objects={old['Id']:old,new['Id']:new};calls=[]
    def run(*args,**kwargs):
        calls.append(args)
        if args[1]=='stop':objects[args[-1]]['State']['Running']=False
        if args[1]=='start':objects[args[-1]]['State']['Running']=True
        if args[1]=='rename':objects[args[2]]['Name']='/'+args[3]
        return ''
    monkeypatch.setattr(r,'inspect',lambda ident:objects[ident]);monkeypatch.setattr(r,'run',run)
    monkeypatch.setattr(r,'funding_cutover_window',lambda now:True)
    monkeypatch.setattr(r,'verify_funding_cutover',lambda:calls.append(('funding_gate',)))
    release.healthy_predecessor=lambda baseline:objects[baseline['Id']]
    if gate is None:
        with pytest.raises(r.ReleaseError,match='health evidence'):release.rollback(row,old,new['Id'])
        assert not calls
    else:
        release.rollback(row,old,new['Id'])
        assert (('funding_gate',) in calls) is gate
        if gate:assert calls[0]==('funding_gate',)
        assert old['State']['Running'] is True


@pytest.mark.parametrize('exited',[False,True])
def test_funding_rollback_rechecks_health_while_waiting(monkeypatch,exited):
    from unittest.mock import Mock
    r=load();assert hasattr(r,'protect_funding_rollback')
    states=iter([{'State':{'Running':True,'Health':{'Status':'healthy'}}},
                 {'State':{'Running':not exited,'Health':{'Status':'unhealthy'}}}])
    monkeypatch.setattr(r,'inspect',lambda ident:next(states))
    monkeypatch.setattr(r,'funding_cutover_window',lambda now:False)
    monkeypatch.setattr(r.time,'sleep',lambda delay:None)
    gate=Mock();monkeypatch.setattr(r,'verify_funding_cutover',gate)
    r.protect_funding_rollback('a'*64)
    gate.assert_not_called()


@pytest.mark.parametrize('unhealthy',[True,False])
def test_funding_query_timeout_rechecks_real_health_instead_of_assuming_failure(monkeypatch,unhealthy):
    import subprocess
    r=load()
    states=iter([{'State':{'Running':True,'Health':{'Status':'healthy'}}},
                 {'State':{'Running':True,'Health':{'Status':'unhealthy' if unhealthy else 'healthy'}}}])
    monkeypatch.setattr(r,'inspect',lambda ident:next(states))
    monkeypatch.setattr(r,'funding_cutover_window',lambda now:True)
    def timeout():raise subprocess.TimeoutExpired(['psql'],10)
    monkeypatch.setattr(r,'verify_funding_cutover',timeout)
    if unhealthy:r.protect_funding_rollback('a'*64)
    else:
        with pytest.raises(subprocess.TimeoutExpired):r.protect_funding_rollback('a'*64)


@pytest.mark.parametrize('change,valid', [({},True),({'provider':'coinmarketcap'},False),({'asset_id':'wrapped-stellar'},False),
 ({'value':0},False),({'value':True},False),({'as_of':1},False),({'is_proxy':True},False)])
def test_market_cap_business_proof_requires_verified_real_fresh_quotes(change,valid):
    r=load();assert hasattr(r,'market_cap_quotes_verified')
    rows={p:{'provider':'coingecko','asset_id':i,'source':'cache_hit','value':1000,'as_of':1800000000,
             'is_proxy':False,'missing_reason':None} for p,i in [('XLMUSDT','stellar'),('ZROUSDT','layerzero')]}
    rows['XLMUSDT'].update(change)
    assert r.market_cap_quotes_verified(rows,1800000010) is valid


@pytest.mark.parametrize('change,valid',[({},True),({'at':'2026-12-05T14:00:00'},False),
 ({'at':'2026-12-05T16:00:00'},False),({'profiles':['changed']},False),({'records':[]},False)])
def test_direction_business_proof_requires_new_closed_hour_and_unchanged_profile(change,valid):
    from datetime import datetime,timezone
    r=load();assert hasattr(r,'direction_record_verified')
    records=[{'variant':v,'symbol':s,'candidate':{'market_state':'STRONG_TREND','state_reason':'ADX confirmed','route':'trend','reject_reason':'market_state_disabled'},'exits':{},'arms':[],'alignment_passed':False}
             for v in ['btc_eth','btc_eth_aggressive'] for s in ['BNBUSDT','BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT']]
    proof={'at':'2026-12-05T15:00:00','profiles':['fixed'],'records':records,
           'state':{'positions':{},'filters':[{},{}],'overheat_study_start':'2026-11-24T01:00:00'}}
    proof.update(change)
    baseline={'at':'2026-12-05T14:00:00','profiles':['fixed']}
    assert r.direction_record_verified(proof,baseline,datetime(2026,12,5,15,11,tzinfo=timezone.utc)) is valid
    if valid:
        proof['records'][0]['candidate']={}
        assert not r.direction_record_verified(proof,baseline,datetime(2026,12,5,15,11,tzinfo=timezone.utc))


def test_direction_ledger_snapshot_reads_existing_rows_without_writing(tmp_path):
    import sqlite3,hashlib
    r=load();path=tmp_path/'entries.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE hours(at TEXT PRIMARY KEY,state TEXT,records TEXT)')
        db.execute('CREATE TABLE profile(settings TEXT UNIQUE NOT NULL)')
        db.execute("INSERT INTO profile VALUES ('unchanged')")
        db.execute("INSERT INTO hours VALUES ('2026-12-05T14:00:00','{}','[]')")
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    result=r.direction_ledger_snapshot(path)
    assert result=={'at':'2026-12-05T14:00:00','state':{},'records':[],'profiles':['unchanged']}
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before
    with pytest.raises(r.ReleaseError):r.direction_ledger_snapshot(tmp_path/'missing.sqlite3')
    assert not (tmp_path/'missing.sqlite3').exists()
    alias=tmp_path/'alias.sqlite3';alias.symlink_to(path)
    with pytest.raises(r.ReleaseError):r.direction_ledger_snapshot(alias)


def test_risk_evidence_profile_updates_only_two_notice_modules_with_hrs_guards():
    r=load();assert hasattr(r,'use_risk_evidence_plan')
    r.use_risk_evidence_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
    assert r.DIAGNOSTIC_PROFILE and len(doc['targets'])==2
    assert set(r.TARGETS)=={'ai-tuner','hrs'}
    paths={'ai_tuner/monitor/evidence_jobs.py','ai_tuner/monitor/risk_incidents.py'}
    for row in doc['targets']:
        assert set(row['files'])==paths and row['environment']=={}
    assert 'deployment/daily-dec5/activate.py' in r.BUNDLE_FILES
    assert 'deployment/collector-diagnostics/plan.json' not in r.BUNDLE_FILES


def test_uid_reconnect_profile_preserves_ten_existing_identity_consumers_and_guards():
    r=load();assert hasattr(r,'use_uid_reconnect_plan')
    r.use_uid_reconnect_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
    assert r.DIAGNOSTIC_PROFILE and len(doc['targets'])==10
    assert {x['container'] for x in doc['targets']}==set(r.UID_CONTAINERS)
    assert all(row['files']==['shared/accounting/equity_bridge.py'] and row['environment']=={} for row in doc['targets'])
    assert 'deployment/daily-dec5/activate.py' in r.BUNDLE_FILES


def test_uid_reconnect_patch_preserves_every_preexisting_source_byte():
    r=load();assert hasattr(r,'patch_uid_reconnect_source')
    text=(ROOT/'shared/accounting/equity_bridge.py').read_text()
    helper=text[text.index('\ndef _sign_identity_at_transport('):text.index('\nasync def signed_spot_uid_sha256(')]
    call='        _sign_identity_at_transport(spot)\n'
    before=text.replace(helper,'',1).replace(call,'',1)
    before+='\nclass MissingCutoverAnchors(ValueError):\n    """Existing production classification must survive."""\n    pass\n'
    actual=r.patch_uid_reconnect_source(before)
    assert actual.replace(helper,'',1).replace(call,'',1)==before
    with pytest.raises(r.ReleaseError):r.patch_uid_reconnect_source(actual)
    with pytest.raises(r.ReleaseError):r.patch_uid_reconnect_source(before.replace('账户身份连接预检未返回有效服务器时间','changed'))


def test_uid_reconnect_prepare_patches_each_pinned_base_and_checks_derived_hash(tmp_path,monkeypatch):
    import hashlib
    r=load();r.use_uid_reconnect_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
    text=(ROOT/'shared/accounting/equity_bridge.py').read_text()
    helper=text[text.index('\ndef _sign_identity_at_transport('):text.index('\nasync def signed_spot_uid_sha256(')]
    before=text.replace(helper,'',1).replace('        _sign_identity_at_transport(spot)\n','',1)
    before+='\nclass MissingCutoverAnchors(ValueError):\n    pass\n'
    after=r.patch_uid_reconnect_source(before);row=next(x for x in doc['targets'] if x['name']=='ai-tuner');path=row['files'][0]
    row['previous_hashes'][path]=hashlib.sha256(before.encode()).hexdigest()
    row['expected_hashes'][path]=hashlib.sha256(after.encode()).hexdigest()
    row['expected_md5'][path]=hashlib.md5(after.encode()).hexdigest()
    monkeypatch.setattr(r,'read_plan',lambda _:doc)
    monkeypatch.setattr(r,'run',lambda *a,**kw:before.rstrip('\n') if a[:2]==('docker','run') else '')
    monkeypatch.setenv('GITHUB_RUN_ID','42')
    r.prepare('ai-tuner',tmp_path/'ok','a'*40,'00000101')
    assert (tmp_path/'ok/app'/path).read_text()==after
    row['expected_hashes'][path]='0'*64
    with pytest.raises(r.ReleaseError,match='patched output'):r.prepare('ai-tuner',tmp_path/'bad','a'*40,'00000101')


def test_timing_grid_profile_is_two_services_two_files_and_preserves_hrs_guards():
    r=load();assert hasattr(r,'use_timing_grid_plan')
    r.use_timing_grid_plan();doc=r.read_plan(ROOT/r.PLAN_PATH)
    assert r.DIAGNOSTIC_PROFILE and set(r.TARGETS)=={'ai-tuner','hrs'}
    paths={'ai_tuner/engine/request_budget.py','ai_tuner/adapters/grid_adapter.py'}
    for row in doc['targets']:
        assert set(row['files'])==paths and row['environment']=={}
        if row['name']=='hrs':assert row['modules']==[]
        else:assert len(row['modules'])==2
    assert 'deployment/daily-dec5/activate.py' in r.BUNDLE_FILES


@pytest.mark.parametrize('change,accepted',[({},True),({'RestartCount':3},False),({'State':{'StartedAt':'changed'}},False),({'State':{'OOMKilled':True}},False)])
def test_rollback_old_runtime_accepts_recorded_restart_history_but_rejects_new_events(monkeypatch,change,accepted):
    r=load();release=object.__new__(r.Release);assert hasattr(release,'healthy_predecessor')
    before=dict(Id='a'*64,Image='sha256:'+'b'*64,RestartCount=2,
                State=dict(Running=True,OOMKilled=False,StartedAt='previous-start',Health={'Status':'healthy'}))
    now=copy.deepcopy(before)
    for key,value in change.items():
        if key=='State':now[key].update(value)
        else:now[key]=value
    monkeypatch.setattr(r,'inspect',lambda ident:now)
    if accepted:assert release.healthy_predecessor(before)['RestartCount']==2
    else:
        with pytest.raises(r.ReleaseError):release.healthy_predecessor(before)


def test_old_rollback_restart_during_health_wait_is_not_hidden(monkeypatch):
    r=load();release=object.__new__(r.Release);assert hasattr(release,'healthy_predecessor')
    before=dict(Id='a'*64,Image='sha256:'+'b'*64,RestartCount=2,
                State=dict(Running=True,OOMKilled=False,StartedAt='previous-start',Health={'Status':'starting'}))
    after=copy.deepcopy(before);after['RestartCount']=3;after['State']['Health']['Status']='healthy'
    states=iter([before,after]);monkeypatch.setattr(r,'inspect',lambda ident:next(states));monkeypatch.setattr(r.time,'sleep',lambda delay:None)
    with pytest.raises(r.ReleaseError):release.healthy_predecessor(before)


@pytest.mark.parametrize('restarts,accepted',[(2,True),(3,False)])
def test_running_predecessor_rollback_preserves_historical_restart_baseline(monkeypatch,restarts,accepted):
    import copy
    r=load();release=object.__new__(r.Release);release.source='f'*40
    old={'Id':'a'*64,'Image':'sha256:'+'b'*64,'Name':'/ai-tuner','RestartCount':2,
         'State':{'Running':True,'OOMKilled':False,'StartedAt':'previous','Health':{'Status':'healthy'}},
         'HostConfig':{'RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':0}}}
    current=copy.deepcopy(old);current['RestartCount']=restarts
    new={'Id':'c'*64,'Name':'/candidate','State':{'Running':False}}
    objects={old['Id']:current,new['Id']:new};calls=[]
    monkeypatch.setattr(r,'inspect',lambda ident:objects[ident])
    monkeypatch.setattr(r,'run',lambda *args,**kw:calls.append(args))
    row={'name':'ai-tuner','container':'ai-tuner','old_id':old['Id'],'old_image':old['Image']}
    if accepted:release.rollback(row,old,new['Id'])
    else:
        with pytest.raises(r.ReleaseError,match='runtime changed'):release.rollback(row,old,new['Id'])
    assert not any(call[:2]==('docker','start') for call in calls)


def test_stopped_predecessor_rollback_disables_restart_until_health_verified(monkeypatch):
    r=load();release=object.__new__(r.Release);release.source='f'*40
    old={'Id':'a'*64,'Image':'sha256:'+'b'*64,'Name':'/ai-tuner','RestartCount':2,
         'State':{'Running':False},'HostConfig':{'RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':0}}}
    new={'Id':'c'*64,'Name':'/candidate','State':{'Running':False}}
    objects={old['Id']:old,new['Id']:new};calls=[]
    monkeypatch.setattr(r,'inspect',lambda ident:objects[ident])
    def run(*args,**kw):
        calls.append(args)
        if args[:2]==('docker','start'):old['State']['Running']=True
    monkeypatch.setattr(r,'run',run)
    def healthy(baseline):
        calls.append(('health',baseline['Id']));return baseline
    release.healthy_predecessor=healthy
    release.rollback({'name':'ai-tuner','container':'ai-tuner','old_id':old['Id'],'old_image':old['Image']},old,new['Id'])
    assert calls.index(('docker','update','--restart=no',old['Id'])) < calls.index(('docker','start',old['Id'])) < calls.index(('health',old['Id'])) < calls.index(('docker','update','--restart=unless-stopped',old['Id']))
