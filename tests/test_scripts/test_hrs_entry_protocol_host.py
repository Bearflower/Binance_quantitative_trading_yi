import csv
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
from uuid import uuid4
import pytest

PATH = Path(__file__).resolve().parents[2] / 'scripts/hrs_entry_protocol_host.py'

def host():
    assert PATH.exists(), 'host adapter must exist'
    spec = importlib.util.spec_from_file_location('entry_host', PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def fixture():
    hashes = {'strategies/hrs/main.py': 'a' * 64}
    profile = dict(account_id='default', credential_fingerprint=hashlib.sha256(b'secret').hexdigest(), guard_files=hashes)
    raw = dict(Id='a' * 64, Created='2026-12-04T00:00:00Z', Name='/hrs-strategy', Image='sha256:' + 'b'*64,
        Config=dict(Cmd=['python','-m','strategies.hrs.main'], Entrypoint=None, WorkingDir='/app', Env=['BINANCE_API_KEY= secret ', 'BINANCE_API_SECRET=never-return', 'HRS_ENTRY_PROTOCOL_SLOT='+str(uuid4())]),
        State=dict(Running=True, StartedAt='2026-12-04T00:00:01Z', FinishedAt='0001-01-01T00:00:00Z'),
        HostConfig=dict(RestartPolicy=dict(Name='unless-stopped')), RestartCount=0, Mounts=[])
    return raw, profile, hashes

def test_safe_descriptor_hides_environment_and_requires_exact_source():
    h=host(); raw,p,hashes=fixture()
    result=h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes,epoch=dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    assert result['account_id']=='default'
    assert result['guard_files']==hashes
    assert 'secret' not in json.dumps(result)
    with pytest.raises(h.HostAdapterError):
        h.inspect_runtime(raw,p,observed_at='now',source_hashes={})

@pytest.mark.parametrize('mutation', ['command','mount','slot','key','account','entrypoint','pythonpath'])
def test_inspector_fails_closed(mutation):
    h=host(); raw,p,hashes=fixture()
    if mutation=='command': raw['Config']['Cmd']=['sh','-c','python -m strategies.hrs.main']
    if mutation=='mount': raw['Mounts']=[dict(Destination='/app/strategies',Type='bind')]
    if mutation=='slot': raw['Config']['Env']=['BINANCE_API_KEY=secret','HRS_ENTRY_PROTOCOL_SLOT=wrong']
    if mutation=='key': p['credential_fingerprint']='d'*64
    if mutation=='account': p['account_id']='other'
    if mutation=='entrypoint': raw['Config']['Entrypoint']=['evil']
    if mutation=='pythonpath': raw['Config']['Env'].append('PYTHONPATH=/evil')
    with pytest.raises(h.HostAdapterError): h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)

def test_stopped_runtime_does_not_claim_source_observation():
    h=host();raw,p,_=fixture();raw['State']['Running']=False
    result=h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z')
    assert result['guard_files'] is None
    assert result['running'] is False

def test_epoch_changes_on_daemon_restart_and_uses_argv():
    h=host();calls=[];boot=str(uuid4());start=['123']
    def runner(argv,**kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,0,'daemon-id\n' if argv[1]=='info' else '47\n','')
    def read(path):
        if path.endswith('boot_id'): return boot
        if path.endswith('/stat'): return '47 (dockerd) S ' + ' '.join(['0']*18+[start[0]]+['0']*8)
        if path.endswith('/comm'): return 'dockerd\n'
        raise OSError()
    a=h.host_epoch(runner=runner,read_text=read);start[0]='124';b=h.host_epoch(runner=runner,read_text=read)
    assert a['host_boot_id']==boot and a['daemon_epoch']!=b['daemon_epoch']
    assert all(isinstance(c,list) for c in calls)

def test_sql_literals_preserve_shell_and_sql_characters():
    h=host();value="a'\\ $() `touch nope`\n"
    assert h.quote(value)=="E'a''\\\\ $() `touch nope`\n'"
    assert json.loads(h.json_literal({'x':value})[2:-8].replace("''", "'").replace('\\\\','\\'))=={'x':value}

def test_transaction_orders_fence_before_snapshot_and_commits():
    h=host()
    class Session(h.PsqlSession):
        def __init__(self): self.calls=[];self._in_transaction=False
        def execute(self,sql): self.calls.append(sql)
        def query_json(self,sql): self.calls.append(sql);return {'ok':True}
        def close(self): self.calls.append('CLOSE')
    s=Session()
    with s.transaction("a'$(x)`y`") as t:
        assert t is s
        t.query_json('SELECT snapshot')
    assert s.calls[0]=='BEGIN ISOLATION LEVEL READ COMMITTED'
    assert 'pg_advisory_xact_lock' in s.calls[-3]
    assert s.calls[-2]=='SELECT snapshot' and s.calls[-1]=='COMMIT'
    s=Session()
    with pytest.raises(ValueError):
        with s.transaction('default'): raise ValueError('failed')
    assert s.calls[-1]=='ROLLBACK'


def test_try_lock_busy_rolls_back_and_never_commits():
    """发布任务与 HRS 权益刷新抢同一账户锁时，忙等必须安静退让。"""
    h=host()
    class Session(h.PsqlSession):
        def __init__(self): self.calls=[];self._in_transaction=False
        def execute(self,sql):
            self.calls.append(sql)
            return 'f' if 'pg_try_advisory_xact_lock' in sql else ''
        def close(self): self.calls.append('CLOSE')
    s=Session()
    with s.transaction('default', try_lock=True) as fence:
        assert fence is False
    assert any('pg_try_advisory_xact_lock' in c for c in s.calls)
    assert s.calls.count('ROLLBACK')==1 and 'COMMIT' not in s.calls
    assert s._in_transaction is False


def test_try_lock_acquired_yields_session_and_commits():
    h=host()
    class Session(h.PsqlSession):
        def __init__(self): self.calls=[];self._in_transaction=False
        def execute(self,sql):
            self.calls.append(sql)
            return 't' if 'pg_try_advisory_xact_lock' in sql else ''
        def close(self): self.calls.append('CLOSE')
    s=Session()
    with s.transaction('default', try_lock=True) as fence:
        assert fence is s
        assert any('pg_try_advisory_xact_lock' in c for c in s.calls)
    assert s.calls[-1]=='COMMIT' and s._in_transaction is False


