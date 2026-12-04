"""Initializer uses only synthetic host, signing and database adapters."""
import json
from pathlib import Path
import pytest


def module():
    import scripts.hrs_entry_protocol_install as mod
    return mod


@pytest.mark.parametrize('orders,valid', [([],True),([dict(symbol='AAAUSDT',orderId=1,side='SELL',type='LIMIT',positionSide='BOTH',reduceOnly=True,closePosition=False)],True),([dict(symbol='AAAUSDT',algoId=2,side='SELL',orderType='STOP_MARKET',positionSide='BOTH',reduceOnly=False,closePosition=True)],True),([dict(symbol='AAAUSDT',orderId=1,side='BUY',type='LIMIT',positionSide='BOTH',reduceOnly=False)],False),([{'reduceOnly':True}],False),({'orders':[],'nextCursor':'x'},False),([dict(symbol='AAAUSDT',orderId=1,side='SELL',type='LIMIT',positionSide='BOTH',reduceOnly=1)],False)])
def test_baseline_conservative_protection_shapes(orders,valid):
    mod=module()
    if valid:mod.check_orders(orders)
    else:
        with pytest.raises(mod.InstallError):mod.check_orders(orders)


def test_signed_baseline_all_symbol_both_paths_and_no_secret_output():
    mod=module();calls=[]
    def request(url,headers):
        calls.append((url,headers))
        if url.endswith('/fapi/v1/time'):return {'serverTime':100000}
        if '/papi/v1/account?' in url:return {'accountEquity':'1'}
        return []
    client=mod.SignedBaselineClient('key-private','secret-private',request=request,monotonic=lambda:1)
    result=client.capture()
    assert result['complete'] is True and result['mode']=='portfolio_margin'
    assert any('/papi/v1/um/openOrders?' in u for u,_ in calls)
    assert any('/papi/v1/um/algo/openAlgoOrders?' in u and 'algoType=CONDITIONAL' in u for u,_ in calls)
    assert all('symbol=' not in u and 'cursor=' not in u for u,_ in calls)
    assert 'secret-private' not in json.dumps(result) and 'key-private' not in json.dumps(result)


@pytest.mark.parametrize('response',[{}, {'orders':[]}, {'accountEquity':'NaN'}])
def test_missing_mode_or_partial_cursor_response_blocks(response):
    mod=module()
    def request(url,headers):
        return {'serverTime':100000} if url.endswith('/fapi/v1/time') else response
    with pytest.raises(mod.InstallError):mod.SignedBaselineClient('key','secret',request=request).capture()


def adapters():
    mod=module()
    class Session:
        def __init__(self):self.calls=[]
        def execute(self,sql):self.calls.append(sql)
        def query_json(self,sql):
            self.calls.append(sql)
            if 'install:identity' in sql:return {'current_user':'trading_migration_admin','observed_at':'2026-12-04T00:00:00Z'}
            if 'install:existing' in sql:return []
            if 'install:audit' in sql:return {'healthy':True}
            if 'install:insert' in sql:return {'id':10,'observed_at':'2026-12-04T00:00:02Z'}
            raise AssertionError(sql)
    class Client:
        def capture(self):return dict(version='hrs_entry_installation_baseline_v2',mode='portfolio_margin',complete=True,credential_fingerprint='a'*64,start_ms=1796342400000,end_ms=1796342401000,ordinary=[],algo=[],endpoints=['/papi/v1/um/openOrders','/papi/v1/um/algo/openAlgoOrders'])
    class Host:
        def prepare(self,**kwargs):
            self.kwargs=kwargs
            return dict(account_mode='portfolio_margin',credential_fingerprint='a'*64,host_boot_id='11111111-1111-4111-8111-111111111111',daemon_epoch='b'*64,installed_at=kwargs['installed_at'],retired_predecessors=[],release_sha=kwargs['release_sha']),Client()
        def verify(self,profile):self.profile=profile
    return Session(),Host()


def test_initialization_is_privileged_prospective_fenced_and_private(tmp_path):
    import hashlib
    from strategies.hrs.entry_protocol_contract import profile_digest
    mod=module();session,host=adapters()
    result=mod.install(session,host,root=Path(__file__).resolve().parents[2],release_sha='c'*40,baseline_dir=tmp_path/'private')
    assert result['status']=='INSTALLED'
    assert session.calls[0].startswith('BEGIN') and '7183' in session.calls[2]
    assert session.calls[-1]=='COMMIT'
    assert not any('SET LOCAL ROLE entry_protocol_reviewer' in q for q in session.calls)
    files=list((tmp_path/'private').glob('*.json'));assert len(files)==1
    assert files[0].stat().st_mode & 0o777==0o600
    assert host.profile['installation_baseline_digest']==hashlib.sha256(files[0].read_bytes()).hexdigest()
    assert host.profile['profile_hash']==profile_digest(host.profile)
    assert len(host.profile['guard_files'])==11
    assert 'key-private' not in json.dumps(result)


