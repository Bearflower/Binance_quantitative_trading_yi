from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest
from asyncpg import Range

from ai_tuner.reconciler.nightly_exit import (
    AmbiguousProtectiveOrder,
    ExcludedStrategyOwner,
    NoEligibleProtectiveOrder,
    ProtectiveOrderPending,
    _missing_owner_exception,
    nightly_exit_repair,
    repair_order,
    verify_fill,
)


ORDER = dict(symbol='ARIAUSDT', orderId=123, side='BUY', status='FILLED', executedQty='3')
ROW = dict(side='BUY', qty=D(1), price=D(2), realized_pnl=D('0.5'), incomes=[D('0.5')],
           commission_asset='USDT', commission=D('.01'), trade_time_utc=1)


def test_partial_fills_are_summed_once():
    values = verify_fill(ORDER, [ROW, dict(ROW, qty=D(2), price=D(5))], 'ARIAUSDT', 'BUY', 123)
    assert values == (3, 4, D('-.02'), 1, 1)


@pytest.mark.parametrize('change', [dict(qty=D(2)), dict(incomes=[]), dict(incomes=[D(1)]),
                                    dict(side='SELL'), dict(commission_asset='BNB')])
def test_incomplete_evidence_blocks_insert(change):
    with pytest.raises(ValueError):
        verify_fill(ORDER, [dict(ROW, qty=D(3)) | change], 'ARIAUSDT', 'BUY', 123)


@pytest.mark.asyncio
@pytest.mark.parametrize('duplicate,conflict', [(False, False), (True, False), (False, True)])
async def test_exact_parent_and_duplicate_guard(duplicate, conflict):
    rec = MagicMock(account_id='default', excluded_strategies=[])
    owner = dict(strategy='hrs', algo_id='1', side='BUY')
    rec.db.fetch_all = AsyncMock(return_value=[owner])
    rec.binance.get_algo_order = AsyncMock(return_value=dict(actualOrderId='123', symbol='ARIAUSDT',
        side='BUY', algoStatus='FINISHED', orderType='TAKE_PROFIT_MARKET'))
    rec.binance.get_order = AsyncMock(return_value=ORDER)
    conn = MagicMock()
    rec.db.pool.acquire.return_value.__aenter__.return_value = conn
    conn.fetch = AsyncMock(side_effect=[[owner,dict(owner,strategy='other')] if conflict else [owner],
                                         [dict(ROW, qty=D(3))]])
    conn.fetchval = AsyncMock(return_value=int(duplicate))
    conn.execute = AsyncMock()
    gap = dict(symbol='ARIAUSDT', order_id=123, side='BUY')
    if conflict:
        with pytest.raises(ValueError):
            await repair_order(rec, gap)
    else:
        assert await repair_order(rec, gap) is (not duplicate)
    writes = [c for c in conn.execute.await_args_list if 'INSERT INTO' in c.args[0]]
    assert len(writes) == int(not duplicate and not conflict)


# ──────────────────────────────────────────────
# 异常分类测试（repair_order）
# ──────────────────────────────────────────────

def _make_rec(*, account_id='default', progress_id='classic:1795582464000:default',
              excluded_strategies=None, no_owner_grace_minutes=1440):
    """构造 repair_order 所需的最简 mock reconciler。"""
    rec = MagicMock()
    rec.account_id = account_id
    rec.progress_id = progress_id
    rec.excluded_strategies = list(excluded_strategies or [])
    rec.no_owner_grace_minutes = no_owner_grace_minutes
    rec.db.fetch_all = AsyncMock(return_value=[])
    rec.binance.get_algo_order = AsyncMock()
    rec.binance.get_order = AsyncMock()
    rec.db.pool.acquire.return_value.__aenter__.return_value = MagicMock()
    return rec


def _gap(*, symbol='ETHUSDT', order_id=8389766326413274532, side='SELL',
         event_time_utc=None, age_minutes=0):
    """构造 gap 行，age_minutes 控制 event_time_utc 距当前的分钟数。"""
    if event_time_utc is None:
        event_time_utc = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    return dict(symbol=symbol, order_id=order_id, side=side, event_time_utc=event_time_utc)


