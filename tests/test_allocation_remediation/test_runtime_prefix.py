"""仅在回环临时库验证 AI 运行证据增量读取和原活动读限额。"""
import asyncio
from datetime import timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import pytest
import pytest_asyncio

from ai_tuner.allocation import activity_evidence as activity
from shared.database import DatabaseManager

_TABLES = {
    'admissions': 'runtime_admission',
    'boots': 'boot_claim',
    'events': 'runtime_event',
    'transports': 'transport_receipt',
}
_FACT = {'kind': 'protocol_window', 'payload': {'version': activity.CERT_VERSION}}
_SLOT = '11111111-1111-4111-8111-111111111111'
_BOOT = '22222222-2222-4222-8222-222222222222'


@pytest_asyncio.fixture
async def conn():
    dsn = os.getenv('ENTRY_PROTOCOL_TEST_DSN')
    if not dsn:
        pytest.skip('请使用本机隔离 ENTRY_PROTOCOL_TEST_DSN')
    endpoint = urlsplit(dsn)
    assert endpoint.hostname in ('127.0.0.1','localhost','::1')
    assert endpoint.path == '/entry_protocol_tests' and not endpoint.query and not endpoint.fragment
    db = await asyncpg.connect(dsn)
    try:
        tx=db.transaction()
        await tx.start()
        await db.execute("""SET LOCAL TIME ZONE 'Asia/Shanghai';
            DROP SCHEMA IF EXISTS trading CASCADE; CREATE SCHEMA trading;
            CREATE TABLE trading.entry_activity_source_fact(id bigint PRIMARY KEY);
            INSERT INTO trading.entry_activity_source_fact VALUES (1)""")
        migration = Path(__file__).resolve().parents[2]/'database/postgres/migrations/2026-12-04-hrs-entry-protocol.sql'
        ddl = migration.read_text()
        await db.execute(ddl[ddl.index('CREATE TABLE IF NOT EXISTS trading.entry_protocol_runtime_admission'):
                             ddl.index('ALTER TABLE trading.entry_protocol_transport_receipt OWNER')])
        await db.execute(f"""INSERT INTO trading.entry_protocol_runtime_admission
            (id,account_id,slot_id,generation,container_id,profile_boundary_id,profile_hash,
             credential_fingerprint,producer_started_at,runtime_metadata)
            VALUES (10,'default','{_SLOT}',1,repeat('a',64),1,repeat('b',64),repeat('c',64),
                    '2026-01-01T00:00:00.12Z','{{"金额":1.2300}}');
            INSERT INTO trading.entry_protocol_boot_claim(account_id,slot_id,generation,boot_id,credential_fingerprint)
            VALUES('default','{_SLOT}',1,'{_BOOT}',repeat('c',64));
            INSERT INTO trading.entry_protocol_runtime_event
            (id,account_id,slot_id,generation,kind,event_time,event_key,payload)
            VALUES (10,'default','{_SLOT}',1,'observed','2026-01-01T00:00:01.12345Z',
                    repeat('d',64),'{{"n":0.001000,"observed":true}}');
            INSERT INTO trading.entry_protocol_transport_receipt
            (receipt_id,account_id,client_order_id,intent_fact_id,slot_id,generation,boot_id,
             profile_hash,symbol,side,quantity,order_type,limit_price)
            VALUES ('{UUID(int=1)}','default','risk_market',1,'{_SLOT}',1,'{_BOOT}',repeat('b',64),
                    'BTCUSDT','BUY',0.0100,'MARKET',NULL),
                   ('{UUID(int=2)}','default','risk_limit',1,'{_SLOT}',1,'{_BOOT}',repeat('b',64),
                    'BTCUSDT','SELL',0.0200,'LIMIT',123.45000)""")
        yield db
    finally:
        await db.close()


class Reader:
    def __init__(self, conn):
        self.conn = conn
        self.sent = []
        self.audits = 0

    async def consume_readonly(self, query, *args, consume):
        if query == activity._WINDOW_FACTS:
            consume(_FACT)
        elif 'trading.entry_protocol_' in query:
            DatabaseManager._validate_sql(None, query)
            self.sent.append([])
            async for row in self.conn.cursor(query, *args, prefetch=3):
                self.sent[-1].append(row.get('tag', 'legacy'))
                consume(row)

    async def fetch_all(self, query, *args):
        assert 'pg_trigger' in query
        self.audits += 1
        return [{'healthy': True}]


