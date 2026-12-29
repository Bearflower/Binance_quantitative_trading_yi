"""验证发布快照增量路径。数据库测试仅连接临时本地库。"""
import fcntl
import os
import subprocess
from urllib.parse import urlsplit
from uuid import UUID

import pytest

from scripts import hrs_entry_protocol_publish as pub
from scripts.hrs_entry_protocol_host import HostAdapterError, PsqlSession, CopyLimitError, quote

TABLES = {
    'facts': 'entry_activity_source_fact',
    'admissions': 'entry_protocol_runtime_admission',
    'boots': 'entry_protocol_boot_claim',
    'events': 'entry_protocol_runtime_event',
    'transports': 'entry_protocol_transport_receipt',
}


class Measured:
    def __init__(self, db):
        self.db = db
        self.batches = []

    def copy_json_stream(self, sql):
        sent = []
        self.batches.append(sent)
        for marker, body in self.db.copy_json_stream(sql):
            if marker != '__meta__':
                sent.append(marker)
            yield marker, body


@pytest.fixture
def db():
    raw = os.getenv('HRS_PUBLISHER_TEST_DSN')
    if not raw:
        pytest.skip('需要本地 HRS_PUBLISHER_TEST_DSN 临时库')
    u = urlsplit(raw)
    assert u.scheme == 'postgresql' and u.hostname in ('127.0.0.1', '::1', 'localhost')
    assert u.path == '/hrs_publisher_race_tests' and not u.query and not u.fragment

    def local(_cmd, **kw):
        # 防止继承 PGHOSTADDR 或 PGSERVICE 改写已核实的回环地址。
        env = {k: v for k,v in os.environ.items() if not k.startswith('PG') or k == 'PGPASSWORD'}
        env.update(PGHOST=u.hostname, PGPORT=str(u.port or 5432),
                   PGDATABASE='hrs_publisher_race_tests')
        if u.username:
            env['PGUSER'] = u.username
        if u.password:
            env['PGPASSWORD'] = u.password
        return subprocess.Popen(['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1'], env=env, **kw)

    with PsqlSession(popen=local) as conn:
        # 临时表结构和样本都在同一事务内，连接关闭时不保留改动。
        conn.execute('BEGIN; DROP SCHEMA IF EXISTS trading CASCADE; CREATE SCHEMA trading')
        for table in TABLES.values():
            conn.execute(f"""CREATE TABLE trading.{table} (
                id bigint PRIMARY KEY, account_id text, generation bigint,
                slot_id uuid, receipt_id uuid, kind text, payload jsonb,
                observed_at timestamptz DEFAULT clock_timestamp())""")
        yield conn


def insert(db, tag, n, *, account='default', kind=None):
    kind = kind or ('capture_boundary' if tag == 'facts' else 'observed')
    db.execute(f"""INSERT INTO trading.{TABLES[tag]}
      (id,account_id,generation,slot_id,receipt_id,kind,payload)
      VALUES ({n},{quote(account)},{n},'{UUID(int=3)}','{UUID(int=n)}',{quote(kind)},
              '{{"金额":123456789.123456789000,"text":"首行\\n末行"}}')""")


def compare(db, got):
    expected = pub._snapshot(db, 'default')
    assert got['facts'] == expected['facts']
    assert got['runtime'] == expected['runtime']
    assert pub._ms(got['observed_at']) <= pub._ms(expected['observed_at'])


def test_incremental_snapshot_reuses_five_families_and_detects_low_insert(db, tmp_path):
    meter = Measured(db)

    def snapshot():
        result = pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path)
        compare(db, result)
        return result

    snapshot()
    assert meter.batches == [[]]
    for key in TABLES:
        insert(db, key, 10)
        insert(db, key, 11, account='other')
    insert(db, 'facts', 12, kind='collection_batch')
    got = snapshot()
    assert sorted(meter.batches[-1]) == sorted(TABLES)
    assert str(got['facts'][0]['payload']['金额']) == '123456789.123456789000'
    snapshot()
    assert meter.batches[-1] == []
    for key in TABLES:
        insert(db, key, 20)
    snapshot()
    assert sorted(meter.batches[-1]) == sorted(TABLES)
    snapshot()
    assert meter.batches[-1] == []
    for tag in TABLES:
        insert(db, tag, 1, kind='intent_state' if tag == 'facts' else 'continuity_gap')
        got = snapshot()
        assert tag in meter.batches[-1]
        snapshot()
        assert meter.batches[-1] == []
    assert got['runtime']['events'][0]['kind'] == 'continuity_gap'
    assert len(meter.batches) == 15


