import asyncio
from contextlib import asynccontextmanager
import importlib
from types import SimpleNamespace

import pytest

from shared.egress_budget import Deferred


def module():
    return importlib.import_module('scripts.continuous_execution_facts')


def cursor(kind=None, symbol=None, left=1000, right=90000, complete=True):
    return dict(source='fapi/userTrades' if symbol else 'fapi/income', account_id='default',
        income_type=kind, symbol=symbol, window_start_ms=left, covered_until_ms=right,
        page_complete=complete, request_status='ok' if complete else 'error')


class DB:
    def __init__(self, rows, symbols=('OLDUSDT',)):
        self.rows, self.symbols, self.sqls = rows, symbols, []
    async def fetch_all(self, sql, *args):
        self.sqls.append(sql)
        if 'execution_fact_cursor' in sql:
            return list(self.rows)
        return [dict(symbol=s) for s in self.symbols]


class Exporter:
    account_id = 'default'
    def __init__(self, db):
        self.db, self.calls = db, []
    async def export_income(self, start, end, income_type):
        return await self.export(start, end, income_type, None)
    async def export_fills(self, symbol, start, end):
        return await self.export(start, end, None, symbol)
    async def export(self, start, end, kind, symbol):
        self.calls.append((kind,symbol,start,end))
        self.db.rows.append(cursor(kind,symbol,start,end))
        return SimpleNamespace(page_complete=True, errors=[], records=[])


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', '1000')
    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'default')


@pytest.mark.asyncio
async def test_incremental_cycle_includes_dormant_symbol_and_real_contiguous_hole():
    m=module()
    rows=[cursor(k) for k in ('REALIZED_PNL','COMMISSION','FUNDING_FEE')]
    rows += [cursor(symbol='OLDUSDT',right=5000), cursor(symbol='OLDUSDT',left=6000,right=99000)]
    db=DB(rows); exp=Exporter(db)
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=100000,overlap_ms=1000)
    fill=[r for r in exp.calls if r[1]=='OLDUSDT'][0]
    assert fill[2] == 4000  # true prefix, not MAX=99000
    assert all(r[2] == 89000 for r in exp.calls if r[0])
    assert report['complete'] is True
    assert report['common_covered_until_ms'] == 100000
    assert report['required_symbols'] == ['OLDUSDT']
    sql=' '.join(db.sqls)
    assert 'execution_fact_fill' in sql and 'execution_fact_income' in sql and 'trade_records' in sql


@pytest.mark.asyncio
async def test_failed_stream_does_not_claim_success_or_stop_others():
    m=module(); db=DB([]); exp=Exporter(db)
    async def broken(symbol,start,end):
        raise TimeoutError('must not leak secret')
    exp.export_fills=broken
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=100000)
    assert report['complete'] is False
    assert report['common_covered_until_ms'] == 1000
    assert any(r.get('error_type') == 'TimeoutError' for r in report['attempts'])
    assert 'secret' not in str(report)
    assert len(exp.calls) == 3


@pytest.mark.asyncio
async def test_bounded_window_and_rotation_preserve_catchup_gap():
    m=module();db=DB([]);exp=Exporter(db)
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=100000,max_window_ms=10000,overlap_ms=1000,rotation=3)
    assert exp.calls[0][1]=='OLDUSDT'
    assert all(end-start<=10000 for _,_,start,end in exp.calls)
    assert report['complete'] is False
    assert report['common_covered_until_ms'] < 100000


@pytest.mark.asyncio
async def test_preserving_sink_never_downgrades_successful_cursor():
    from scripts.collect_execution_facts import CoveragePreservingSink
    old=SimpleNamespace(**cursor('COMMISSION'),window_end_ms=90000)
    class Sink:
        writes=[]
        async def load_cursor(self,*args): return old
        async def save_cursor(self,row): self.writes.append(row)
    sink=Sink();wrapped=CoveragePreservingSink(sink)
    failed=SimpleNamespace(**cursor('COMMISSION',right=1000,complete=False),window_end_ms=100000)
    failed._known_transient_request_failure=True
    await wrapped.save_cursor(failed)
    shorter=SimpleNamespace(**cursor('COMMISSION',right=80000),window_end_ms=80000)
    await wrapped.save_cursor(shorter)
    assert sink.writes==[]
    longer=SimpleNamespace(**cursor('COMMISSION',right=100000),window_end_ms=100000)
    await wrapped.save_cursor(longer)
    assert sink.writes==[longer]


