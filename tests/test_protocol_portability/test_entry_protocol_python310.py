"""Run with pytest + stdlib only on Python 3.10 and newer.

Load the certificate file directly: importing allocation.__init__ pulls optional
scheduler dependencies that are deliberately absent from the AI-reader smoke test.
"""
from datetime import datetime, timezone
from decimal import Decimal
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import sys
from uuid import UUID

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))


def load_file(name, relative):
    spec=importlib.util.spec_from_file_location(name,ROOT/relative)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract=load_file('portability_contract','strategies/hrs/entry_protocol_contract.py')
certificate=load_file('portability_certificate','ai_tuner/allocation/entry_protocol.py')


@pytest.mark.parametrize('fraction',['1','12','123','1234','12345','123456','1234567','12345678','123456789'])
@pytest.mark.parametrize('zone',['Z','+00:00','+08:00'])
def test_fractional_timestamp_uses_exact_microsecond_truncation(fraction,zone):
    raw='2026-12-04T09:10:11.'+fraction+zone
    expected=datetime.fromisoformat('2026-12-04T09:10:11.'+fraction[:6].ljust(6,'0')+zone.replace('Z','+00:00')).astimezone(timezone.utc).isoformat(timespec='microseconds')
    assert contract.normalize({'started_at':raw})=={'started_at':expected}
    if sys.version_info >= (3,11):
        # This is the approved old producer's direct fromisoformat behavior.
        assert expected==datetime.fromisoformat(raw.replace('Z','+00:00')).astimezone(timezone.utc).isoformat(timespec='microseconds')


def test_docker_nanoseconds_nested_json_and_postgres_codec_parity():
    value={'payload':json.dumps({'runtime_metadata':json.dumps({'created_at':'2026-12-04T00:00:00.123456789Z','started_at':'2026-12-04T00:00:00.987654321Z'}),'geometry':json.dumps({'event_time':'2026-12-04T08:00:00.111111999+08:00','quantity':2,'price':'12.3400'}),'slot_id':str(UUID(int=1))})}
    expected={'payload':{'runtime_metadata':{'created_at':datetime(2026,12,4,0,0,0,123456,tzinfo=timezone.utc),'started_at':datetime(2026,12,4,0,0,0,987654,tzinfo=timezone.utc)},'geometry':{'event_time':datetime(2026,12,4,0,0,0,111111,tzinfo=timezone.utc),'quantity':Decimal('2.000'),'price':Decimal('12.3400')},'slot_id':UUID(int=1)}}
    assert contract.normalize(value)==contract.normalize(expected)
    assert contract.digest(value)==contract.digest(expected)


def protocol_fixture():
    profile=dict(source_version=contract.VERSION,account_id='default',account_mode='classic_um',credential_fingerprint='a'*64,guard_files={name:'b'*64 for name in contract.GUARD_FILES},reviewed_by='host-reviewer',release_sha='c'*40,installation_baseline_digest='d'*64,host_boot_id=str(UUID(int=1)),daemon_epoch='e'*64)
    profile['profile_hash']=contract.profile_digest(profile)
    facts=[dict(id=1,account_id='default',kind='capture_boundary',created_by='postgres',observed_at='2026-12-04T00:00:00Z',payload=profile)]
    metadata=dict(created_at='2026-12-03T23:59:00.123456789Z',started_at='2026-12-03T23:59:01.987654321Z',guard_files=profile['guard_files'])
    runtime=dict(audit_healthy=True,admissions=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,container_id='f'*64,profile_boundary_id=1,profile_hash=profile['profile_hash'],credential_fingerprint='a'*64,producer_started_at=metadata['started_at'],admitted_at='2026-12-04T00:00:00Z',runtime_metadata=metadata,created_by='entry_protocol_reviewer')],boots=[dict(account_id='default',slot_id=str(UUID(int=2)),generation=1,boot_id=str(UUID(int=3)),credential_fingerprint='a'*64,claimed_at='2026-12-04T00:00:00Z',created_by='trading_user')],events=[dict(id=1,account_id='default',slot_id=str(UUID(int=2)),generation=1,kind='observed',event_time='2026-12-04T00:00:02Z',observed_at='2026-12-04T00:00:02Z',event_key='a'*64,payload={'runtime_metadata':metadata},created_by='entry_protocol_reviewer')],transports=[])
    return facts,runtime