def test_prefix_cannot_hide_data_tampering_or_delete(db, tmp_path):
    meter = Measured(db)
    for tag in TABLES:
        insert(db, tag, 1)
    pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path)
    files = list(tmp_path.glob('*'))
    assert len(files) == 1
    file = files[0]
    assert file.stat().st_mode & 0o777 == 0o600
    file.write_bytes(file.read_bytes().replace(b'observed"', b'missing"'))
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    assert 'events' in meter.batches[-1]
    db.execute("UPDATE trading.entry_protocol_runtime_event SET kind='source_denied'")
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    assert 'events' in meter.batches[-1]
    db.execute("DELETE FROM trading.entry_protocol_runtime_event")
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    file.write_bytes(file.read_bytes()[:-8])
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    assert meter.batches[-1]


def test_multiple_digest_blocks_and_changed_early_block(db, tmp_path):
    db.execute("""INSERT INTO trading.entry_protocol_runtime_event
        (id,account_id,kind,payload) SELECT i,'default','observed','{}'
        FROM generate_series(1,2053) i""")
    meter = Measured(db)
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    insert(db, 'events', 2100, kind='missing')
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    assert meter.batches[-1] == ['events']
    db.execute("UPDATE trading.entry_protocol_runtime_event SET kind='stopped' WHERE id=1")
    compare(db, pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path))
    assert len(meter.batches[-1]) == 2054


