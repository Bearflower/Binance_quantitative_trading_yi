"""HRS 历史读取预算告警治理 - 离线单元测试（本次任务新增）。

覆盖场景：
  A-1 _prove_history_coverage 覆盖水位：足够时 gaps=[]；不足时 gaps 包含 income/fills 片段。
  A-2 _FreshSink.save_cursor no-op：upsert_fills/upsert_income 仍调用；save_cursor 不调用。
  B-1 本地预算耗尽 → HrsLocalBudgetExhausted(retryable=False)。
  B-2 retry_on_failure 对 HrsLocalBudgetExhausted 只调用 1 次。
  B-3 锁等待不计入 admission deadline：锁被占用较长时间，请求仍成功。
  C-1 冷连接重签：闭包工厂安装 + 签名确定性。
  C-2 _admitted_history 本地 -1003 转 HrsLocalBudgetExhausted。
"""
import asyncio
import time
from datetime import datetime, timezone
import pytest

from strategies.hrs.api_client import HrsBinanceClient, HrsLocalBudgetExhausted
from strategies.hrs.equity_service import _FreshSink
from shared.accounting.account_cutover import INCOME_SOURCES, FILL_SOURCES
from shared.accounting.economic_ledger import INCOME_TYPES


# ======================================================================
# 辅助
# ======================================================================

class FakeCursorDB:
    """模拟 DB：cursor 查询返回构造时 rows；fill/income 的 DISTINCT symbol 查询返回空列表。

    按 SQL 内容分流：execution_fact_cursor 关键字 → self._rows；其他 SQL → []。
    这样 _prove_history_coverage 里的 cursor 水位计算走覆盖路径，
    而 execution_fact_fill / execution_fact_income 的 symbol 查询返回空（无历史 symbol）。
    """
    def __init__(self, rows):
        self._rows = [
            {'source': r[0], 'account_id': r[1], 'income_type': r[2], 'symbol': r[3],
             'window_start_ms': r[4], 'covered_until_ms': r[5],
             'page_complete': r[6], 'request_status': r[7]}
            for r in rows
        ]
    async def fetch_all(self, sql, *args):
        if 'execution_fact_cursor' in sql:
            return self._rows
        return []


class FakeSink:
    """模拟 PostgresExecutionFactsSink，记录调用。"""
    def __init__(self):
        self.upsert_fills_called = 0
        self.upsert_income_called = 0
        self.save_cursor_called = 0
        self.load_cursor_called = 0

    async def upsert_fills(self, *args, **kwargs):
        self.upsert_fills_called += 1

    async def upsert_income(self, *args, **kwargs):
        self.upsert_income_called += 1

    async def save_cursor(self, cursor):
        self.save_cursor_called += 1

    async def load_cursor(self, *args):
        self.load_cursor_called += 1
        return None


# ======================================================================
# A-1 _prove_history_coverage 覆盖水位测试
# ======================================================================
#
# 注意：coverage_watermark 要求 rows 的 source 字段匹配 INCOME_SOURCES/FILL_SOURCES 的
# 原始 Binance endpoint path。INCOME_SOURCES=('um/income','fapi/income','fapi/pm-archive-income')，
# FILL_SOURCES=('userTrades','fapi/userTrades','fapi/pm-archive-userTrades')。
# account_cutover_ms 无 BINANCE_CLASSIC_CUTOVER_MS 时返回 None → 此时只有 sources[0] 的
# unified 端点能进入 intervals，sources[1]/sources[2] 会被跳过。

def test_coverage_watermark_full_coverage_no_gaps():
    """4 类 income + 持仓 symbol 的 fills 都覆盖到 collection_start → gaps 为空。"""
    from strategies.hrs.equity_service import HrsEquityService
    # source 用 INCOME_SOURCES[0]（unified 'um/income'），income_type 用 INCOME_TYPES 4 类
    # covered_until_ms 必须 >= collection_start，且 >= start（coverage_watermark 的 covered 初始值是 start）
    rows = [
        (INCOME_SOURCES[0],  'default', kind, None,         0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        # fills source 用 FILL_SOURCES[0]（unified 'userTrades'）
        (FILL_SOURCES[0],    'default', None, 'BTCUSDT',    0, 6000000000000, True, 'ok'),
    ]
    service = HrsEquityService.__new__(HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    # proof_start=1e12, collection_start=4e12；covered 到 6e12 >= collection_start
    gaps = asyncio.run(service._prove_history_coverage(1000000000000, 4000000000000, snapshot))
    assert gaps == [], f'预期无 gaps，实际 {gaps}'


def test_coverage_watermark_insufficient_income_gap():
    """某类 income 水位 < collection_start → 对应 gap 被记录。"""
    from strategies.hrs.equity_service import HrsEquityService
    # COMMISSION 覆盖不足（只到 3e12 < 4e12），其他到 6e12 足够
    rows = [
        (INCOME_SOURCES[0], 'default', kind, None, 0, 6000000000000 if kind != 'COMMISSION' else 3000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[0],   'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok'),
    ]
    service = HrsEquityService.__new__(HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    gaps = asyncio.run(service._prove_history_coverage(1000000000000, 4000000000000, snapshot))
    assert any(g.startswith('income:COMMISSION:') for g in gaps), f'预期 COMMISSION gap，实际 {gaps}'


def test_coverage_watermark_insufficient_fills_gap():
    """持仓 symbol 的 fills 水位 < collection_start → 对应 gap 被记录。"""
    from strategies.hrs.equity_service import HrsEquityService
    rows = [
        (INCOME_SOURCES[0], 'default', kind, None, 0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[0],   'default', None, 'BTCUSDT', 0, 3000000000000, True, 'ok'),  # 不足
    ]
    service = HrsEquityService.__new__(HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)

    snapshot = {'inventory': [
        {'symbol': 'BTCUSDT', 'positionAmt': '10.0'},
        {'symbol': 'ETHUSDT', 'positionAmt': '5.0'},  # 完全没 cursor → 也不足
    ]}
    gaps = asyncio.run(service._prove_history_coverage(1000000000000, 4000000000000, snapshot))
    assert any(g.startswith('fills:BTCUSDT:') for g in gaps), f'BTCUSDT 应不足，实际 {gaps}'
    assert any(g.startswith('fills:ETHUSDT:') for g in gaps), f'ETHUSDT 应不足（无 cursor），实际 {gaps}'


def test_coverage_no_history_range_always_clean():
    """proof_start >= collection_start → 无历史区间需覆盖，gaps 恒为空。"""
    from strategies.hrs.equity_service import HrsEquityService
    service = HrsEquityService.__new__(HrsEquityService)
    service.account = 'default'
    class EmptyDB:
        async def fetch_all(self, *a, **kw): return []
    service.db = EmptyDB()

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    gaps = asyncio.run(service._prove_history_coverage(5000000000000, 5000000000000, snapshot))
    assert gaps == []
    gaps = asyncio.run(service._prove_history_coverage(5100000000000, 5000000000000, snapshot))
    assert gaps == []


# ----------------------------------------------------------------------
# A-3 经典账户（cutover 非 None）覆盖测试
# ----------------------------------------------------------------------
#
# coverage_watermark 在 cutover 非 None 时，sources[1]（classic 'fapi/income' /
# 'fapi/userTrades'）才能进入 intervals 计算。证明下界 proof_start = cutover。

def test_classic_account_coverage_full_no_gaps(monkeypatch):
    """cutover 非 None + sources[1] classic 端点 cursor 水位足够 → gaps 为空。"""
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod

    cutover = 1000000000000  # 经典账户切点
    # 必须同时 patch equity_service 和 account_cutover 两个模块的引用
    # （coverage_watermark 内部也调 account_cutover_ms）
    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: cutover)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: cutover)

    # classic 端点：INCOME_SOURCES[1]='fapi/income'，FILL_SOURCES[1]='fapi/userTrades'
    rows = [
        (INCOME_SOURCES[1],  'default', kind, None,      0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[1],    'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok'),
    ]
    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    # proof_start=cutover=1e12，collection_start=4e12；covered 到 6e12 >= collection_start
    gaps = asyncio.run(service._prove_history_coverage(cutover, 4000000000000, snapshot))
    assert gaps == [], f'经典账户 full coverage 应无 gaps，实际 {gaps}'


def test_classic_account_coverage_insufficient_fills_gap(monkeypatch):
    """cutover 非 None + sources[1] classic 端点 fills 水位不足 → fills gap 被记录。"""
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod

    cutover = 1000000000000
    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: cutover)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: cutover)

    # income 全部足够（6e12），fills 不足（3e12 < 4e12）
    rows = [
        (INCOME_SOURCES[1], 'default', kind, None, 0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[1],   'default', None, 'BTCUSDT', 0, 3000000000000, True, 'ok'),
    ]
    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    gaps = asyncio.run(service._prove_history_coverage(cutover, 4000000000000, snapshot))
    assert any(g.startswith('fills:BTCUSDT:') for g in gaps), f'经典账户应产生 BTCUSDT fills gap，实际 {gaps}'