@pytest.mark.asyncio
async def test_account_lock_busy_and_cancellation_release():
    from scripts.collect_execution_facts import collector_writer_lock
    class Conn:
        unlocked=False
        async def fetchval(self,sql,*args): return True
        async def execute(self,sql,*args): self.unlocked=True
    conn=Conn()
    class Pool:
        @asynccontextmanager
        async def acquire(self): yield conn
    db=SimpleNamespace(pool=Pool())
    with pytest.raises(asyncio.CancelledError):
        async with collector_writer_lock(db,'default'):
            raise asyncio.CancelledError()
    assert conn.unlocked
    async def busy(*args):return False
    conn.fetchval=busy
    with pytest.raises(RuntimeError,match='writer_busy'):
        async with collector_writer_lock(db,'default'):pass


def test_fixed_cadence_skips_missed_ticks_without_drift():
    m=module()
    assert m.next_tick(100,105,30)==130
    assert m.next_tick(100,165,30)==190


@pytest.mark.asyncio
async def test_preservation_read_failure_cannot_overwrite_existing_proof():
    from scripts.collect_execution_facts import CoveragePreservingSink
    class Sink:
        writes=[]
        class DB:
            async def fetch_one(self,*args):raise OSError('database read failed')
        db=DB()
        async def load_cursor(self,*args):return None  # production legacy suppresses failures
        async def save_cursor(self,row):self.writes.append(row)
    sink=Sink()
    with pytest.raises(OSError):
        await CoveragePreservingSink(sink).save_cursor(SimpleNamespace(**cursor('COMMISSION')))
    assert sink.writes==[]


@pytest.mark.asyncio
async def test_partial_cursor_does_not_resume_shorter_bounded_request():
    from scripts.collect_execution_facts import CoveragePreservingSink
    old=SimpleNamespace(**cursor('COMMISSION',right=80000,complete=False),window_end_ms=100000)
    class Sink:
        async def load_cursor(self,*args):return old
    wrapped=CoveragePreservingSink(Sink(), replay_partial=False)
    assert await wrapped.load_cursor('fapi/income','default','COMMISSION',None,1000) is None


@pytest.mark.asyncio
async def test_page_budget_failure_is_explicit_for_adaptive_bound():
    m=module();db=DB([]);exp=Exporter(db)
    async def full(start,end,income_type):
        return SimpleNamespace(page_complete=False,errors=['max pages'],records=[],
                               cursor=SimpleNamespace(request_status='partial'))
    exp.export_income=full
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=100000)
    assert all(r.get('error_type')=='IncompletePageBudget' for r in report['attempts'] if r['income_type'])


def test_health_requires_real_current_complete_prefix(tmp_path):
    m=module();path=tmp_path/'health.json'
    m.write_health(path,dict(complete=True,observed_at_ms=200000,common_covered_until_ms=199000))
    assert m.healthy(path,now_ms=200000)
    assert not m.healthy(path,now_ms=300001)
    m.write_health(path,dict(complete=True,observed_at_ms=200000,common_covered_until_ms=1000))
    assert not m.healthy(path,now_ms=200000)
    m.write_health(path,dict(complete=False,observed_at_ms=200000,common_covered_until_ms=199000))
    assert not m.healthy(path,now_ms=200000)