@pytest.mark.parametrize('bad',['identity','existing','audit','runtime','partial_baseline','fingerprint'])
def test_install_blocks_without_forging_boundary(tmp_path,bad):
    mod=module();session,host=adapters()
    query=session.query_json
    def q(sql):
        if bad=='identity' and 'install:identity' in sql:return {'current_user':'entry_protocol_reviewer','observed_at':'2026-12-04T00:00:00Z'}
        if bad=='existing' and 'install:existing' in sql:return [{'id':1}]
        if bad=='audit' and 'install:audit' in sql:return {'healthy':False}
        return query(sql)
    session.query_json=q
    if bad=='runtime':host.verify=lambda profile: (_ for _ in ()).throw(ValueError('private-secret'))
    prepare=host.prepare
    def wrapped(**kwargs):
        profile,client=prepare(**kwargs)
        capture=client.capture
        def changed():
            baseline=capture()
            if bad=='partial_baseline':baseline['complete']=False
            if bad=='fingerprint':baseline['credential_fingerprint']='d'*64
            return baseline
        client.capture=changed
        return profile,client
    host.prepare=wrapped
    result=mod.install(session,host,root=Path(__file__).resolve().parents[2],release_sha='c'*40,baseline_dir=tmp_path/'private')
    assert result['status']=='BLOCKED_DATA' and 'private-secret' not in json.dumps(result)
    assert not any('install:insert' in sql for sql in session.calls)
    assert session.calls[-1]=='ROLLBACK'


@pytest.mark.parametrize('bad',[None,'missing_secret','duplicate_env','release','runtime','retired_live','pythonpath'])
def test_docker_installer_binds_deployed_source_release_private_env_and_retirement(monkeypatch,bad):
    mod=module();identity='1'*64;retired='2'*64;slot='11111111-1111-4111-8111-111111111111'
    raw=dict(Id=identity,Config=dict(Env=['BINANCE_API_KEY=key-private','BINANCE_API_SECRET=secret-private','HRS_ENTRY_PROTOCOL_SLOT='+slot,'PYTHONPATH=/app'],Cmd=['python','-m','strategies.hrs.main'],Entrypoint=None,WorkingDir='/app'))
    old=dict(Id=retired,Config=dict(Cmd=['python','-m','strategies.hrs.main'],Entrypoint=None,WorkingDir='/app'),State=dict(Running=False,FinishedAt='2026-12-03T00:00:00Z'),HostConfig=dict(RestartPolicy=dict(Name='no')))
    if bad=='missing_secret':raw['Config']['Env'].pop(1)
    if bad=='duplicate_env':raw['Config']['Env'].append('BINANCE_API_KEY=other')
    if bad=='retired_live':old['State']['Running']=True
    if bad=='pythonpath':raw['Config']['Env'][-1]='PYTHONPATH=/evil'
    def run(runner,argv):
        if argv[1]=='inspect':return json.dumps([old if argv[-1]==retired else raw])
        return 'GIT_SHA='+('d' if bad=='release' else 'c')*40+'\n'
    monkeypatch.setattr(mod,'_run',run)
    monkeypatch.setattr(mod,'host_epoch',lambda **kwargs:dict(host_boot_id=slot,daemon_epoch='b'*64))
    class Host:
        def __init__(self,**kwargs):pass
        def inspect_runtimes(self,profile,**kwargs):
            if bad=='runtime':raise ValueError('secret-private')
            assert profile['guard_files']=={'strategies/hrs/main.py':'a'*64}
            return [dict(container_id=identity,running=True,healthy=True,restart_count=0)]
    monkeypatch.setattr(mod,'DockerHost',Host)
    adapter=mod.DockerInstallation()
    if bad:
        with pytest.raises(mod.InstallError) as error:
            adapter.prepare(account_id='default',release_sha='c'*40,guard_files={'strategies/hrs/main.py':'a'*64},installed_at='2026-12-04T00:00:00Z',retired_ids=[retired])
        assert 'secret-private' not in str(error.value)
    else:
        profile,client=adapter.prepare(account_id='default',release_sha='c'*40,guard_files={'strategies/hrs/main.py':'a'*64},installed_at='2026-12-04T00:00:00Z',retired_ids=[retired])
        assert profile['pythonpath']=='/app'
        assert profile['command']==['python','-m','strategies.hrs.main']
        assert profile['retired_predecessors']==[dict(container_id=retired,finished_at='2026-12-03T00:00:00Z')]
        assert 'key-private' not in json.dumps(profile) and 'secret-private' not in json.dumps(profile)