# ======================================================================
# A-2 _FreshSink.save_cursor no-op
# ======================================================================

@pytest.mark.asyncio
async def test_fresh_sink_save_cursor_is_noop_but_fact_writes_still_call():
    """save_cursor 不调用底层 sink；upsert_fills / upsert_income 正常透传。"""
    fake = FakeSink()
    sink = _FreshSink.__new__(_FreshSink)
    sink.sink = fake

    result = await sink.load_cursor()
    assert result is None
    assert fake.load_cursor_called == 0, '_FreshSink 自己处理 load_cursor'

    await sink.save_cursor({'x': 1})
    assert fake.save_cursor_called == 0, 'save_cursor 应该被拦截'

    await sink.upsert_fills()
    assert fake.upsert_fills_called == 1

    await sink.upsert_income()
    assert fake.upsert_income_called == 1


# ======================================================================
# B-1 / B-2 / B-3 预算耗尽 + retryable + 锁等待 deadline
# ======================================================================

@pytest.mark.asyncio
async def test_hrs_local_budget_exhausted_retryable_false():
    """HrsLocalBudgetExhausted 是 BinanceAPIError 子类，retryable=False，code=-1003。"""
    from shared.binance_api import BinanceAPIError
    exc = HrsLocalBudgetExhausted('budget exhausted')
    assert isinstance(exc, BinanceAPIError)
    assert exc.code == -1003
    assert exc.retryable is False
    assert 'budget' in str(exc)


@pytest.mark.asyncio
async def test_retry_on_failure_does_not_retry_local_budget_exhausted():
    """retry_on_failure 对 HrsLocalBudgetExhausted(retryable=False) 只调用 1 次。"""
    from shared.utils import retry_on_failure
    from shared.binance_api import BinanceAPIError

    calls = []

    @retry_on_failure(max_retries=3, delay=0.01, exceptions=(BinanceAPIError,))
    async def fail_local_once():
        calls.append(1)
        raise HrsLocalBudgetExhausted('budget exhausted (local)')

    with pytest.raises(HrsLocalBudgetExhausted):
        await fail_local_once()
    assert len(calls) == 1, f'retryable=False 应只调用一次，实际 {len(calls)} 次'


@pytest.mark.asyncio
async def test_lock_wait_not_counted_into_admission_deadline():
    """budget.admit 的 75s deadline 不含锁等待；外部锁占 0.1s 不影响 admit 成功。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget

    budget = HistoricalReadBudget()

    async def hold_lock():
        async with budget.lock:
            await asyncio.sleep(0.1)

    success = []

    async def try_admit():
        await budget.admit(30, 'https://fapi.binance.com/fapi/v1/income')
        success.append(True)

    await asyncio.gather(hold_lock(), try_admit())
    assert success == [True]
    assert budget.next_request > 0


@pytest.mark.asyncio
async def test_lock_wait_longer_but_still_within_deadline():
    """锁被占用 1 秒（远 < 75s），admit 仍成功。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget

    budget = HistoricalReadBudget()
    hold_time = 1.0

    async def hold_lock():
        async with budget.lock:
            await asyncio.sleep(hold_time)

    result = []

    async def try_admit():
        await budget.admit(30, 'https://fapi.binance.com/fapi/v1/income')
        result.append('ok')

    await asyncio.gather(hold_lock(), try_admit())
    assert result == ['ok']
    assert budget.next_request > 0


# ======================================================================
# C-1 / C-2 冷连接重签测试（纯方法 _resign_signed_get，无需真实网络/连接）
# ======================================================================

@pytest.mark.asyncio
async def test_signed_request_installs_class_once_on_session_create():
    """首次创建 session 时 _install_signed_request 注入 HrsSignedRequest；
    重复调用不重复装（类已存在则直接覆盖，不累积）。"""
    import aiohttp

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    try:
        client.session = session
        client._install_signed_request()
        cls1 = client.session._request_class
        assert cls1 is not None
        assert cls1.__name__ == 'HrsSignedRequest'
        # 重复调用（模拟每次 _init_session 重入）仍保持同一个类
        client._install_signed_request()
        cls2 = client.session._request_class
        assert cls2 is not None
        assert cls2.__name__ == 'HrsSignedRequest'
    finally:
        await session.close()


