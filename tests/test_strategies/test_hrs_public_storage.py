"""使用独立测试库衡量表、索引及 TOAST，严禁指向应用数据库。"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from random import Random
from time import process_time
from urllib.parse import urlsplit
from uuid import uuid4

import pytest


def test_compact_public_default_off():
    import yaml
    compose = yaml.safe_load((Path(__file__).parents[2] / 'docker-compose.yml').read_text())
    settings = compose['services']['hrs-strategy']['environment']
    assert 'HRS_COMPACT_PUBLIC_EVIDENCE=${HRS_COMPACT_PUBLIC_EVIDENCE:-0}' in settings


def klines(seed):
    rng = Random(seed)
    rows = []
    for i in range(300):
        ts = 1700000000000 + (i + seed) * 60000
        prices = [f'{rng.uniform(49, 51):.6f}' for _ in range(4)]
        rows.append([ts, *prices, f'{rng.random():.5f}', ts+59999, f'{rng.random():.6f}',
                     rng.randrange(500), f'{rng.random():.6f}', f'{rng.random():.6f}', '0'])
    return dict(path='/fapi/v1/klines', params=dict(interval='1m', symbol='TESTUSDT'), response=rows)


@pytest.mark.asyncio
async def test_public_storage_pg(monkeypatch, tmp_path):
    import asyncpg
    from strategies.hrs import decision_capture as capture

    dsn = os.environ.get('HRS_STORAGE_TEST_DSN')
    if not dsn:
        pytest.skip('需要独立的本地 hrs_storage_tests 库')
    endpoint = urlsplit(dsn)
    assert endpoint.hostname == '127.0.0.1' and endpoint.path == '/hrs_storage_tests'
    assert not endpoint.query and not endpoint.fragment
    conn = await asyncpg.connect(dsn)
    migration = Path(__file__).parents[2] / 'database/postgres/migrations/2026-11-17-hrs-decision-evidence.sql'
    ddl = migration.read_text().split('DO $$')[0]
    cases = [klines(i) for i in range(96)]
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    identities, sizes, mixed = [], [], []
    transaction = conn.transaction()
    try:
        await transaction.start()
        for flag in ('0', '1'):
            schema = 'bench_' + uuid4().hex
            await conn.execute('CREATE SCHEMA ' + schema)
            await conn.execute(ddl.replace('hrs.', schema + '.'))
            monkeypatch.setenv('HRS_COMPACT_PUBLIC_EVIDENCE', flag)

            class DB:
                async def execute(self, sql, *args):
                    return await conn.execute(sql.replace('hrs.', schema + '.'), *args)

                async def fetch_all(self, sql, *args):
                    return await conn.fetch(sql.replace('hrs.', schema + '.'), *args)

            recorder = capture.DecisionRecorder(DB())
            start = process_time()
            for i, payload in enumerate(cases):
                at = now + timedelta(seconds=i)
                await recorder.record('bench', 'public_market_response', payload, as_of=at, available_at=at)
            cpu = process_time() - start
            table = schema + '.hrs_decision_evidence'
            data = await conn.fetch('SELECT * FROM ' + table + ' ORDER BY event_time')
            assert len(data) == len(cases)
            # 取两种真实 JSONB 文本，旧行的空格及键序由 PostgreSQL 决定。
            mixed.append(dict(data[int(flag)]))
            identities.append([(r['evidence_id'], r['payload_sha256']) for r in data])
            size = await conn.fetchval('SELECT pg_total_relation_size($1::regclass)', table)
            sizes.append(size)
            print('开关', flag, '总字节', size, '客户端写入 CPU 秒', round(cpu, 4))
            for i, row in enumerate(data):
                payload = capture.restore_public_payload(row['payload'], row['payload_sha256'])
                assert json.loads(payload) == cases[i]
        assert identities[0] == identities[1]
        assert sizes[1] < sizes[0]
        from ai_tuner.hrs_evidence_export import read_evidence_sources
        from ai_tuner.replay.hrs_evidence_archive import EvidenceArchive
        from tests.test_ai_tuner_mvp.test_hrs_evidence_export import _PublicRows

        for row in mixed:
            row.pop('recorded_at')
        assert capture.PUBLIC_MARKER not in json.loads(mixed[0]['payload'])
        assert capture.PUBLIC_MARKER in json.loads(mixed[1]['payload'])

        class MixedSource(_PublicRows):
            async def fetchrow(self, query, *args):
                rows = await self.fetch(query)
                return dict(expected_count=len(rows), first_event=now if rows else None,
                            last_event=now + timedelta(seconds=1) if rows else None)

        for archived in (False, True):
            export = await read_evidence_sources(
                MixedSource(mixed), 'test', window_start=now, as_of=now+timedelta(hours=1),
                archive_root=tmp_path/'archive' if archived else None)
            if archived:
                with EvidenceArchive.open(export['evidence_archive']['path']) as archive:
                    restored = list(archive.iter_records('decision_evidence'))
            else:
                restored = export['decision_evidence']
            assert len(restored) == 2
            for i, row in enumerate(restored):
                item = row['payload'] if archived else json.loads(row['payload'])
                assert item == cases[i]
                assert capture.canonical_payload(item)[1] == row['payload_sha256'] == mixed[i]['payload_sha256']
    finally:
        try:
            await transaction.rollback()
        finally:
            await conn.close()
