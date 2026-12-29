"""Replay the 57-character grid close reason against an isolated PG15 cluster."""
import datetime as dt
import os
from pathlib import Path

import asyncpg
import pytest

from strategies.grid.execution.pg_projection import ORDER_UPSERT


@pytest.mark.asyncio
async def test_close_reason_replay_and_repeat_migration():
    # Use a new empty database in the disposable regression cluster only.
    socket = os.environ.get("GRID_REPLAY_TEST_SOCKET")
    if not socket:
        pytest.skip("requires isolated grid replay cluster")
    assert Path(socket).parent == Path("/tmp") and Path(socket).name.startswith("refactor.")
    db = await asyncpg.connect(host=socket,port=55432,user="tester",database="grid_replay_tests")
    sql = Path(__file__).resolve().parents[2]/"database/postgres/init-scripts"
    migration = (sql/"20-grid-close-reason.sql").read_text()
    reason = "grid_pause_reduce_only;source=" + "eg-" + "a"*24
    assert len(reason)==57
    args = ("demo","eg-replay",1,"123",None,"SELL","LIMIT",1,2,0,"FILLED",
            dt.datetime(2026,12,14),1,None,reason)
    try:
        assert not await db.fetchval("SELECT to_regclass('trading.trade_records')")
        await db.execute((sql/"03-create-trade-records.sql").read_text())
        await db.execute("""
            ALTER TABLE trading.trade_records ALTER COLUMN close_reason TYPE varchar(20),
              ADD COLUMN client_order_id text, ADD COLUMN grid_epoch_id bigint;
            CREATE UNIQUE INDEX replay_key ON trading.trade_records(account_id,strategy,client_order_id)
              WHERE client_order_id IS NOT NULL;
            INSERT INTO trading.trade_records(strategy,symbol,side,order_type,close_reason)
              VALUES ('existing','ETHUSDT','SELL','LIMIT','historical');
        """)
        with pytest.raises(asyncpg.StringDataRightTruncationError):
            await db.execute(ORDER_UPSERT,*args)
        for _ in range(2):
            await db.execute(migration)
            await db.execute(ORDER_UPSERT,*args)
        rows = await db.fetch("SELECT close_reason FROM trading.trade_records ORDER BY id")
        assert [row[0] for row in rows]==["historical",reason]
    finally:
        await db.close()