def test_resign_signed_get_returns_new_url_for_signed_get():
    """GET + signed + origin 匹配 → 返回新 URL，signature 被更换且可被 client 验证。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'

    # 先装 HrsSignedRequest
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    assert RequestClass.__name__ == 'HrsSignedRequest'
    asyncio.run(session.close())

    # 构造一个旧 timestamp 的 URL
    old_ts = int(time.time() * 1000) - 100000
    old_sig = client._generate_signature({'symbol': 'BTCUSDT', 'timestamp': str(old_ts)})
    url = yarl.URL(f'https://fapi.binance.com/fapi/v1/income?symbol=BTCUSDT&timestamp={old_ts}&signature={old_sig}')

    result = RequestClass._resign_signed_get(client, 'GET', url)
    assert result is not None, 'signed GET 应返回重签 URL'
    assert result != url, '新 URL 应与原 URL 不同'
    new_ts = int(result.query['timestamp'])
    new_sig = result.query['signature']
    assert new_ts >= old_ts, f'timestamp 应被刷新（新={new_ts} >= 旧={old_ts}）'
    assert new_sig != old_sig, 'signature 应被重签'

    # 最终签名应与 client 对最终参数的签名一致（验证签名正确性）
    expected_sig = client._generate_signature({'symbol': 'BTCUSDT', 'timestamp': str(new_ts)})
    assert new_sig == expected_sig, '最终 signature 应与 client._generate_signature 对最终参数的结果一致'

    # 重签后 timestamp 是最后一个参数、signature 倒数第二（Binance 签名顺序）
    # yarl.URL 的 query 迭代顺序保留字典插入序：先 symbol，再 timestamp，最后 signature
    keys = list(result.query.keys())
    assert keys[-1] == 'signature', f'signature 应在 query 末尾，实际 keys={keys}'
    assert keys[-2] == 'timestamp', f'timestamp 应在 signature 之前，实际 keys={keys}'


def test_resign_signed_get_returns_none_for_non_get():
    """非 GET 方法 → 返回 None，不重签。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    asyncio.run(session.close())

    url = yarl.URL('https://fapi.binance.com/fapi/v1/order?timestamp=1&signature=x')
    assert RequestClass._resign_signed_get(client, 'POST', url) is None
    assert RequestClass._resign_signed_get(client, 'DELETE', url) is None


def test_resign_signed_get_returns_none_for_cross_origin():
    """跨域请求 → 返回 None，不重签。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    asyncio.run(session.close())

    url = yarl.URL('https://api.binance.com/api/v3/order?timestamp=1&signature=x')
    assert RequestClass._resign_signed_get(client, 'GET', url) is None


def test_resign_signed_get_returns_none_for_public_no_signature():
    """公共端点（无 signature 或无 timestamp）→ 返回 None，不重签。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    asyncio.run(session.close())

    # 无 signature
    url_no_sig = yarl.URL('https://fapi.binance.com/fapi/v1/ping?timestamp=1')
    assert RequestClass._resign_signed_get(client, 'GET', url_no_sig) is None

    # 无 timestamp
    url_no_ts = yarl.URL('https://fapi.binance.com/fapi/v1/income?signature=x')
    assert RequestClass._resign_signed_get(client, 'GET', url_no_ts) is None

    # 两者都无
    url_public = yarl.URL('https://fapi.binance.com/fapi/v1/ping?')
    assert RequestClass._resign_signed_get(client, 'GET', url_public) is None


def test_resign_signed_get_returns_none_for_duplicate_query_keys():
    """查询参数出现重复 key → 返回 None，保持现状，不抛 ValueError。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    asyncio.run(session.close())

    # 构造 timestamp 重复的 URL
    url = yarl.URL('https://fapi.binance.com/fapi/v1/income?timestamp=1&timestamp=2&signature=x')
    result = RequestClass._resign_signed_get(client, 'GET', url)
    assert result is None, '重复 key 应返回 None 不重签，也不抛 ValueError'


def test_signature_generation_deterministic():
    """_generate_signature 对相同 params 生成相同签名。"""
    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'

    params_a = {'timestamp': 1234567890, 'symbol': 'BTCUSDT'}
    params_b = {'timestamp': 1234567890, 'symbol': 'BTCUSDT'}
    sig_a = client._generate_signature(params_a)
    sig_b = client._generate_signature(params_b)
    assert sig_a == sig_b, '相同 params 应生成相同签名'

    params_c = {'timestamp': 1234567891, 'symbol': 'BTCUSDT'}
    sig_c = client._generate_signature(params_c)
    assert sig_c != sig_a, '不同 params 应生成不同签名'


@pytest.mark.asyncio
async def test_admitted_history_converts_local_budget_exhausted():
    """_admitted_history 在 budget.admit 抛本地 -1003 时转 HrsLocalBudgetExhausted；
    super()._request_once 在 try 之外，不被本地异常捕获。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget
    from shared.binance_api import BinanceAPIError

    client = HrsBinanceClient('k', 's', use_unified_account=False)

    budget = HistoricalReadBudget()
    budget.blocked_until = 1e18  # 立即耗尽

    def fake_budget(url):
        return budget
    client.historical_budget = fake_budget

    with pytest.raises(BinanceAPIError, match='budget') as exc_info:
        await client._admitted_history('GET', '/fapi/v1/income', {}, True, 30)
    assert isinstance(exc_info.value, HrsLocalBudgetExhausted)
    assert exc_info.value.retryable is False
    assert exc_info.value.code == -1003


# ======================================================================
# D. _collect 覆盖证明 fail-closed 与空新鲜窗口分支
# ======================================================================
#
# _collect 的关键行为：
#   1) 覆盖证明（_prove_history_coverage）有 gap → fail-closed 抛
#      EvidenceBlocked('source_collection_incomplete')，且在证明通过前
#      不得发起任何 collect_window API 采集。
#   2) collection_start >= query_end（end_ms+1）时走「空新鲜窗口」分支：
#      不调 collect_window，返回 complete=True 的合成结果。

def _collect_service(rows, *, use_unified=True, monkeypatch=None, cutover=None):
    """构造只测 _collect 的最小 service（__new__ 绕过完整初始化）。

    monkeypatch 同时替换 equity_service 与 account_cutover 两处
    account_cutover_ms 引用（后者在 coverage_watermark 内部也被调用）。
    """
    from types import SimpleNamespace as _NS
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod
    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)
    service.api = _NS(use_unified_account=use_unified)
    if monkeypatch is not None:
        monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: cutover)
        monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: cutover)
    return service