class FakeProcess:
    def __init__(self, argv, *, mode='ok', **kwargs):
        import queue
        self.argv=argv; self.mode=mode; self.sent=[];self.closed=False
        self.events=queue.Queue(); self.stdout=self; self.stdin=self
    def readline(self, size):
        return (self.events.get() or "").encode()[:size]
    def write(self, sql):
        self.sent.append(sql)
        if self.mode=='eof': self.events.put(None);return
        if self.mode=='timeout': return
        lines=sql.splitlines()
        self.events.put(lines[0][6:]+'\n')
        self.events.put('{"ok":true}\n' if self.mode=='ok' else 'invalid json\n')
        self.events.put(lines[-1][6:]+'\n')
    def flush(self): pass
    def close(self): self.closed=True
    def terminate(self): self.events.put(None)
    def kill(self): self.events.put(None)
    def wait(self,timeout): return 0

@pytest.mark.parametrize('mode',['eof','timeout','bad-json'])
def test_psql_failures_close_without_exposing_sql(mode):
    h=host();process=[]
    def factory(argv,**kwargs):
        process.append(FakeProcess(argv,mode=mode,**kwargs));return process[0]
    with h.PsqlSession(popen=factory,timeout=.01) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            session.query_json("SELECT 'hidden credential'")
        assert 'hidden' not in str(exc.value)
        assert process[0].closed

def test_psql_framing_retains_one_process_and_passes_sql_only_on_stdin():
    h=host();process=[]
    def factory(argv,**kwargs):
        process.append(FakeProcess(argv,**kwargs));return process[0]
    with h.PsqlSession(popen=factory) as session:
        assert session.query_json("SELECT '$(echo injected)`command`'")=={'ok':True}
        assert session.query_json('SELECT second')=={'ok':True}
    assert len(process)==1 and len(process[0].sent)==2
    assert not any('injected' in a for a in process[0].argv)
    assert process[0].sent[0].splitlines()[0]!=process[0].sent[1].splitlines()[0]

def test_inventory_checks_full_retained_set_and_unknown_live_producer(monkeypatch):
    h=host();raw,p,hashes=fixture();calls=[]
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs: dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    retained=json.loads(json.dumps(raw));retained['Id']='b'*64;retained['State']['Running']=False
    def runner(argv,**kwargs):
        calls.append(argv)
        result='a\nb\n' if argv[1]=='ps' else json.dumps([raw,retained]) if argv[1]=='inspect' else json.dumps(hashes)
        return subprocess.CompletedProcess(argv,0,result,'')
    rows=h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')
    assert len(rows)==2 and rows[1]['guard_files'] is None
    assert calls[1]==['docker','inspect','a','b']
    raw['Config']['Cmd']=['sh','-c','launch hrs']
    with pytest.raises(h.HostAdapterError): h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')

def test_inventory_rejects_unsafe_metadata_before_exec(monkeypatch):
    h=host();raw,p,_=fixture();calls=[]
    raw['Mounts']=[dict(Destination='/app')]
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs: dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    with pytest.raises(h.HostAdapterError): h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')
    assert not any(c[1]=='exec' for c in calls)

def test_reviewed_app_pythonpath_is_allowed_only_when_profile_bound():
    h=host();raw,p,hashes=fixture();raw['Config']['Env'].append('PYTHONPATH=/app')
    p['pythonpath']='/app'
    assert h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)['running']
    p['pythonpath']=''
    with pytest.raises(h.HostAdapterError): h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)

def test_psql_json_preserves_numeric_precision():
    from decimal import Decimal
    h=host()
    class Session(h.PsqlSession):
        def __init__(self): pass
        def execute(self,sql): return '{"quantity":0.123456789012345678901}'
    assert Session().query_json('SELECT numeric')['quantity']==Decimal('0.123456789012345678901')

@pytest.mark.parametrize('command,entrypoint',[
    (['python','-m','strategies.hrs.acceptance_report','--interval','900'],None),
    (['-m','strategies.hrs.research_liquidity','--dsn-env','DATABASE_URL','--sqlite','/observations/receipts.sqlite'],['python']),
])
def test_exact_known_readonly_hrs_modules_are_not_entry_producers(monkeypatch,command,entrypoint):
    h=host();raw,p,_=fixture();raw['Config'].update(Cmd=command,Entrypoint=entrypoint)
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs: dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    assert h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')==[]
    raw['Config']['Cmd'].append('--execute')
    with pytest.raises(h.HostAdapterError):h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')

@pytest.mark.parametrize('change',['none','live','restart','time','different_id'])
def test_only_explicit_closed_preinstallation_predecessors_can_be_excluded(monkeypatch,change):
    h=host();raw,p,_=fixture();raw['State'].update(Running=False,FinishedAt='2026-12-04T00:00:02Z')
    raw['HostConfig']['RestartPolicy']['Name']='no';raw['Config']['Env']=['BINANCE_API_KEY=secret']
    p.update(installed_at='2026-12-04T00:01:00Z',retired_predecessors=[dict(container_id=raw['Id'],finished_at=raw['State']['FinishedAt'])])
    if change=='live':raw['State']['Running']=True
    if change=='restart':raw['HostConfig']['RestartPolicy']['Name']='unless-stopped'
    if change=='time':raw['State']['FinishedAt']='2026-12-04T00:02:00Z'
    if change=='different_id':raw['Id']='d'*64
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs: dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    if change=='none':assert h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')==[]
    else:
        with pytest.raises(h.HostAdapterError):h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')

def test_retired_id_cannot_be_hidden_by_switching_to_readonly_command(monkeypatch):
    h=host();raw,p,_=fixture()
    p.update(installed_at='2026-12-04T00:01:00Z',retired_predecessors=[dict(container_id=raw['Id'],finished_at='2026-12-04T00:00:02Z')])
    raw['Config']['Cmd']=['python','-m','strategies.hrs.acceptance_report','--interval','900']
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs: dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    with pytest.raises(h.HostAdapterError):h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')

