"""Only reviewed production sources and the HRS slot may change in this release."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_protected_health_failure_keeps_gate_and_records_exact_service(tmp_path):
    from types import SimpleNamespace
    mod=load('activate')
    def reject(before,live):raise RuntimeError('health degraded')
    driver=SimpleNamespace(verify_protected=reject,protected_state=lambda row:{
        'id':row['Id'],'started_at':row['State']['StartedAt'],
        'health':row['State']['Health']['Status']})
    live={'Name':'/trading_system-grid-executor','Id':'a'*64,'State':{
        'StartedAt':'2026-12-04T00:00:00Z','Health':{'Status':'unhealthy','Log':[
            {'Start':'now','End':'later','ExitCode':1,'Output':'private diagnostic'}]}}}
    with pytest.raises(RuntimeError,match='health degraded'):
        mod.record_protected_check(driver,{'health':'healthy'},live,tmp_path)
    row=json.loads((tmp_path/'protected-health-observations.jsonl').read_text())
    assert row['name']=='trading_system-grid-executor'
    assert row['after']['health']=='unhealthy'
    assert row['probes'][0]['exit_code']==1
    assert 'private diagnostic' not in json.dumps(row)

ROOT=Path(__file__).resolve().parents[2]

def load(name):
    spec=importlib.util.spec_from_file_location('hrs_protocol_release_'+name,ROOT/'deployment/hrs-entry-protocol'/f'{name}.py')
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod


def plan():return json.loads((ROOT/'deployment/hrs-entry-protocol/plan.json').read_text())


def test_only_exact_immutable_three_production_bases_are_overlaid(tmp_path):
    mod=load('prepare');p=plan()
    mod.prepare(ROOT,tmp_path/'build',p,dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='3',GITHUB_RUN_ID='42',GITHUB_RUN_ATTEMPT='1'))
    for spec in p['services']:
        folder=tmp_path/'build'/spec['name'];docker=(folder/'Dockerfile').read_text()
        assert docker.count('FROM '+spec['base_image'])==1
        assert 'USER ' not in docker and 'pip install' not in docker
        assert set(json.loads((folder/'expected.json').read_text()))==set(spec['files'])
        for path,before in spec['files'].items():
            assert f'COPY {path} /app/{path}' in docker
            assert (f'RUN test ! -e /app/{path}' if before is None else before) in docker
            assert (folder/path).read_bytes()==(ROOT/path).read_bytes()
        assert 'DEPLOY_ID=00000301' in (folder/'VERSION').read_text()
    assert p['services'][0]['base_image'].endswith('bacd5f746af3145a26aa0eea897d39171f5f5cda4c42fc07ccd55f781cf6e675')
    assert p['services'][1]['base_image'].endswith('0dd664a220dff979b21d7e82bbb7b44f71528258021067423464cfc15abfeb7d')


@pytest.mark.parametrize('bad',['scope','hash','env','slot','container','base'])
def test_plan_rejects_scope_identity_and_environment_drift(bad):
    mod=load('prepare');p=plan();s=p['services'][0]
    if bad=='scope':s['files']['shared/binance_api.py']='a'*64
    elif bad=='hash':s['files']['strategies/hrs/main.py']='bad'
    elif bad=='env':s['runtime_env']['TRADE_ENABLED']='true'
    elif bad=='slot':s['runtime_env']['HRS_ENTRY_PROTOCOL_SLOT']='bad'
    elif bad=='container':s['container']='another-writer'
    elif bad=='base':s['base_image']='latest'
    with pytest.raises(RuntimeError):mod.validate(p)


def predecessor(name):
    return dict(Name='/'+name,Id='d'*64,Config=dict(User='1001:1001',Cmd=['python','app.py'],
        Env=['SECRET=preserved','LEVERAGE=2'],Labels={'prior':'retained'},Healthcheck={'Test':['CMD','true']}),
        HostConfig=dict(Binds=['/frozen:/config:ro'],Memory=123,RestartPolicy={'Name':'always','MaximumRetryCount':0}),
        NetworkSettings=dict(Networks={'net':dict(Aliases=['svc'],IPAMConfig=None,Links=None,DriverOpts=None)}))


@pytest.mark.parametrize('service',['hrs','ai-tuner','hrs-acceptance'])
def test_runtime_clone_preserves_user_mounts_settings_and_only_adds_hrs_slot(service):
    mod=load('activate');p=plan();s=next(x for x in p['services'] if x['name']==service)
    old=predecessor(s['container']);original=copy.deepcopy(old)
    body=mod.candidate_body(old,'sha256:'+'b'*64,'a'*40,s)
    assert old==original
    assert body['User']=='1001:1001' and body['Healthcheck']==old['Config']['Healthcheck']
    assert body['HostConfig']['Binds']==old['HostConfig']['Binds']
    assert body['HostConfig']['Memory']==123
    assert body['HostConfig']['RestartPolicy']=={'Name':'no','MaximumRetryCount':0}
    env=dict(x.split('=',1) for x in body['Env'])
    assert env['SECRET']=='preserved' and env['LEVERAGE']=='2'
    assert body['Labels']['prior']=='retained'
    if service=='hrs':assert env['HRS_ENTRY_PROTOCOL_SLOT']==s['runtime_env']['HRS_ENTRY_PROTOCOL_SLOT']
    else:assert env=={'SECRET':'preserved','LEVERAGE':'2'}


def test_mount_hiding_new_guard_is_blocked():
    mod=load('activate');s=plan()['services'][0];old=predecessor(s['container'])
    old['HostConfig']['Binds']=['/old:/app/strategies/hrs:ro']
    with pytest.raises(RuntimeError,match='hidden'):
        mod.candidate_body(old,'sha256:'+'b'*64,'a'*40,s)


@pytest.mark.parametrize('has_proof',[False,True])
def test_queue_only_retries_empty_pre_activation_lock_attempt(tmp_path,monkeypatch,has_proof):
    mod=load('activate');state=tmp_path/'release';calls=[]
    def activate():
        calls.append(1);state.mkdir()
        if len(calls)==1:
            if has_proof:(state/'protected.json').write_text('{}')
            raise BlockingIOError('busy')
        return 'done'
    monkeypatch.setattr(mod.time,'sleep',lambda _:None)
    if has_proof:
        with pytest.raises(BlockingIOError):mod.activate_when_available(activate,state,timeout=1)
        assert len(calls)==1
    else:assert mod.activate_when_available(activate,state,timeout=1)=='done' and len(calls)==2


def test_driver_configuration_retains_stopped_archive_proof_and_pins_container():
    mod=load('activate');driver=mod.configure_driver()
    assert driver.PLAN_RELATIVE=='deployment/hrs-entry-protocol/plan.json'
    assert driver.STATE_PREFIX=='hrs-entry-protocol-'
    import inspect
    text=inspect.getsource(driver.stopped_sources)
    assert 'response.status==404' in text and "result[path]=None" in text
    assert 'docker\',\'run' not in text


def test_stopped_predecessor_uses_archives_for_existing_and_absence_without_start(monkeypatch):
    import io
    import tarfile
    mod=load('activate');driver=mod.configure_driver();requests=[]
    data=b'old production source'
    archive=io.BytesIO()
    with tarfile.open(fileobj=archive,mode='w') as tar:
        info=tarfile.TarInfo('old.py');info.size=len(data);tar.addfile(info,io.BytesIO(data))
    class Connection:
        def __init__(self,*args,**kwargs):pass
        def request(self,method,path):requests.append((method,path))
        def getresponse(self):
            missing='new.py' in requests[-1][1]
            return SimpleNamespace(status=404 if missing else 200,read=lambda _:b'' if missing else archive.getvalue())
        def close(self):pass
    monkeypatch.setattr(driver,'DockerConnection',Connection)
    monkeypatch.setattr(driver,'run',lambda *args,**kwargs:pytest.fail('must never launch old writer'))
    assert driver.stopped_sources('retained',['old.py','new.py'])=={'old.py':hashlib.sha256(data).hexdigest(),'new.py':None}
    assert len(requests)==2 and all(method=='GET' and '/archive?path=' in url for method,url in requests)


def test_uid_repair_bases_pin_deployed_sources_independently_of_candidate_edits():
    deployed={'ai-tuner': {'ai_tuner/allocation/activity_evidence.py': '8ea89d6a570d6ddd97a88510e5f03aba2c430e2cf5b42c2bd768e60701f985a4',
              'ai_tuner/allocation/entry_protocol.py': '13f86dc28b61fdee15f87fbd3a46067ec86dcd78e9808febe4f1c3d1d387de05',
              'strategies/hrs/entry_protocol_contract.py': '288bdd496af666e8f7c179b9f6cc483f8e413f821f247c303235cf019e021cba'},
 'hrs': {'ai_tuner/allocation/activity_evidence.py': '8ea89d6a570d6ddd97a88510e5f03aba2c430e2cf5b42c2bd768e60701f985a4',
         'ai_tuner/allocation/entry_protocol.py': '13f86dc28b61fdee15f87fbd3a46067ec86dcd78e9808febe4f1c3d1d387de05',
         'shared/binance_api.py': 'b0e075ca586e9f55ea06536ec1f09691bf5eea7c07d4963459671893cedb9421',
         'shared/entry_risk_policy.py': '37ac36fe8fd78cd64fdcc8077a7acd6b4020b9dfb780527c904ff8090d4e3c23',
         'shared/order_submission_authorization.py': '8746b9d74fb5bec3538b2a8730b008d757895fa3fc115ce0c32fd13330050dad',
         'strategies/hrs/acceptance_report.py': 'a19e3e526d224be7d3f6fbdb98c4bb14e41fdea4f8b5aa1d1c258ed72c64967b',
         'strategies/hrs/accepted_live_gap.py': '4624ac88fadc4fd262476f000292d24a43c63b0cd54f23f03557d9dfaf145e53',
         'strategies/hrs/api_client.py': '9719489295ff9e6ece12cdf0e35dbdd012a161f9831ebadc6acf6f354c272382',
         'strategies/hrs/decision_capture.py': '7f7fec668f6e97a080a3f713b3f21347e933402712f9bfa0d053329c793c0919',
         'strategies/hrs/entry_capture.py': '37f62b2159d57d7f96d9b7f9d3965f1273ec547e59b67088a4a9e686337fcb58',
         'strategies/hrs/entry_protocol_contract.py': '9dd655150c0934e0cb65093b69878daba1874745f08a018cd02afedb49c12b38',
         'strategies/hrs/entry_protocol_runtime.py': '105f3e32cb13a81127a927952410aae75e3234dc04a74d70c48e5c229f6330bd',
         'strategies/hrs/equity_evidence.py': '830ebc01ed0c9b43a5ff46d3a45e495611d8c6716b9accacec85173a0e366017',
         'strategies/hrs/equity_history_gap.py': '480f01519348773bff444749a66ad243d4344a52209629a0b51c939091335ef9',
         'strategies/hrs/equity_service.py': 'c5febbe37659c5d227af5cf256fef2235d6946f6c5110d233b5e126a402e3ca7',
         'strategies/hrs/executor.py': '985337a28b7d36aafc382ab34f9b9e5c8e6d2e11b380957f817d2ed8cae685fc',
         'strategies/hrs/historical_read_budget.py': 'a62ade5b8f2af89fbefc9cbeb9888137b45579660997ba8164334af2871dbd54',
         'strategies/hrs/main.py': 'db0b979610297d2e6fadbb0aafd70990f4621b83de4d21862c72f237132c4078',
         'strategies/hrs/strategy.py': '1a8ef89a79b30d71c41add4f75d1d82a505720d008d77754add302089285f4cb'},
 'hrs-acceptance': {'strategies/hrs/acceptance_report.py': 'a19e3e526d224be7d3f6fbdb98c4bb14e41fdea4f8b5aa1d1c258ed72c64967b',
                    'strategies/hrs/accepted_live_gap.py': '543839673a25a8f00a3f5c4d2f2e7f66eba71f32c28c020d73239961413013df',
                    'strategies/hrs/equity_evidence.py': '830ebc01ed0c9b43a5ff46d3a45e495611d8c6716b9accacec85173a0e366017',
                    'strategies/hrs/equity_history_gap.py': '4619a1fe71be2628248995ddc38b473debaadbda0e310e3c50cbdf8742b30b4e'}}
    ids={'ai-tuner': 'ce65d482712af2c880974184e942e88b94535810b3015bebb03cb35738d16cb7',
 'hrs': '373c9b984dc8efbcf8d33f82b30731c317e11fc5dcfa4416e9c73890d483faf8',
 'hrs-acceptance': 'a20eb21d013d945432cd0c07b08cc81327cb370bee63245f7c6b2c641fc7b85f'}
    for spec in plan()["services"]:
        assert spec["container_id"]==ids[spec["name"]]
        for path,before in spec["files"].items():
            assert before==deployed[spec["name"]][path]


def test_slot_cannot_replace_unexpected_existing_runtime_identity():
    mod=load('activate');s=plan()['services'][0];old=predecessor(s['container'])
    old['Config']['Env'].append('HRS_ENTRY_PROTOCOL_SLOT=11111111-1111-4111-8111-111111111111')
    with pytest.raises(RuntimeError,match='slot'):
        mod.candidate_body(old,'sha256:'+'b'*64,'a'*40,s)


@pytest.mark.parametrize('field',['service','base','revision','created'])
def test_candidate_metadata_requires_this_service_base_and_ci_revision(field):
    mod=load('activate');s=plan()['services'][0]
    meta={'Created':'2026-12-04T00:00:00Z','Config':{'Labels':{
        'codex.hrs_entry_protocol.service':'hrs','codex.hrs_entry_protocol.base_image':s['base_image'],
        'org.opencontainers.image.revision':'a'*40}}}
    key={'service':'codex.hrs_entry_protocol.service','base':'codex.hrs_entry_protocol.base_image','revision':'org.opencontainers.image.revision'}
    if field=='created':meta['Created']=''
    else:meta['Config']['Labels'][key[field]]='wrong'
    with pytest.raises(RuntimeError,match='metadata'):mod.validate_candidate_metadata(meta,s,'a'*40)


def test_guard_manifest_is_exact_installed_eleven_files_preserving_base_shared_client(tmp_path):
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    mod=load('prepare');p=plan()
    mod.prepare(ROOT,tmp_path/'build',p,dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='3',GITHUB_RUN_ID='42',GITHUB_RUN_ATTEMPT='1'))
    folder=tmp_path/'build'/'hrs'
    guard=json.loads((folder/'guard-files.json').read_text())
    assert set(guard)==set(GUARD_FILES) and len(guard)==11
    unchanged=p['untouched_guard_files']
    assert len(unchanged)==5
    for path,digest in unchanged.items():
        assert guard[path]==digest
        docker=(folder/'Dockerfile').read_text()
        assert digest in docker and 'sha256sum /app/'+path in docker
        assert 'COPY '+path+' ' not in docker
        assert not (folder/path).exists()
    assert guard['shared/binance_api.py']=='b0e075ca586e9f55ea06536ec1f09691bf5eea7c07d4963459671893cedb9421'
    assert guard['shared/binance_api.py']!=hashlib.sha256((ROOT/'shared/binance_api.py').read_bytes()).hexdigest()
    for path in set(GUARD_FILES)-set(unchanged):
        assert guard[path]==hashlib.sha256((ROOT/path).read_bytes()).hexdigest()
    assert not (tmp_path/'build'/'ai-tuner'/'guard-files.json').exists()


@pytest.mark.parametrize('bad',['missing','extra','invalid'])
def test_guard_base_manifest_must_pin_exact_unchanged_paths(bad):
    mod=load('prepare');p=plan();pins=p['untouched_guard_files']
    if bad=='missing':pins.pop('shared/binance_api.py')
    elif bad=='extra':pins['shared/other.py']='a'*64
    else:pins['shared/binance_api.py']=None
    with pytest.raises(RuntimeError,match='guard'):mod.validate(p)


def test_predecessor_unchanged_guard_drift_blocks_activation(monkeypatch):
    mod=load('activate');driver=mod.configure_driver();p=plan();spec=p['services'][0]
    old={'Id':spec['container_id'],'Image':'sha256:'+'e'*64,'State':{'Running':True}}
    monkeypatch.setattr(driver,'run',lambda *a,**k:json.dumps([{'Id':old['Image'],'RepoDigests':[spec['base_image']]}]))
    observed=dict(p['untouched_guard_files']);observed['shared/binance_api.py']='a'*64
    monkeypatch.setattr(driver,'sources',lambda *args:observed)
    with pytest.raises(RuntimeError,match='guard'):driver.verify_predecessor(old,spec)


@pytest.mark.parametrize('service',['hrs','ai-tuner','hrs-acceptance'])
def test_docker_inherited_reviewed_image_labels_match_strict_expected_clone(service):
    from scripts.deploy_full_regression import ReleaseError
    mod=load('activate');driver=mod.configure_driver()
    spec=next(s for s in plan()['services'] if s['name']==service)
    old=predecessor(spec['container'])
    body=mod.candidate_body(old,'sha256:'+'b'*64,'a'*40,spec)
    # Docker merges image LABEL values into explicit container Config.Labels.
    image_labels={'codex.hrs_entry_protocol.service':service,
                  'codex.hrs_entry_protocol.base_image':spec['base_image']}
    actual_config={k:copy.deepcopy(v) for k,v in body.items() if k not in ('HostConfig','NetworkingConfig')}
    actual_config['Labels']={**image_labels,**actual_config['Labels']}
    staged=dict(Config=actual_config,HostConfig=copy.deepcopy(body['HostConfig']),
                NetworkSettings=copy.deepcopy(old['NetworkSettings']))
    driver.validate_runtime(staged,body)
    assert body['Labels']['prior']=='retained'
    for key,value in image_labels.items():assert body['Labels'][key]==value
    # Exact comparison must still reject an unexpected inherited image label.
    staged['Config']['Labels']['unreviewed.image.label']='drift'
    with pytest.raises(ReleaseError,match='configuration differs'):
        driver.validate_runtime(staged,body)



def test_consumer_contract_patch_never_changes_approved_hrs_guard_profile(tmp_path):
    import shutil
    mod=load('prepare');p=plan();contract='strategies/hrs/entry_protocol_contract.py'
    root=tmp_path/'candidate'
    for path in set().union(*(s['files'] for s in p['services'])):
        target=root/path;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/path,target)
    patched=(root/contract).read_bytes()+b'\n# equivalent Python 3.10 parsing correction\n'
    (root/contract).write_bytes(patched)
    mod.prepare(root,tmp_path/'build',p,dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='3',GITHUB_RUN_ID='42',GITHUB_RUN_ATTEMPT='1'))
    hrs=tmp_path/'build'/'hrs';ai=tmp_path/'build'/'ai-tuner'
    assert contract not in p['services'][0]['files']
    assert not (hrs/contract).exists()
    assert 'COPY '+contract+' ' not in (hrs/'Dockerfile').read_text()
    old='9dd655150c0934e0cb65093b69878daba1874745f08a018cd02afedb49c12b38'
    assert p['untouched_guard_files'][contract]==old
    assert old in (hrs/'Dockerfile').read_text()
    guards=json.loads((hrs/'guard-files.json').read_text())
    assert len(guards)==11 and guards[contract]==old
    assert (ai/contract).read_bytes()==patched
    assert 'COPY '+contract+' /app/'+contract in (ai/'Dockerfile').read_text()
    assert json.loads((ai/'expected.json').read_text())[contract]==hashlib.sha256(patched).hexdigest()


def test_acceptance_observer_overlay_is_explicit_and_readonly_runtime_unchanged(tmp_path):
    mod=load('prepare');p=plan()
    assert set(mod.SERVICES)=={'hrs','ai-tuner','hrs-acceptance'}
    observer=next(s for s in p['services'] if s['name']=='hrs-acceptance')
    assert set(observer['files'])=={'strategies/hrs/acceptance_report.py'}
    assert observer['runtime_env']=={}
    old=predecessor(observer['container'])
    old['HostConfig'].update(ReadonlyRootfs=True,Memory=268435456)
    old['Config']['Cmd']=['python','-m','strategies.hrs.acceptance_report','--interval','900']
    body=load('activate').candidate_body(old,'sha256:'+'b'*64,'a'*40,observer)
    assert body['HostConfig']['ReadonlyRootfs'] is True
    assert body['HostConfig']['Memory']==268435456
    assert body['Cmd']==old['Config']['Cmd']
    assert body['Env']==old['Config']['Env']


def test_generic_driver_has_explicit_image_mapping_without_changing_default_cli():
    import inspect
    mod=load('activate').configure_driver()
    assert 'images' in inspect.signature(mod.main).parameters


def test_explicit_image_mapping_requires_all_and_only_reviewed_plan_services():
    mod=load('activate').configure_driver()
    pair={'services':[{'name':'hrs'},{'name':'ai-tuner'}]}
    assert mod.release_images(pair,'ai','hrs')=={'hrs':'hrs','ai-tuner':'ai'}
    triple={'services':pair['services']+[{'name':'hrs-acceptance'}]}
    supplied={'hrs':'hrs','ai-tuner':'ai','hrs-acceptance':'observer'}
    assert mod.release_images(triple,'ai','hrs',supplied)==supplied
    for bad in ({'hrs':'hrs'},dict(supplied,unreviewed='bad')):
        with pytest.raises(RuntimeError):mod.release_images(triple,'ai','hrs',bad)
    with pytest.raises(RuntimeError):mod.release_images(triple,'ai','hrs')


def test_observer_acceptance_requires_a_new_coherent_report_not_old_health_file():
    from datetime import datetime, timezone
    mod=load('activate');started='2026-12-05T10:00:00.123456789Z'
    good={'generated_at':'2026-12-05T10:00:01+00:00','database_snapshot_coherent':True,'status':'PENDING'}
    assert mod.observer_report_ready(good,started)
    for change in ({'generated_at':'2026-12-05T09:59:59Z'},
                   {'database_snapshot_coherent':False}, {'source_error_type':'ValueError'},
                   {'status':'UNKNOWN'}):
        assert not mod.observer_report_ready(dict(good,**change),started)