def test_install_uses_explicit_independently_reviewed_guard_manifest(tmp_path):
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    mod=module();session,host=adapters()
    guards={name:'d'*64 for name in GUARD_FILES}
    result=mod.install(session,host,root=tmp_path/'absent-source-root',release_sha='c'*40,baseline_dir=tmp_path/'private',guard_files=guards)
    assert result['status']=='INSTALLED'
    assert host.kwargs['guard_files']==guards
    assert host.profile['guard_files']==guards


@pytest.mark.parametrize('bad',['missing','extra','short','uppercase','notdict'])
def test_install_rejects_malformed_reviewed_manifest_before_boundary_write(tmp_path,bad):
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    mod=module();session,host=adapters()
    guards={name:'d'*64 for name in GUARD_FILES}
    if bad=='missing':guards.pop(GUARD_FILES[0])
    if bad=='extra':guards['extra.py']='e'*64
    if bad=='short':guards[GUARD_FILES[0]]='x'
    if bad=='uppercase':guards[GUARD_FILES[0]]='D'*64
    if bad=='notdict':guards=[]
    result=mod.install(session,host,root=Path(__file__).resolve().parents[2],release_sha='c'*40,baseline_dir=tmp_path/'private',guard_files=guards)
    assert result['status']=='BLOCKED_DATA'
    assert not any('install:insert' in sql for sql in session.calls)


def test_explicit_manifest_does_not_replace_independent_docker_verification(tmp_path):
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    mod=module();session,host=adapters()
    host.verify=lambda profile: (_ for _ in ()).throw(ValueError('actual hash drift'))
    result=mod.install(session,host,root=tmp_path/'absent',release_sha='c'*40,baseline_dir=tmp_path/'private',guard_files={p:'d'*64 for p in GUARD_FILES})
    assert result['status']=='BLOCKED_DATA'
    assert session.calls[-1]=='ROLLBACK'


@pytest.mark.parametrize('bad',[None,'writable','symlink','duplicate','malformed'])
def test_reviewed_guard_manifest_file_rejects_uncontrolled_or_ambiguous_artifacts(tmp_path,bad):
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    mod=module();guards={name:'d'*64 for name in GUARD_FILES}
    path=tmp_path/'guards.json';path.write_text(json.dumps(guards));path.chmod(0o600)
    if bad=='writable':path.chmod(0o666)
    if bad=='symlink':
        link=tmp_path/'link.json';link.symlink_to(path);path=link
    if bad=='duplicate':path.write_text('{"x":"one","x":"two"}')
    if bad=='malformed':path.write_text('[]')
    if bad:
        with pytest.raises(mod.InstallError):mod.load_guard_manifest(path)
    else:assert mod.load_guard_manifest(path)==guards


def test_classic_baseline_is_explicit_and_authenticates_exact_mode_without_pm_fallback():
    mod=module();calls=[]
    def request(url,headers):
        calls.append(url)
        if url.endswith('/fapi/v1/time'):return {'serverTime':100000}
        if '/fapi/v1/accountConfig?' in url:return dict(canTrade=True,dualSidePosition=False,multiAssetsMargin=False)
        return []
    result=mod.SignedBaselineClient('key-private','secret-private',account_mode='classic_um',request=request,monotonic=lambda:1).capture()
    assert result['mode']=='classic_um'
    assert result['endpoints']==['/fapi/v1/openOrders','/fapi/v1/openAlgoOrders']
    assert all(url.startswith('https://fapi.binance.com/') for url in calls)
    assert any('/fapi/v1/openAlgoOrders?' in url and 'algoType=CONDITIONAL' in url for url in calls)


@pytest.mark.parametrize('config',[{},dict(canTrade=1,dualSidePosition=False,multiAssetsMargin=False),dict(canTrade=True,dualSidePosition=True,multiAssetsMargin=False),dict(canTrade=True,dualSidePosition=False,multiAssetsMargin=True)])
def test_unverified_classic_mode_never_falls_back_to_pm(config):
    mod=module();calls=[]
    def request(url,headers):
        calls.append(url)
        return {'serverTime':100000} if url.endswith('/fapi/v1/time') else config
    with pytest.raises(mod.InstallError):mod.SignedBaselineClient('key','secret',account_mode='classic_um',request=request).capture()
    assert all('papi.binance.com' not in url for url in calls)


