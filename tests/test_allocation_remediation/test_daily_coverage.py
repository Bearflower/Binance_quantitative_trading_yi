import hashlib
import json
import os
from urllib.parse import urlsplit

import asyncpg
import pytest
from ai_tuner.allocation import activity_evidence as a, daily_coverage as d

def digest(rows):
    h=hashlib.sha256()
    rows.update_digest(h)
    return h.hexdigest()

def packet(items):
    body=json.dumps(items)
    return dict(seq=1,total=1,n=len(items),payload=body,
                fingerprint=hashlib.sha256(body.encode()).digest())

class Fake:
    def __init__(self,rows):
        self.rows=rows
    async def consume_readonly(self,query,*args,consume):
        for row in self.rows:
            consume(row)

async def read(db,account='default'):
    return await d.read(db,account,a._ActivityCursors(),a._json,lambda *args:None,lambda *args:None)

@pytest.fixture
def reset(monkeypatch):
    monkeypatch.setattr(d,'_previous',{})
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','200')
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default')

@pytest.mark.asyncio
@pytest.mark.parametrize('change',[dict(seq=2),dict(total=2),dict(n=3),dict(payload=None),
    dict(fingerprint=b'a'*32),dict(payload='[]'),dict(total=0),dict(n=0)])
async def test_incomplete_blocks(change,reset):
    row=packet([['default',None,'ETH',True,'ok',300,200,'fapi/userTrades']])
    with pytest.raises(ValueError):
        await read(Fake([dict(row,**change)]))
    assert not d._previous

@pytest.mark.asyncio
async def test_account_and_failed_attempt(reset):
    row=packet([['default',None,'ETH',True,'ok',300,200,'fapi/userTrades']])
    await read(Fake([row]))
    before=d._previous
    for bad in [[],[row,row],[dict(row,total=2)]]:
        with pytest.raises(ValueError):
            await read(Fake(bad))
        assert d._previous is before
    for r in [row,dict(row,payload=None)]:
        with pytest.raises(ValueError):
            await read(Fake([r]),'another')

@pytest.mark.asyncio
async def test_gap_and_cutover(monkeypatch,reset):
    rows=[]
    for src,left,right,ok in [('userTrades',100,180,True),('userTrades',170,199,True),
         ('fapi/userTrades',200,210,True),('fapi/userTrades',210,211,False),
         ('fapi/userTrades',211,220,True),('fapi/userTrades',220,299,True)]:
        rows.append(['default',None,'ETH',ok,'ok',right,left,src])
    r=packet(rows)
    original=[dict(zip(d._FIELDS,item)) for item in rows]
    for cutover in ('200','180',''):
        monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS',cutover)
        got=await read(Fake([r if not d._previous else dict(r,payload=None)]))
        for left in (100,180,199,200,210,211):
            for right in (200,210,211,212,299,300):
                if left<right:
                    args=('default','ETH',left,right)
                    assert a._covered(original,*args)==a._covered(got,*args)
        assert digest(got)==a._digest(original)