def runtime(*args, **kwargs):
    return kwargs['runtime_evidence']


async def read(reader):
    return await activity.read_activity_evidence(reader, 'default', 1, 1000, ['hrs'])


@pytest.mark.asyncio
async def test_cold_hot_delta_low_identity_and_cache_tamper(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    reader = Reader(conn)
    initial = await read(reader)
    assert len(reader.sent) == 4 and initial['audit_healthy']
    initial['transports'].sort(key=lambda row: str(row['receipt_id']))
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR', str(tmp_path))
    reader.sent.clear()
    for _ in range(2):
        got = await read(reader)
        assert reader.sent[-1][:1] == ['__meta__']
        assert got == initial and activity._json(got) == activity._json(initial)
        assert isinstance(got['events'][0]['slot_id'], UUID)
        assert got['events'][0]['event_time'].tzinfo == timezone.utc
        assert got['events'][0]['event_time'].microsecond == 123450
        assert got['transports'][0]['limit_price'] is None
        assert got['transports'][1]['limit_price'].as_tuple() == Decimal('123.45000').as_tuple()
        assert isinstance(got['admissions'][0]['runtime_metadata'], str)
        assert isinstance(got['events'][0]['payload'], str)
    assert reader.sent == [['__meta__','admissions','boots','events','transports','transports'], ['__meta__']]
    assert reader.audits == 6
    for n in (20,1):
        await conn.execute(f"""INSERT INTO trading.entry_protocol_runtime_event
            (id,account_id,slot_id,generation,kind,event_time,event_key,payload)
            VALUES({n},'default','{_SLOT}',1,'continuity_gap',now(),'{n:064x}','{{}}')""")
        result = await read(reader)
        assert any(e['id'] == n and e['kind']=='continuity_gap' for e in result['events'])
        assert reader.sent[-1].count('events') == (1 if n == 20 else 3)
    file = next(tmp_path.iterdir())
    raw = file.read_bytes()
    assert b'continuity_gap' in raw
    file.write_bytes(raw.replace(b'continuity_gap', b'observed'))
    assert (await read(reader))['events'][0]['kind']=='continuity_gap'
    assert reader.sent[-1].count('events') == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', ['rows', 'bytes'])
async def test_exact_budget_includes_prior_fact_and_unchanged_runtime(conn, tmp_path, monkeypatch, limit):
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    reader=Reader(conn)
    got=await read(reader)
    rows=[_FACT]+[row for tag in _TABLES for row in got[tag]]
    cap = len(rows) if limit=='rows' else sum(len(activity._json(r).encode()) for r in rows)
    monkeypatch.setattr(activity, '_MAX_ACTIVITY_'+limit.upper(), cap)
    assert await read(reader)==got
    monkeypatch.setattr(activity, '_MAX_ACTIVITY_'+limit.upper(), cap-1)
    result=await read(reader)
    assert 'activity_'+limit+'_budget_exceeded' in result['hrs']['reasons']
    assert reader.audits == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['ADD COLUMN new_field int', 'ALTER COLUMN quantity TYPE text USING quantity::text'])
async def test_type_or_shape_drift_blocks_even_if_cache_exists(conn, tmp_path, monkeypatch, change):
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    reader = Reader(conn)
    assert (await read(reader))['audit_healthy']
    if 'TYPE' in change:
        await conn.execute('ALTER TABLE trading.entry_protocol_transport_receipt DROP CONSTRAINT entry_protocol_transport_receipt_quantity_check')
    await conn.execute('ALTER TABLE trading.entry_protocol_transport_receipt '+change)
    assert (await read(reader))['hrs']['reasons'] == ['activity_source_unavailable']


