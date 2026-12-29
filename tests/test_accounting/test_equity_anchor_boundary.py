"""权益锚点和逐品种空仓证明必须独立。"""
from datetime import datetime, timezone
from decimal import Decimal
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import asyncpg
import pytest

from shared.accounting.equity_bridge import classic_position_owner, read_anchors

pytestmark = pytest.mark.asyncio


def anchors(uid="historical-uid"):
    return [dict(observation=name, total_equity=value, exchange_uid_sha256=uid)
            for name, value in (("classic_open", "13.001"), ("pm_final", "12.0009"))]


async def test_preserves_historical_uid_and_exact_amounts(monkeypatch):
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "main")
    db = SimpleNamespace(fetch_all=AsyncMock(return_value=anchors()))
    assert await read_anchors(db, 1000, "historical-uid") == (Decimal("12.0009"), Decimal("13.001"))


@pytest.mark.parametrize("rows", [
    anchors() + anchors()[:1], anchors() + anchors()[1:], anchors(""), anchors("  "), anchors(None),
    *[[dict(anchors()[0], total_equity=value), anchors()[1]] for value in ("NaN", "Infinity", "0", "-1")],
])
async def test_rejects_invalid_anchors(monkeypatch, rows):
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "main")
    with pytest.raises(ValueError):
        await read_anchors(SimpleNamespace(fetch_all=AsyncMock(return_value=rows)), 1000)


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


POSITION = dict(symbol="BTCUSDT", positionSide="BOTH", updateTime=3000, positionAmt="3")


@pytest.mark.parametrize("invalid", [stamp(999), stamp(3001), stamp(1500).replace(tzinfo=None)])
@pytest.mark.parametrize("supplied", [True, False])
async def test_invalid_flat_time_never_starts_replay(monkeypatch, invalid, supplied):
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "main")
    db = SimpleNamespace(fetch_one=AsyncMock(return_value={"flat_at": stamp(1000) if supplied else invalid}),
                         fetch_all=AsyncMock(return_value=[]))
    assert await classic_position_owner(db, POSITION, 1000, verified_flat_at=invalid if supplied else None) is None
    db.fetch_all.assert_not_awaited()


async def test_equity_does_not_prove_flat_position(monkeypatch):
    dsn = os.getenv("ENTRY_ACTIVITY_TEST_DSN")
    if not dsn:
        pytest.skip("需要独立的本地 entry_activity_tests 库")
    url = urlsplit(dsn)
    assert url.scheme in ("postgres", "postgresql") and url.hostname in ("127.0.0.1", "::1", "localhost")
    assert url.path == "/entry_activity_tests" and not url.query and not url.fragment
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "main")
    monkeypatch.setenv("BINANCE_CLASSIC_CUTOVER_MS", "1000")
    conn = await asyncpg.connect(dsn)
    tx = conn.transaction()
    try:
        await tx.start()
        # 所有读写仅访问当前连接的临时表，回滚时连同表定义一起撤销。
        await conn.execute("""
            CREATE TEMP TABLE account_mode_equity(account_id text, cutover_ms bigint, observation text,
                                                   observed_at timestamptz);
            INSERT INTO pg_temp.account_mode_equity VALUES ('main',1000,'classic_open',to_timestamp(1.1));
            CREATE TEMP TABLE position_flat_baseline(account_id text, symbol text, exchange_qty numeric,
                                                     flat_at timestamptz);
            CREATE TEMP TABLE execution_fact_cursor(source text, account_id text, income_type text, symbol text,
                window_start_ms bigint, covered_until_ms bigint, page_complete boolean, request_status text);
            INSERT INTO pg_temp.execution_fact_cursor VALUES ('fapi/userTrades','main',NULL,'BTCUSDT',1000,3001,true,'ok');
            CREATE TEMP TABLE execution_fact_fill(account_id text, symbol text, trade_id bigint, order_id bigint,
                                                  side text, qty numeric, trade_time_utc timestamptz);
            INSERT INTO pg_temp.execution_fact_fill VALUES ('main','BTCUSDT',10,20,'BUY',3,to_timestamp(2));
            CREATE TEMP TABLE trade_records(account_id text, symbol text, order_id text, strategy text,
                                            executed_at timestamp);
            INSERT INTO pg_temp.trade_records VALUES ('main','BTCUSDT','20','hrs','1970-01-01 08:00:02');
            CREATE TEMP TABLE order_strategy_evidence(account_id text, symbol text, order_id bigint,
                                                      strategy text, source_kind text);
        """)
        db = SimpleNamespace(
            fetch_one=lambda sql, *args: conn.fetchrow(sql.replace("trading.", "pg_temp."), *args),
            fetch_all=lambda sql, *args: conn.fetch(sql.replace("trading.", "pg_temp."), *args),
        )
        assert await classic_position_owner(db, POSITION, 1000) is None
        await conn.execute("""
            INSERT INTO pg_temp.position_flat_baseline VALUES
                ('other','BTCUSDT',0,to_timestamp(1.5)), ('main','ETHUSDT',0,to_timestamp(1.5)),
                ('main','BTCUSDT',1,to_timestamp(1.5)), ('main','BTCUSDT',0,to_timestamp(0.999)),
                ('main','BTCUSDT',0,to_timestamp(3.001));
        """)
        assert await classic_position_owner(db, POSITION, 1000) is None
        assert await classic_position_owner(db, POSITION, 1000, verified_flat_at=stamp(1500)) == "hrs"
        await conn.execute("INSERT INTO pg_temp.position_flat_baseline VALUES ('main','BTCUSDT',0,to_timestamp(1))")
        assert await classic_position_owner(db, POSITION, 1000) == "hrs"
    finally:
        try:
            if conn.is_in_transaction():
                await tx.rollback()
        finally:
            await conn.close()