@pytest.mark.parametrize('env',[{}, {'BINANCE_ACCOUNT_MODE':'classic'}, {'BINANCE_ACCOUNT_MODE':' PM '}, {'BINANCE_USE_PM':'false','USE_UNIFIED_ACCOUNT':'false'}, {'BINANCE_ACCOUNT_MODE':'classic','USE_UNIFIED_ACCOUNT':'true'}, {'USE_UNIFIED_ACCOUNT':'1'}])
def test_initializer_mode_parser_exactly_matches_trading_configuration(env):
    from shared.binance_account_mode import configured_pm
    mod=module()
    try:expected='portfolio_margin' if configured_pm(env) else 'classic_um'
    except ValueError:
        with pytest.raises(mod.InstallError):mod.configured_account_mode(env)
    else:assert mod.configured_account_mode(env)==expected


def test_install_classic_baseline_matches_explicit_runtime_profile(tmp_path):
    mod=module();session,host=adapters();prepare=host.prepare
    def classic(**kwargs):
        profile,client=prepare(**kwargs);profile['account_mode']='classic_um'
        capture=client.capture
        def baseline():
            result=capture();result.update(mode='classic_um',endpoints=['/fapi/v1/openOrders','/fapi/v1/openAlgoOrders'])
            return result
        client.capture=baseline
        return profile,client
    host.prepare=classic
    result=mod.install(session,host,root=Path(__file__).resolve().parents[2],release_sha='c'*40,baseline_dir=tmp_path/'private')
    assert result['status']=='INSTALLED'
    assert host.profile['account_mode']=='classic_um'
    baseline=json.loads(next((tmp_path/'private').glob('*.json')).read_text())
    assert baseline['mode']=='classic_um' and baseline['endpoints']==['/fapi/v1/openOrders','/fapi/v1/openAlgoOrders']

@pytest.mark.parametrize('change',[None,'status','running','restarts','started','finished','future_created','entrypoint','working_dir','restart_policy','command'])
def test_initializer_classifies_only_explicit_verified_never_started_ids(monkeypatch,change):
    mod=module();identity='1'*64;retired='2'*64;zero='0001-01-01T00:00:00Z';slot='11111111-1111-4111-8111-111111111111'
    raw=dict(Id=identity,Config=dict(Env=['BINANCE_API_KEY=key-private','BINANCE_API_SECRET=secret-private','HRS_ENTRY_PROTOCOL_SLOT='+slot],Cmd=['python','-m','strategies.hrs.main'],Entrypoint=None,WorkingDir='/app'))
    old=dict(Id=retired,Created='2026-12-03T00:00:00Z',RestartCount=0,Config=dict(Cmd=['python','-m','strategies.hrs.main'],Entrypoint=None,WorkingDir='/app'),State=dict(Status='created',Running=False,StartedAt=zero,FinishedAt=zero),HostConfig=dict(RestartPolicy=dict(Name='no')))
    if change=='status':old['State']['Status']='exited'
    if change=='running':old['State']['Running']=True
    if change=='restarts':old['RestartCount']=1
    if change=='started':old['State']['StartedAt']='2026-12-03T00:00:01Z'
    if change=='finished':old['State']['FinishedAt']='2026-12-03T00:00:02Z'
    if change=='future_created':old['Created']='2026-12-05T00:00:00Z'
    if change=='entrypoint':old['Config']['Entrypoint']=['evil']
    if change=='working_dir':old['Config']['WorkingDir']='/evil'
    if change=='restart_policy':old['HostConfig']['RestartPolicy']['Name']='always'
    if change=='command':old['Config']['Cmd']=['sh','-c','echo hrs']
    def run(runner,argv):return json.dumps([old if argv[-1]==retired else raw]) if argv[1]=='inspect' else 'GIT_SHA='+'c'*40+'\n'
    monkeypatch.setattr(mod,'_run',run);monkeypatch.setattr(mod,'host_epoch',lambda **kwargs:dict(host_boot_id=slot,daemon_epoch='b'*64))
    class Host:
        def __init__(self,**kwargs):pass
        def inspect_runtimes(self,profile,**kwargs):return [dict(container_id=identity,running=True,healthy=True,restart_count=0)]
    monkeypatch.setattr(mod,'DockerHost',Host)
    adapter=mod.DockerInstallation()
    if change:
        with pytest.raises(mod.InstallError):adapter.prepare(account_id='default',release_sha='c'*40,guard_files={},installed_at='2026-12-04T00:00:00Z',retired_ids=[retired])
    else:
        profile,_=adapter.prepare(account_id='default',release_sha='c'*40,guard_files={},installed_at='2026-12-04T00:00:00Z',retired_ids=[retired])
        assert profile['retired_predecessors']==[dict(container_id=retired,lifecycle='never_started',created_at=old['Created'],started_at=zero,finished_at=zero)]