@pytest.mark.asyncio
async def test_cancellation_waits_for_file_reader_and_releases_slot(tmp_path, monkeypatch):
    from ai_tuner.allocation import runtime_prefix as prefix
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR',str(tmp_path))
    loop=asyncio.get_running_loop()
    started=asyncio.Event()
    released=threading.Event()
    finished=threading.Event()
    original=prefix._Cache.prepare
    def slow(self):
        assert threading.current_thread() is not threading.main_thread()
        loop.call_soon_threadsafe(started.set)
        try:
            assert released.wait(4)
            return original(self)
        finally:
            finished.set()
    monkeypatch.setattr(prefix._Cache, 'prepare', slow)
    task=asyncio.create_task(read(Reader(None)))
    try:
        await asyncio.wait_for(started.wait(),1)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(.01)
        assert activity._READER_SLOT.locked() and not task.done()
    finally:
        released.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task,2)
    assert finished.is_set() and not activity._READER_SLOT.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('publish,configured', [(True,True), (False,True), (False,False)])
async def test_only_read_worker_receives_cache_path(monkeypatch, tmp_path, publish, configured):
    from types import SimpleNamespace
    from ai_tuner.monitor import history_process as hp
    seen = {}
    async def stop_before_start(*args, **kwargs):
        seen.update(kwargs['env'])
        raise hp.WorkerFailed('stop')
    name = 'AI_HRS_PREFIX_CACHE_DIR'
    if configured:
        monkeypatch.setenv(name, str(tmp_path))
    else:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR_SECRET', 'never-forward')
    monkeypatch.setenv('BINANCE_API_KEY', 'never-forward')
    monkeypatch.setattr(hp, '_pressure', lambda *args: False)
    monkeypatch.setattr(hp.asyncio, 'create_subprocess_exec', stop_before_start)
    db = SimpleNamespace(host='127.0.0.1', user='local', port=1, database='test', _password='never-forward')
    with pytest.raises(hp.WorkerFailed, match='stop'):
        await hp.run_worker(db, {}, dict(timeout_seconds=1, reserve_mib=1, max_worker_mib=1, poll_ms=1),
                            publish=publish)
    assert seen.get(name) == (str(tmp_path) if configured and not publish else None)
    assert 'never-forward' not in seen.values()


@pytest.mark.asyncio
async def test_complete_certificate_matches_original_and_late_gap_rejected(conn, tmp_path, monkeypatch):
    from tests.test_allocation_remediation.test_entry_protocol import fixture
    from ai_tuner.allocation.entry_protocol import build_certificate, validate_certificate
    facts, _ = fixture()
    profile = facts[0]['payload']
    await conn.execute("""DELETE FROM trading.entry_protocol_transport_receipt;
        UPDATE trading.entry_protocol_boot_claim SET claimed_at='2026-01-01T00:00:00Z',
           created_by='trading_user', credential_fingerprint=repeat('a',64);
        UPDATE trading.entry_protocol_runtime_event SET event_time='2026-01-01T00:00:02Z',
           observed_at='2026-01-01T00:00:02Z',created_by='entry_protocol_reviewer'""")
    await conn.execute("""UPDATE trading.entry_protocol_runtime_admission
        SET profile_hash=$1,credential_fingerprint=repeat('a',64),created_by='entry_protocol_reviewer',
            producer_started_at='2026-01-01T00:00:00Z',admitted_at='2026-01-01T00:00:00Z'""",
        profile['profile_hash'])
    reader = Reader(conn)
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    window = dict(account_id='default',boundary_id=1,start_ms=1767225600001,
                  end_ms=1767225601001,cutoff_ms=1767225721001)
    original = build_certificate(facts, await read(reader), **window)
    fact = dict(id=2,account_id='default',kind='protocol_window',created_by='entry_protocol_reviewer',
                observed_at='2026-01-01T00:03:00Z',payload=original)
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR', str(tmp_path))
    for _ in range(2):
        assert build_certificate(facts, await read(reader), **window) == original
        assert validate_certificate(fact,facts,await read(reader),'default') == original
    await conn.execute(f"""INSERT INTO trading.entry_protocol_runtime_event
        (id,account_id,slot_id,generation,kind,event_time,observed_at,event_key,payload)
        VALUES(1,'default','{_SLOT}',1,'continuity_gap','2026-01-01T00:00:00Z',
               '2026-01-02T00:00:00Z',repeat('e',64),'{{}}')""")
    assert validate_certificate(fact,facts,await read(reader),'default') is None