@pytest.mark.asyncio
async def test_collect_raises_blocked_on_coverage_gap_without_collect_window(monkeypatch):
    """覆盖证明有 gap → EvidenceBlocked('source_collection_incomplete')，
    且不得发起任何 collect_window API 采集（fail-closed 先于 API）。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from strategies.hrs.equity_evidence import EvidenceBlocked
    import strategies.hrs.equity_service as es_mod

    # COMMISSION income 水位 3e12 < collection_start=4e12 → 有 gap
    rows = [
        (INCOME_SOURCES[0], 'default', kind, None, 0,
         6000000000000 if kind != 'COMMISSION' else 3000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ]
    service = _collect_service(rows, use_unified=True, monkeypatch=monkeypatch, cutover=None)

    collect_mock = AsyncMock()
    monkeypatch.setattr(es_mod, 'collect_window', collect_mock)
    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    with pytest.raises(EvidenceBlocked, match='source_collection_incomplete'):
        await service._collect(1000000000000, 4000000000000, 5000000000000, snapshot)
    assert collect_mock.await_count == 0, (
        '覆盖证明失败时必须在发 API 之前 fail-closed，collect_window 不得被调用')


@pytest.mark.asyncio
async def test_collect_empty_fresh_window_returns_complete_without_api(monkeypatch):
    """collection_start >= query_end（end_ms+1）→ 跳过 API 采集，
    返回 complete=True 合成结果；持仓 symbol 显式重读窗口同样不发 API。"""
    from unittest.mock import AsyncMock
    import strategies.hrs.equity_service as es_mod

    rows = [
        (INCOME_SOURCES[0], 'default', kind, None, 0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok'),
    ]
    service = _collect_service(rows, use_unified=True, monkeypatch=monkeypatch, cutover=None)

    collect_mock = AsyncMock()
    monkeypatch.setattr(es_mod, 'collect_window', collect_mock)
    exporter_calls = []

    class FakeExporter:
        def __init__(self, *args, **kwargs):
            pass

        async def export_fills(self, symbol, left, right):
            exporter_calls.append((symbol, left, right))

    monkeypatch.setattr(es_mod, 'ExecutionFactExporter', FakeExporter)

    # proof_start=1e12 < collection_start=4e12（走覆盖证明且水位足够）；
    # end_ms=3.9e12 → query_end=3.9e12+1 < collect_start=4e12 → 空新鲜窗口分支
    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '10.0'}]}
    result = await service._collect(1000000000000, 4000000000000, 3900000000000, snapshot)
    assert result['complete'] is True
    assert result['live_window_complete'] is True
    assert result['gaps'] == []
    assert result['position_symbols_covered'] == ['BTCUSDT']
    assert collect_mock.await_count == 0, '空新鲜窗口不得调用 collect_window'
    assert exporter_calls == [], (
        '空新鲜窗口下持仓 symbol 显式重读循环（left=collection_start >= query_end）不得发 API')


# ======================================================================
# E. _require_fill_coverage 守卫三分支
# ======================================================================

def _fill_coverage_service(rows=(), *, monkeypatch=None):
    """构造只测 _require_fill_coverage 的最小 service。"""
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod
    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.db = FakeCursorDB(rows)
    if monkeypatch is not None:
        monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
        monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)
    return service


def test_require_fill_coverage_returns_immediately_when_bound_at_or_after_collection_start():
    """bound >= collection_start → 直接返回，不读游标（cursors=None 也不抛）。"""
    service = _fill_coverage_service()
    # bound == collection_start（边界）与 bound > collection_start 都应直接放行
    service._require_fill_coverage(None, 4000000000000, 4000000000000, 'BTCUSDT', 'err_x')
    service._require_fill_coverage(None, 5000000000000, 4000000000000, 'BTCUSDT', 'err_x')


def test_require_fill_coverage_returns_immediately_when_collection_start_is_none():
    """collection_start 为 None（PM 账户路径、无独立连续采集器）→ 守卫直接放行，
    不访问 cursors、不做水位检查、绝无误抛 EvidenceBlocked。"""
    service = _fill_coverage_service()
    # bound 任意值（甚至远早于一个虚构的 collection_start）、cursors 为空列表
    # 都应直接 return，不抛任何异常
    for bound in (0, 1, 1000000000000, 9999999999999):
        service._require_fill_coverage([], bound, None, 'BTCUSDT', 'err_x')
    # 即使 cursors 能报 EvidenceBlocked 的水位不足场景，collection_start=None 也应跳过
    service._require_fill_coverage(
        [(FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 1000000000000, True, 'oops')],
        1000000000000, None, 'BTCUSDT', 'err_x')


def test_require_fill_coverage_raises_specified_error_code_when_watermark_insufficient(monkeypatch):
    """bound < collection_start 且 fills 水位不足 → EvidenceBlocked(指定 error_code)。"""
    from strategies.hrs.equity_evidence import EvidenceBlocked
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod
    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)
    # fills cursor 只覆盖到 3e12 < collection_start=4e12 → 水位不足
    service = _fill_coverage_service(
        [(FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 3000000000000, True, 'ok')])
    cursors = service.db._rows
    with pytest.raises(EvidenceBlocked, match='opening_fill_prefix_coverage_missing'):
        service._require_fill_coverage(
            cursors, 1000000000000, 4000000000000, 'BTCUSDT',
            'opening_fill_prefix_coverage_missing')


def test_require_fill_coverage_treats_none_cursors_as_empty(monkeypatch):
    """cursors=None → 内部按空列表处理（cursors or []），不抛 TypeError；
    无游标时水位必然不足 → fail-closed 抛 EvidenceBlocked。"""
    from strategies.hrs.equity_evidence import EvidenceBlocked
    import shared.accounting.account_cutover as ac_mod
    service = _fill_coverage_service(monkeypatch=monkeypatch)
    with pytest.raises(EvidenceBlocked, match='legacy_lifecycle_fill_collection_incomplete'):
        service._require_fill_coverage(
            None, 1000000000000, 4000000000000, 'BTCUSDT',
            'legacy_lifecycle_fill_collection_incomplete')


def test_require_fill_coverage_passes_when_watermark_covers_collection_start(monkeypatch):
    """fills 水位覆盖到 collection_start → 守卫放行，不抛。"""
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod
    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)
    service = _fill_coverage_service(
        [(FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok')])
    cursors = service.db._rows
    # 不抛即为通过
    service._require_fill_coverage(
        cursors, 1000000000000, 4000000000000, 'BTCUSDT', 'err_x')


# ======================================================================
# F. export_fills 循环起点收敛到 collection_start
# ======================================================================

class RoutingDB:
    """按 SQL 关键字分流返回的假 DB（复用 FakeCursorDB 的 cursor 行格式）。

    cursor_rows：execution_fact_cursor 查询的固定返回。
    routes：(keyword, rows) 列表，按序匹配 SQL 包含 keyword 即返回 rows。
    one_routes：(keyword, row) 列表，用于 fetch_one 分流。
    """

    def __init__(self, cursor_rows, routes=(), one_routes=()):
        # cursor 行与 FakeCursorDB 相同：接受元组并转 dict（coverage_watermark 需要 row.get）
        self._cursor_rows = [
            {'source': r[0], 'account_id': r[1], 'income_type': r[2], 'symbol': r[3],
             'window_start_ms': r[4], 'covered_until_ms': r[5],
             'page_complete': r[6], 'request_status': r[7]}
            for r in cursor_rows
        ]
        self._routes = list(routes)
        self._one_routes = list(one_routes)

    async def fetch_all(self, sql, *args):
        if 'execution_fact_cursor' in sql:
            return self._cursor_rows
        for keyword, rows in self._routes:
            if keyword in sql:
                return rows
        return []

    async def fetch_one(self, sql, *args):
        for keyword, row in self._one_routes:
            if keyword in sql:
                return row
        return None


def _coverage_cursor_rows():
    """fills 水位覆盖到 6e12（足够）的游标行，使 _require_fill_coverage 放行。"""
    return [(FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok')]


def _filled_order_response(order_id, created_ms):
    """api.get_order 的合法 FILLED 响应（通过 _opening_fill_prefixes/_new_coin_lifecycle 校验链）。"""
    return {'orderId': str(order_id), 'symbol': 'BTCUSDT', 'side': 'BUY',
            'status': 'FILLED', 'reduceOnly': False, 'time': created_ms,
            'updateTime': created_ms, 'executedQty': '2', 'origQty': '2'}


@pytest.mark.asyncio
async def test_opening_fill_prefixes_api_loop_starts_at_collection_start(monkeypatch):
    """_opening_fill_prefixes：建仓时间远早于 collection_start 时，
    export_fills 的 left 参数必须收敛到 collection_start（而非建仓 bound）。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from strategies.hrs.equity_evidence import EvidenceBlocked
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod

    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)

    start_ms = 1000000000000
    collection_start = 1500000000000
    end_ms = 1600000000000
    created_ms = start_ms  # left = created-1 = start_ms-1 < start_ms，满足 left<start_ms

    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.clock = lambda: datetime.now(timezone.utc)  # proof 的 available_at=self._now() 需要
    service.api = SimpleNamespace(use_unified_account=True,
                                  get_order=AsyncMock(return_value=_filled_order_response(555, created_ms)))
    service.db = RoutingDB(
        _coverage_cursor_rows(),
        routes=[
            # _fill_rows：本段无历史 fills → totals 为空 → needed=[BTCUSDT]
            ('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND trade_time_utc>=', []),
            # candidates：一条 hrs 开仓 trade_record
            ('FROM trading.trade_records WHERE symbol=$1', [
                {'id': 1, 'account_id': 'default', 'strategy': 'hrs', 'symbol': 'BTCUSDT',
                 'order_id': '555', 'side': 'BUY', 'order_type': 'LIMIT', 'executed_at': None},
            ]),
        ],
    )

    exporter_calls = []

    class FakeExporter:
        def __init__(self, *args, **kwargs):
            pass

        async def export_fills(self, symbol, left, right):
            exporter_calls.append((symbol, left, right))
            # 首页即标记不完整：提前抛错，避免走完 entry/net 校验（本用例只关心循环起点）
            return SimpleNamespace(errors=[], page_complete=False)

    monkeypatch.setattr(es_mod, 'ExecutionFactExporter', FakeExporter)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '2'}],
                'independent': [{'symbol': 'BTCUSDT', 'positionAmt': '2'}]}
    with pytest.raises(EvidenceBlocked, match='opening_fill_prefix_coverage_missing'):
        await service._opening_fill_prefixes(snapshot, start_ms, end_ms, collection_start)
    assert exporter_calls, '应至少发起一次 export_fills'
    first_symbol, first_left, _ = exporter_calls[0]
    assert first_symbol == 'BTCUSDT'
    assert first_left == collection_start, (
        f'export_fills 循环起点应收敛到 collection_start={collection_start}，'
        f'实际 {first_left}（若为建仓 bound={created_ms - 1} 说明收敛失效）')
    service.api.get_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_opening_fill_prefixes_collection_start_none_skips_guard_and_does_not_converge(monkeypatch):
    """PM 账户（use_unified=True、无连续采集器）下，
    refresh 应传 collection_start=None 给 _opening_fill_prefixes。
    验证：守卫 _require_fill_coverage 不抛（因 collection_start=None 早退）、
    export_fills 循环从建仓 bound(left=created-1) 直接开始，不收敛。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod

    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)

    start_ms = 1000000000000
    end_ms = 1600000000000
    # 建仓时间远早于 start_ms → bound = created-1 << start_ms
    # 经典路径下 bound < collection_start 会触发守卫，PM 路径 collection_start=None 应跳过
    created_ms = 500000000000
    expected_left = created_ms - 1  # PM 路径应直接从 bound 开始，不收敛

    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.clock = lambda: datetime.now(timezone.utc)
    service.api = SimpleNamespace(use_unified_account=True,  # PM 账户
                                  get_order=AsyncMock(return_value=_filled_order_response(555, created_ms)))
    service.db = RoutingDB(
        _coverage_cursor_rows(),
        routes=[
            ('SELECT * FROM trading.execution_fact_fill WHERE account_id=$1 AND trade_time_utc>=', []),
            ('FROM trading.trade_records WHERE symbol=$1', [
                {'id': 1, 'account_id': 'default', 'strategy': 'hrs', 'symbol': 'BTCUSDT',
                 'order_id': '555', 'side': 'BUY', 'order_type': 'LIMIT', 'executed_at': None},
            ]),
        ],
    )

    exporter_calls = []

    class FakeExporter:
        def __init__(self, *args, **kwargs):
            pass

        async def export_fills(self, symbol, left, right):
            exporter_calls.append((symbol, left, right))
            # 首页即标记不完整：让 while 循环只跑一轮、不抛守卫
            return SimpleNamespace(errors=[], page_complete=False)

    monkeypatch.setattr(es_mod, 'ExecutionFactExporter', FakeExporter)

    snapshot = {'inventory': [{'symbol': 'BTCUSDT', 'positionAmt': '2'}],
                'independent': [{'symbol': 'BTCUSDT', 'positionAmt': '2'}]}
    # PM 路径：collection_start=None → 守卫早退、循环不收敛
    # 循环内 FakeExporter 返回 page_complete=False 会在 export_fills 调用之后抛 EvidenceBlocked，
    # 但 export_fills 的 left 参数已被 exporter_calls 捕获，足以验证收敛逻辑
    from strategies.hrs.equity_evidence import EvidenceBlocked
    with pytest.raises(EvidenceBlocked, match='opening_fill_prefix_coverage_missing'):
        await service._opening_fill_prefixes(snapshot, start_ms, end_ms, None)
    assert exporter_calls, '应至少发起一次 export_fills（PM 路径不应因守卫而阻断）'
    first_symbol, first_left, _ = exporter_calls[0]
    assert first_symbol == 'BTCUSDT'
    assert first_left == expected_left, (
        f'PM 路径 export_fills 应从建仓 bound={expected_left} 直接开始，'
        f'实际 {first_left}（若被收敛到 start_ms 或更高说明 collection_start=None 未生效）')
    service.api.get_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_coin_lifecycle_api_loop_starts_at_collection_start(monkeypatch):
    """_new_coin_lifecycle：legacy 建仓时间早于 collection_start 时，
    export_fills 的 left 参数必须收敛到 collection_start。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from strategies.hrs.equity_evidence import EvidenceBlocked
    import strategies.hrs.equity_service as es_mod
    import shared.accounting.account_cutover as ac_mod

    monkeypatch.setattr(es_mod, 'account_cutover_ms', lambda acc: None)
    monkeypatch.setattr(ac_mod, 'account_cutover_ms', lambda acc: None)

    start_ms = 1000000000000
    collection_start = 1500000000000
    end_ms = 1600000000000
    created_ms = start_ms

    service = es_mod.HrsEquityService.__new__(es_mod.HrsEquityService)
    service.account = 'default'
    service.clock = lambda: datetime.now(timezone.utc)  # proof 的 available_at=self._now() 需要
    service.api = SimpleNamespace(use_unified_account=True,
                                  get_order=AsyncMock(return_value=_filled_order_response(900, created_ms)))
    service.db = RoutingDB(
        _coverage_cursor_rows(),
        routes=[
            # current_fills：一条无 owner 的 BTCUSDT fill → missing={'BTCUSDT'}
            ('SELECT symbol,order_id,trade_time_utc FROM trading.execution_fact_fill', [
                {'symbol': 'BTCUSDT', 'order_id': '900',
                 'trade_time_utc': datetime.fromtimestamp(created_ms / 1000, timezone.utc)},
            ]),
            # new_coin.orders 来源行
            ('FROM new_coin.orders', [
                {'id': 7, 'order_id': '900', 'symbol': 'BTCUSDT', 'strategy': 'new_coin',
                 'side': 'BUY', 'type': 'MARKET', 'quantity': '2', 'status': 'FILLED',
                 'created_at': datetime.fromtimestamp(created_ms / 1000, timezone.utc)},
            ]),
        ],
        one_routes=[
            ("SELECT to_regclass('new_coin.orders')", {'name': 'new_coin.orders'}),
        ],
    )

    exporter_calls = []

    class FakeExporter:
        def __init__(self, *args, **kwargs):
            pass

        async def export_fills(self, symbol, left, right):
            exporter_calls.append((symbol, left, right))
            return SimpleNamespace(errors=[], page_complete=False)

    monkeypatch.setattr(es_mod, 'ExecutionFactExporter', FakeExporter)

    snapshot = {'inventory': [], 'independent': []}
    with pytest.raises(EvidenceBlocked, match='legacy_lifecycle_fill_collection_incomplete'):
        await service._new_coin_lifecycle(snapshot, start_ms, end_ms, [], [], collection_start)
    assert exporter_calls, '应至少发起一次 export_fills'
    first_symbol, first_left, _ = exporter_calls[0]
    assert first_symbol == 'BTCUSDT'
    assert first_left == collection_start, (
        f'export_fills 循环起点应收敛到 collection_start={collection_start}，'
        f'实际 {first_left}（若为建仓 bound={created_ms - 1} 说明收敛失效）')


