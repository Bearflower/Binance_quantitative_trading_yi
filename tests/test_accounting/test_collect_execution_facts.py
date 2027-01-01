from types import SimpleNamespace

import pytest

from scripts.collect_execution_facts import collect_window, MAX_CHUNK_MS


class FakeDb:
    def __init__(self, *, persisted_income_symbols=()):
        self.queries = []
        self.persisted_income_symbols = persisted_income_symbols

    async def fetch_all(self, query, *args):
        self.queries.append((query, args))
        if "execution_fact_income" in query:
            return [{"symbol": symbol} for symbol in self.persisted_income_symbols]
        return [{"symbol": "BTCUSDT"}]


class FakeExporter:
    def __init__(self):
        self.account_id = "default"
        self.income_calls = []
        self.fill_calls = []

    async def export_income(self, start, end, *, income_type):
        self.income_calls.append((start, end, income_type))
        records = [SimpleNamespace(symbol="GRIDUSDT")] if income_type == "COMMISSION" else []
        return SimpleNamespace(records=records, page_complete=True, errors=[])

    async def export_fills(self, symbol, start, end):
        self.fill_calls.append((symbol, start, end))
        return SimpleNamespace(records=[], page_complete=True, errors=[])


@pytest.mark.asyncio
async def test_collect_window_splits_pm_trade_limit_and_covers_income_and_db_symbols():
    exporter, db = FakeExporter(), FakeDb()
    start, end = 1000, 1000 + MAX_CHUNK_MS + 4000
    summary = await collect_window(exporter, db, start, end, pause_seconds=0)
    assert len(exporter.income_calls) == 6
    assert len(exporter.fill_calls) == 4
    assert {(symbol) for symbol, _, _ in exporter.fill_calls} == {"BTCUSDT", "GRIDUSDT"}
    assert all(stop - begin <= MAX_CHUNK_MS for begin, stop, _ in exporter.income_calls)
    assert all(stop - begin <= MAX_CHUNK_MS for _, begin, stop in exporter.fill_calls)
    assert summary["complete"] is True
    assert db.queries[0][1][0].tzinfo is None  # trade_records uses Beijing-naive timestamps


@pytest.mark.asyncio
async def test_collect_window_reports_incomplete_income_without_marking_success():
    class IncompleteExporter(FakeExporter):
        async def export_income(self, start, end, *, income_type):
            if income_type == "FUNDING_FEE":
                return SimpleNamespace(records=[], page_complete=False, errors=[])
            return await super().export_income(start, end, income_type=income_type)

    summary = await collect_window(IncompleteExporter(), FakeDb(), 1000, 2000, pause_seconds=0)
    assert summary["complete"] is False
    assert any("FUNDING_FEE" in item for item in summary["gaps"])


@pytest.mark.asyncio
async def test_collect_window_retries_fills_for_persisted_income_symbol():
    class CursorCompletedExporter(FakeExporter):
        async def export_income(self, start, end, *, income_type):
            return SimpleNamespace(records=[], page_complete=True, errors=[])

    exporter = CursorCompletedExporter()
    db = FakeDb(persisted_income_symbols=("RETRYUSDT",))
    await collect_window(exporter, db, 1000, 2000, pause_seconds=0)
    assert {symbol for symbol, _, _ in exporter.fill_calls} == {"BTCUSDT", "RETRYUSDT"}
    assert db.queries[1][1][0] == "default"


@pytest.mark.asyncio
async def test_single_cutover_millisecond_includes_symbol_discovery():
    exporter, db = FakeExporter(), FakeDb()
    summary = await collect_window(exporter, db, 1000, 1000, pause_seconds=0)
    assert summary["complete"] and exporter.fill_calls
    assert all(begin == end == 1000 for _, begin, end in exporter.fill_calls)
    assert (db.queries[0][1][1] - db.queries[0][1][0]).total_seconds() == .001


class ClassicDb(FakeDb):
    def __init__(self,cursors=()):
        super().__init__();self.cursors=list(cursors)
    async def fetch_all(self,query,*args):
        if 'execution_fact_cursor' in query:return self.cursors
        if 'execution_fact_income' in query:return []
        return [{'symbol':'FOXCONNUSDT'}]

class ClassicExporter(FakeExporter):
    api_client=SimpleNamespace(use_unified_account=False)
    async def export_income(self,start,end,*,income_type):
        return SimpleNamespace(records=[],page_complete=True,errors=[])