@pytest.mark.asyncio
async def test_malformed_native_refresh_invalidates_prior_cursor():
    from scripts.collect_execution_facts import CoveragePreservingSink
    from scripts.export_execution_facts import ExecutionFactExporter, CursorRecord
    old=CursorRecord('fapi/income','default','REALIZED_PNL',None,1000,
                     window_end_ms=2000,covered_until_ms=2000,page_complete=True,request_status='ok')
    class Sink:
        saved=old
        async def load_cursor(self,*args):return self.saved
        async def save_cursor(self,row):self.saved=row
        async def upsert_income(self,rows):pass
    class Client:
        use_unified_account=False
        async def get_income_history(self,**kwargs):
            return [dict(incomeType='COMMISSION',income='1',asset='USDT',tranId=1,time=1500)]
    sink=Sink();exporter=ExecutionFactExporter('default',Client(),CoveragePreservingSink(sink),refresh_completed=True)
    result=await exporter.export_income(1000,2000,income_type='REALIZED_PNL')
    assert result.errors and not result.page_complete
    assert sink.saved.page_complete is False


@pytest.mark.asyncio
async def test_missing_prefix_outside_retention_is_not_requested():
    m=module();db=DB([]);exp=Exporter(db)
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=1000+90*86400000)
    assert exp.calls==[]
    assert report['complete'] is False
    assert all(r['error_type']=='NativeRetentionGap' for r in report['attempts'])


@pytest.mark.asyncio
async def test_hung_pool_admission_is_bounded():
    from scripts.collect_execution_facts import collector_writer_lock
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            await asyncio.Event().wait()
            yield None
    with pytest.raises(asyncio.TimeoutError):
        async with collector_writer_lock(SimpleNamespace(pool=Pool()),'default',wait_seconds=.01):pass


@pytest.mark.asyncio
@pytest.mark.parametrize('error,kept', [(asyncio.TimeoutError(), True), (Deferred('quota'), True),
                                         (ValueError('invalid native response'), False)])
async def test_only_known_transient_failures_preserve_complete_cursor(error,kept):
    from scripts.collect_execution_facts import CoveragePreservingSink, CollectorExporter
    from scripts.export_execution_facts import CursorRecord
    old=CursorRecord('fapi/income','default','REALIZED_PNL',None,1000,
                     window_end_ms=2000,covered_until_ms=2000,page_complete=True,request_status='ok')
    class Sink:
        saved=old
        async def load_cursor(self,*args):return self.saved
        async def save_cursor(self,row):self.saved=row
        async def upsert_income(self,rows):pass
    class Client:
        use_unified_account=False
        async def get_income_history(self,**kwargs):raise error
    sink=Sink();exporter=CollectorExporter('default',Client(),CoveragePreservingSink(sink),refresh_completed=True)
    result=await exporter.export_income(1000,2000,income_type='REALIZED_PNL')
    assert not result.page_complete
    assert sink.saved.page_complete is kept


@pytest.mark.asyncio
async def test_new_income_symbol_enters_health_scope_immediately():
    m=module();db=DB([],symbols=());exp=Exporter(db)
    original=exp.export_income
    async def income(start,end,income_type):
        result=await original(start,end,income_type)
        db.symbols=('NEWUSDT',)
        return result
    exp.export_income=income
    report=await m.collect_cycle(exp,db,cutover_ms=1000,target_ms=100000)
    assert report['required_symbols']==['NEWUSDT']
    assert report['complete'] is False
    assert report['common_covered_until_ms']==1000