@pytest.mark.asyncio
async def test_postgres_live_mutations(reset):
    url=os.environ.get('ENTRY_ACTIVITY_TEST_DSN')
    if not url:
        pytest.skip('ENTRY_ACTIVITY_TEST_DSN 未配置，跳过本机 PostgreSQL 实测')
    assert urlsplit(url).hostname=='127.0.0.1' and urlsplit(url).path=='/entry_activity_tests'
    c=await asyncpg.connect(url)
    class Reader:
        async def consume_readonly(self,q,*args,consume):
            self.changed=0
            async with c.transaction(readonly=True):
                async for row in c.cursor(q,*args,prefetch=3):
                    if row['payload'] is not None:self.changed+=row['n']
                    consume(row)
    db=Reader()
    async def compare():
        rows=await read(db)
        old=[dict(r) for r in await c.fetch(a._DAILY_FILL_CURSORS,'default',list(a.FILL_SOURCES))]
        assert digest(rows)==a._digest(old)
        for symbol in ('ETH','BTC'):
            for start,end in [(100,200),(100,799),(200,800),(255,300)]:
                assert a._covered(rows,'default',symbol,start,end)==a._covered(old,'default',symbol,start,end)
        return digest(rows)
    try:
        await c.execute('''CREATE SCHEMA IF NOT EXISTS trading;
          DROP TABLE IF EXISTS trading.execution_fact_cursor;
          CREATE TABLE trading.execution_fact_cursor(id bigserial,account_id text,source text,
          income_type text,symbol text,window_start_ms bigint,covered_until_ms bigint,
          page_complete boolean,request_status text)''')
        await compare()
        await c.execute("""INSERT INTO trading.execution_fact_cursor
          SELECT i,'default','fapi/userTrades',NULL,'ETH',i,i+1,true,'ok' FROM generate_series(200,799) i""")
        before=await compare()
        assert db.changed==600
        assert await compare()==before and db.changed==0
        await c.execute("UPDATE trading.execution_fact_cursor SET page_complete=false WHERE id=273")
        assert await compare()!=before and db.changed==256
        await c.execute("UPDATE trading.execution_fact_cursor SET page_complete=true WHERE id=273")
        assert await compare()==before
        await c.execute("INSERT INTO trading.execution_fact_cursor VALUES (10,'default','userTrades',NULL,'ETH',100,199,true,'ok')")
        assert await compare()!=before and db.changed==1
        await c.execute("DELETE FROM trading.execution_fact_cursor WHERE id=10")
        assert await compare()==before and db.changed==0
        await c.execute("UPDATE trading.execution_fact_cursor SET symbol='BTC' WHERE id=273")
        assert await compare()!=before
        d._previous={}
        await compare()
        assert db.changed==600
    finally:
        await c.close()

@pytest.mark.asyncio
async def test_daily_completed_and_late_gap(reset,monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    from ai_tuner.monitor import history_process
    monkeypatch.setattr(history_process,'_pressure',lambda *args:False)
    from datetime import datetime,timezone
    strategy='btc_eth_aggressive'
    facts=[
        dict(id=1,account_id='default',kind='capture_boundary',observed_at=datetime.fromtimestamp(0,timezone.utc),payload={}),
        dict(id=2,account_id='default',created_by='synthetic_admin',kind='protocol_window',payload=dict(
            capture_boundary_id=1,all_entry_paths_before_submit=True,reviewed_by='test',source_id='test',
            symbols=['ETH'],symbol_universe_complete=True,strategy_ids=[strategy],start_ms=200,end_ms=300)),
        dict(id=3,account_id='default',kind='collection_batch',payload=dict(
            source=a.SOURCE,finished_ms=300,candidate_count=0,candidate_sha256=a._digest([]),
            credential_fingerprint='a'*64,succeeded_client_order_ids=[]))]
    class DB:
        async def consume_readonly(self,q,*args,consume):
            if q==d.SQL:
                block=packet(self.rows)
                if block['fingerprint'] in args[2]:
                    block['payload']=None
                consume(block)
            elif 'entry_activity_source_fact' in q:
                for f in facts:consume(f)
        async def fetch_all(self,q,*args):
            return [{'healthy':True}]
    db=DB()
    db.rows=[['default',None,'ETH',True,'ok',250,200,'fapi/userTrades'],
             ['default',None,'ETH',True,'ok',300,250,'fapi/userTrades']]
    for valid in (True,True,False,True):
        db.rows[0][3]=valid
        original=[dict(zip(d._FIELDS,row)) for row in db.rows]
        expected=a.project_activity_evidence([],[],[],original,facts,'default',200,300,[strategy])
        actual=await a.read_activity_evidence(db,'default',200,300,[strategy],daily_fill_projection=True)
        assert expected==actual
        assert actual[strategy]['coverage_complete'] is valid
        assert actual[strategy]['owned_entry_fills']==(0 if valid else None)
    monkeypatch.setattr(a,'_MAX_ACTIVITY_ROWS',1)
    low=await a.read_activity_evidence(db,'default',200,300,[strategy],daily_fill_projection=True)
    assert 'activity_rows_budget_exceeded' in low[strategy]['reasons']