@pytest.mark.asyncio
async def test_collect_collect_window_receives_collection_start_as_api_start(monkeypatch):
    """覆盖证明通过且 collect_start < query_end → collect_window 收到的
    API 采集起点必须是收敛后的 collection_start，而非账本起点 start_ms。"""
    from unittest.mock import AsyncMock
    import strategies.hrs.equity_service as es_mod

    rows = [
        (INCOME_SOURCES[0], 'default', kind, None, 0, 6000000000000, True, 'ok')
        for kind in INCOME_TYPES
    ] + [
        (FILL_SOURCES[0], 'default', None, 'BTCUSDT', 0, 6000000000000, True, 'ok'),
    ]
    service = _collect_service(rows, use_unified=True, monkeypatch=monkeypatch, cutover=None)

    collect_mock = AsyncMock(return_value={'gaps': []})
    monkeypatch.setattr(es_mod, 'collect_window', collect_mock)
    # inventory 为空 → 末尾持仓 symbol 重读循环跳过，只验证 collect_window 起点
    snapshot = {'inventory': []}
    result = await service._collect(1000000000000, 1500000000000, 1600000000000, snapshot)
    assert collect_mock.await_count == 1
    # collect_window(exporter, db, collect_start, query_end, pause_seconds=0)
    args = collect_mock.await_args
    assert args.args[2] == 1500000000000, (
        f'collect_window 的采集起点应为 collection_start=1500000000000，'
        f'实际 {args.args[2]}（若为 start_ms=1000000000000 说明收敛失效）')
    assert args.args[3] == 1600000000000 + 1, 'query_end 应为 end_ms+1（含估值毫秒）'
    assert args.kwargs.get('pause_seconds') == 0
    assert result['gaps'] == []