@pytest.mark.asyncio
async def test_new_classic_symbol_proves_empty_history_since_cutover(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    exporter=ClassicExporter();start=1000+MAX_CHUNK_MS+1234
    result=await collect_window(exporter,ClassicDb(),start,start+2000,pause_seconds=0)
    assert exporter.fill_calls==[('FOXCONNUSDT',start,start+2000),('FOXCONNUSDT',1000,1000+MAX_CHUNK_MS),('FOXCONNUSDT',1000+MAX_CHUNK_MS,start)]
    assert result['complete'] and result['backfill_windows']==2

@pytest.mark.asyncio
async def test_old_completed_prefix_is_not_requested_again(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    exporter=ClassicExporter();start=1000+MAX_CHUNK_MS
    cursor=dict(account_id='default',source='fapi/userTrades',income_type=None,symbol='FOXCONNUSDT',window_start_ms=1000,
                covered_until_ms=start,page_complete=True,request_status='ok')
    result=await collect_window(exporter,ClassicDb([cursor]),start,start+2000,pause_seconds=0)
    assert exporter.fill_calls==[('FOXCONNUSDT',start,start+2000)] and result['backfill_windows']==0

@pytest.mark.asyncio
async def test_backfill_is_bounded_and_failure_stays_explicit(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    exporter=ClassicExporter();start=1000+10*MAX_CHUNK_MS
    result=await collect_window(exporter,ClassicDb(),start,start+2000,pause_seconds=0)
    assert len(exporter.fill_calls)==3 and not result['complete']
    assert any('backfill_remaining:FOXCONNUSDT' in gap for gap in result['gaps'])

@pytest.mark.asyncio
async def test_failed_old_page_is_visible_but_does_not_stop_live_collection(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    start=1000+MAX_CHUNK_MS
    class FailsHistory(ClassicExporter):
        async def export_fills(self,symbol,left,right):
            self.fill_calls.append((symbol,left,right))
            return SimpleNamespace(records=[],page_complete=left>=start,errors=[])
    result=await collect_window(FailsHistory(),ClassicDb(),start,start+2000,pause_seconds=0)
    assert result['live_window_complete'] and not result['complete']
    assert any(g.startswith('backfill_error:')for g in result['gaps'])

@pytest.mark.asyncio
async def test_pending_old_symbol_survives_rolling_symbol_discovery(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    start=1000+MAX_CHUNK_MS
    class OldOnly(ClassicDb):
        async def fetch_all(self,sql,*args):
            if 'execution_fact_cursor' in sql:return []
            if 'execution_fact_income' in sql and int(args[1].timestamp()*1000)==1000:return [{'symbol':'OLDUSDT'}]
            return []
    exporter=ClassicExporter()
    result=await collect_window(exporter,OldOnly(),start,start+2000,pause_seconds=0)
    assert exporter.fill_calls==[('OLDUSDT',1000,start)]
    assert result['complete']and result['backfill_windows']==1

@pytest.mark.asyncio
async def test_actual_exporter_persists_prefix_and_resumes_across_runs(monkeypatch):
    from dataclasses import asdict
    from unittest.mock import AsyncMock
    from scripts.export_execution_facts import ExecutionFactExporter
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    class Sink:
        def __init__(self):self.saved={}
        async def save_cursor(self,c):self.saved[(c.source,c.account_id,c.income_type,c.symbol,c.window_start_ms)]=c
        async def load_cursor(self,*key):return self.saved.get(key)
        async def upsert_fills(self,rows):return len(rows)
    sink=Sink()
    class DB(ClassicDb):
        async def fetch_all(self,sql,*args):
            if 'execution_fact_cursor' in sql:return [asdict(c)for c in sink.saved.values()if c.symbol==args[1]]
            return await super().fetch_all(sql,*args)
    class Exporter(ExecutionFactExporter):
        async def export_income(self,*args,**kwargs):return SimpleNamespace(records=[],page_complete=True,errors=[])
    api=SimpleNamespace(use_unified_account=False,get_user_trades=AsyncMock(return_value=[]))
    start=1000+3*MAX_CHUNK_MS+1234
    def exporter():return Exporter(account_id='default',api_client=api,sink=sink,refresh_completed=True)
    first=await collect_window(exporter(),DB(),start,start+2000,pause_seconds=0)
    assert first['backfill_windows']==2 and not first['complete']
    api.get_user_trades.reset_mock()
    second=await collect_window(exporter(),DB(),start,start+2000,pause_seconds=0)
    assert second['backfill_windows']==2 and second['complete']
    assert [c.kwargs['start_time']for c in api.get_user_trades.await_args_list]==[start,1000+2*MAX_CHUNK_MS,1000+3*MAX_CHUNK_MS]
    api.get_user_trades.reset_mock()
    third=await collect_window(exporter(),DB(),start,start+2000,pause_seconds=0)
    assert third['backfill_windows']==0 and third['complete']
    assert api.get_user_trades.await_count==1

@pytest.mark.asyncio
async def test_pending_rotation_gives_other_symbols_budget_after_permanent_failure(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000');monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    class DB(ClassicDb):
        async def fetch_all(self,sql,*args):
            if 'execution_fact_cursor' in sql:return []
            return [{'symbol':s}for s in('AUSDT','BUSDT','CUSDT')]
    class Exporter(ClassicExporter):
        async def export_fills(self,symbol,left,right):
            self.fill_calls.append((symbol,left,right));failed=symbol=='AUSDT'and left<start
            return SimpleNamespace(records=[],page_complete=not failed,errors=[])
    start=1000+MAX_CHUNK_MS
    seen=set()
    for hour in range(3):
        exporter=Exporter();await collect_window(exporter,DB(),start,start+hour*3600000,pause_seconds=0)
        seen.update(s for s,left,right in exporter.fill_calls if left<start)
    assert seen=={'AUSDT','BUSDT','CUSDT'}


@pytest.mark.asyncio
async def test_monthly_writer_yields_between_streams(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    from scripts import collect_execution_facts as m
    db = FakeDb()
    held = []
    entries = []
    pauses = []

    @asynccontextmanager
    async def lease(database, account, *, wait_seconds):
        assert database is db and account == 'default' and not held
        held.append(account)
        entries.append(account)
        try:
            yield
        finally:
            held.pop()

    async def export(self, *args, **kwargs):
        assert held and not self._cursor_store
        self._cursor_store['stale'] = True
        return SimpleNamespace(records=[], page_complete=True, errors=[])

    async def pause(seconds):
        pauses.append((seconds, bool(held)))

    monkeypatch.setenv('EXECUTION_FACTS_DB_WRITE', 'true')
    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'default')
    monkeypatch.setattr(m, 'collector_writer_lock', lease)
    monkeypatch.setattr(m, '_maybe_open_sink', AsyncMock(return_value=(object(), db)))
    monkeypatch.setattr(m, '_maybe_close_sink', AsyncMock())
    monkeypatch.setattr(m, 'verify_collector_ledger', AsyncMock(return_value=None))
    monkeypatch.setattr(m, 'account_cutover_ms', lambda _: None)
    client = SimpleNamespace(use_unified_account=True, close=AsyncMock())
    monkeypatch.setattr(m, '_build_client_from_env', lambda **kw: (client, 0))
    monkeypatch.setattr(m.CollectorExporter, 'export_income', export)
    monkeypatch.setattr(m.CollectorExporter, 'export_fills', export)
    monkeypatch.setattr(m.asyncio, 'sleep', pause)
    args = SimpleNamespace(start_ms=1000, end_ms=2000, account_id='default',
                           pause_seconds=.5, page_limit=1000)
    assert await m._run(args) == 0
    assert len(entries) == len(pauses) > 1 and not held
    assert set(pauses) == {(.5, False)}


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['timeout', 'cancel'])
async def test_monthly_writer_releases_only_after_export_stops(monkeypatch, operation):
    import asyncio
    from contextlib import asynccontextmanager
    from scripts import collect_execution_facts as m

    events = []
    ready = asyncio.Event()

    @asynccontextmanager
    async def lease(*args, **kwargs):
        events.append('locked')
        try:
            yield
        finally:
            events.append('released')

    async def stalled(*args):
        try:
            ready.set()
            await asyncio.Event().wait()
        finally:
            events.append('stopped')

    monkeypatch.setattr(m, 'collector_writer_lock', lease)
    monkeypatch.setattr(m.CollectorExporter, 'export_fills', stalled)
    exporter = m.MonthlyCollectorExporter(writer_db=FakeDb(), account_id='default',
                                          api_client=None)
    if operation == 'timeout':
        exporter.stream_timeout = .05
    task = asyncio.create_task(exporter.export_fills('ETHUSDT', 1, 2))
    await asyncio.wait_for(ready.wait(), 1)
    if operation == 'cancel':
        task.cancel()
    with pytest.raises(asyncio.CancelledError if operation == 'cancel' else asyncio.TimeoutError):
        await task
    assert events == ['locked', 'stopped', 'released']


@pytest.mark.asyncio
async def test_monthly_preflight_never_debits_or_replays(monkeypatch):
    from unittest.mock import AsyncMock, call
    from scripts import collect_execution_facts as m
    from shared import egress_budget as budget
    monkeypatch.setenv(budget.ENV, '/unused')
    probe = AsyncMock(side_effect=[budget._Capacity(), None, None])
    monkeypatch.setattr(budget, '_admission', probe)
    pause = AsyncMock()
    monkeypatch.setattr(m.asyncio, 'sleep', pause)
    exporter = m.MonthlyCollectorExporter(writer_db=FakeDb(), account_id='default', api_client=None)
    leased = AsyncMock()
    monkeypatch.setattr(exporter, '_leased', leased)
    await exporter.export_income(1000, 2000, income_type='COMMISSION')
    await exporter.export_fills('ETHUSDT', 1000, 2000)
    assert probe.await_args_list == [call(n, priority=False, check_only=True) for n in (30, 30, 5)]
    pause.assert_awaited_once_with(2)
    assert leased.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('capacity', [True, False])
async def test_monthly_preflight_bounded_across_streams(monkeypatch, capacity):
    from unittest.mock import AsyncMock
    from scripts import collect_execution_facts as m
    from shared import egress_budget as budget
    monkeypatch.setenv(budget.ENV, '/unused')
    probe = AsyncMock(side_effect=budget._Capacity() if capacity else budget.Deferred())
    monkeypatch.setattr(budget, '_admission', probe)
    pause = AsyncMock()
    monkeypatch.setattr(m.asyncio, 'sleep', pause)
    exporter = m.MonthlyCollectorExporter(writer_db=FakeDb(), account_id='default', api_client=None)
    for _ in range(6):
        await exporter._pace_monthly_read('income')
    assert pause.await_count == (45 if capacity else 0)
    assert exporter.capacity_wait_seconds == (0 if capacity else 90)