@pytest.mark.asyncio
async def test_hung_lock_query_times_out_and_releases_session():
    from scripts.collect_execution_facts import collector_writer_lock
    class Conn:
        unlocked=False
        async def fetchval(self,*args):await asyncio.Event().wait()
        async def execute(self,*args):self.unlocked=True
    conn=Conn()
    class Pool:
        released=False
        @asynccontextmanager
        async def acquire(self):
            try:yield conn
            finally:self.released=True
    pool=Pool()
    with pytest.raises(asyncio.TimeoutError):
        async with collector_writer_lock(SimpleNamespace(pool=pool),'default',wait_seconds=.01):pass
    assert pool.released and conn.unlocked


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False,True])
async def test_startup_invalidates_prior_health_before_database_wait(tmp_path,monkeypatch,failure):
    m=module();path=tmp_path/'health.json';now=int(m.time.time()*1000)
    m.write_health(path,dict(complete=True,observed_at_ms=now,common_covered_until_ms=now-1000))
    assert m.healthy(path)
    monkeypatch.setenv('EXECUTION_FACTS_DB_WRITE','true')
    entered=asyncio.Event()
    async def open_db():
        entered.set()
        if failure:raise OSError('database unavailable')
        await asyncio.Event().wait()
    monkeypatch.setattr(m,'_maybe_open_sink',open_db)
    task=asyncio.create_task(m._run(SimpleNamespace(health_path=str(path))))
    await entered.wait()
    try:
        assert not m.healthy(path)
        row=__import__('json').loads(path.read_text())
        assert row['complete'] is False and row['status']=='STARTING'
        assert 'common_covered_until_ms' not in row
    finally:
        if failure:
            with pytest.raises(OSError):await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):await task


@pytest.mark.asyncio
async def test_failed_startup_configuration_also_invalidates_prior_health(tmp_path,monkeypatch):
    m=module();path=tmp_path/'health.json';now=int(m.time.time()*1000)
    m.write_health(path,dict(complete=True,observed_at_ms=now,common_covered_until_ms=now-1000))
    monkeypatch.delenv('EXECUTION_FACTS_DB_WRITE',raising=False)
    with pytest.raises(RuntimeError,match='continuous_db_write_required'):
        await m._run(SimpleNamespace(health_path=str(path)))
    assert not m.healthy(path)


def test_healthcheck_cli_never_mutates_report(tmp_path,monkeypatch):
    m=module();path=tmp_path/'health.json';now=int(m.time.time()*1000)
    m.write_health(path,dict(complete=True,observed_at_ms=now,common_covered_until_ms=now-1000))
    before=path.read_bytes();mtime=path.stat().st_mtime_ns
    monkeypatch.setattr('sys.argv',['collector','--healthcheck','--health-path',str(path)])
    with pytest.raises(SystemExit) as result:m.main()
    assert result.value.code==0
    assert path.read_bytes()==before and path.stat().st_mtime_ns==mtime


@pytest.mark.asyncio
async def test_symbol_discovery_uses_real_database_guard_and_all_native_sources():
    from shared.database import DatabaseManager
    m=module();queries=[]
    class Conn:
        async def fetch(self,sql,*args,**kwargs):
            queries.append((sql,args))
            if 'execution_fact_income' in sql:
                return [{'symbol':'INCOMEONLY'},{'symbol':'COMMON'},{'symbol':''}]
            if 'execution_fact_fill' in sql:
                return [{'symbol':'DORMANTFILL'},{'symbol':'COMMON'}]
            if 'trade_records' in sql:
                return [{'symbol':'ORDERONLY'},{'symbol':None}]
            return []
    class Pool:
        @asynccontextmanager
        async def acquire(self):yield Conn()
    # Real fetch_all and _validate_sql; only PostgreSQL transport is offline.
    db=object.__new__(DatabaseManager);db.pool=Pool()
    result=await m._symbols(db,'default',1000,100000)
    assert result==['COMMON','DORMANTFILL','INCOMEONLY','ORDERONLY']
    assert len(queries)==3
    for sql,args in queries:
        assert len(args)==3 and args[0]=='default'
        assert 'SELECT DISTINCT symbol' in sql
        if 'trade_records' in sql:
            assert args[1].tzinfo is None and args[2].tzinfo is None
            assert (args[1].hour,args[1].minute,args[1].second)==(8,0,1)
        else:
            assert args[1].utcoffset().total_seconds()==0
        assert args[2]>args[1]
    assert await db.fetch_all(m._CURSOR_SQL,'default',1000)==[]


