"""前瞻配置轮换必须保留全部历史事实。"""
import copy
import hashlib
import json
from pathlib import Path
from uuid import UUID
import pytest
from strategies.hrs.entry_protocol_contract import GUARD_FILES, VERSION, profile_digest


def fixture(tmp_path):
    slot=str(UUID(int=2)); boot=str(UUID(int=3))
    initial=dict(container_id='f'*64,account_id='default',slot_id=slot,credential_fingerprint='a'*64,
        started_at='2026-01-01T00:00:00Z',host_boot_id=boot,daemon_epoch='b'*64)
    baseline=dict(version='hrs_entry_installation_baseline_v2',complete=True,mode='classic_um',
        account_id='default',credential_fingerprint='a'*64,release_sha='c'*40,
        installed_at='2026-01-01T00:00:00Z',guard_files={p:'b'*64 for p in GUARD_FILES},
        ordinary=[],algo=[],runtime_identity=initial)
    path=tmp_path/'baseline.json';path.write_text(json.dumps(baseline));path.chmod(0o600)
    profile=dict(source_version=VERSION,account_id='default',account_mode='classic_um',
        credential_fingerprint='a'*64,guard_files=baseline['guard_files'],release_sha='c'*40,
        installation_baseline_digest=hashlib.sha256(path.read_bytes()).hexdigest(),reviewed_by='installer',
        installed_at=baseline['installed_at'],host_boot_id=boot,daemon_epoch='b'*64)
    profile['profile_hash']=profile_digest(profile)
    boundary=dict(id=1,kind='capture_boundary',account_id='default',created_by='trading_migration_admin',
        observed_at='2026-01-01T00:00:00Z',payload=profile)
    admission=dict(id=1,account_id='default',slot_id=slot,generation=20,container_id='f'*64,
        profile_boundary_id=1,profile_hash=profile['profile_hash'],credential_fingerprint='a'*64,
        producer_started_at=initial['started_at'],admitted_at=initial['started_at'],
        runtime_metadata=initial,created_by='entry_protocol_reviewer')
    stop=dict(account_id='default',slot_id=slot,generation=20,kind='stopped',event_key='e'*64,
        event_time='2026-01-01T00:00:01Z',observed_at='2026-01-01T00:00:01Z',created_by='entry_protocol_reviewer',
        payload=dict(container_id='f'*64,restart_disabled=True,runtime_metadata=dict(initial,
            running=False,restart_disabled=True,finished_at='2026-01-01T00:00:01Z')))
    snapshot=dict(facts=[boundary],runtime=dict(admissions=[admission],boots=[dict(account_id='default',slot_id=slot,
        generation=20,claimed_at=initial['started_at'],credential_fingerprint='a'*64,created_by='trading_user')],events=[stop],transports=[]))
    class Session:
        def __init__(self): self.calls=[];self.snapshot=snapshot;self.inserted=None
        def execute(self,sql): self.calls.append(sql)
        def query_json(self,sql):
            self.calls.append(sql)
            if 'successor:identity' in sql:return dict(current_user='trading_migration_admin',observed_at='2026-01-01T00:00:03Z')
            if 'successor:audit' in sql:return dict(healthy=True)
            if 'hrs:snapshot' in sql:return copy.deepcopy(self.snapshot)
            if 'hrs:input-counts' in sql:
                return dict(facts=len(self.snapshot['facts']),**{k:len(self.snapshot['runtime'][k]) for k in ('admissions','boots','events','transports')})
            if 'successor:insert' in sql:
                return dict(id=2,observed_at='2026-01-01T00:00:04Z')
            raise AssertionError(sql)
    class Host:
        def prepare(self,**kwargs):
            self.kwargs=kwargs
            return dict(profile,installed_at=kwargs['installed_at'],guard_files=kwargs['guard_files'],release_sha=kwargs['release_sha'],
                runtime_identity=dict(initial,container_id='d'*64,slot_id=slot),retired_predecessors=[]),object()
        def verify(self,p):self.profile=p
    kwargs=dict(account_id='default',release_sha='d'*40,baseline_path=path,guard_files={p:'d'*64 for p in GUARD_FILES},
        expected_boundary_id=1,expected_profile_hash=profile['profile_hash'],expected_container_id='f'*64,expected_slot=slot)
    return Session(),Host(),kwargs


