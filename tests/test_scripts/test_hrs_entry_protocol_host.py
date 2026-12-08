import hashlib
import importlib.util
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
    def __iter__(self): return self
    def __next__(self):
        value=self.events.get()
        if value is None: raise StopIteration
        return value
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