@pytest.mark.asyncio
async def test_owners_empty_age_ge_grace_raises_NoEligibleProtectiveOrder():
    """owners 为空 + 成交年龄 >= 宽限期 → NoEligibleProtectiveOrder（人工平仓）。"""
    rec = _make_rec(no_owner_grace_minutes=60)
    rec.db.fetch_all = AsyncMock(return_value=[])  # OWNERS 返回空
    # 成交年龄 = 120 分钟，宽限期 60 分钟 → 超过宽限期
    gap = _gap(age_minutes=120)
    with pytest.raises(NoEligibleProtectiveOrder) as caught:
        await repair_order(rec, gap)
    assert '人工平仓' in str(caught.value)


@pytest.mark.asyncio
async def test_owners_nonempty_but_no_actual_order_match_raises_NoEligibleProtectiveOrder():
    """owners 非空但 algo_order 的 actualOrderId 均不匹配 → NoEligibleProtectiveOrder。"""
    rec = _make_rec()
    rec.db.fetch_all = AsyncMock(return_value=[
        dict(strategy='hrs', algo_id='1', side='SELL'),
    ])
    rec.binance.get_algo_order = AsyncMock(return_value=dict(
        actualOrderId='999999999',  # 不匹配目标 order_id=8389766326413274532
        symbol='ETHUSDT', side='SELL', algoStatus='FINISHED', orderType='TAKE_PROFIT_MARKET'
    ))
    gap = _gap(age_minutes=120)
    with pytest.raises(NoEligibleProtectiveOrder) as caught:
        await repair_order(rec, gap)
    assert 'actualOrderId' in str(caught.value)


@pytest.mark.asyncio
async def test_owners_empty_age_lt_grace_raises_ProtectiveOrderPending():
    """owners 为空 + 成交年龄 < 宽限期 → ProtectiveOrderPending（保护单可能延迟写入）。"""
    rec = _make_rec(no_owner_grace_minutes=1440)
    rec.db.fetch_all = AsyncMock(return_value=[])  # OWNERS 返回空
    # 成交年龄 = 30 分钟，宽限期 1440 分钟 → 小于宽限期
    gap = _gap(age_minutes=30)
    with pytest.raises(ProtectiveOrderPending) as caught:
        await repair_order(rec, gap)
    assert '延迟写入' in str(caught.value)


@pytest.mark.asyncio
async def test_unique_owner_in_excluded_strategies_raises_ExcludedStrategyOwner():
    """唯一 owner 匹配 actualOrderId，但策略在 excluded_strategies → ExcludedStrategyOwner。"""
    rec = _make_rec(excluded_strategies=['网格交易策略'])
    rec.db.fetch_all = AsyncMock(return_value=[
        dict(strategy='网格交易策略', algo_id='1', side='SELL'),
    ])
    rec.binance.get_algo_order = AsyncMock(return_value=dict(
        actualOrderId=str(8389766326413274532),
        symbol='ETHUSDT', side='SELL', algoStatus='FINISHED', orderType='TAKE_PROFIT_MARKET'
    ))
    gap = _gap(age_minutes=120)
    with pytest.raises(ExcludedStrategyOwner) as caught:
        await repair_order(rec, gap)
    assert 'excluded_strategies' in str(caught.value)


@pytest.mark.asyncio
async def test_claims_not_unique_raises_AmbiguousProtectiveOrder():
    """同一 algo_id 下多个不同 strategy 声明（claims 不唯一）→ AmbiguousProtectiveOrder。"""
    rec = _make_rec()
    # OWNERS 返回同一 algo_id='1' 有两条不同 strategy 的记录
    rec.db.fetch_all = AsyncMock(return_value=[
        dict(strategy='hrs', algo_id='1', side='SELL'),
        dict(strategy='grid', algo_id='1', side='SELL'),
    ])
    rec.binance.get_algo_order = AsyncMock(return_value=dict(
        actualOrderId=str(8389766326413274532),
        symbol='ETHUSDT', side='SELL', algoStatus='FINISHED', orderType='TAKE_PROFIT_MARKET'
    ))
    gap = _gap(age_minutes=120)
    with pytest.raises(AmbiguousProtectiveOrder) as caught:
        await repair_order(rec, gap)
    # 循环内 claims 有 2 个 → len(claims) != 1 → 'ambiguous protective order'
    assert 'ambiguous' in str(caught.value).lower()