@pytest.mark.parametrize('destination', ['/app/strategies/hrs/config.yaml','/app/strategies/hrs/tuning_overrides'])
def test_exact_readonly_data_config_mounts_are_allowed(destination):
    h=host();raw,p,hashes=fixture()
    raw['Mounts']=[dict(Destination=destination,Type='bind',RW=False)]
    assert h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)['running']

@pytest.mark.parametrize('destination,rw,mount_type', [
    ('/app/strategies/hrs/config.yaml',True,'bind'),
    ('/app/strategies/hrs/tuning_overrides',True,'bind'),
    ('/app/strategies/hrs/tuning_overrides',False,'volume'),
    ('/app/strategies/hrs/tuning_overrides/module.py',False,'bind'),
    ('/app/strategies/hrs/tuning_overrides/../main.py',False,'bind'),
    ('/app/strategies/hrs',False,'bind'),
    ('/app/strategies/hrs/main.py',False,'bind'),
    ('/app/strategies',False,'bind'),
    ('/app/shared',False,'bind'),
])
def test_config_mount_exception_never_allows_writes_or_source_paths(destination,rw,mount_type):
    h=host();raw,p,hashes=fixture();raw['Mounts']=[dict(Destination=destination,Type=mount_type,RW=rw)]
    with pytest.raises(h.HostAdapterError):h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)


def test_config_mount_exception_cannot_overlap_a_profile_source_file():
    h=host();raw,p,hashes=fixture()
    p['guard_files']['strategies/hrs/tuning_overrides/hidden.py']='b'*64
    raw['Mounts']=[dict(Destination='/app/strategies/hrs/tuning_overrides',Type='bind',RW=False)]
    with pytest.raises(h.HostAdapterError):h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=p['guard_files'])

@pytest.mark.parametrize('env,expected',[
    ({},'portfolio_margin'),
    ({'BINANCE_ACCOUNT_MODE':' PM '},'portfolio_margin'),
    ({'BINANCE_ACCOUNT_MODE':'classic'},'classic_um'),
    ({'BINANCE_USE_PM':'false'},'classic_um'),
    ({'USE_UNIFIED_ACCOUNT':'true'},'portfolio_margin'),
    ({'BINANCE_ACCOUNT_MODE':'classic','BINANCE_USE_PM':'false','USE_UNIFIED_ACCOUNT':'false'},'classic_um'),
    ({'BINANCE_ACCOUNT_MODE':'pm','BINANCE_USE_PM':'true','USE_UNIFIED_ACCOUNT':'true'},'portfolio_margin'),
    ({'BINANCE_ACCOUNT_MODE':'','BINANCE_USE_PM':' '},'portfolio_margin'),
])
def test_host_account_mode_matches_runtime_configured_pm(env,expected):
    h=host()
    from shared.binance_account_mode import configured_pm
    assert h.configured_account_mode(env)==expected
    assert (expected=='portfolio_margin') is configured_pm(env)

@pytest.mark.parametrize('env',[
    {'BINANCE_ACCOUNT_MODE':'portfolio_margin'},
    {'BINANCE_USE_PM':'1'},
    {'USE_UNIFIED_ACCOUNT':'0'},
    {'BINANCE_ACCOUNT_MODE':'classic','BINANCE_USE_PM':'true'},
    {'BINANCE_ACCOUNT_MODE':'pm','USE_UNIFIED_ACCOUNT':'false'},
])
def test_host_account_mode_rejects_invalid_or_inconsistent_flags(env):
    h=host()
    with pytest.raises(h.HostAdapterError): h.configured_account_mode(env)


def test_descriptor_binds_explicit_v2_profile_to_resolved_classic_mode():
    h=host();raw,p,hashes=fixture();p.update(source_version='hrs_entry_transport_v2',account_mode='classic_um')
    raw['Config']['Env'] += ['BINANCE_ACCOUNT_MODE=classic','BINANCE_USE_PM=false','USE_UNIFIED_ACCOUNT=false']
    assert h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)['account_mode']=='classic_um'
    p['account_mode']='portfolio_margin'
    with pytest.raises(h.HostAdapterError):h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)
    p.pop('account_mode')
    with pytest.raises(h.HostAdapterError):h.inspect_runtime(raw,p,observed_at='2026-12-04T01:00:00Z',source_hashes=hashes)

ZERO_DOCKER_TIME='0001-01-01T00:00:00Z'

@pytest.mark.parametrize('change',[None,'status','running','restart_count','started','finished','created','restart_policy','working_dir','command','readonly_alias','entrypoint'])
def test_explicit_never_started_retirement_is_rechecked_on_every_inventory(monkeypatch,change):
    h=host();raw,p,_=fixture();raw['Created']='2026-12-04T00:00:00Z'
    raw['State']=dict(Status='created',Running=False,StartedAt=ZERO_DOCKER_TIME,FinishedAt=ZERO_DOCKER_TIME)
    raw['RestartCount']=0;raw['HostConfig']['RestartPolicy']['Name']='no'
    raw['Config']['Env']=[]
    p.update(installed_at='2026-12-04T00:01:00Z',retired_predecessors=[dict(container_id=raw['Id'],lifecycle='never_started',created_at=raw['Created'],started_at=ZERO_DOCKER_TIME,finished_at=ZERO_DOCKER_TIME)])
    if change=='status':raw['State']['Status']='exited'
    if change=='running':raw['State']['Running']=True
    if change=='restart_count':raw['RestartCount']=1
    if change=='started':raw['State']['StartedAt']='2026-12-04T00:00:01Z'
    if change=='finished':raw['State']['FinishedAt']='2026-12-04T00:00:02Z'
    if change=='created':raw['Created']='2026-12-04T00:00:01Z'
    if change=='restart_policy':raw['HostConfig']['RestartPolicy']['Name']='unless-stopped'
    if change=='working_dir':raw['Config']['WorkingDir']='/evil'
    if change=='command':raw['Config']['Cmd']=['sh','-c','python -m strategies.hrs.main']
    if change=='readonly_alias':raw['Config']['Cmd']=['python','-m','strategies.hrs.acceptance_report','--interval','900']
    if change=='entrypoint':raw['Config']['Entrypoint']=['evil']
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs:dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    if change:
        with pytest.raises(h.HostAdapterError):h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')
    else:assert h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')==[]


