"""Migrate the two existing check constraints without changing any facts/ACLs."""
from pathlib import Path
from decimal import Decimal
import pytest
from tests.test_accounting.test_runtime_cutover import isolated_runtime_pool

ROOT=Path(__file__).resolve().parents[2]
MIGRATION=ROOT/'database/postgres/migrations/2026-12-02-dividend-funding-attribution.sql'

@pytest.mark.asyncio
async def test_dividend_attribution_schema_migration_preserves_old_rows_and_append_only(isolated_runtime_pool):
    pool=isolated_runtime_pool
    await pool.execute('CREATE SCHEMA trading')
    for name in ('16-reviewed-income-attribution.sql','19-derived-income-attribution.sql'):
        old=(ROOT/'database/postgres/init-scripts'/name).read_text().replace(", 'SPECIAL_FUNDING_FEE'",'')
        await pool.execute(old)
    await pool.execute("INSERT INTO trading.derived_income_attribution(account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc,method,evidence,algorithm_version) VALUES ('main','FUNDING_FEE',1,'btc_eth','ABCUSDT',-.1,'USDT',now(),'verified_position_interval','{}',1)")
    before=dict(await pool.fetchrow('SELECT * FROM trading.derived_income_attribution WHERE tran_id=1'))
    acl=await pool.fetchval("SELECT relacl::text FROM pg_class WHERE oid='trading.derived_income_attribution'::regclass")
    sql=MIGRATION.read_text()
    await pool.execute(sql);await pool.execute(sql)
    assert dict(await pool.fetchrow('SELECT * FROM trading.derived_income_attribution WHERE tran_id=1'))==before
    assert await pool.fetchval("SELECT relacl::text FROM pg_class WHERE oid='trading.derived_income_attribution'::regclass")==acl
    await pool.execute("INSERT INTO trading.derived_income_attribution(account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc,method,evidence,algorithm_version) VALUES ('main','SPECIAL_FUNDING_FEE',2,'btc_eth','ABCUSDT',-.12,'USDT',now(),'verified_position_interval','{}',1)")
    await pool.execute("INSERT INTO trading.reviewed_income_attribution(account_id,income_type,tran_id,strategy,symbol,income,asset,event_time_utc,evidence,reviewed_by) VALUES ('main','SPECIAL_FUNDING_FEE',2,'btc_eth','ABCUSDT',-.12,'USDT',now(),'{}','test')")
    import asyncpg
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute("INSERT INTO trading.derived_income_attribution SELECT account_id,'UNKNOWN',3,strategy,symbol,income,asset,event_time_utc,method,evidence,algorithm_version,created_at FROM trading.derived_income_attribution WHERE tran_id=1")
    with pytest.raises(asyncpg.RaiseError,match='insert-only'):
        await pool.execute('UPDATE trading.derived_income_attribution SET income=0 WHERE tran_id=1')
    assert await pool.fetchval('SELECT income FROM trading.derived_income_attribution WHERE tran_id=2')==Decimal('-.12')


@pytest.mark.asyncio
async def test_dividend_migration_rejects_unreviewed_constraint_and_runtime_ddl(isolated_runtime_pool):
    import asyncpg
    pool=isolated_runtime_pool
    await pool.execute('CREATE SCHEMA trading')
    for name in ('16-reviewed-income-attribution.sql','19-derived-income-attribution.sql'):
        await pool.execute((ROOT/'database/postgres/init-scripts'/name).read_text())
    async with pool.acquire() as connection:
        await connection.execute('SET ROLE trading_user')
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await connection.execute('ALTER TABLE trading.derived_income_attribution DROP CONSTRAINT derived_income_attribution_income_type_check')
        finally:await connection.execute('RESET ROLE')
    await pool.execute("ALTER TABLE trading.reviewed_income_attribution DROP CONSTRAINT reviewed_income_attribution_income_type_check; ALTER TABLE trading.reviewed_income_attribution ADD CONSTRAINT reviewed_income_attribution_income_type_check CHECK(income_type IN ('UNKNOWN'))")
    with pytest.raises(asyncpg.RaiseError,match='unexpected income type definition'):
        await pool.execute(MIGRATION.read_text())
    definition=await pool.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='trading.reviewed_income_attribution'::regclass AND conname='reviewed_income_attribution_income_type_check'")
    assert 'UNKNOWN' in definition and 'SPECIAL_FUNDING_FEE' not in definition