def test_certificate_with_docker_nano_metadata_roundtrips_without_allocation_import():
    facts,runtime=protocol_fixture()
    start=1796342400001
    payload=certificate.build_certificate(facts,runtime,account_id='default',boundary_id=1,start_ms=start,end_ms=start+1000,cutoff_ms=start+121000)
    fact=dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',observed_at='2026-12-04T00:03:00Z',payload=payload)
    # Frozen from the unmodified approved contract on CPython 3.11.13 before
    # this portability fix: existing producer certificate bytes must not change.
    assert payload['runtime_sha256']=='1a6233c627fd3d571de393d12e893dfc7dc8e46e55dfa469b368813fba395ba7'
    assert payload['source_id']=='entry-protocol-v2:sha256:d4e01e62700cec2a7e8a495b1a5e4425cb76fa94d9f6ffb765269efa054fe8ea'
    assert contract.digest(runtime)=='c8d1f4babf3fcaacb94a3cba6f6de0416cbc3b1b4d20847151d6981a4ab2cc1d'
    assert certificate.validate_certificate(fact,facts,runtime,'default')==payload
    # PostgreSQL JSON and asyncpg decoded objects must bind the identical prefix.
    decoded=contract.normalize(runtime)
    assert certificate.validate_certificate(fact,facts,decoded,'default')==payload
    assert certificate.__spec__.name=='portability_certificate'


def test_pure_certificate_import_succeeds_without_any_site_packages():
    program=("import importlib.util,sys; sys.path.insert(0,"+repr(str(ROOT))+"); "
             "spec=importlib.util.spec_from_file_location('pure_reader',"+
             repr(str(ROOT/'ai_tuner/allocation/entry_protocol.py'))+
             "); module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
             "assert 'ai_tuner.allocation' not in sys.modules")
    result=subprocess.run([sys.executable,'-I','-S','-c',program],capture_output=True,text=True,check=False)
    assert result.returncode==0


@pytest.mark.skipif(not os.getenv('HRS_ENTRY_PROTOCOL_RAW_FIXTURE'),reason='private production snapshot is optional and never committed')
def test_private_actual_published_certificate_recomputes_without_changing_its_payload():
    # The caller supplies the reviewed, private account-fenced snapshot. Keep
    # raw financial rows out of assertion expressions and diagnostic output.
    snapshot=json.loads(Path(os.environ['HRS_ENTRY_PROTOCOL_RAW_FIXTURE']).read_text(),parse_float=Decimal)
    snapshot['runtime']['audit_healthy']=True
    proofs=[f for f in snapshot['facts'] if f.get('kind')=='protocol_window'
            and f['payload'].get('version')==contract.CERT_VERSION]
    fact=max(proofs,key=lambda f:int(f['id']))
    payload=fact['payload']
    validated=certificate.validate_certificate(fact,snapshot['facts'],snapshot['runtime'],fact['account_id'])
    rebuilt=certificate.build_certificate(snapshot['facts'],snapshot['runtime'],account_id=fact['account_id'],
        boundary_id=payload['capture_boundary_id'],start_ms=payload['start_ms'],end_ms=payload['end_ms'],
        cutoff_ms=payload['cutoff_ms'],reviewed_by=payload['reviewed_by'])
    matches=validated==payload and rebuilt==payload
    assert matches, 'private published certificate must retain its original digest and payload'


def test_terminal_stop_proof_normalizes_raw_uuid_and_docker_nanoseconds():
    facts,runtime=protocol_fixture();a=runtime['admissions'][0]
    a['runtime_metadata'].update(account_id=a['account_id'],slot_id=a['slot_id'],
        container_id=a['container_id'],credential_fingerprint=a['credential_fingerprint'],
        host_boot_id=str(UUID(int=4)),daemon_epoch='e'*64)
    actual=dict(a['runtime_metadata'],running=False,restart_disabled=True,
                finished_at='2026-12-04T00:00:01.123456789Z')
    stop=dict(runtime['events'][0],kind='stopped',slot_id=UUID(a['slot_id']),
        event_time=actual['finished_at'],observed_at='2026-12-04T00:00:02Z',
        payload={'container_id':a['container_id'],'restart_disabled':True,'runtime_metadata':actual})
    cutoff=1796342403000
    assert certificate.validated_terminal_stop(a,[stop],account_id='default',cutoff_ms=cutoff)==1796342401123
    alive=dict(stop,kind='observed',event_time='2026-12-04T00:00:03Z',
        observed_at='2026-12-05T00:00:00Z',payload={})
    assert certificate.validated_terminal_stop(a,[stop,alive],account_id='default',cutoff_ms=cutoff) is None
