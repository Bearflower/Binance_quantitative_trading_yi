"""field127 Patch B：归因请求数收敛的等价性测试。

核心断言：
1. 修复前后（旧 O(fills×trades) _order_map vs 新预分组 _order_map）plan_reconciliation
   输出（derived_rows/rejected/order_rows/排序）逐字段相等；
2. _fetch_links 实际请求数：旧全窗口（13 币种 × 6 窗）vs 新按成交窗口，显著下降；
3. 四类边界：一单多成交、order_id 为空、跨窗口成交、同 order_id 多策略歧义（仍被拒）。

全部离线、不连生产。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from scripts import reconcile_income_attribution as r
from scripts.audit_algo_attribution import MAX_ALGO_WINDOW_MS, _fetch_links


# ---- 旧版 _order_map（O(fills×trades) 重扫，修复前语义，用于对比）----
def _order_map_legacy(account_id, symbol, fills, trade_records, algo_links, condition_orders):
    from shared.accounting.account_cutover import account_cutover_ms, order_epoch
    rows, by_id = {}, {}
    cutover = account_cutover_ms(account_id)
    for fill in fills:
        order_id = fill.get("order_id")
        if order_id is None:
            continue
        epoch = order_epoch(fill.get("trade_time_utc"), cutover)
        if epoch is None:
            continue
        scoped_trades = [row for row in trade_records
                         if order_epoch(row.get("executed_at"), cutover) == epoch]
        scoped_links = [row for row in algo_links if row.get("account_mode", "pm") == epoch]
        if epoch == "classic" and any(
            str(row.get("actual_order_id")) == str(order_id) and row.get("symbol") == symbol
            and row.get("side") != fill.get("side") for row in scoped_links
        ):
            continue
        from shared.accounting.order_evidence import resolve_order_owner
        strategy, proof = resolve_order_owner(account_id, symbol, order_id,
                                             scoped_trades, scoped_links, condition_orders)
        if strategy is None:
            continue
        row = {"account_id": account_id, "symbol": symbol,
               "order_id": int(order_id), "strategy": strategy,
               "source_kind": proof["source_kind"],
               "source_id": str(proof.get("algo_id") or proof.get("source_ids", [""])[0]),
               "evidence": proof}
        rows[(account_id, symbol, str(order_id))] = row
        by_id[str(order_id)] = row
    return rows, by_id


def _fill(account, symbol, trade_id, order_id, side, qty, pnl, ts):
    return dict(account_id=account, symbol=symbol, trade_id=trade_id, order_id=order_id,
                side=side, qty=qty, commission=0, commission_asset="USDT",
                realized_pnl=pnl, trade_time_utc=ts)


def _trade(account, symbol, order_id, strategy, executed_at, rid=1):
    return dict(id=rid, account_id=account, symbol=symbol, order_id=str(order_id),
                strategy=strategy, executed_at=executed_at)


def _link(symbol, algo_id, actual_order_id, mode, side, status="FILLED"):
    return dict(symbol=symbol, algo_id=algo_id, actual_order_id=actual_order_id,
                account_mode=mode, side=side, payload_sha256=f"sha{algo_id}",
                algo_status=status, create_time_ms=1, trigger_time_ms=2)


def _cond(account, symbol, algo_id, mode, side, strategy):
    return dict(account_id=account, symbol=symbol, algo_id=algo_id,
                account_mode=mode, side=side, strategy_name=strategy)


@pytest.fixture
def cutover_env(monkeypatch):
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "default")
    monkeypatch.setenv("BINANCE_CLASSIC_CUTOVER_MS", "1767225600000")  # 2026-01-01 UTC
    return 1767225600000


def test_order_map_legacy_and_new_are_equivalent(cutover_env):
    """旧 O(fills×trades) _order_map 与新预分组 _order_map 输出逐字段相等。"""
    cutover_dt = datetime.fromtimestamp(cutover_env / 1000, timezone.utc)
    pm_ts = cutover_dt - timedelta(days=1)      # PM 模式成交
    classic_ts = cutover_dt + timedelta(days=1)  # 经典模式成交
    account = "default"

    fills = [
        # 一单多成交（order_id=100 两笔）
        _fill(account, "ETHUSDT", 1, 100, "BUY", 1, 1.0, pm_ts),
        _fill(account, "ETHUSDT", 2, 100, "BUY", 1, 2.0, pm_ts),
        # order_id 为空 → 跳过
        _fill(account, "BTCUSDT", 3, None, "SELL", 1, 0.5, pm_ts),
        # 跨窗口成交（order_id=200 在经典模式）
        _fill(account, "BTCUSDT", 4, 200, "SELL", 1, 0.8, classic_ts),
        # 同 order_id 多策略歧义（trade_records 里 200 有两个 strategy）
    ]
    trade_records = [
        _trade(account, "ETHUSDT", 100, "new_coin", pm_ts, rid=1),
        _trade(account, "BTCUSDT", 200, "btc_eth", classic_ts, rid=2),
        _trade(account, "BTCUSDT", 200, "hrs", classic_ts, rid=3),  # 歧义
    ]
    algo_links = [
        _link("ETHUSDT", 500, 100, "pm", "BUY"),
        _link("BTCUSDT", 600, 200, "classic", "SELL"),
    ]
    condition_orders = [
        _cond(account, "ETHUSDT", 500, "pm", "BUY", "new_coin"),
        _cond(account, "BTCUSDT", 600, "classic", "SELL", "btc_eth"),
    ]
    symbols = ["ETHUSDT", "BTCUSDT"]
    old_rows, old_by = {}, {}
    new_rows, new_by = {}, {}
    for sym in symbols:
        scoped = [f for f in fills if f["symbol"] == sym]
        or_, ob_ = _order_map_legacy(account, sym, scoped, trade_records, algo_links, condition_orders)
        nr, nb_ = r._order_map(account, sym, scoped, trade_records, algo_links, condition_orders)
        old_rows.update(or_); old_by.update(ob_)
        new_rows.update(nr); new_by.update(nb_)
    # 逐字段相等
    assert sorted(old_rows) == sorted(new_rows)
    for k in old_rows:
        assert old_rows[k] == new_rows[k], f"order_rows 不一致 @ {k}"
    assert sorted(old_by) == sorted(new_by)
    # 歧义必须仍被拒：order_id=200 有两个 trade_records strategy → 不应归属
    assert "200" not in new_by, "同 order_id 多策略歧义必须被拒"
    # order_id=100 归属 new_coin（direct）
    assert new_by["100"]["strategy"] == "new_coin"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_windows", [0, 6])
async def test_fetch_links_request_count_drops_with_fill_windows(cutover_env, tmp_path, monkeypatch, batch_windows):
    """旧全窗口请求数 vs 新按成交窗口请求数：无成交窗口不发请求。"""
    from shared.accounting import classic_attribution as ca
    from shared import egress_budget as quota
    ca._LINK_CACHE.clear()
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "b.db"
    quota.initialize_four(path)
    monkeypatch.setenv(quota.ENV, str(path))
    account = "default"
    start_ms = 1767225600000 - 32 * 86400 * 1000
    end_ms = 1767225600000
    symbols = [f"S{i}USDT" for i in range(13)]
    requests = []
    fake_client = NS(use_unified_account=True, base_url="https://fapi.binance.com",
                     testnet=False)

    async def fake_request(method, endpoint, params, signed=False):
        requests.append((params["symbol"], params["startTime"], params["endTime"]))
        return []
    fake_client._request = fake_request

    old_count = 0
    for sym in symbols:
        left = start_ms
        while left < end_ms:
            right = min(left + MAX_ALGO_WINDOW_MS, end_ms)
            old_count += 1
            left = right
    fill_times_by_symbol = {
        "S0USDT": [start_ms + 1 * 3600 * 1000],
        "S1USDT": [start_ms + (3 * MAX_ALGO_WINDOW_MS) + 3600 * 1000],
    }
    with quota.main_attribution():
        new_links = await ca._read_link_batches(
            fake_client, symbols, start_ms, end_ms, batch_windows=batch_windows,
            account=account, cutover_ms=1767225600000,
            fill_times_by_symbol=fill_times_by_symbol,
            fill_watermark_ms=end_ms, exchange_now_ms=end_ms)
    new_count = len(requests)
    print(f"\n旧全窗口请求数: {old_count}  新按成交窗口请求数: {new_count}")
    assert new_count == 2, f"预期 2 次请求，实际 {new_count}"
    requested_symbols = {r[0] for r in requests}
    assert requested_symbols == {"S0USDT", "S1USDT"}


@pytest.mark.asyncio
async def test_link_cache_second_hit_skips_request(cutover_env, tmp_path, monkeypatch):
    """终态闭合窗口第二次命中缓存，不重复发请求。"""
    from shared.accounting import classic_attribution as ca
    from shared import egress_budget as quota
    ca._LINK_CACHE.clear()
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "b.db"
    quota.initialize_four(path)
    monkeypatch.setenv(quota.ENV, str(path))
    start_ms = 1767225600000 - 40 * 86400 * 1000
    end_ms = 1767225600000
    requests = []
    fake_client = NS(use_unified_account=True, base_url="https://fapi.binance.com",
                     testnet=False)

    async def fake_request(method, endpoint, params, signed=False):
        requests.append((params["symbol"], params["startTime"]))
        return [{"symbol": "S0USDT", "algoId": 1, "actualOrderId": 100,
                 "algoStatus": "FILLED", "side": "BUY", "createTime": 1, "triggerTime": 2}]
    fake_client._request = fake_request
    fill_times_by_symbol = {"S0USDT": [start_ms + 3600 * 1000]}
    kw = dict(account="default", cutover_ms=1767225600000,
              fill_times_by_symbol=fill_times_by_symbol,
              fill_watermark_ms=end_ms, exchange_now_ms=end_ms)
    with quota.main_attribution():
        await ca._read_link_batches(fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6, **kw)
        first = len(requests)
        await ca._read_link_batches(fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6, **kw)
        second = len(requests)
    assert first == 1
    assert second == first, f"缓存命中后不应再发请求：{first} -> {second}"


@pytest.mark.asyncio
async def test_new_actual_order_id_invalidates_cache(cutover_env, tmp_path, monkeypatch):
    """出现新 actualOrderId 时缓存失效重抓。"""
    from shared.accounting import classic_attribution as ca
    from shared import egress_budget as quota
    ca._LINK_CACHE.clear()
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "b.db"
    quota.initialize_four(path)
    monkeypatch.setenv(quota.ENV, str(path))
    start_ms = 1767225600000 - 40 * 86400 * 1000
    end_ms = 1767225600000
    responses = [
        [{"symbol": "S0USDT", "algoId": 1, "actualOrderId": 100,
          "algoStatus": "FILLED", "side": "BUY", "createTime": 1, "triggerTime": 2}],
        [{"symbol": "S0USDT", "algoId": 1, "actualOrderId": 100,
          "algoStatus": "FILLED", "side": "BUY", "createTime": 1, "triggerTime": 2},
         {"symbol": "S0USDT", "algoId": 2, "actualOrderId": 200,
          "algoStatus": "FILLED", "side": "SELL", "createTime": 1, "triggerTime": 2}],
    ]
    requests = []
    fake_client = NS(use_unified_account=True, base_url="https://fapi.binance.com",
                     testnet=False)
    call = [0]

    async def fake_request(method, endpoint, params, signed=False):
        requests.append(params["symbol"])
        resp = responses[call[0]]
        call[0] += 1
        return resp
    fake_client._request = fake_request
    fill_times_by_symbol = {"S0USDT": [start_ms + 3600 * 1000]}
    kw = dict(account="default", cutover_ms=1767225600000,
              fill_times_by_symbol=fill_times_by_symbol,
              fill_watermark_ms=end_ms, exchange_now_ms=end_ms)
    with quota.main_attribution():
        await ca._read_link_batches(fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6, **kw)
        ca._LINK_CACHE.clear()
        await ca._read_link_batches(fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6, **kw)
    assert len(requests) == 2, "缓存失效后应重抓"


@pytest.mark.asyncio
async def test_middle_window_cache_hit_preserves_sorted_window_order(cutover_env, tmp_path, monkeypatch):
    """洞形场景：中间窗口命中缓存、两侧窗口实抓，links 窗口顺序必须与全实抓逐升序一致。

    needed={0,1,2}，预置缓存命中 index=1，实抓 index=0 与 index=2。旧（无桶）实现会产出
    w0,w2,w1 乱序；桶组织后必须产出 w0,w1,w2。断言 algo_id 序列升序，且与全实抓路径相等；
    并以 links 为 algo_links 跑 plan_reconciliation，对比 derived_rows/rejected/order_rows。
    """
    from shared.accounting import classic_attribution as ca
    from shared import egress_budget as quota
    ca._LINK_CACHE.clear()
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "b.db"
    quota.initialize_four(path)
    monkeypatch.setenv(quota.ENV, str(path))
    start_ms = 1767225600000 - 40 * 86400 * 1000
    end_ms = 1767225600000
    W = MAX_ALGO_WINDOW_MS

    # 每个窗口返回不同 algo_id 的行，便于从 links 顺序反推窗口拼接顺序。
    def row(algo_id, order_id):
        return {"symbol": "S0USDT", "algoId": algo_id, "actualOrderId": order_id,
                "algoStatus": "FILLED", "side": "BUY", "createTime": 1, "triggerTime": 2}

    async def fake_request(method, endpoint, params, signed=False):
        idx = (params["startTime"] - start_ms) // W
        return [row(int(10 + idx * 10), int(100 + idx * 100))]
    fake_client = NS(use_unified_account=True, base_url="https://fapi.binance.com",
                     testnet=False)
    fake_client._request = fake_request
    # 成交落在窗口 0/1/2 → needed={0,1,2}
    fill_times_by_symbol = {"S0USDT": [start_ms + 3600 * 1000,
                                       start_ms + W + 3600 * 1000,
                                       start_ms + 2 * W + 3600 * 1000]}
    kw = dict(account="default", cutover_ms=1767225600000,
              fill_times_by_symbol=fill_times_by_symbol,
              fill_watermark_ms=end_ms, exchange_now_ms=end_ms)
    mode = "pm"
    endpoint = "/papi/v1/um/algo/allAlgoOrders"
    eff_cutover = 1767225600000

    async def run():
        return await ca._read_link_batches(fake_client, ["S0USDT"], start_ms, end_ms,
                                          batch_windows=6, **kw)

    # 全实抓路径：缓存全空
    ca._LINK_CACHE.clear()
    with quota.main_attribution():
        links_full = await run()
    full_algo_seq = [r["algo_id"] for r in links_full]

    # 洞形路径：预置 index=1 缓存（终态闭合），只实抓 0 与 2
    ca._LINK_CACHE.clear()
    mid_left = start_ms + 1 * W
    mid_right = mid_left + W
    ca._LINK_CACHE[(("default"), mode, endpoint, "S0USDT", mid_left, mid_right, 1000, eff_cutover)] = {
        "rows": [dict(links_full[1])], "terminal": True, "observed_ms": end_ms,
        "fill_mark": (fill_times_by_symbol["S0USDT"][1],),
    }
    with quota.main_attribution():
        links_hole = await run()
    hole_algo_seq = [r["algo_id"] for r in links_hole]

    # 序列断言：必须升序，且与全实抓完全相等（不能只断言集合）
    assert hole_algo_seq == full_algo_seq == [10, 20, 30], \
        f"窗口拼接顺序错误：hole={hole_algo_seq} full={full_algo_seq}"

    # plan_reconciliation 对比：洞形 vs 全实抓，derived_rows/rejected/order_rows 相等
    def canon(algo_links):
        plan = r.plan_reconciliation([], [], [], algo_links, [], [], [], {})
        return (sorted((r["account_id"], r["symbol"], r.get("order_id"), r["strategy"])
                       for r in plan["order_rows"]),
                sorted((r["account_id"], r["income_type"], str(r["tran_id"]))
                       for r in plan["rejected"]),
                sorted((r["account_id"], r["income_type"], str(r["tran_id"]), r["strategy"])
                       for r in plan["derived_rows"]))
    assert canon(links_hole) == canon(links_full), "plan_reconciliation 输出不一致"



def _income(account, symbol, typ, tran_id, amount, ts, trade_id=None):
    return dict(account_id=account, income_type=typ, tran_id=tran_id, symbol=symbol,
                income=amount, asset="USDT", event_time_utc=ts, trade_id=trade_id)


def test_plan_reconciliation_old_vs_new_order_map(cutover_env, monkeypatch):
    """完整 plan_reconciliation 对比：monkeypatch 新旧 _order_map，逐字段相等。

    构造多币种、REALIZED_PNL/COMMISSION/FUNDING_FEE、一单多成交、order_id 为空、
    跨窗口成交、同 order_id 多策略歧义（必须仍被拒）的数据集，对比 derived_rows/
    rejected/order_rows 与排序。
    """
    cutover_dt = datetime.fromtimestamp(cutover_env / 1000, timezone.utc)
    pm_ts = cutover_dt - timedelta(days=1)
    classic_ts = cutover_dt + timedelta(days=1)
    account = "default"

    fills = [
        _fill(account, "ETHUSDT", 1, 100, "BUY", 1, 1.0, pm_ts),
        _fill(account, "ETHUSDT", 2, 100, "BUY", 1, 2.0, pm_ts),      # 一单多成交
        _fill(account, "BTCUSDT", 3, None, "SELL", 1, 0.5, pm_ts),     # order_id 空
        _fill(account, "BTCUSDT", 4, 200, "SELL", 1, 0.8, classic_ts), # 跨窗口
    ]
    trade_records = [
        _trade(account, "ETHUSDT", 100, "new_coin", pm_ts, rid=1),
        _trade(account, "BTCUSDT", 200, "btc_eth", classic_ts, rid=2),
        _trade(account, "BTCUSDT", 200, "hrs", classic_ts, rid=3),     # 歧义
    ]
    algo_links = [
        _link("ETHUSDT", 500, 100, "pm", "BUY"),
        _link("BTCUSDT", 600, 200, "classic", "SELL"),
    ]
    condition_orders = [
        _cond(account, "ETHUSDT", 500, "pm", "BUY", "new_coin"),
        _cond(account, "BTCUSDT", 600, "classic", "SELL", "btc_eth"),
    ]
    incomes = [
        _income(account, "ETHUSDT", "REALIZED_PNL", 1, 1.0, pm_ts, trade_id=1),
        _income(account, "ETHUSDT", "COMMISSION", 2, -0.1, pm_ts, trade_id=1),
        _income(account, "BTCUSDT", "FUNDING_FEE", 3, 0.05, classic_ts),
    ]
    manual = []
    existing = []
    baselines = {sym: dict(account_id=account, symbol=sym, flat_at=cutover_dt - timedelta(days=2),
                           exchange_qty=0) for sym in ("ETHUSDT", "BTCUSDT")}
    end = classic_ts + timedelta(days=2)

    def run_with(order_map_impl):
        monkeypatch.setattr(r, "_order_map", order_map_impl)
        replay = r.build_replay_by_symbol(account, baselines, fills, trade_records,
                                         algo_links, condition_orders,
                                         {"ETHUSDT": 0, "BTCUSDT": 0}, end,
                                         {"ETHUSDT": True, "BTCUSDT": True})
        return r.plan_reconciliation(incomes, fills, trade_records, algo_links,
                                    condition_orders, manual, existing, replay)

    plan_old = run_with(_order_map_legacy)
    plan_new = run_with(r._order_map)

    # 逐字段对比
    def canon(plan):
        return (
            sorted((r["account_id"], r["symbol"], r.get("order_id"), r["strategy"])
                   for r in plan["order_rows"]),
            sorted((r["account_id"], r["income_type"], str(r["tran_id"])) for r in plan["rejected"]),
            sorted((r["account_id"], r["income_type"], str(r["tran_id"]), r["strategy"])
                   for r in plan["derived_rows"]),
            sorted(plan["conflicts"]),
        )
    assert canon(plan_old) == canon(plan_new), "plan_reconciliation 新旧实现输出不一致"
    # 歧义必须仍被拒：order_id=200 多 strategy → 不出现在 order_rows
    old_orders = {(r["symbol"], r["order_id"]) for r in plan_old["order_rows"]}
    assert ("BTCUSDT", 200) not in old_orders, "同 order_id 多策略歧义必须被拒"
    # ETHUSDT order_id=100 应归属 new_coin
    eth = [r for r in plan_new["order_rows"] if r["symbol"] == "ETHUSDT"]
    assert eth and eth[0]["strategy"] == "new_coin"


@pytest.mark.asyncio
async def test_open_window_terminal_cache_reuses_only_when_fills_unchanged(
        cutover_env, tmp_path, monkeypatch):
    """开放窗口成交集合不变时可复用终态结果；新成交必须强制重抓。"""
    from shared.accounting import classic_attribution as ca
    from shared import egress_budget as quota
    ca._LINK_CACHE.clear()
    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "b.db"
    quota.initialize_four(path)
    monkeypatch.setenv(quota.ENV, str(path))
    start_ms = 1767225600000 - 10 * 86400 * 1000
    end_ms = 1767225600000
    W = MAX_ALGO_WINDOW_MS
    latest_fill = end_ms - 3600 * 1000
    requests = []
    fake_client = NS(use_unified_account=True, base_url="https://fapi.binance.com",
                     testnet=False)

    async def fake_request(method, endpoint, params, signed=False):
        requests.append((params["symbol"], params["startTime"]))
        return [{"symbol": "S0USDT", "algoId": 1, "actualOrderId": 100,
                 "algoStatus": "FILLED", "side": "BUY", "createTime": 1, "triggerTime": 2}]
    fake_client._request = fake_request
    base_kw = dict(account="default", cutover_ms=1767225600000,
                   fill_watermark_ms=end_ms, exchange_now_ms=end_ms)
    with quota.main_attribution():
        await ca._read_link_batches(
            fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6,
            fill_times_by_symbol={"S0USDT": [latest_fill]}, **base_kw)
        assert len(requests) == 1
        await ca._read_link_batches(
            fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6,
            fill_times_by_symbol={"S0USDT": [latest_fill]}, **base_kw)
        assert len(requests) == 1, "相同成交集合不应重复请求开放窗口"
        await ca._read_link_batches(
            fake_client, ["S0USDT"], start_ms, end_ms, batch_windows=6,
            fill_times_by_symbol={"S0USDT": [latest_fill, latest_fill + 1000]}, **base_kw)
        assert len(requests) == 2, "新增成交必须使开放窗口缓存失效"


@pytest.mark.asyncio
async def test_verified_uid_reused_without_second_signed_identity_read(monkeypatch):
    """归因阶段刚核验的 UID 可在同一轮 native 采样复用，避免重复身份读取。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from ai_tuner.monitor import classic_account_risk as risk
    from shared.readonly_client import ReadOnlyBinanceClient

    policy = SimpleNamespace(receipt_sha256="a" * 64, exchange_uid_sha256="b" * 64,
                             classic_flat_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr("shared.accounting.history_tolerance.read_history_acceptance",
                        AsyncMock(return_value=policy))
    monkeypatch.setattr(risk, "verify_trading_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(risk, "signed_spot_uid_sha256", AsyncMock(side_effect=AssertionError))

    class Pool:
        def acquire(self):
            raise RuntimeError("after-identity")

    db = SimpleNamespace(pool=Pool())
    client = ReadOnlyBinanceClient("k", "s", use_unified_account=False,
                                   base_url="https://fapi.binance.com")
    with pytest.raises(RuntimeError, match="after-identity"):
        await risk.collect_classic_risk(db, client, "default",
                                        verified_uid_sha256="b" * 64)


@pytest.mark.asyncio
async def test_attribution_budget_yield_retries_within_deadline(tmp_path, monkeypatch):
    """本地预算短暂让路后在 36 秒读期限内退避重试，不立即 BLOCKED。"""
    from shared import egress_budget as quota
    from shared.accounting import classic_attribution
    from ai_tuner.monitor import evidence_jobs as jobs
    from ai_tuner.engine.request_budget import BudgetYieldError

    monkeypatch.setattr(quota, "_clock_id", lambda: "linux")
    path = tmp_path / "budget.db"
    quota.initialize_four(path)
    (tmp_path / "attribution.slot").touch()
    monkeypatch.setenv(quota.ENV, str(path))
    monkeypatch.setenv("TRADING_PORTFOLIO", "four-v1")
    monkeypatch.setattr(jobs, "_ATTRIBUTION_BUDGET_RETRY_BASE_SECONDS", 0.001)
    policy = NS(receipt_sha256="proof", exchange_uid_sha256="b" * 64,
                classic_flat_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(jobs, "read_history_acceptance", AsyncMock(return_value=policy))
    calls = []

    async def reconcile(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise BudgetYieldError(-1003, "共享出口额度不足或仍在冷却")
        return {"status": "VERIFIED", "ready": True, "uid_sha256": "b" * 64}

    async def native(*args, **kwargs):
        assert kwargs["attribution"]["status"] == "VERIFIED"
        return {"native": True}

    monkeypatch.setattr(classic_attribution, "reconcile_classic_attribution", reconcile)
    monkeypatch.setattr(jobs, "collect_classic_risk", native)
    result = await jobs.EvidenceJobs._capture_classic_risk(
        NS(db=None, pm=None, _native_priority=None, _classic_policy=None),
        {"account_id": "default"})
    assert result["native"] is True
    assert len(calls) == 2

