import filecmp
import gzip
import hashlib
import json
import sys

import pytest

from scripts.ops import hrs_archive_drill as drill
from scripts.ops import hrs_archive_segments as segments


DECISION, EQUITY = drill.FAMILIES
ROW = ' {"kind":"权益", "amount":1.2000}\r\n'.encode()


@pytest.fixture
def batch(tmp_path):
    source, archive, copy = (tmp_path / name for name in ("rows.jsonl", "rows.gz", "copy.jsonl"))
    source.write_bytes(ROW + b'{"seq":1}\n' + ROW)
    receipt = drill.pack(source, archive, DECISION)
    return source, archive, copy, receipt


@pytest.mark.parametrize("family", drill.FAMILIES)
def test_repeated_history(tmp_path, family):
    source, archive, copy = (tmp_path / name for name in ("raw", "gz", "copy"))
    expected = hashlib.sha256()
    with source.open("wb") as f:
        for i in range(10000):
            row = b'{"seq":%d,"payload":"' % i + b"12345678" * 128 + b'"}\n'
            expected.update(row)
            f.write(row)
    receipt = drill.pack(source, archive, family)
    assert receipt["rows"] == 10000
    assert archive.stat().st_size < receipt["raw_bytes"] == source.stat().st_size
    assert receipt["raw_sha256"] == expected.hexdigest()
    assert drill.restore(archive, copy, family, receipt) == receipt
    assert filecmp.cmp(source, copy, shallow=False)


@pytest.mark.parametrize("bad", [b"", b"{}", b"\n", b"[]\n", b"\xff\n", b'{"x":NaN}\n', b"{\n"])
def test_bad_input(tmp_path, bad):
    source = tmp_path / "raw"
    source.write_bytes(bad)
    with pytest.raises(ValueError):
        drill.pack(source, tmp_path / "gz", EQUITY)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("damage", ["truncate", "crc", "padding", "other"])
def test_damage(batch, damage):
    source, archive, copy, receipt = batch
    data = archive.read_bytes()
    damaged = {"truncate": data[:-1], "crc": data[:-8] + bytes([data[-8] ^ 1]) + data[-7:],
               "padding": data + b"\0", "other": gzip.compress(ROW)}[damage]
    archive.write_bytes(damaged)
    with pytest.raises(ValueError, match="archive digest"):
        drill.restore(archive, copy, DECISION, receipt)
    if damage != "padding":
        receipt["gzip_sha256"] = hashlib.sha256(damaged).hexdigest()
        with pytest.raises((ValueError, EOFError, gzip.BadGzipFile)):
            drill.restore(archive, copy, DECISION, receipt)
    assert set(copy.parent.iterdir()) == {source, archive}


@pytest.mark.parametrize("change", [
    {"rows": 4}, {"rows": 3.0}, {"raw_sha256": "0"*64}, {"raw_bytes": 1},
    {"raw_bytes": drill.MAX_BYTES + 1}, {"version": "old"}, {"family": EQUITY},
])
def test_bad_receipt(batch, change):
    source, archive, copy, receipt = batch
    with pytest.raises(ValueError):
        drill.restore(archive, copy, DECISION, receipt | change)
    assert set(copy.parent.iterdir()) == {source, archive}


def test_no_overwrite(batch):
    source, archive, copy, receipt = batch
    original = source.read_bytes()
    copy.symlink_to(source)
    for target in (source, archive, copy):
        with pytest.raises(FileExistsError):
            drill.pack(source, target, DECISION)
        with pytest.raises(FileExistsError):
            drill.restore(archive, target, DECISION, receipt)
    assert source.read_bytes() == original
    assert copy.is_symlink()


def test_limits(batch, monkeypatch):
    source, archive, copy, receipt = batch
    monkeypatch.setattr(drill, "MAX_LINE_BYTES", len(ROW) - 1)
    with pytest.raises(ValueError, match="limit"):
        drill.pack(source, copy, DECISION)
    with pytest.raises(ValueError, match="limit"):
        drill.restore(archive, copy, DECISION, receipt)
    monkeypatch.setattr(drill, "MAX_LINE_BYTES", len(ROW))
    drill.restore(archive, copy, DECISION, receipt)
    assert copy.read_bytes() == source.read_bytes()