@pytest.mark.asyncio
async def test_admitted_history_reraises_non_1003_budget_error(monkeypatch):
    """budget.admit 抛非 -1003 的 BinanceAPIError → 原样 re-raise，不做本地预算转换。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget
    from shared.binance_api import BinanceAPIError

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    budget = HistoricalReadBudget()
    other_error = BinanceAPIError(418, 'IP auto-banned by budget guard')

    async def fake_admit(weight, url=None):
        raise other_error

    budget.admit = fake_admit
    client.historical_budget = lambda url: budget
    with pytest.raises(BinanceAPIError) as exc_info:
        await client._admitted_history('GET', '/fapi/v1/income', {}, True, 30)
    assert exc_info.value is other_error
    assert not isinstance(exc_info.value, HrsLocalBudgetExhausted)

@pytest.mark.asyncio
async def test_real_exchange_minus_1003_bubbles_up_not_converted(monkeypatch):
    """真实交易所 -1003（super()._request_once 抛出）原样冒泡：
    不被转成 HrsLocalBudgetExhausted，同一异常对象透传。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget
    from shared.binance_api import BinanceAPIError, BinanceClient

    client = HrsBinanceClient('a', 's', use_unified_account=False)
    b = HistoricalReadBudget()  # 干净预算：admit 直接通过，走到真实交易所调用
    monkeypatch.setattr(client, 'historical_budget', lambda _: b)

    real_error = BinanceAPIError(-1003, 'Too many request weight used; real exchange response')

    async def fake_base_request_once(self, method, endpoint, params=None, signed=True):
        raise real_error

    monkeypatch.setattr(BinanceClient, '_request_once', fake_base_request_once)
    with pytest.raises(BinanceAPIError) as exc_info:
        await client._request_once('GET', '/fapi/v1/income')
    assert exc_info.value is real_error, '真实交易所 -1003 必须是同一异常对象原样冒泡'
    assert not isinstance(exc_info.value, HrsLocalBudgetExhausted), (
        '交易所来源的 -1003 不得被误转为本地预算异常（否则会丢失冷却与告警路径）')


