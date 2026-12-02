"""Exercise original-fact preservation and explicit archive provenance in real PG."""
from pathlib import Path
from decimal import Decimal
import json
import pytest
from shared.database import DatabaseManager
from shared.execution_facts_sink import PostgresExecutionFactsSink
from scripts.restore_pm_archive import persist_plan,missing_facts,RAW_INSERT
from scripts.export_execution_facts import _parse_income_row,CursorRecord
from shared.accounting.account_cutover import INCOME_SOURCES,coverage_watermark
from tests.test_accounting.test_runtime_cutover import isolated_runtime_pool


@pytest.mark.asyncio
async def test_native_dividend_insert_raw_page_and_cursor_keep_old_facts_immutable(isolated_runtime_pool,monkeypatch):
    pool=isolated_runtime_pool
    async with pool.acquire() as connection:
        await connection.execute(Path('database/postgres/init-scripts/11-execution-facts.sql').read_text())
        await connection.execute(Path('database/postgres/migrations/2026-11-04-income-immutability.sql').read_text())
    db=DatabaseManager('unused',1,'unused','unused','unused');db.pool=pool
    native=dict(symbol='ABCUSDT',incomeType='SPECIAL_FUNDING_FEE',income='-0.12345678',asset='USDT',time=1795482001024,tranId=303,tradeId='')
    fact=_parse_income_row('main',native,INCOME_SOURCES[2])
    cutoff=1795582464000;left=1793462400000
    cursor=CursorRecord(source=INCOME_SOURCES[2],account_id='main',income_type='SPECIAL_FUNDING_FEE',symbol=None,
        window_start_ms=left,window_end_ms=cutoff-1,covered_until_ms=cutoff-1,returned_count=1,page_complete=True,request_status='ok')
    raw=(RAW_INSERT,(INCOME_SOURCES[2],'pm_archive_page','main:303',json.dumps({'rows':[native],'manifest_sha256':'a'*64}),'b'*64))
    plan=dict(missing_income=[fact],missing_fills=[],raw_queries=[raw],cursors=[cursor])
    await persist_plan(PostgresExecutionFactsSink(db),db,plan)
    old=await pool.fetchrow('SELECT * FROM trading.execution_fact_income WHERE tran_id=303')
    assert old['income']==Decimal('-0.12345678') and old['event_time_utc'].microsecond==24000
    assert missing_facts([fact],[old],'income')==[]
    plan['missing_income']=[]
    await persist_plan(PostgresExecutionFactsSink(db),db,plan)
    after=await pool.fetchrow('SELECT * FROM trading.execution_fact_income WHERE tran_id=303')
    assert dict(after)==dict(old)
    assert await pool.fetchval("SELECT count(*) FROM trading.income_ingestion_attempt WHERE state='complete'")==1
    assert await pool.fetchval("SELECT count(*) FROM trading.execution_fact_raw WHERE entity_key='pm_archive_page'")==1
    with pytest.raises(ValueError):missing_facts([fact],[dict(old,income=Decimal('1'))],'income')
    rows=[dict(r) for r in await pool.fetch('SELECT * FROM trading.execution_fact_cursor')]
    monkeypatch.setenv('TRADE_ACCOUNT_ID','main');monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS',str(cutoff))
    assert coverage_watermark(rows,'main',left,cutoff,INCOME_SOURCES,'SPECIAL_FUNDING_FEE',None)==cutoff


@pytest.mark.asyncio
async def test_older_core_rows_are_not_claimed_but_older_dividend_rows_are_checked(isolated_runtime_pool):
    from types import SimpleNamespace
    from scripts.restore_pm_archive import verify_database
    pool=isolated_runtime_pool
    async with pool.acquire() as connection:
        await connection.execute(Path('database/postgres/init-scripts/11-execution-facts.sql').read_text())
        await connection.execute("INSERT INTO trading.execution_fact_income(account_id,tran_id,symbol,income_type,income,asset,event_time_utc) VALUES ('main',1,'ABCUSDT','COMMISSION',-.1,'USDT','2026-10-01')")
    db=DatabaseManager('unused',1,'unused','unused','unused');db.pool=pool
    proof=SimpleNamespace(start=1788998400000,core_start=1793462400000,end=1795582463999)
    assert await verify_database(db,'main',proof,[],[])==([],[])
    await pool.execute("INSERT INTO trading.execution_fact_income(account_id,tran_id,symbol,income_type,income,asset,event_time_utc) VALUES ('main',2,'ABCUSDT','SPECIAL_FUNDING_FEE',-.1,'USDT','2026-10-01')")
    with pytest.raises(ValueError,match='economic income absent'):
        await verify_database(db,'main',proof,[],[])