@pytest.mark.asyncio
async def test_ownership_changed_raises_AmbiguousProtectiveOrder():
    """最终 ownership changed → AmbiguousProtectiveOrder。"""
    rec = _make_rec()
    rec.db.fetch_all = AsyncMock(return_value=[
        dict(strategy='hrs', algo_id='1', side='SELL'),
    ])
    rec.binance.get_algo_order = AsyncMock(return_value=dict(
        actualOrderId=str(8389766326413274532),
        symbol='ETHUSDT', side='SELL', algoStatus='FINISHED', orderType='TAKE_PROFIT_MARKET'
    ))
    rec.binance.get_order = AsyncMock(return_value=ORDER)
    conn = MagicMock()
    rec.db.pool.acquire.return_value.__aenter__.return_value = conn
    # fetch 返回的 trade_records 里 strategy 已变
    conn.fetch = AsyncMock(return_value=[dict(strategy='other', side='SELL')])
    conn.fetchval = AsyncMock(return_value=0)
    conn.execute = AsyncMock()
    gap = _gap(age_minutes=120)
    with pytest.raises(AmbiguousProtectiveOrder) as caught:
        await repair_order(rec, gap)
    assert 'ownership changed' in str(caught.value)


@pytest.mark.asyncio
async def test_missing_oid_raises_AmbiguousProtectiveOrder():
    """gap.order_id 为空 → AmbiguousProtectiveOrder（证据缺失）。"""
    rec = _make_rec()
    gap = dict(symbol='ETHUSDT', order_id=None, side='SELL',
               event_time_utc=datetime.now(timezone.utc))
    with pytest.raises(AmbiguousProtectiveOrder):
        await repair_order(rec, gap)


# ──────────────────────────────────────────────
# nightly_exit_repair 分级测试
# ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_nightly_exit_repair_NoEligibleProtectiveOrder_is_info_not_warning(monkeypatch):
    """NoEligibleProtectiveOrder → info 级别、不计入 unresolved。"""
    from ai_tuner.reconciler import nightly_exit as _ne
    log = MagicMock()
    monkeypatch.setattr(_ne, 'log', log)

    rec = MagicMock()
    rec.account_id = 'default'
    rec.progress_id = 'classic:1795582464000:default'
    rec.fact_epoch = object()
    rec.excluded_strategies = []
    rec.no_owner_grace_minutes = 1440
    rec.state_schema = 'public'
    rec.state_table = 'pnl_reconcile_state'
    rec._ensure_state_table = AsyncMock()
    gap = _gap(age_minutes=2000)
    rec.db.fetch_all = AsyncMock(return_value=[gap])

    async def mock_repair(*_a, **_kw):
        raise NoEligibleProtectiveOrder('人工平仓')
    monkeypatch.setattr(_ne, 'repair_order', mock_repair)

    await nightly_exit_repair(rec)

    # info 调用应包含"人工平仓"
    info_calls = [c for c in log.info.call_args_list if '人工平仓' in str(c)]
    assert len(info_calls) >= 1
    # warning 不应出现（除了末尾的"凌晨成交补录完成"）
    warning_calls = [c for c in log.warning.call_args_list if '条件单成交待核实' in str(c)]
    assert len(warning_calls) == 0
    # 最终 unresolved=0
    final_log = [c for c in log.info.call_args_list if '补录完成' in str(c)]
    assert final_log, '应有凌晨成交补录完成的日志'
    assert final_log[-1].kwargs['unresolved'] == 0