def test_racing_writer_or_untrusted_file_never_replaces_target(db, tmp_path):
    insert(db, 'events', 1)
    store = tmp_path / 'cache'
    store.mkdir(mode=0o700)
    pub._snapshot(db,'default',prefix_cache_dir=store)
    file = next(store.iterdir())
    before = file.read_bytes()
    fd = os.open(store, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        insert(db, 'events', 2)
        compare(db, pub._snapshot(db, 'default', prefix_cache_dir=store))
        assert file.read_bytes() == before
    finally:
        os.close(fd)
    target = tmp_path / 'target'
    file.rename(target)
    file.symlink_to(target)
    compare(db, pub._snapshot(db,'default',prefix_cache_dir=store))
    assert file.is_symlink() and target.read_bytes() == before


def test_malformed_incremental_envelope_fails_closed(tmp_path):
    class Broken:
        def copy_json_stream(self, sql):
            yield '__meta__', {'observed_at':'2026-01-01T00:00:00+00:00'}
    records = Broken().copy_json_stream(None)
    reader = Broken()
    reader.copy_json_stream = lambda sql: records
    with pytest.raises(HostAdapterError):
        pub._snapshot(reader, 'default', prefix_cache_dir=tmp_path)
    assert records.gi_frame is None


def test_cli_routes_cache_only_to_publisher(monkeypatch, tmp_path):
    from contextlib import nullcontext
    seen = {}
    def capture(session, host, **kwargs):
        seen.update(kwargs)
        return dict(status='WAITING')
    monkeypatch.setattr(pub, 'PsqlSession', lambda **kwargs: nullcontext(None))
    monkeypatch.setattr(pub, 'publish', capture)
    assert pub.main(['--auto', '--prefix-cache-dir', str(tmp_path)]) == 0
    assert seen['prefix_cache_dir'] == tmp_path


@pytest.mark.parametrize('limit', ['rows','bytes'])
def test_cached_and_streamed_rows_share_the_same_limits(db, tmp_path, monkeypatch, limit):
    from scripts import hrs_entry_protocol_prefix as prefix
    insert(db, 'events', 1)
    pub._snapshot(db, 'default', prefix_cache_dir=tmp_path)
    insert(db, 'events', 2)
    if limit == 'rows':
        monkeypatch.setattr(prefix, '_MAX_COPY_ROWS', 2)
        with pytest.raises(CopyLimitError):
            pub._snapshot(db, 'default', prefix_cache_dir=tmp_path)
        assert db._process is None or db._process.poll() is not None
        return
    compare(db, pub._snapshot(db, 'default', prefix_cache_dir=tmp_path))
    # 预留原完整 CSV 数据和不足一个时钟哨兵的空间，仍应拒绝。
    rows = next(tmp_path.iterdir()).read_bytes().splitlines()
    data_size = sum(len(row) + row.count(b'"') + 3 for row in rows)
    monkeypatch.setattr(prefix, '_MAX_COPY_BYTES', data_size+1)
    with pytest.raises(CopyLimitError):
        pub._snapshot(db, 'default', prefix_cache_dir=tmp_path)


@pytest.mark.parametrize('change', ['missing', 'duplicate', 'replace', 'wrong_account'])
def test_cannot_reassemble_modified_output(db, tmp_path, change):
    insert(db, 'events', 1)
    class Drift:
        def copy_json_stream(self, sql):
            for tag, body in list(db.copy_json_stream(sql)):
                if tag == 'events':
                    if change == 'missing':
                        continue
                    if change == 'duplicate':
                        yield tag, body
                    if change == 'replace':
                        body = body.replace('observed"', 'missing"')
                    if change == 'wrong_account':
                        body = body.replace('"default"', '"other"')
                yield tag, body
    with pytest.raises(HostAdapterError):
        pub._snapshot(Drift(), 'default', prefix_cache_dir=tmp_path)
    compare(db, pub._snapshot(db, 'default', prefix_cache_dir=tmp_path))


def test_different_accounts_never_share_files_or_rows(db, tmp_path):
    insert(db, 'events', 1)
    insert(db, 'events', 2, account="oth'er")
    for account, number in [('default',1), ("oth'er",2), ('default',1)]:
        result = pub._snapshot(db, account, prefix_cache_dir=tmp_path)
        assert [row['id'] for row in result['runtime']['events']] == [number]
    assert len(list(tmp_path.iterdir())) == 2


def test_hot_prefix_does_not_skip_latest_certificate_or_final_fence(monkeypatch, tmp_path):
    import hashlib
    import json
    from datetime import datetime, timezone
    from tests.test_scripts import test_hrs_entry_protocol_publish as existing

    facts, runtime, descriptor = existing.fixture()
    proof = pub.build_certificate(facts, runtime, account_id='default', boundary_id=1,
        start_ms=1767225600001, end_ms=1767225630000, cutoff_ms=1767225780000)
    facts.append(dict(id=2, account_id='default', kind='protocol_window',
                      created_by='entry_protocol_reviewer',
                      observed_at='2026-01-01T00:03:00+00:00', payload=proof))

    class Snapshot(existing.DB):
        reads = 0
        def copy_json_stream(self, sql):
            if 'entry_protocol_boot_claim' not in sql:
                yield from super().copy_json_stream(sql)
                return
            assert not self.active and self.tx == 2 and 'sha256' in sql
            rows = {}
            expected = {}
            for name in TABLES:
                raw = [json.dumps(r) for r in (facts if name == 'facts' else runtime[name])]
                rows[name] = raw
                block = b''.join(hashlib.sha256(s.encode()).digest() for s in raw)
                expected[name] = [len(raw), hashlib.sha256(
                    hashlib.sha256(block).digest() if raw else b'').hexdigest()]
            yield '__meta__', dict(observed_at=self.now, reused=True, manifest=expected)
            if not self.reads:
                for key, group in rows.items():
                    for row in group:
                        yield key, row
            self.reads += 1

        def query_json(self, sql):
            row = super().query_json(sql)
            if 'hrs:input-counts' in sql:
                assert self.active and self.tx == 3
                row['events'] += 1
            return row
    db = Snapshot(facts, runtime)
    original = pub._certificate.validate_certificate
    calls = []
    def validate(*args):
        assert not db.active and db.tx == 2
        calls.append(True)
        return original(*args)
    monkeypatch.setattr(pub._certificate, 'validate_certificate', validate)
    for auto in (True, True, False):
        db.tx = 0
        result = pub.publish(db, existing.Host([descriptor]), account_id='default',
            prefix_cache_dir=tmp_path,
            clock=lambda: datetime(2026,1,1,0,3,tzinfo=timezone.utc),
            **({'auto': True} if auto else dict(start_ms=1767225600001, end_ms=1767225630000)))
        assert result['status'] == 'WAITING'
        assert result['reason'] == ('hourly_certificate_interval_pending' if auto
                                     else 'certificate_prefix_changed')
    assert len(calls) == 3
    assert not any("'protocol_window'" in sql for k,sql in db.calls if k == 'execute')


def test_hot_prefix_honors_original_csv_field_character_limit(db, tmp_path):
    import csv
    insert(db, 'events', 1)
    db.execute("""UPDATE trading.entry_protocol_runtime_event
                  SET payload=jsonb_build_object('text',repeat('雪',1400))""")
    meter = Measured(db)
    pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path)
    assert meter.batches[-1] == ['events']
    before = csv.field_size_limit()
    try:
        # 原始长度不足 2048 字符，但 UTF-8 超过 4096 字节。
        csv.field_size_limit(2048)
        pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path)
        assert meter.batches[-1] == []
        # 元数据仍可读取，缓存里单个超限的原始字段不能绕过正常 CSV 限额。
        csv.field_size_limit(1024)
        with pytest.raises(HostAdapterError):
            pub._snapshot(meter, 'default', prefix_cache_dir=tmp_path)
    finally:
        csv.field_size_limit(before)
