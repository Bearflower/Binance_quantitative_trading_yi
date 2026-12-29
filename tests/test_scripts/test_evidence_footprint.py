"""仅使用一次性本地 PostgreSQL，不复用应用凭据。"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest

SQL = Path(__file__).resolve().parents[2] / 'scripts/ops/evidence_footprint.sql'


def test_evidence_footprint():
    query = SQL.read_text()
    config = shutil.which('pg_config')
    if not config:
        pytest.skip('local PostgreSQL required')
    binaries = Path(subprocess.check_output([config, '--bindir'], text=True).strip())
    if not (binaries / 'initdb').exists():
        pytest.skip('local PostgreSQL server binaries required')
    with tempfile.TemporaryDirectory(dir='/tmp') as work:
        def run(program, *args, sql=None):
            return subprocess.run([str(binaries / program), *args], cwd=work,
                                  input=sql, text=True, stdout=subprocess.PIPE,
                                  check=True, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}).stdout

        run('initdb', '-D', 'db', '-U', 'tester', '-A', 'trust', '--no-sync')
        run('pg_ctl', '-D', 'db', '-l', 'pg.log', '-o', f"-k {work} -h ''", '-w', 'start')
        try:
            def execute(sql):
                return run('psql', '-XqAt', '-v', 'ON_ERROR_STOP=1',
                           '-h', work, '-U', 'tester', '-d', 'postgres', sql=sql)
            execute("""
                CREATE SCHEMA hrs;
                CREATE SCHEMA trading;
                CREATE TABLE hrs.hrs_decision_evidence(kind text, payload_sha256 text, payload jsonb);
                CREATE TABLE trading.hrs_equity_evidence(payload jsonb);
            """)
            empty = json.loads(execute(query))
            assert len(empty['relations']) == 2
            assert empty['sample'] == []
            execute("""
                INSERT INTO hrs.hrs_decision_evidence
                  SELECT 'public_market_response', repeat('a',64), '{"private":"SECRET"}'
                  FROM generate_series(1,20001);
                INSERT INTO trading.hrs_equity_evidence SELECT '{"private":"SECRET"}'::jsonb FROM generate_series(1,5001);
            """)
            # 只在隔离的小规模测试库中抽取全部块。
            raw = execute(query.replace('SYSTEM (0.5)', 'SYSTEM (100)').replace('SYSTEM (10)', 'SYSTEM (100)'))
            assert 'SECRET' not in raw and 'a' * 64 not in raw
            data = json.loads(raw)
            assert data['read_only'] is True
            assert data['database_bytes'] > 0
            for row in data['relations']:
                assert row['total_bytes'] >= row['heap_bytes'] + row['index_bytes'] + row['toast_bytes']
            by_kind = {row['kind']: row for row in data['sample']}
            market = by_kind['public_market_response']
            assert market['rows_seen'] == 20000
            assert market['distinct_digests'] == 1
            assert market['payload_bytes'] > 0
            assert by_kind['equity']['rows_seen'] == 5000
            assert by_kind['equity']['distinct_digests'] is None
            assert execute('SELECT count(*) FROM hrs.hrs_decision_evidence').strip() == '20001'
            execute("""
                ALTER TABLE trading.hrs_equity_evidence ADD COLUMN account_id text,
                    ADD COLUMN as_of timestamptz, ADD COLUMN available_at timestamptz;
                INSERT INTO trading.hrs_equity_evidence
                SELECT jsonb_build_object('result', '{"ledger_version":1}'::jsonb,
                       'capture', '{"inventory":"SECRET"}'::jsonb, 'SECRET', n, 'fills', n),
                       'default', now(), now() FROM generate_series(1,10) n;
            """)
            output = execute(SQL.with_name('hrs_equity_fields.sql').read_text())
            assert 'SECRET' not in output
            fields = {item['field']: item for item in map(json.loads, output.splitlines())}
            assert fields['capture.inventory']['distinct_values'] == 1
            assert fields['fills']['distinct_values'] == 8
            assert all(item['samples'] == 8 and item['read_only'] for item in fields.values())
        finally:
            run('pg_ctl', '-D', 'db', '-m', 'fast', '-w', 'stop')