@pytest.mark.asyncio
async def test_nightly_exit_repair_AmbiguousProtectiveOrder_still_warns(monkeypatch):
    """AmbiguousProtectiveOrder → warning + unresolved += 1。"""
    from ai_tuner.reconciler import nightly_exit as _ne
    log = MagicMock()
    monkeypatch.setattr(_ne, 'log', log)

    rec = MagicMock()
    rec.account_id = 'default'
    rec.progress_id = 'classic:1795582464000:default'
    rec.fact_epoch = object()
    rec.excluded_strategies = []
    rec.no_owner_grace_minutes = 1440
    rec.state_schema = 'public'
    rec.state_table = 'pnl_reconcile_state'
    rec._ensure_state_table = AsyncMock()
    gap = _gap(age_minutes=120)
    rec.db.fetch_all = AsyncMock(return_value=[gap])

    async def mock_repair(*_a, **_kw):
        raise AmbiguousProtectiveOrder('ownership changed')
    monkeypatch.setattr(_ne, 'repair_order', mock_repair)

    await nightly_exit_repair(rec)

    warning_calls = [c for c in log.warning.call_args_list if '条件单成交待核实' in str(c)]
    assert len(warning_calls) == 1
    final_log = [c for c in log.info.call_args_list if '补录完成' in str(c)]
    assert final_log[-1].kwargs['unresolved'] == 1


@pytest.mark.asyncio
async def test_nightly_exit_repair_ProtectiveOrderPending_warns_but_skips_unresolved(monkeypatch):
    """ProtectiveOrderPending → warning 含"保护单归属待定"，不计入 unresolved。"""
    from ai_tuner.reconciler import nightly_exit as _ne

    log = MagicMock()
    monkeypatch.setattr(_ne, 'log', log)

    rec = MagicMock()
    rec.account_id = 'default'
    rec.progress_id = 'classic:1795582464000:default'
    rec.fact_epoch = object()
    rec.excluded_strategies = []
    rec.no_owner_grace_minutes = 1440
    rec.state_schema = 'public'
    rec.state_table = 'pnl_reconcile_state'
    rec._ensure_state_table = AsyncMock()
    gap = _gap(age_minutes=30)
    rec.db.fetch_all = AsyncMock(return_value=[gap])

    async def mock_repair(*_a, **_kw):
        raise ProtectiveOrderPending('怀疑保护单记录延迟写入')
    monkeypatch.setattr(_ne, 'repair_order', mock_repair)

    await nightly_exit_repair(rec)

    # warning 出现且文本含"保护单归属待定"
    warning_msgs = [c for c in log.warning.call_args_list]
    assert len(warning_msgs) >= 1
    last_warning = warning_msgs[-1]
    assert '保护单归属待定' in str(last_warning)
    # unresolved 不计入
    final_log = [c for c in log.info.call_args_list if '补录完成' in str(c)]
    assert final_log[-1].kwargs['unresolved'] == 0


# ──────────────────────────────────────────────
# GAPS 传参见证测试
# ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_gaps_query_passes_progress_id_and_fact_epoch():
    """GAPS 查询应传入 account_id, progress_id, fact_epoch 三个参数。"""
    rec = MagicMock()
    rec.account_id = 'default'
    rec.progress_id = 'classic:1795582464000:default'
    rec.fact_epoch = Range(
        datetime(2026, 11, 25, 4, 54, 24, tzinfo=timezone.utc), None
    )
    rec.excluded_strategies = []
    rec.no_owner_grace_minutes = 1440
    rec.state_schema = 'public'
    rec.state_table = 'pnl_reconcile_state'
    rec._ensure_state_table = AsyncMock()
    rec.db.fetch_all = AsyncMock(return_value=[])

    await nightly_exit_repair(rec)

    # 验证 fetch_all 被调用，且参数包含 progress_id 和 fact_epoch
    fetch_call = rec.db.fetch_all.await_args_list[0]
    args = fetch_call.args
    # 第一个参数是 SQL 模板
    sql_template = args[0]
    # 后续参数依次为 account_id, progress_id, fact_epoch
    fetch_args = args[1:]
    assert len(fetch_args) == 3, f'GAPS 应传 3 个位置参数，实际 {len(fetch_args)}: {fetch_args}'
    assert fetch_args[0] == rec.account_id
    assert fetch_args[1] == rec.progress_id
    assert fetch_args[2] == rec.fact_epoch

    # SQL 文本断言：包含 $2（游标表用 progress_id）、$3::tstzrange（fact_epoch 过滤）、
    # max(i.event_time_utc)（代替 DISTINCT）
    assert '$2' in sql_template, 'SQL 应包含 $2 占位符用于 progress_id'
    assert '$3::tstzrange' in sql_template, 'SQL 应包含 $3::tstzrange 用于 fact_epoch'
    assert 'max(i.event_time_utc)' in sql_template, 'SQL 应包含 max(event_time_utc) 用于时间聚合'
    assert 'GROUP BY' in sql_template, 'SQL 应包含 GROUP BY 替代 DISTINCT'