def test_only_first_writer_contention_with_current_coverage_is_warning(tmp_path):
    from ai_tuner.ops.inspection_log_severity import severity
    m = module()
    path = tmp_path / 'health.json'
    m.write_health(path, dict(complete=True, observed_at_ms=200000, common_covered_until_ms=199000))
    before = path.read_bytes()
    for streak, now, expected in [(1, 201000, 'warning'), (2, 202000, 'error'),
                                  (1, 291000, 'error'), (1, 199000, 'error')]:
        report = m.collection_failure('default', RuntimeError('execution_facts_writer_busy'),
                                      now, path, streak)
        assert report['complete'] is False and report['deferred'] is True
        assert severity(m.json.dumps(report)) == expected
    assert path.read_bytes() == before
    for error in (RuntimeError('other'), ValueError('execution_facts_writer_busy')):
        assert not m.collection_failure('default', error, 201000, path, 1)['deferred']
    path.write_text('null')
    assert not m.healthy(path, now_ms=201000)
    assert m.collection_failure('default', RuntimeError('execution_facts_writer_busy'),
                                201000, path, 1)['level'] == 'error'


@pytest.mark.asyncio
async def test_monthly_contention_waits_before_read_and_timestamps_after_lock(monkeypatch):
    m = module()
    clock = [0]
    seen = []

    @asynccontextmanager
    async def lock(db, account, *, wait_seconds):
        assert wait_seconds == 35 and account == 'default'
        clock[0] += 30
        yield

    async def collect(*a, **kwargs):
        seen.append(kwargs['target_ms'])
        return {'complete': True}

    monkeypatch.setattr(m, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]+100))
    monkeypatch.setattr(m, 'collector_writer_lock', lock)
    monkeypatch.setattr(m, 'collect_cycle', collect)
    args = SimpleNamespace(interval_seconds=30, cycle_seconds=25, stream_seconds=8,
                           overlap_ms=60000, max_window_ms=604799999)
    result = await m.collect_tick(None, SimpleNamespace(account_id='default'), args, 1, 0, {})
    assert seen == [129000] and result['writer_wait_ms'] == 30000
    assert result['complete'] is True


@pytest.mark.asyncio
async def test_busy_writer_never_starts_exchange_request(monkeypatch):
    from unittest.mock import AsyncMock
    m = module()
    @asynccontextmanager
    async def lock(*args, **kwargs):
        raise RuntimeError('execution_facts_writer_busy')
        yield
    read = AsyncMock()
    monkeypatch.setattr(m, 'collector_writer_lock', lock)
    monkeypatch.setattr(m, 'collect_cycle', read)
    with pytest.raises(RuntimeError, match='writer_busy'):
        await m.collect_tick(None, SimpleNamespace(account_id='default'),
                             SimpleNamespace(interval_seconds=30, cycle_seconds=25), 1, 0, {})
    read.assert_not_awaited()


class StreamingDB(DB):
    def __init__(self, rows):
        super().__init__(rows)
        self.reads = 0

    async def consume_readonly(self, sql, account, start, *, consume):
        assert 'ORDER BY' in sql and 'window_start_ms' in sql
        self.reads += 1
        for row in self.rows:
            consume(row)

    async def fetch_all(self, sql, *args):
        assert 'execution_fact_cursor' not in sql
        return await super().fetch_all(sql, *args)


@pytest.mark.asyncio
async def test_streamed_coverage_matches_legacy_frontier_at_batch_boundaries():
    m = module()
    rows = [cursor(symbol='OLDUSDT', left=1000+i, right=1001+i) for i in range(1025)]
    rows[512]['page_complete'] = False
    rows += [cursor('COMMISSION', left=1000, right=2000),
             cursor('COMMISSION', left=1000, right=2400),
             dict(cursor('FUNDING_FEE'), source='um/income'),
             dict(cursor('REALIZED_PNL'), account_id='other')]
    rows.sort(key=lambda row: row['window_start_ms'])
    db = StreamingDB(rows)
    streams = m._streams(1000, 100000, ['OLDUSDT', 'NEWUSDT'])
    got = await m._frontiers(db, 'default', 1000, 100000, streams)
    assert got == {s: m._frontier(rows, 'default', s, 100000) for s in streams}
    assert got[None, 'OLDUSDT', 1000] == 1512
    assert db.reads == 1