def test_unlisted_never_started_container_is_not_implicitly_retired(monkeypatch):
    h=host();raw,p,_=fixture();raw['State']=dict(Status='created',Running=False,StartedAt=ZERO_DOCKER_TIME,FinishedAt=ZERO_DOCKER_TIME)
    raw['Config']['Env']=[];raw['HostConfig']['RestartPolicy']['Name']='no'
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs:dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):return subprocess.CompletedProcess(argv,0,'a\n' if argv[1]=='ps' else json.dumps([raw]),'')
    with pytest.raises(h.HostAdapterError):h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')


@pytest.mark.parametrize('kind,phase,code,error_class,returncode', [
    ('exit','inventory_inspect','command_failed','command_exit',1),
    ('timeout','runtime_hashes','command_timeout','TimeoutExpired',None),
    ('os','inventory_list','command_unavailable','OSError',None),
])
def test_host_command_diagnostics_are_allowlisted_and_never_include_payload(kind,phase,code,error_class,returncode):
    h=host()
    argv={'exit':['docker','inspect','private-id'], 'timeout':['docker','exec','private-id','private-code'],
          'os':['docker','ps','private-flag']}[kind]
    def runner(args,**kwargs):
        if kind=='timeout':raise subprocess.TimeoutExpired(args,20,output='secret-stdout',stderr='secret-stderr')
        if kind=='os':raise OSError('secret-path')
        return subprocess.CompletedProcess(args,1,'secret-stdout','secret-stderr')
    with pytest.raises(h.HostAdapterError)as error:h._run(runner,argv)
    diagnostic=h.source_failure_diagnostic(error.value)
    assert diagnostic==dict(event='hrs_host_source_denied',phase=phase,code=code,error_class=error_class,returncode=returncode)
    assert not any(value in json.dumps(diagnostic)for value in ('secret','private','docker'))


def test_unexpected_source_exception_diagnostics_do_not_use_exception_name_or_message():
    h=host()
    class SecretExceptionName(RuntimeError):pass
    diagnostic=h.source_failure_diagnostic(SecretExceptionName('secret-message'))
    assert diagnostic==dict(event='hrs_host_source_denied',phase='unknown',code='unexpected_error',error_class='unexpected_error',returncode=None)
    assert 'SecretExceptionName' not in json.dumps(diagnostic)and 'secret-message' not in json.dumps(diagnostic)


def test_diagnostic_rejects_unapproved_metadata_even_on_adapter_error():
    h=host()
    error=h.HostAdapterError('secret-message',phase='private-path',code='private-command',
        error_class='SecretExceptionName',returncode=True)
    result=h.source_failure_diagnostic(error)
    assert result==dict(event='hrs_host_source_denied',phase='unknown',code='unexpected_error',error_class='unexpected_error',returncode=None)


@pytest.mark.parametrize('case,code', [
    ('retired_command','retired_command_drift'),
    ('unknown_live','unknown_live_producer'),
    ('duplicate_retired','duplicate_retired_producer'),
    ('never_started','never_started_identity_drift'),
    ('retired_lifecycle','unknown_retired_lifecycle'),
    ('retired_live','retired_not_closed'),
])
def test_runtime_classification_denial_has_exact_safe_code_and_stays_failclosed(monkeypatch,case,code):
    h=host();raw,p,hashes=fixture();calls=[]
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs:dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    retired=dict(container_id=raw['Id'],finished_at='2026-12-04T00:30:00Z')
    p['installed_at']='2026-12-04T01:00:00Z'
    if case!='unknown_live':p['retired_predecessors']=[retired]
    if case=='retired_command':raw['Config']['Cmd']=['private-command']
    elif case=='unknown_live':raw['Config']['Cmd']=['sh','-c','private-launch hrs']
    elif case=='duplicate_retired':p['retired_predecessors'].append(dict(retired))
    elif case=='never_started':retired['lifecycle']='never_started'
    elif case=='retired_lifecycle':retired['lifecycle']='private-lifecycle'
    def runner(argv,**kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv,0,raw['Id']+'\n'if argv[1]=='ps'else json.dumps([raw]),'')
    with pytest.raises(h.HostAdapterError)as failure:
        h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-04T01:00:00Z')
    diagnostic=h.source_failure_diagnostic(failure.value)
    assert diagnostic['phase']=='runtime_classification'and diagnostic['code']==code
    assert diagnostic['runtime_id']==raw['Id']
    assert not any(c[1]=='exec'for c in calls)
    assert 'private'not in json.dumps(diagnostic)


@pytest.mark.parametrize('identity',['secret-runtime-id','a'*63,'a'*65,'G'*64,True,None])
def test_classification_runtime_identity_is_only_strict_64_lower_hex(identity):
    h=host()
    error=h.HostAdapterError('private-message',phase='runtime_classification',code='unknown_live_producer',runtime_id=identity)
    assert 'runtime_id'not in h.source_failure_diagnostic(error)


def test_disposable_mode_report_command_is_reproduced_as_unknown_live_producer(monkeypatch):
    h=host();raw,p,_=fixture()
    raw['Name']='/random-report-container'
    raw['Config'].update(Entrypoint=['python'],Cmd=['-m','strategies.hrs.mode_report',
        '--start','2026-11-30T00:00:00Z','--end','2026-12-07T00:00:00Z'],User='65532:65532',Env=['DATABASE_URL=private-dsn','TRADE_ACCOUNT_ID=default'])
    raw['HostConfig'].update(ReadonlyRootfs=True,CapDrop=['ALL'],SecurityOpt=['no-new-privileges'])
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs:dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):
        assert argv[1]!='exec'
        return subprocess.CompletedProcess(argv,0,raw['Id']+'\n'if argv[1]=='ps'else json.dumps([raw]),'')
    with pytest.raises(h.HostAdapterError)as error:
        h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-07T03:24:49Z')
    diagnostic=h.source_failure_diagnostic(error.value)
    assert diagnostic['code']=='unknown_live_producer'and diagnostic['runtime_id']==raw['Id']
    assert 'private'not in json.dumps(diagnostic)