@pytest.mark.asyncio
async def test_gaps_excludes_pre_cutover_events(monkeypatch):
    """fact_epoch 把切点前的成交排除在候选集之外——mock fetch_all 返回空，repair_order 不应被调用。"""
    from ai_tuner.reconciler import nightly_exit as _ne

    repair_called = []

    async def mock_repair(*_a, **_kw):
        repair_called.append(True)
        return False

    rec = MagicMock()
    rec.account_id = 'default'
    rec.progress_id = 'classic:1795582464000:default'
    # 经典模式 fact_epoch = Range(boundary, None)：切点之后
    rec.fact_epoch = Range(
        datetime(2026, 11, 25, 4, 54, 24, tzinfo=timezone.utc), None
    )
    rec.excluded_strategies = []
    rec.no_owner_grace_minutes = 1440
    rec.state_schema = 'public'
    rec.state_table = 'pnl_reconcile_state'
    rec._ensure_state_table = AsyncMock()
    # DB 返回空——说明切点前的成交已被 fact_epoch 排除
    rec.db.fetch_all = AsyncMock(return_value=[])

    monkeypatch.setattr(_ne, 'repair_order', mock_repair)

    await nightly_exit_repair(rec)

    assert not repair_called, 'GAPS 返回空时 repair_order 不应被调用'


# ──────────────────────────────────────────────
# _missing_owner_exception 直接单测（边界用例）
# ──────────────────────────────────────────────

def _rec_with_grace(grace):
    """构造最简 reconciler mock，只暴露 no_owner_grace_minutes。"""
    rec = MagicMock()
    rec.no_owner_grace_minutes = grace
    return rec


def test_missing_owner_event_time_none_yields_ambiguous():
    """gap['event_time_utc'] 缺失 → AmbiguousProtectiveOrder（证据不全）。"""
    rec = _rec_with_grace(1440)
    gap = dict(symbol='ETHUSDT', order_id=8389766326413274532, side='SELL')
    exc = _missing_owner_exception(rec, gap)
    assert isinstance(exc, AmbiguousProtectiveOrder)
    assert 'event_time_utc' in str(exc)


def test_missing_owner_age_lt_grace_yields_pending():
    """成交年龄 < 宽限期 → ProtectiveOrderPending（保护单可能延迟写入）。"""
    rec = _rec_with_grace(1440)
    # 年龄 = 10 分钟，宽限期 = 1440 分钟
    gap = _gap(age_minutes=10)
    exc = _missing_owner_exception(rec, gap)
    assert isinstance(exc, ProtectiveOrderPending)
    assert '延迟写入' in str(exc)


def test_missing_owner_age_ge_grace_yields_no_eligible():
    """成交年龄 >= 宽限期 → NoEligibleProtectiveOrder（人工平仓）。"""
    rec = _rec_with_grace(60)
    # 年龄 = 120 分钟，宽限期 = 60 分钟
    gap = _gap(age_minutes=120)
    exc = _missing_owner_exception(rec, gap)
    assert isinstance(exc, NoEligibleProtectiveOrder)
    assert '人工平仓' in str(exc)