@pytest.mark.asyncio
async def test_streamed_cursor_rejects_disorder_before_requests():
    db = StreamingDB([cursor('COMMISSION', left=2000), cursor('COMMISSION', left=1000)])
    exporter = Exporter(db)
    with pytest.raises(ValueError, match='cursor_order'):
        await module().collect_cycle(exporter, db, cutover_ms=1000, target_ms=100000)
    assert not exporter.calls


@pytest.mark.asyncio
async def test_stream_rereads_newly_discovered_symbol_and_does_not_hide_lag():
    db = StreamingDB([])
    exp = Exporter(db)
    async def read(sql, account, start, *, consume):
        db.reads += 1
        db.symbols = ['OLDUSDT', 'EXTRAUSDT']
        for row in sorted(db.rows, key=lambda r: r['window_start_ms']):
            consume(row)
    db.consume_readonly = read
    result = await module().collect_cycle(exp, db, cutover_ms=1000, target_ms=100000)
    assert db.reads == 2 and not result['complete']
    assert result['common_covered_until_ms'] == 1000


@pytest.mark.asyncio
async def test_cursor_stream_does_not_publish_partial_read_on_failure():
    db = StreamingDB([])

    async def interrupted(sql, account, start, *, consume):
        for i in range(513):
            consume(cursor('COMMISSION', left=start+i, right=start+i+1))
        raise OSError('cursor interrupted')

    db.consume_readonly = interrupted
    exporter = Exporter(db)
    with pytest.raises(OSError, match='interrupted'):
        await module().collect_cycle(exporter, db, cutover_ms=1000, target_ms=100000)
    assert not exporter.calls


@pytest.mark.asyncio
async def test_cursor_before_classic_cutover_uses_original_mode_rules():
    class Both(DB):
        async def consume_readonly(self, *args, **kwargs):
            pytest.fail('cross-cutover rows need original PM and classic merge')

    m = module()
    db = Both([dict(cursor('COMMISSION', left=500, right=999), source='um/income'),
               cursor('COMMISSION', left=1000, right=1200)])
    stream = ('COMMISSION', None, 500)
    assert await m._frontiers(db, 'default', 500, 5000, [stream]) == {stream: 1200}


# ── 经典游标压缩（compact_classic_cursors）单测 ──────────────────────

class FakeTransaction:
    """模拟 asyncpg 事务：记录 start/commit/rollback 调用。"""
    def __init__(self, conn):
        self.conn = conn
    async def start(self):
        self.conn.calls.append(('tx.start', None))
    async def commit(self):
        self.conn.calls.append(('tx.commit', None))
    async def rollback(self):
        self.conn.calls.append(('tx.rollback', None))


class FakeConn:
    """记录 execute/fetchval/fetchrow 的 SQL 文本与参数。"""
    def __init__(self):
        self.calls = []

    def transaction(self):
        return FakeTransaction(self)

    async def execute(self, sql, *args):
        self.calls.append(('execute', sql, args))
        if 'INSERT INTO' in sql:
            return 'INSERT 0 17'
        return 'OK'

    async def fetchval(self, sql, *args):
        self.calls.append(('fetchval', sql, args))
        return 17

    async def fetchrow(self, sql, *args):
        self.calls.append(('fetchrow', sql, args))
        return dict(valid_rows=1033656, intervals=17)


class FakePool:
    def __init__(self, conn):
        self.conn = conn
    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def _db_with_pool():
    conn = FakeConn()
    return SimpleNamespace(pool=FakePool(conn)), conn