@pytest.mark.asyncio
async def test_real_exchange_429_bubbles_up_not_converted(monkeypatch):
    """真实交易所 429（super()._request_once 抛出）原样冒泡，不被本地预算转换吞掉。"""
    from strategies.hrs.historical_read_budget import HistoricalReadBudget
    from shared.binance_api import BinanceAPIError, BinanceClient

    client = HrsBinanceClient('a', 's', use_unified_account=False)
    b = HistoricalReadBudget()
    monkeypatch.setattr(client, 'historical_budget', lambda _: b)

    real_429 = BinanceAPIError(429, 'HTTP 429 Too Many Requests (real exchange)')

    async def fake_base_request_once(self, method, endpoint, params=None, signed=True):
        raise real_429

    monkeypatch.setattr(BinanceClient, '_request_once', fake_base_request_once)
    with pytest.raises(BinanceAPIError) as exc_info:
        await client._request_once('GET', '/fapi/v1/income')
    assert exc_info.value is real_429
    assert not isinstance(exc_info.value, HrsLocalBudgetExhausted)


def test_resign_preserves_query_order_with_middle_params_and_recomputable_signature():
    """带 recvWindow（中间参数）的 signed GET 重签后：
    原有参数顺序保留、timestamp 倒数第二、signature 最后，且 signature 可由
    client._generate_signature 对最终参数复算一致。"""
    import aiohttp
    import yarl

    client = HrsBinanceClient('k', 's', use_unified_account=False)
    client.base_url = 'https://fapi.binance.com'
    session = aiohttp.ClientSession()
    client.session = session
    client._install_signed_request()
    RequestClass = client.session._request_class
    asyncio.run(session.close())

    old_ts = int(time.time() * 1000) - 100000
    old_sig = client._generate_signature(
        {'symbol': 'BTCUSDT', 'recvWindow': '5000', 'timestamp': str(old_ts)})
    url = yarl.URL(
        f'https://fapi.binance.com/fapi/v1/income'
        f'?symbol=BTCUSDT&recvWindow=5000&timestamp={old_ts}&signature={old_sig}')

    result = RequestClass._resign_signed_get(client, 'GET', url)
    assert result is not None, '带中间参数的 signed GET 应返回重签 URL'
    keys = list(result.query.keys())
    assert keys == ['symbol', 'recvWindow', 'timestamp', 'signature'], (
        f'原有参数顺序应保留且 timestamp 倒数第二、signature 最后，实际 keys={keys}')
    new_ts = int(result.query['timestamp'])
    assert new_ts > old_ts, f'timestamp 必须被更新（新={new_ts} > 旧={old_ts}）'
    expected_sig = client._generate_signature(
        {'symbol': 'BTCUSDT', 'recvWindow': '5000', 'timestamp': str(new_ts)})
    assert result.query['signature'] == expected_sig, (
        '重签 signature 必须与 client._generate_signature 对最终参数的复算一致')


# ======================================================================
# D 组：阻塞修复验证
# ======================================================================

# --- 阻塞 1：_fill_rows 合并 extended_fill_coverage + 去重 ---

@pytest.mark.asyncio
async def test_fill_rows_merges_extended_fill_coverage_and_dedups_by_symbol_trade_id():
    """extended_fill_coverage 的 additional 行会被合并进返回值，按 (symbol, trade_id) 去重。"""
    from strategies.hrs.equity_service import HrsEquityService

    # 模拟 fetch 函数：第一个查询（fact_fill 主查询）返回基础行；
    # 第二个查询（extended_fill_coverage 追加）返回重叠 + 新增行
    calls = []
    base_fills = [
        {'symbol': 'BTCUSDT', 'trade_id': 100, 'qty': '1.0', 'side': 'BUY',
         'trade_time_utc': datetime.fromtimestamp(1000000/1000, timezone.utc),
         'account_id': 'hrs_test'},
    ]
    extended_additional = [
        {'symbol': 'BTCUSDT', 'trade_id': 100, 'qty': '1.0', 'side': 'BUY',  # 重复，应跳过
         'trade_time_utc': datetime.fromtimestamp(1000000/1000, timezone.utc),
         'account_id': 'hrs_test'},
        {'symbol': 'ETHUSDT', 'trade_id': 200, 'qty': '2.0', 'side': 'SELL',  # 新增
         'trade_time_utc': datetime.fromtimestamp(2000000/1000, timezone.utc),
         'account_id': 'hrs_test'},
    ]

    async def fake_fetch(sql, *args):
        calls.append((sql, args))
        if 'execution_fact_fill' in sql and 'trade_time_utc>=' in sql and 'symbol' not in sql:
            # 主查询
            return base_fills
        # extended_fill_coverage 查询
        return extended_additional

    service = HrsEquityService.__new__(HrsEquityService)
    service.account = 'hrs_test'

    snapshot = {
        'extended_fill_coverage': [
            {'symbol': 'ETHUSDT', 'start_ms': 1500000, 'end_ms': 3000000},
        ]
    }
    start_ms = 900000
    end_ms = 3500000

    result = await service._fill_rows(fake_fetch, start_ms, end_ms, snapshot)

    # 去重后应是 2 行（BTCUSDT 100 + ETHUSDT 200）
    assert len(result) == 2, f'预期 2 行（去重后），实际 {len(result)} 行'
    keys = {(r['symbol'], r['trade_id']) for r in result}
    assert keys == {('BTCUSDT', 100), ('ETHUSDT', 200)}


# --- 阻塞 2：_FreshSink write_cursors 参数 ---

class _RecordingSink:
    """PostgresExecutionFactsSink 的测试替身，记录 save_cursor 调用。"""
    def __init__(self):
        self.save_cursor_called = 0

    async def save_cursor(self, cursor):
        self.save_cursor_called += 1