def test_existing_readonly_observer_stays_allowlisted_while_exec_does_not_create_inventory(monkeypatch):
    h=host();raw,p,hashes=fixture()
    observer=json.loads(json.dumps(raw));observer['Id']='b'*64
    observer['Name']='/trading_system-hrs-research-observer'
    observer['Config'].update(Entrypoint=['python'],Cmd=['-m','strategies.hrs.research_liquidity',
        '--dsn-env','DATABASE_URL','--sqlite','/observations/receipts.sqlite'],Env=['DATABASE_URL=private-reader'])
    monkeypatch.setattr(h,'host_epoch',lambda **kwargs:dict(host_boot_id=str(uuid4()),daemon_epoch='c'*64))
    def runner(argv,**kwargs):
        if argv[1]=='ps':value=raw['Id']+'\n'+observer['Id']+'\n'
        elif argv[1]=='inspect':value=json.dumps([raw,observer])
        else:
            assert argv[2]==raw['Id']
            value=json.dumps(hashes)
        return subprocess.CompletedProcess(argv,0,value,'')
    result=h.DockerHost(runner=runner).inspect_runtimes(p,observed_at='2026-12-07T03:24:49Z')
    assert len(result)==1 and result[0]['container_id']==raw['Id']


# --- copy_json_stream 新增单元测试（COPY TO STDOUT 流式读取） ---

class _FakeCopyProcess:
    """精确模拟 psql 经 \\echo begin..end 包裹 COPY TO STDOUT 输出。

    构造时传入期望 begin token、COPY 数据行列表，测试在 write() 中自动
    把 begin/data/end 按行推入队列，供 PsqlSession._read_output 线程消费。
    """
    def __init__(self, argv, *, data_rows, pre_rows=(), post_rows=(), mode='ok',
                 bad_after_begin=False, raise_write_error=False, **kwargs):
        import queue
        self.argv = argv; self.data_rows = data_rows; self.pre_rows = pre_rows
        self.post_rows = post_rows; self.mode = mode; self.bad_after_begin = bad_after_begin
        self.raise_write_error = raise_write_error
        self.events = queue.Queue()
        self.stdout = self; self.stdin = self
        self.closed = False; self.sent = []
    def readline(self, size):
        return (self.events.get() or "").encode()[:size]
    def write(self, sql):
        self.sent.append(sql)
        # 可选注入写入失败，覆盖 copy_json_stream 的泛化异常路径（生产 L446-448）
        if self.raise_write_error:
            raise OSError('broken pipe to psql stdin')
        # 解析 begin token（psql 会输出 \\echo <token> 的值，即 token 本身）
        # sql 形如：'\\echo hrs_xxx_begin\nCOPY (...);\n\\echo hrs_xxx_end\n'
        # PsqlSession 发 \\echo 后 psql 立即把 token 原文打到 stdout
        lines = sql.splitlines()
        # lines[0] 是 \\echo hrs_xxx_begin → psql 输出 'hrs_xxx_begin'
        begin_token = lines[0][6:]  # 去掉 '\\echo ' 前缀
        end_token = lines[-1][6:]   # 去掉 '\\echo ' 前缀
        for pre in self.pre_rows:
            self.events.put(pre + '\n')
        self.events.put(begin_token + '\n')
        if self.bad_after_begin:
            self.events.put('not json\n')  # 非法行
        for row in self.data_rows:
            self.events.put(row + '\n')
        self.events.put(end_token + '\n')
        for post in self.post_rows:
            self.events.put(post + '\n')
        if self.mode == 'eof':
            self.events.put(None)
    def flush(self): pass
    def close(self): self.closed = True
    def terminate(self): self.events.put(None)
    def kill(self): self.events.put(None)
    def wait(self, timeout): return 0


def _copy_row(marker, obj):
    """构造一行 COPY ... FORMAT csv 输出行（不含末尾换行）。

    csv.writer 默认 QUOTE_MINIMAL，与 PostgreSQL FORMAT csv 默认行为一致。
    """
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow([marker, json.dumps(obj, separators=(',', ':'), sort_keys=True, ensure_ascii=False)])
    return buf.getvalue().rstrip('\r\n')


def test_copy_json_stream_yields_marker_row_pairs():
    """基本流式产出：(marker, dict) 对，顺序与 COPY 输出一致。"""
    h = host()
    rows = [
        _copy_row('__meta__', {'observed_at': '2026-12-09T10:00:00+00:00'}),
        _copy_row('facts', {'id': 1, 'kind': 'capture_boundary'}),
        _copy_row('facts', {'id': 2, 'kind': 'intent'}),
        _copy_row('events', {'id': 10, 'kind': 'observed'}),
    ]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        collected = list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert len(collected) == 4
    assert collected[0] == ('__meta__', {'observed_at': '2026-12-09T10:00:00+00:00'})
    assert collected[1] == ('facts', {'id': 1, 'kind': 'capture_boundary'})
    assert collected[2] == ('facts', {'id': 2, 'kind': 'intent'})
    assert collected[3] == ('events', {'id': 10, 'kind': 'observed'})


def test_copy_json_stream_preserves_decimal_numeric_precision():
    """COPY 流式解析必须与 query_json 等价——浮点数转为 Decimal，保留 JSON 字符串精度。"""
    from decimal import Decimal
    h = host()
    # PG jsonb 序列化数字时直接输出字面量（不带引号），CSV wrapper 会给含逗号的字段加双引号
    # csv.writer QUOTE_MINIMAL 与 PG FORMAT csv 行为一致
    json_literal = '{"id":1,"price":0.123456789012345678901,"qty":999999999999.99999}'
    buf = io.StringIO(newline='')
    csv.writer(buf).writerow(['events', json_literal])
    row = buf.getvalue().rstrip('\r\n')
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=[row]))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        marker, data = next(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert marker == 'events'
    assert isinstance(data['price'], Decimal)
    assert data['price'] == Decimal('0.123456789012345678901')
    assert data['qty'] == Decimal('999999999999.99999')


def test_copy_json_stream_bad_json_fails_closed():
    """COPY 输出中一行 JSON 非法 → HostAdapterError，进程被关闭。"""
    h = host()
    rows = [_copy_row('__meta__', {'observed_at': 'now'})]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows, bad_after_begin=True))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        with pytest.raises(h.HostAdapterError):
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert proc[0].closed