@pytest.mark.asyncio
async def test_metadata_not_accepted_as_evidence_when_delta_lost(conn, tmp_path, monkeypatch):
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR', str(tmp_path))
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    class Broken(Reader):
        async def consume_readonly(self,query,*args,consume):
            def cut(row):
                if row.get('tag') != 'events':
                    consume(row)
            await super().consume_readonly(query,*args,consume=cut)
    reader = Broken(conn)
    result = await read(reader)
    assert result['hrs']['reasons'] == ['activity_source_unavailable']
    assert reader.audits == 0
    assert len((await read(Reader(conn)))['events']) == 1


def test_hot_runtime_records_share_fixed_column_names():
    from ai_tuner.allocation.runtime_prefix import _decode
    sample = dict(id=1, account_id='default', slot_id=_SLOT, generation=1,
                  kind='observed', event_time='2026-01-01T00:00:00.1+00:00',
                  observed_at='2026-01-01T00:00:01.2+00:00', event_key='a'*64,
                  payload='{}', created_by='entry_protocol_reviewer')
    first, second = [_decode('events', json.dumps(sample).encode(), 'default') for _ in range(2)]
    assert first == second
    assert all(a is b for a,b in zip(first, second))
    assert first['account_id'] is second['account_id']


def test_corrupt_cache_readline_bounded_before_split(tmp_path, monkeypatch):
    from io import BytesIO
    from ai_tuner.allocation import runtime_prefix as prefix

    monkeypatch.setattr(prefix, '_MAX_CACHE_LINE_BYTES', 64, raising=False)
    class Probe(BytesIO):
        def readline(self, size=-1):
            assert 0 < size <= 65
            return super().readline(size)

    cache = prefix._Cache(tmp_path, 'default', None, 650_000, 320 * 1024 * 1024)
    cache.stream = Probe(b'events\t'+b'a'*56+b'\n')
    assert list(cache._lines()) == [('events', b'a'*56)]
    for ending in (b'\n', b''):
        cache.stream = Probe(b'events\t'+b'a'*4096+ending)
        with pytest.raises(ValueError):
            list(cache._lines())
        assert cache.stream.tell() == 65


@pytest.mark.asyncio
async def test_oversize_cache_rebuild_and_large_database_row_not_cached(conn, tmp_path, monkeypatch):
    from ai_tuner.allocation import runtime_prefix as prefix
    monkeypatch.setenv('AI_HRS_PREFIX_CACHE_DIR',str(tmp_path))
    monkeypatch.setattr(prefix, '_MAX_CACHE_LINE_BYTES', 2048, raising=False)
    monkeypatch.setattr(activity, 'project_activity_evidence', runtime)
    reader = Reader(conn)
    original = await read(reader)
    file = next(tmp_path.iterdir())
    good = file.read_bytes()
    file.write_bytes(b'events\t' + b'x'*16384 + b'\n')
    assert await read(reader) == original
    assert reader.sent[-1].count('events') == 1 and file.read_bytes() == good
    await conn.execute(f"""INSERT INTO trading.entry_protocol_runtime_event
        (id,account_id,slot_id,generation,kind,event_time,event_key,payload)
        SELECT n,'default','{_SLOT}',1,'continuity_gap',now(),repeat(n::text,32),
               jsonb_build_object('text',repeat('雪',CASE WHEN n=21 THEN 2048 ELSE 1 END))
        FROM generate_series(20,22) n""")
    for _ in range(2):
        result = await read(reader)
        assert [r['id'] for r in result['events']] == [10,20,21,22]
        assert len(json.loads(result['events'][2]['payload'])['text']) == 2048
        assert reader.sent[-1].count('events') == 3
        assert file.read_bytes() == good
    monkeypatch.setattr(activity, '_MAX_ACTIVITY_BYTES', 8192)
    assert 'activity_bytes_budget_exceeded' in (await read(reader))['hrs']['reasons']
