"""Mixed PG15 proof. Run only on the disposable loopback database."""
import json
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest

from shared.hrs_equity_storage import equity_payload_sql, split_equity, write_equity
from strategies.hrs.decision_capture import DecisionRecorder
from strategies.hrs.equity_evidence import canonical
from ai_tuner.hrs_evidence_export import _restore_public_row, DataBlocked

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT/'database/postgres/migrations'


def document(i):
    varying = dict(valuation_sha256=str(i)*64,valuation_available_at=str(i))
    return dict(account_id='default',result=dict(ledger_version=i),
                history_gap_bounds=dict(account_id='default', version='hrs_conservative_gap_bounds_v1',
                    receipts=[{'proof':'資料'*3000}],bounds=[dict(i=n,**varying) for n in [2,1]],**varying),
                historical_income_report={'coverage':True},order_owners=['a'])


def test_unsupported_shapes_and_modes_fail_closed(monkeypatch):
    asset = document(1)
    asset['history_gap_bounds']['bounds'][0]['valuation_sha256']='different'
    assert split_equity(canonical(asset)[0]) is None
    assert split_equity('{}') is None
    monkeypatch.setenv('HRS_EQUITY_STORAGE','unknown')
    with pytest.raises(ValueError):
        equity_payload_sql()


def test_contract(tmp_path):
    from scripts.ops.hrs_storage_contract import build
    from scripts.database_permissions import validate
    build(tmp_path/'contract')
    rules=validate(json.loads((tmp_path/'contract/permissions.json').read_text()))
    assert rules['objects'][-1]['grants']['ai_tuner_snapshot_writer']=='append'
    assert rules['objects'][-2]['grants']['trading_user']=='append'
    with pytest.raises(FileExistsError):
        build(tmp_path/'contract')


@pytest.mark.asyncio
async def test_pg_storage_roundtrip_and_roles(monkeypatch):
    import asyncpg
    dsn = os.environ.get('HRS_PARTS_TEST_DSN')
    if not dsn:
        pytest.skip('requires isolated hrs_parts_tests')
    u=urlsplit(dsn)
    assert u.hostname=='127.0.0.1' and u.path=='/hrs_parts_tests' and not u.query and not u.fragment
    db=await asyncpg.connect(dsn)
    try:
        for role in ['trading_user','ai_tuner_snapshot_writer','hrs_acceptance_reader']:
            if not await db.fetchval('SELECT EXISTS(SELECT FROM pg_roles WHERE rolname=$1)',role):
                await db.execute('CREATE ROLE '+role)
        await db.execute('CREATE SCHEMA hrs; CREATE SCHEMA trading;')
        ddl=(BASE/'2026-11-17-hrs-equity-service.sql').read_text().split('CREATE TABLE IF NOT EXISTS trading.hrs_equity_evidence (')[1].split(');')[0]
        await db.execute('CREATE TABLE trading.hrs_equity_evidence ('+ddl+');')
        await db.execute((BASE/'2026-11-17-hrs-decision-evidence.sql').read_text().split('DO $$')[0])
        await db.execute('''GRANT USAGE ON SCHEMA trading,hrs TO trading_user,hrs_acceptance_reader,ai_tuner_snapshot_writer;
            GRANT SELECT,INSERT ON trading.hrs_equity_evidence TO trading_user;
            GRANT SELECT,INSERT ON hrs.hrs_decision_evidence TO ai_tuner_snapshot_writer;
            GRANT SELECT ON trading.hrs_equity_evidence,hrs.hrs_decision_evidence TO hrs_acceptance_reader;
            CREATE INDEX hrs_equity_pm_lookup_idx ON trading.hrs_equity_evidence(account_id,as_of DESC,available_at DESC)
                WHERE payload->'result' ? 'ledger_version';''')
        at=datetime.now(timezone.utc)
        await db.execute("INSERT INTO trading.hrs_equity_evidence VALUES('default','old',NULL,$1,$1,'{}')",at)
        for migration in ['equity-parts','public-bodies']:
            await db.execute((BASE/f'2026-12-14-hrs-{migration}.sql').read_text())
        monkeypatch.setenv('HRS_EQUITY_STORAGE','write')
        for i in [1,2,2]:
            raw,sha=canonical(document(i))
            async with db.transaction():
                await db.execute('SET LOCAL ROLE trading_user')
                await write_equity(db,'default',sha,'segment',at,at,raw,canonical)
        assert await db.fetchval('SELECT count(*) FROM trading.hrs_equity_parts')==1
        with pytest.raises(ValueError,match='conflict'):
            async with db.transaction():
                await write_equity(db,'default',sha,'bad',at,at,raw,canonical)
        class Adapter:
            execute=db.execute
            fetch_all=db.fetch
        recorder=DecisionRecorder(Adapter())
        data=dict(path='/fapi/v1/klines',response=['value']*2000)
        async with db.transaction():
            await db.execute('SET LOCAL ROLE ai_tuner_snapshot_writer')
            for i in [0,1,2,2]:
                monkeypatch.setenv('HRS_PUBLIC_STORAGE','legacy' if not i else 'write')
                await recorder.record(str(i),'public_market_response',data,as_of=at,available_at=at)
        assert await db.fetchval('SELECT count(*) FROM hrs.hrs_public_bodies')==1
        monkeypatch.setenv('HRS_EQUITY_STORAGE','read')
        async with db.transaction():
            await db.execute('SET LOCAL ROLE hrs_acceptance_reader')
            got=await db.fetch(f"SELECT evidence_sha256,{equity_payload_sql()} FROM trading.hrs_equity_evidence")
            assert len(got)==3
            for r in got:
                if r[0]=='old':assert r[1]=='{}'
                else:assert canonical(json.loads(r[1]))[1]==r[0]
            await db.execute('SET LOCAL enable_seqscan=off')
            plan=await db.fetch(f"""EXPLAIN SELECT {equity_payload_sql('e')} FROM trading.hrs_equity_evidence e
                WHERE account_id='default' AND payload->'result' ? 'ledger_version'
                ORDER BY as_of DESC, available_at DESC LIMIT 1""")
            assert 'hrs_equity_pm_lookup_idx' in str(plan)
            rows=await db.fetch('''SELECT kind,payload,payload_sha256,public_body_sha256,
               (SELECT body FROM hrs.hrs_public_bodies b WHERE b.payload_sha256=d.public_body_sha256) AS public_body
               FROM hrs.hrs_decision_evidence d''')
            assert len(rows)==3
            for r in rows:
                row=dict(r)
                _restore_public_row(row)
                assert json.loads(row['payload'])==data
                if r['public_body']:
                    with pytest.raises(DataBlocked):
                        _restore_public_row(dict(r,public_body=None))
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await db.execute('DELETE FROM trading.hrs_equity_parts')
    finally:
        await db.close()


def test_ordinary_decision_has_identical_byte_budget_in_mixed_mode():
    from ai_tuner.hrs_evidence_export import _bounded_decisions
    row = dict(kind='scan_start',payload={'financial_context':{}},run_id='scan')
    extra = dict(row,public_body=None,public_body_sha256=None)
    assert _bounded_decisions([extra],1000) == _bounded_decisions([row],1000)
    assert extra == row
