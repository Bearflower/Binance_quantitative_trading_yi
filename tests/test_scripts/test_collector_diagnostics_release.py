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