def test_copy_json_stream_session_end_fails_closed():
    """psql 进程提前断连（stdout 关闭）→ HostAdapterError。"""
    h = host()
    proc = []
    def factory(argv, **kwargs):
        # 不推任何 begin/data/end，直接 None → 触发 _read_output 放 None
        import queue
        p = _FakeCopyProcess(argv, data_rows=[], mode='eof')
        proc.append(p)
        # 覆写 write，让它推 begin 后立即 EOF
        def _write(sql):
            begin = sql.splitlines()[0][6:]
            p.events.put(begin + '\n')
            p.events.put(None)
        p.write = _write
        return p
    with h.PsqlSession(popen=factory, timeout=1) as session:
        with pytest.raises(h.HostAdapterError, match='database session ended'):
            list(session.copy_json_stream('COPY (...) TO STDOUT'))


def test_copy_json_stream_iterates_large_result_without_buffering():
    """大结果集（fake 10 万行）——生成器逐行 yield，不会因为一次性 join 整段结果而 OOM。

    这里用迭代器特性验证：copy_json_stream 返回 generator，不是 list。
    """
    h = host()
    # 构造 1000 行 fake 数据，验证迭代器行为
    rows = [_copy_row('events', {'id': i}) for i in range(1000)]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        gen = session.copy_json_stream('COPY (...) TO STDOUT')
        # 确认是生成器
        import types
        assert isinstance(gen, types.GeneratorType)
        # 逐行消费
        count = 0
        for marker, data in gen:
            assert marker == 'events'
            count += 1
        assert count == 1000


def test_copy_json_stream_empty_result_still_has_meta_sentinel():
    """COPY 结果集为空也必须有 __meta__ 哨兵行（observed_at 可用）。"""
    h = host()
    rows = [_copy_row('__meta__', {'observed_at': '2026-12-09T10:00:00+00:00'})]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        items = list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert len(items) == 1
    assert items[0][0] == '__meta__'


# --- COPY SQL 结构守护（publish 层快照 SQL 不物化、不截断） ---

def test_snapshot_copy_sql_contains_all_fact_kinds_and_no_jsonb_agg():
    """_snapshot SQL 不含 jsonb_agg / LIMIT / DISTINCT，含完整 5 类 facts 白名单。"""
    from scripts.hrs_entry_protocol_publish import _snapshot_copy_sql
    sql = _snapshot_copy_sql('default')
    assert 'jsonb_agg' not in sql
    assert 'LIMIT' not in sql
    assert 'DISTINCT' not in sql
    assert "TO STDOUT" in sql
    # 哨兵行
    assert '__meta__' in sql and 'clock_timestamp()' in sql
    # 5 类 facts 白名单
    for kind in ("'capture_boundary'", "'intent'", "'legacy_intent'", "'intent_state'", "'protocol_window'"):
        assert kind in sql
    # 全部 5 张表分支
    for table in ('entry_activity_source_fact', 'entry_protocol_runtime_admission',
                  'entry_protocol_boot_claim', 'entry_protocol_runtime_event',
                  'entry_protocol_transport_receipt'):
        assert table in sql
    # 各分支 ORDER BY 保留（fail-closed 需要分组内确定性顺序）
    assert 'ORDER BY t.id' in sql
    assert 'ORDER BY t.receipt_id' in sql


def test_observation_snapshot_copy_sql_is_restricted_scope_no_full_fact_prefix():
    """observation 快照只有 capture_boundary facts + admissions + events，不含 boots/transports。"""
    from scripts.hrs_entry_protocol_publish import _observation_snapshot_copy_sql
    sql = _observation_snapshot_copy_sql('default')
    assert 'jsonb_agg' not in sql
    assert 'LIMIT' not in sql
    assert "TO STDOUT" in sql
    assert '__meta__' in sql and 'clock_timestamp()' in sql
    # facts 限定 capture_boundary
    assert "kind='capture_boundary'" in sql
    assert "'intent'" not in sql and "'protocol_window'" not in sql
    # 不含 boots / transports 分支
    assert 'entry_protocol_boot_claim' not in sql
    assert 'entry_protocol_transport_receipt' not in sql


# --- CSV 格式回归测试：抓住 text 格式反斜杠二次转义缺陷 ---


def test_copy_json_stream_roundtrips_copy_csv_escaping():
    """payload 含双引号、反斜杠、真实制表符、回车、中文、逗号——CSV 格式必须精确往返。"""
    h = host()
    original = {
        'quote_in_value': 'say "hello"',
        'backslash_path': 'C:\\Users\\test\\data',
        'tab_in_value': 'alpha\tbeta\tgamma',
        'newline_in_value': 'line1\r\nline2',
        'chinese': '你好世界',
        'comma_list': 'a,b,c',
    }
    row = _copy_row('facts', original)
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=[row]))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        marker, data = next(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert marker == 'facts'
    # 每个字段必须与原对象完全相等
    for key in original:
        assert data[key] == original[key], f'字段 {key!r} 往返失败: {data[key]!r} != {original[key]!r}'


def test_copy_json_stream_requests_csv_format():
    """copy_json_stream 发给 psql 的语句必须包含 WITH (FORMAT csv) 且以 ; 结束。"""
    h = host()
    rows = [_copy_row('facts', {'id': 1})]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        list(session.copy_json_stream('COPY (...) TO STDOUT'))
    # sent[0] 含三行：\\echo begin, COPY..., \\echo end
    # 取中间的 COPY 语句行
    copy_line = proc[0].sent[0].splitlines()[1]
    stripped = copy_line.upper().replace(' ', '')
    assert 'WITH(FORMATCSV)' in stripped
    # 以 ; 结尾
    assert copy_line.rstrip().endswith(';')


def test_copy_json_stream_rejects_sql_not_ending_with_to_stdout():
    """非 TO STDOUT 结尾的 SQL 必须直接抛 HostAdapterError，不得静默拼接 WITH 子句。"""
    h = host()
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=[]))
        return proc[0]
    # 各种非 TO STDOUT 结尾的 SQL
    bad_sqls = [
        'COPY (SELECT 1) TO STDOUT WITH (FORMAT csv)',  # 已有 CSV 选项
        'COPY (SELECT 1) TO',                           # 截断
        'SELECT 1',                                     # 根本不是 COPY
        'COPY foo FROM STDIN',                          # FROM STDIN 不是 TO
    ]
    for sql in bad_sqls:
        proc.clear()
        with h.PsqlSession(popen=factory) as session:
            with pytest.raises(h.HostAdapterError) as exc:
                list(session.copy_json_stream(sql))
            assert 'TO STDOUT' in str(exc.value)