def test_cli(tmp_path, monkeypatch, capsys):
    raw, gz, out, receipt = map(str, (tmp_path / x for x in ("raw", "gz", "out", "receipt")))
    (tmp_path / "raw").write_bytes(ROW)
    monkeypatch.setattr(sys, "argv", ["drill", "pack", EQUITY, raw, gz])
    drill.main()
    encoded = capsys.readouterr().out
    assert json.loads(encoded)["rows"] == 1
    (tmp_path / "receipt").write_text(encoded)
    monkeypatch.setattr(sys, "argv", ["drill", "restore", EQUITY, gz, out, "--receipt", receipt])
    drill.main()
    assert (tmp_path / "out").read_bytes() == ROW


@pytest.mark.asyncio
@pytest.mark.parametrize('family', drill.FAMILIES)
@pytest.mark.parametrize('segmented', [False, True])
async def test_pg_restore_into_separate_empty_table(tmp_path, family, segmented):
    """Restore exact table rows on a disposable cluster, never on a live schema."""
    import os
    from pathlib import Path
    from urllib.parse import urlsplit
    import asyncpg

    dsn = os.getenv('HRS_STORAGE_TEST_DSN')
    if not dsn:
        pytest.skip('requires local hrs_storage_tests')
    url = urlsplit(dsn)
    assert url.hostname == '127.0.0.1' and url.path == '/hrs_storage_tests'
    assert not url.query and not url.fragment
    root = Path(__file__).resolve().parents[2] / 'database/postgres/migrations'
    if family == DECISION:
        ddl = (root/'2026-11-17-hrs-decision-evidence.sql').read_text()
        table = 'hrs.hrs_decision_evidence'
        fields = "i::text, 'r', 'public_market_response', 'X', now(), now(), repeat('1',64), payload, now()"
    else:
        ddl = (root/'2026-11-17-hrs-equity-service.sql').read_text()
        table = 'trading.hrs_equity_evidence'
        fields = "'default', lpad(i::text,64,'0'), null, now(), now(), payload"
    definition = ddl.split('CREATE TABLE IF NOT EXISTS '+table, 1)[1].split(';', 1)[0]
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute('CREATE TEMP TABLE original_rows '+definition)
            await conn.execute('CREATE TEMP TABLE restored_rows '+definition)
            await conn.execute(f"""
                INSERT INTO original_rows SELECT {fields}
                FROM (SELECT i, jsonb_build_object('price',1.23456789123456789123456789,
                      'data',repeat('证明',2000),'id',i) payload FROM generate_series(1,150) i) s
            """)
            source, archive, copy = [tmp_path / n for n in ('dump', 'batch.gz', 'restored')]
            order = ', '.join(f'{key} COLLATE "C"' for key in segments.KEYS[family])
            with source.open('wb') as handle:
                async for row in conn.cursor(f'SELECT row_to_json(t)::text FROM original_rows t ORDER BY {order}'):
                    handle.write(row[0].encode() + b'\n')
            if segmented:
                head = None
                for _ in range(5):
                    receipt = segments.advance(source, archive, family, rows=31, after=head)
                    head = receipt["head"]
                assert receipt["done"]
                segments.restore(archive, copy, family, head)
                assert filecmp.cmp(source, copy, shallow=False)
            else:
                receipt = drill.pack(source, archive, family)
                drill.restore(archive, copy, family, receipt)
            with copy.open('rb') as handle:
                await conn.executemany('INSERT INTO restored_rows SELECT * FROM '
                    'jsonb_populate_record(NULL::restored_rows,$1::jsonb)',
                    ((line.decode(),) for line in handle))
            assert await conn.fetchval('SELECT count(*) FROM restored_rows') == receipt['rows'] == 150
            assert not await conn.fetchval('''SELECT EXISTS(
                (SELECT * FROM original_rows EXCEPT ALL SELECT * FROM restored_rows)
                UNION ALL (SELECT * FROM restored_rows EXCEPT ALL SELECT * FROM original_rows))''')
    finally:
        await conn.close()