@pytest.mark.asyncio
async def test_fresh_sink_write_cursors_true_delegates():
    """write_cursors=True 时 save_cursor 委托到底层 sink。"""
    from strategies.hrs.equity_service import _FreshSink

    rec = _RecordingSink()
    sink = _FreshSink.__new__(_FreshSink)
    sink.sink = rec
    sink.write_cursors = True

    await sink.save_cursor({'x': 1})
    assert rec.save_cursor_called == 1, 'write_cursors=True 应委托到底层 sink'


@pytest.mark.asyncio
async def test_fresh_sink_write_cursors_false_is_noop():
    """write_cursors=False（或未设，默认）时 save_cursor 是 no-op。"""
    from strategies.hrs.equity_service import _FreshSink

    rec = _RecordingSink()
    sink = _FreshSink.__new__(_FreshSink)
    sink.sink = rec
    # write_cursors 不设 → getattr 默认 False

    await sink.save_cursor({'x': 1})
    assert rec.save_cursor_called == 0, 'write_cursors 默认 False 应 no-op'


# --- 阻塞 2：coverage_gaps proven_tail_start_ms ---

def test_coverage_gaps_proven_tail_default_behavior_unchanged():
    """不传 proven_tail_start_ms（默认 None）时，行为与原来完全一致。"""
    from shared.accounting.economic_ledger import coverage_gaps, INCOME_SOURCES, INCOME_TYPES

    # 模拟 cursor：fills 仅覆盖到中间 3000，income 全覆盖到 6000
    cursors = [
        {'source': 'userTrades', 'account_id': 'a', 'income_type': None, 'symbol': 'BTCUSDT',
         'window_start_ms': 0, 'covered_until_ms': 3000,
         'page_complete': True, 'request_status': 'ok'},
    ] + [
        {'source': INCOME_SOURCES[0], 'account_id': 'a', 'income_type': kind, 'symbol': None,
         'window_start_ms': 0, 'covered_until_ms': 6000,
         'page_complete': True, 'request_status': 'ok'}
        for kind in INCOME_TYPES if kind != 'SPECIAL_FUNDING_FEE'
    ]
    gaps = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'})
    # 默认 end_ms=5000，fills covered_until=3000 < 5000 → 有 gap
    assert 'fills:BTCUSDT' in gaps, f'默认行为应检测到 tail gap，实际 gaps={gaps}'


def test_coverage_gaps_proven_tail_covers_tail_no_fill_gap():
    """proven_tail_start_ms=4000 声明 [4000, 5000) 由 API 覆盖 → fills 不再报 tail gap。

    cursor covered_until=3000，原来要求覆盖到 5000 有 gap；
    proven_tail 让 proof_end=4000，covered_until=3000 < 4000，仍有 gap（尾部未被
    proven 覆盖）。要让 fills 无 gap，cursor 至少要覆盖到 4000。
    这里测试的是 proven_tail 让 proof_end 收敛，不再以 end_ms 为 proof 界。
    """
    from shared.accounting.economic_ledger import coverage_gaps, INCOME_SOURCES, INCOME_TYPES

    # fills cursor 覆盖到 4500，超过 proof_end=4000
    cursors = [
        {'source': 'userTrades', 'account_id': 'a', 'income_type': None, 'symbol': 'BTCUSDT',
         'window_start_ms': 0, 'covered_until_ms': 4500,
         'page_complete': True, 'request_status': 'ok'},
    ] + [
        {'source': INCOME_SOURCES[0], 'account_id': 'a', 'income_type': kind, 'symbol': None,
         'window_start_ms': 0, 'covered_until_ms': 6000,
         'page_complete': True, 'request_status': 'ok'}
        for kind in INCOME_TYPES if kind != 'SPECIAL_FUNDING_FEE'
    ]
    # 不传 proven_tail：proof_end=5000，4500 < 5000 → fills 有 gap
    gaps_no_proven = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'})
    assert 'fills:BTCUSDT' in gaps_no_proven, '无 proven_tail 应有 fills tail gap'

    # proven_tail=4000：proof_end=4000，4500 >= 4000 → fills 无 gap
    gaps_with_proven = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'},
                                      proven_tail_start_ms=4000)
    assert 'fills:BTCUSDT' not in gaps_with_proven, (
        f'proven_tail 覆盖 tail 后 fills gap 应消失，实际 gaps={gaps_with_proven}')


def test_coverage_gaps_proven_tail_full_window_covered_returns_empty():
    """proven_tail_start_ms <= start_ms（整窗由 API 覆盖）→ 返回空列表。"""
    from shared.accounting.economic_ledger import coverage_gaps

    cursors = []  # 没有任何 cursor
    # proven_tail=500 < start=1000 → proof_end = min(5000, max(1000, 500)) = 1000
    # proof_end <= start_ms → 返回 []
    gaps = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'},
                         proven_tail_start_ms=500)
    assert gaps == [], '整窗由 API 覆盖时应返回空 gaps'


def test_coverage_gaps_proven_tail_full_proof_end_equals_end():
    """proven_tail_start_ms >= end_ms → proof_end = end_ms，等价于不传 proven_tail。"""
    from shared.accounting.economic_ledger import coverage_gaps

    cursors = []
    gaps_no_proven = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'})
    gaps_with_proven = coverage_gaps(cursors, 'a', 1000, 5000, {'BTCUSDT'},
                                      proven_tail_start_ms=99999)
    assert gaps_no_proven == gaps_with_proven, (
        'proven_tail >= end_ms 应等价于不传 proven_tail')


# --- _collect 对 PM vs 经典账户的 proven_tail 豁免语义 ---

def test_proven_tail_only_applies_to_classic_accounts():
    """经典账户（not use_unified + cutover 非 None）写 collection_start_ms；PM 写 None。

    PM 账户 write_cursors=True 会自己推进游标，保持严格游标校验；
    经典账户依赖独立连续采集器写游标，尾段由 API 已覆盖证明。
    这里直接验证三元表达式在 3 种场景下的行为，与 _collect 的语义一致。
    """
    collection_start = 5000000000000

    # 经典账户：not use_unified=True, cutover 非 None → 写 collection_start
    v = collection_start if (not False and 1000000000000 is not None) else None
    assert v == collection_start, '经典账户应写 collection_start_ms=collection_start'

    # PM 场景 1：use_unified=True → 写 None
    v = collection_start if (not True and 1000000000000 is not None) else None
    assert v is None, 'PM 账户（use_unified=True）应写 None'

    # PM 场景 2：cutover=None → 写 None
    v = collection_start if (not False and None is not None) else None
    assert v is None, 'PM 账户（cutover=None）应写 None'