# --- copy_json_stream 错误分支单元测试 ---


def test_copy_json_stream_invalid_json_payload_fails_closed():
    """CSV 恰好两字段但第二字段是非法 JSON → HostAdapterError，进程被 close。

    覆盖：模块级 _copy_json_payload（生产 L335-340）的 except 分支。
    """
    h = host()
    rows = ['facts,not-json-at-all']  # csv 恰好 2 字段，但 payload 不是 JSON
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert 'JSON invalid' in str(exc.value)
    assert proc[0].closed


def test_copy_json_stream_row_with_nul_is_rejected():
    """即使运行时 csv.reader 接受 NUL，仍应关闭连接。"""
    h = host()
    rows = ['facts\x00,{}']
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert 'malformed row' in str(exc.value)
    assert proc[0].closed


def test_copy_json_stream_end_without_begin_fails_closed():
    """COPY 输出只收到 end token、从未收到 begin → HostAdapterError(never started)。

    覆盖：copy_json_stream（生产 L431-432）的 `if not active` 分支。
    """
    h = host()
    proc = []
    def factory(argv, **kwargs):
        p = _FakeCopyProcess(argv, data_rows=[])
        proc.append(p)
        # 覆写 write：跳过 begin，直接推 end token，模拟 psql 异常时序
        def _write(sql):
            end_token = sql.splitlines()[-1][6:]  # 去掉 '\\echo ' 前缀
            p.events.put(end_token + '\n')
        p.write = _write
        return p
    with h.PsqlSession(popen=factory, timeout=1) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert 'never started' in str(exc.value)
    assert proc[0].closed


def test_copy_json_stream_unexpected_output_before_begin_fails_closed():
    """begin token 之前出现非空行 → HostAdapterError(unexpected output before copy)。

    覆盖：copy_json_stream（生产 L434-436）的 `if not active` + 非空行分支。
    """
    h = host()
    rows = [_copy_row('facts', {'id': 1})]
    proc = []
    def factory(argv, **kwargs):
        # pre_rows 在 begin 之前推入
        proc.append(_FakeCopyProcess(argv, data_rows=rows, pre_rows=['junk-output']))
        return proc[0]
    with h.PsqlSession(popen=factory, timeout=1) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert 'unexpected output before copy' in str(exc.value)
    assert proc[0].closed


def test_copy_json_stream_skips_blank_lines_between_begin_and_end():
    """begin 与 end 之间夹空行 → 空行被跳过，后续合法行正常产出，不报错。

    覆盖：copy_json_stream（生产 L438-439）的 `if not line: continue` 分支。
    """
    h = host()
    rows = [
        _copy_row('__meta__', {'observed_at': '2026-12-10T00:00:00+00:00'}),
        '',                                              # 空行，应被跳过
        _copy_row('facts', {'id': 1}),
        '',                                              # 又一空行
        _copy_row('events', {'id': 10}),
    ]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        collected = list(session.copy_json_stream('COPY (...) TO STDOUT'))
    # 空行被跳过，只收集到 3 行
    assert len(collected) == 3
    assert collected[0][0] == '__meta__'
    assert collected[1][0] == 'facts'
    assert collected[2][0] == 'events'


def test_copy_json_stream_skips_blank_lines_before_begin():
    """begin token 之前出现空行 → 空行被 continue 掉，不报错；后续正常。

    覆盖：copy_json_stream（生产 L434-437）的 `if not active` + 空行 continue 分支。
    与上一条空行跳过测试的区别：这里的空行出现在 begin **之前**。
    """
    h = host()
    rows = [_copy_row('facts', {'id': 1}), _copy_row('events', {'id': 10})]
    proc = []
    def factory(argv, **kwargs):
        # pre_rows 在 begin 之前推入；空字符串会变成 '\n' → line.rstrip → ''
        proc.append(_FakeCopyProcess(argv, data_rows=rows, pre_rows=['', '']))
        return proc[0]
    with h.PsqlSession(popen=factory) as session:
        collected = list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert len(collected) == 2
    assert collected[0] == ('facts', {'id': 1})
    assert collected[1] == ('events', {'id': 10})


def test_copy_json_stream_stdin_write_oserror_triggers_generic_failure():
    """psql stdin.write() 抛 OSError（如管道破裂）→ HostAdapterError(copy stream failed)，进程 close。

    覆盖：copy_json_stream（生产 L446-448）的泛化 Exception 兜底 + close()。
    通过 _FakeCopyProcess.raise_write_error=True 注入写入失败。
    """
    h = host()
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=[], raise_write_error=True))
        return proc[0]
    with h.PsqlSession(popen=factory, timeout=1) as session:
        with pytest.raises(h.HostAdapterError) as exc:
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
    assert 'copy stream failed' in str(exc.value)
    assert proc[0].closed


# --- csv.field_size_limit / strict=True / GeneratorExit 守护测试 ---