def test_prospective_successor_preserves_baseline_without_exchange_capture(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path);before=copy.deepcopy(session.snapshot)
    result=succeed(session,host,**kwargs)
    assert result['status']=='INSTALLED'
    assert host.profile['installation_baseline_digest']==before['facts'][0]['payload']['installation_baseline_digest']
    assert host.profile['predecessor_boundary_id']==1
    assert host.profile['profile_hash']==profile_digest(host.profile)
    assert session.snapshot==before
    assert host.kwargs['retired_ids']==['f'*64]
    assert session.calls[-1]=='COMMIT'
    assert len(host.profile['guard_files'])==11
    assert not any('UPDATE ' in s or 'DELETE ' in s or 'boot_claim(' in s for s in session.calls)


@pytest.mark.parametrize('bad',['boundary','hash','container','slot','missing_stop','late_stop','revived','baseline_bytes','baseline_mode','baseline_permissions','credentials','mode','host_epoch','unclaimed','audit','extra_guard'])
def test_successor_rejects_unproven_inputs_without_new_boundary(tmp_path,bad):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    if bad=='boundary':kwargs['expected_boundary_id']=9
    elif bad=='hash':kwargs['expected_profile_hash']='e'*64
    elif bad=='container':kwargs['expected_container_id']='e'*64
    elif bad=='slot':kwargs['expected_slot']=str(UUID(int=8))
    elif bad=='missing_stop':session.snapshot['runtime']['events']=[]
    elif bad=='late_stop':session.snapshot['runtime']['events'][0]['observed_at']='2026-01-02T00:00:00Z'
    elif bad=='revived':session.snapshot['runtime']['events'].append(dict(session.snapshot['runtime']['events'][0],kind='observed',event_time='2026-01-01T00:00:02Z'))
    elif bad=='baseline_bytes':kwargs['baseline_path'].write_text('{}')
    elif bad=='baseline_permissions':kwargs['baseline_path'].chmod(0o644)
    elif bad=='baseline_mode':
        body=json.loads(kwargs['baseline_path'].read_text());body['mode']='portfolio_margin';kwargs['baseline_path'].write_text(json.dumps(body))
        p=session.snapshot['facts'][0]['payload'];p['installation_baseline_digest']=hashlib.sha256(kwargs['baseline_path'].read_bytes()).hexdigest();p['profile_hash']=profile_digest(p);kwargs['expected_profile_hash']=p['profile_hash']
    elif bad=='unclaimed':session.snapshot['runtime']['boots']=[]
    elif bad=='extra_guard':kwargs['guard_files']['extra.py']='e'*64
    elif bad=='audit':
        original=session.query_json
        session.query_json=lambda sql:dict(healthy=False) if 'successor:audit' in sql else original(sql)
    else:
        original=host.prepare
        def prepare(**args):
            p,c=original(**args);p[dict(credentials='credential_fingerprint',mode='account_mode',host_epoch='daemon_epoch')[bad]]='wrong';return p,c
        host.prepare=prepare
    result=succeed(session,host,**kwargs)
    assert result['status']=='BLOCKED_DATA'
    assert not any('successor:insert' in s for s in session.calls)
    assert not any(s.startswith('BEGIN') for s in session.calls) or session.calls[-1]=='ROLLBACK'


def test_successor_rejects_historical_admission_profile_mismatch(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    session.snapshot['runtime']['admissions'][0]['credential_fingerprint']='e'*64
    assert succeed(session,host,**kwargs)['status']=='BLOCKED_DATA'


def test_retired_selection_includes_only_existing_proven_and_legacy_containers():
    from scripts.hrs_entry_protocol_successor import SuccessorDockerInstallation
    import subprocess
    host=SuccessorDockerInstallation(runner=lambda *a,**k:subprocess.CompletedProcess(a,0,'1'*64+'\n'+'3'*64+'\n',''))
    assert host.existing_retirements(['1'*64,'2'*64], [{'container_id':'3'*64}])==['1'*64,'3'*64]


def test_full_snapshot_precedes_short_writer_fence(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path)
    assert succeed(session,host,**kwargs)['status']=='INSTALLED'
    read=next(i for i,s in enumerate(session.calls) if 'hrs:snapshot' in s)
    lock=next(i for i,s in enumerate(session.calls) if '7183' in s)
    assert read<lock


def test_prefix_drift_after_docker_preflight_waits_without_boundary(tmp_path):
    from scripts.hrs_entry_protocol_successor import succeed
    session,host,kwargs=fixture(tmp_path);original=host.prepare
    def prepare(**args):
        result=original(**args)
        session.snapshot['runtime']['events'].append(dict(session.snapshot['runtime']['events'][0],kind='missing'))
        return result
    host.prepare=prepare
    assert succeed(session,host,**kwargs)['status']=='WAITING'
    assert not any('successor:insert' in s for s in session.calls)