@pytest.mark.asyncio
async def test_compact_skips_fake_db_without_pool():
    m = module()
    # 无 pool 的 fake DB：collect_cycle 走原逻辑，compact 安全返回不抛错。
    db = DB([])
    assert m._has_real_pool(db) is False
    result = await m.compact_classic_cursors(db, 'default', cutover_ms=1000)
    assert result == dict(applied=False, account_id='default', skipped='no_real_pool')


@pytest.mark.asyncio
async def test_compact_dry_run_only_previews_and_never_writes():
    m = module()
    db, conn = _db_with_pool()
    result = await m.compact_classic_cursors(db, 'default', cutover_ms=1000, apply=False)
    assert result['applied'] is False
    assert result['valid_rows'] == 1033656 and result['intervals'] == 17
    kinds = [c[0] for c in conn.calls]
    assert kinds == ['fetchrow']  # 只有预览 SELECT，无 DDL/DML/事务
    sql = conn.calls[0][1]
    assert 'page_complete IS TRUE' in sql and "request_status = 'ok'" in sql
    assert 'covered_until_ms >= $3' in sql


@pytest.mark.asyncio
async def test_compact_apply_runs_transaction_create_delete_insert():
    m = module()
    db, conn = _db_with_pool()
    result = await m.compact_classic_cursors(db, 'default', cutover_ms=1000, apply=True)
    assert result['applied'] is True and result['intervals'] == 17
    kinds = [c[0] for c in conn.calls]
    # 顺序：建临时表 → 统计区间 → DELETE → INSERT → 提交
    assert kinds == ['tx.start', 'execute', 'fetchval', 'execute',
                     'execute', 'tx.commit']
    create_sql = conn.calls[1][1]
    assert 'CREATE TEMP TABLE' in create_sql and 'ON COMMIT DROP' in create_sql
    assert 'page_complete IS TRUE' in create_sql and "request_status = 'ok'" in create_sql
    delete_sql = conn.calls[3][1]
    assert delete_sql.startswith('DELETE FROM')
    insert_sql = conn.calls[4][1]
    assert insert_sql.startswith('INSERT INTO')
    # 参数绑定：account + 两个经典来源 + cutover
    args = conn.calls[1][2]
    assert args[0] == 'default' and args[2] == 1000
    assert set(args[1]) == {'fapi/userTrades', 'fapi/income'}


@pytest.mark.asyncio
async def test_compact_exception_rolls_back_and_is_swallowed_in_collect_tick(monkeypatch):
    m = module()

    class BrokenConn(FakeConn):
        async def execute(self, sql, *args):
            if 'CREATE TEMP TABLE' in sql:
                raise OSError('compaction blew up')
            return await super().execute(sql, *args)

    conn = BrokenConn()
    db = SimpleNamespace(pool=FakePool(conn))
    # 直接在 collect_tick 外调用：异常向上抛（便于断言 rollback 路径）。
    with pytest.raises(OSError, match='compaction blew up'):
        await m.compact_classic_cursors(db, 'default', cutover_ms=1000, apply=True)
    kinds = [c[0] for c in conn.calls]
    assert 'tx.commit' not in kinds and 'tx.rollback' in kinds

    # collect_tick 内 compaction 异常被吞成 warning，不影响 collect_cycle 结果。
    swallowed = []

    @asynccontextmanager
    async def lock(_db, account, *, wait_seconds):
        yield

    async def cycle(exporter, _db, **kwargs):
        return {'complete': True, 'attempts': []}

    async def broken_compact(_db, account, **kwargs):
        swallowed.append(True)
        raise OSError('compaction blew up')

    monkeypatch.setattr(m, 'collector_writer_lock', lock)
    monkeypatch.setattr(m, 'collect_cycle', cycle)
    monkeypatch.setattr(m, 'compact_classic_cursors', broken_compact)
    args = SimpleNamespace(interval_seconds=30, cycle_seconds=25, stream_seconds=8,
                           overlap_ms=60000, max_window_ms=604799999)
    report = await m.collect_tick(db, SimpleNamespace(account_id='default'),
                                  args, 1000, 0, {})
    assert swallowed == [True] and report['complete'] is True