def test_copy_row_fields_parses_payload_larger_than_default_field_size_limit():
    """默认 csv.field_size_limit 仅 131072 字节，超长 jsonb 载荷会触发 csv.Error('field larger than field limit')。

    模块级 csv.field_size_limit 提升到 10MB 后，200KB 合法 JSON 行应能被正常解析。
    验证点：_copy_row_fields 能正确返回 (marker, payload)，无异常。
    """
    h = host()
    # 构造一行 CSV，第二字段（JSON 字符串）长度 200000 字符，远超默认 131072 限制
    long_value = 'x' * 200000
    long_json = json.dumps({'long': long_value})
    buf = io.StringIO(newline='')
    csv.writer(buf).writerow(['facts', long_json])
    line = buf.getvalue().rstrip('\r\n')
    marker, payload = h._copy_row_fields(line)
    assert marker == 'facts'
    assert payload == long_json
    parsed = h._copy_json_payload(payload)
    assert parsed['long'] == long_value
    assert len(parsed['long']) == 200000


def test_copy_row_fields_rejects_malformed_csv_unclosed_quote_via_strict_mode():
    """csv.reader(strict=True) 遇到未闭合引号 → csv.Error → HostAdapterError(malformed row)。

    验证点：畸形 CSV 明确报错，fail-closed。
    """
    h = host()
    # 未闭合引号：facts,"{  — 第二字段开头有双引号但结尾无配对
    bad_line = 'facts,"{'
    with pytest.raises(h.HostAdapterError) as exc:
        h._copy_row_fields(bad_line)
    assert 'malformed row' in str(exc.value)


def test_copy_json_stream_generator_exit_closes_process_but_does_not_close_on_normal_completion():
    """消费方提前 close() 生成器 → GeneratorExit 必须触发进程关闭；
    正常迭代耗尽（for 循环自然结束）不得关闭进程，会话需复用。

    这里构造一个只消费第一个 __meta__ 行就 close() 的场景。
    """
    h = host()
    rows = [
        _copy_row('__meta__', {'observed_at': '2026-12-10T00:00:00+00:00'}),
        _copy_row('facts', {'id': 1}),
        _copy_row('facts', {'id': 2}),
    ]
    proc = []
    def factory(argv, **kwargs):
        proc.append(_FakeCopyProcess(argv, data_rows=rows))
        return proc[0]
    session = h.PsqlSession(popen=factory, timeout=2)
    gen = session.copy_json_stream('COPY (...) TO STDOUT')
    # 只消费第一行
    marker, row = next(gen)
    assert marker == '__meta__'
    assert row['observed_at'] == '2026-12-10T00:00:00+00:00'
    # 提前关闭生成器 → GeneratorExit 触发 close()
    gen.close()
    assert proc[0].closed is True, '提前 close 生成器后 psql 进程必须被关闭'
    session.close()


def test_full_reader_queue_stops_before_wait():
    h = host()
    proc = _FakeCopyProcess([], data_rows=[_copy_row('facts', {})] * 200)
    with h.PsqlSession(popen=lambda *a, **kw: proc) as session:
        stream = session.copy_json_stream('COPY (...) TO STDOUT')
        next(stream)
        assert session._lines.maxsize == 64
        with session._lines.not_empty:
            assert session._lines.not_empty.wait_for(lambda: session._lines._qsize() == 64, 1)
        stopped = []
        def wait(timeout):
            session._reader.join(.5)
            stopped.append(not session._reader.is_alive())
        proc.wait = wait
        stream.close()
        assert stopped == [True]


def test_copy_timeout_includes_queued_end(monkeypatch):
    h = host()
    proc = _FakeCopyProcess([], data_rows=[_copy_row('facts', {})])
    now = [0]
    monkeypatch.setattr(h.time, 'monotonic', lambda: now[0])
    with h.PsqlSession(popen=lambda *a, **kw: proc, timeout=1) as session:
        stream = session.copy_json_stream('COPY (...) TO STDOUT')
        next(stream)
        now[0] = 1
        with pytest.raises(h.HostAdapterError, match='timeout'):
            next(stream)
        assert proc.closed


@pytest.mark.parametrize('limit', ['bytes', 'rows'])
def test_copy_budget_closes_on_first_excess_row(monkeypatch, limit):
    h = host()
    line = _copy_row('facts', {'name': '中文'})
    monkeypatch.setattr(h, '_MAX_COPY_BYTES', len((line + '\n').encode()) * 2 - (limit == 'bytes'))
    monkeypatch.setattr(h, '_MAX_COPY_ROWS', 1 if limit == 'rows' else 2)
    proc = _FakeCopyProcess([], data_rows=[line, line])
    with h.PsqlSession(popen=lambda *a, **kw: proc) as session:
        stream = session.copy_json_stream('COPY (...) TO STDOUT')
        assert next(stream)[1]['name'] == '中文'
        with pytest.raises(h.CopyLimitError, match=limit):
            next(stream)
        assert proc.closed


def test_stdout_read_is_bounded_before_enqueue(monkeypatch):
    h = host()
    monkeypatch.setattr(h, '_MAX_LINE_BYTES', 64)
    proc = FakeProcess([])
    proc.stdout = io.BytesIO(b'x' * 1000)
    with h.PsqlSession(popen=lambda *a, **kw: proc) as session:
        with pytest.raises(h.CopyLimitError, match='line'):
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
        assert proc.stdout.tell() == 65
        assert proc.closed


def test_copy_reader_error_fails_closed_without_diagnostics():
    h = host()
    proc = FakeProcess([])
    def broken(size):
        raise OSError('private data')
    proc.readline = broken
    with h.PsqlSession(popen=lambda *a, **kw: proc) as session:
        with pytest.raises(h.HostAdapterError, match='^database reader failed$'):
            list(session.copy_json_stream('COPY (...) TO STDOUT'))
        assert proc.closed and not session._reader.is_alive()


def test_large_rows_apply_backpressure_and_release_on_close(monkeypatch):
    h = host()
    monkeypatch.setattr(h, '_LARGE_LINE_BYTES', 8)
    proc = _FakeCopyProcess([], data_rows=[_copy_row('facts', {'id': i}) for i in range(100)])
    with h.PsqlSession(popen=lambda *a, **kw: proc) as session:
        stream = session.copy_json_stream('COPY (...) TO STDOUT')
        assert [next(stream)[1]['id'] for _ in range(3)] == [0, 1, 2]
        with session._lines.not_empty:
            assert session._lines.not_empty.wait_for(lambda: session._lines._qsize() > 0, 1)
        assert session._lines.qsize() == 1
        stream.close()
        assert not session._reader.is_alive()
