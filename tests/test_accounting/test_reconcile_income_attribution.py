from datetime import datetime, timezone
from decimal import Decimal
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from scripts.reconcile_income_attribution import (
    plan_reconciliation, apply_plan, verified_position_at_cutoff,
    build_replay_by_symbol, _BASELINE_SQL,
    verified_fact_cutoff,
)


AT = datetime(2026, 11, 9, tzinfo=timezone.utc)


def _income():
    return {"account_id": "main", "symbol": "ABCUSDT", "tran_id": 21,
            "income_type": "COMMISSION", "income": Decimal("-0.1"),
            "asset": "USDT", "event_time_utc": AT, "trade_id": 7}


def _fill():
    return {"account_id": "main", "symbol": "ABCUSDT", "trade_id": 7,
            "order_id": 10, "commission": Decimal("0.1"),
            "commission_asset": "USDT", "realized_pnl": Decimal("0")}


def _trade():
    return {"id": 1, "account_id": "main", "symbol": "ABCUSDT",
            "order_id": "10", "strategy": "hrs"}


def test_shadow_plan_never_assigns_by_symbol_and_preserves_amount():
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [], [], {})
    assert plan["derived_rows"][0]["strategy"] == "hrs"
    assert plan["derived_rows"][0]["income"] == Decimal("-0.1")
    assert plan["order_rows"][0]["order_id"] == 10
    unknown = plan_reconciliation([_income()], [_fill()], [], [], [], [], [], {})
    assert unknown["derived_rows"] == []
    assert unknown["rejected"][0]["reason"] == "order_owner_missing"


def test_manual_conflict_blocks_writer_and_same_manual_owner_is_skipped():
    manual = {**_income(), "strategy": "btc_eth"}
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [manual], [], {})
    assert plan["conflicts"][0]["reason"] == "manual_owner_conflict"
    with pytest.raises(ValueError, match="conflict"):
        apply_plan(None, plan, coverage_complete=True)
    manual["strategy"] = "hrs"
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [manual], [], {})
    assert plan["derived_rows"] == []


def test_existing_derived_identity_is_immutable():
    old = {**_income(), "strategy": "btc_eth"}
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [], [old], {})
    assert plan["conflicts"][0]["reason"] == "derived_owner_conflict"
    old = {**_income(), "strategy": "hrs", "method": "exact_order",
           "evidence": {"different": True}, "algorithm_version": 1}
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [], [old], {})
    assert plan["conflicts"][0]["reason"] == "derived_evidence_conflict"


def test_late_matching_trade_record_preserves_existing_algo_derivation():
    links = [{"account_id": "main", "symbol": "ABCUSDT", "actual_order_id": "10",
              "algo_id": "123", "payload_sha256": "abc"}]
    conditions = [{"account_id": "main", "symbol": "ABCUSDT", "algo_id": "123",
                   "strategy_name": "hrs"}]
    before = plan_reconciliation([_income()], [_fill()], [], links, conditions, [], [], {})
    old = dict(before["derived_rows"][0])
    after = plan_reconciliation([_income()], [_fill()], [_trade()], links, conditions,
                                [], [old], {})
    assert after["conflicts"] == []
    assert after["derived_rows"] == []
    changed_link = [{**links[0], "payload_sha256": "different"}]
    changed = plan_reconciliation([_income()], [_fill()], [_trade()],
                                  changed_link, conditions, [], [old], {})
    assert changed["conflicts"][0]["reason"] == "derived_evidence_conflict"


@pytest.mark.asyncio
async def test_writer_accepts_late_matching_trade_record_without_rewriting_order_proof():
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class Connection:
        def __init__(self):
            self.writes = 0

        def transaction(self, **_):
            return Transaction()

        async def execute(self, *_):
            self.writes += 1

        async def fetchrow(self, *_):
            return {"strategy": "hrs", "source_kind": "pm_algo_link", "source_id": "123",
                    "evidence": {"source_kind": "pm_algo_link", "algo_id": "123",
                                 "payload_sha256": "abc", "actual_order_id": "10"}}

    connection = Connection()
    proof = {"source_kind": "pm_algo_link", "algo_id": "123",
             "payload_sha256": "abc", "actual_order_id": "10",
             "trade_record_ids": ["1"]}
    plan = {"conflicts": [], "baseline_rows": [], "derived_rows": [],
            "order_rows": [{"account_id": "main", "symbol": "ABCUSDT", "order_id": 10,
                            "strategy": "hrs", "source_kind": "pm_algo_link",
                            "source_id": "123", "evidence": proof}]}
    result = await apply_plan(connection, plan, coverage_complete=True)
    assert result["order_rows_seen"] == 1
    assert connection.writes == 1


def test_apply_requires_full_coverage_before_any_write():
    plan = plan_reconciliation([_income()], [_fill()], [_trade()], [], [], [], [], {})
    with pytest.raises(ValueError, match="coverage"):
        apply_plan(None, plan, coverage_complete=False)


def test_safe_cutoff_uses_earliest_income_or_fill_watermark():
    cursors = [
        {"account_id": "main", "source": "um/income", "income_type": kind,
         "symbol": None, "window_start_ms": 0, "covered_until_ms": end,
         "page_complete": True, "request_status": "ok"}
        for kind, end in (("REALIZED_PNL", 100), ("COMMISSION", 90),
                          ("FUNDING_FEE", 80))]
    cursors.append({"account_id": "main", "source": "userTrades",
                    "income_type": None, "symbol": "ABCUSDT", "window_start_ms": 0,
                    "covered_until_ms": 70, "page_complete": True,
                    "request_status": "ok"})
    assert verified_fact_cutoff(cursors, "main", 0, 100, {"ABCUSDT"}) == 70


def test_baseline_query_includes_exact_cutoff_for_idempotent_rerun():
    assert "flat_at <= $3" in _BASELINE_SQL


@pytest.mark.asyncio
async def test_position_snapshot_requires_no_trades_between_cutoff_and_observation(monkeypatch):
    client = type("Client", (), {})()
    client._request = AsyncMock(side_effect=[
        [{"symbol": "ABCUSDT", "positionSide": "BOTH", "positionAmt": "0"}], []])
    monkeypatch.setattr("scripts.reconcile_income_attribution.time.time", lambda: 1800000000)
    qty, reason, proof = await verified_position_at_cutoff(client, "ABCUSDT", 1799999999000)
    assert qty == Decimal(0) and reason is None
    assert proof["position_side"] == "BOTH"
    client._request.side_effect = [
        [{"symbol": "ABCUSDT", "positionSide": "BOTH", "positionAmt": "0"}], [{"id": 1}]]
    assert (await verified_position_at_cutoff(client, "ABCUSDT", 1799999999000))[1] == "post_cutoff_fill"
    client._request.side_effect = [
        [{"symbol": "ABCUSDT", "positionSide": "BOTH", "positionAmt": "0"}], {"error": "unavailable"}]
    assert (await verified_position_at_cutoff(client, "ABCUSDT", 1799999999000))[1] == "post_cutoff_fill_coverage_incomplete"


def test_funding_replay_from_existing_flat_baseline():
    baseline = {"account_id": "main", "symbol": "ABCUSDT",
                "flat_at": AT - timedelta(seconds=3), "exchange_qty": Decimal(0),
                "evidence": {"position": "zero"}}
    opening = {**_fill(), "side": "BUY", "qty": Decimal("1"),
               "trade_time_utc": AT - timedelta(seconds=1)}
    replay = build_replay_by_symbol("main", {"ABCUSDT": baseline}, [opening],
                                     [_trade()], [], [],
                                     {"ABCUSDT": Decimal("1")}, AT + timedelta(seconds=1),
                                     {"ABCUSDT": True})
    funding = {**_income(), "income_type": "FUNDING_FEE", "trade_id": None}
    plan = plan_reconciliation([funding], [opening], [_trade()], [], [], [], [], replay)
    assert plan["derived_rows"][0]["method"] == "verified_position_interval"
    old = dict(plan["derived_rows"][0])
    old["evidence"] = {**old["evidence"], "verification_cutoff": "older-cutoff"}
    repeat = plan_reconciliation([funding], [opening], [_trade()], [], [], [], [old], replay)
    assert repeat["conflicts"] == []
    assert repeat["derived_rows"] == []


@pytest.mark.asyncio
async def test_classic_symbols_share_one_snapshot_with_its_original_observation_time(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000')
    clock=[2.0]
    monkeypatch.setattr('scripts.reconcile_income_attribution.time.time',lambda:clock[0])
    class Client:
        use_unified_account=False
        get_position=AsyncMock(return_value=[
            dict(symbol='AAAUSDT',positionSide='BOTH',positionAmt='1'),
            dict(symbol='BBBUSDT',positionSide='BOTH',positionAmt='0')])
        _request=AsyncMock(return_value=[])
    client=Client()
    first=await verified_position_at_cutoff(client,'AAAUSDT',1500)
    clock[0]=2.2
    second=await verified_position_at_cutoff(client,'BBBUSDT',1500)
    assert first[0]==Decimal(1) and second[0]==Decimal(0)
    client.get_position.assert_awaited_once_with()
    assert first[2]['snapshot_observed_ms']==second[2]['snapshot_observed_ms']==2000
    assert all(call.args[2]['endTime']==2000 for call in client._request.await_args_list)
    clock[0]=2.3
    await verified_position_at_cutoff(client,'AAAUSDT',1600)
    assert client.get_position.await_count==2  # another cutoff needs another proof
    clock[0]=20.0
    await verified_position_at_cutoff(client,'AAAUSDT',1600)
    assert client.get_position.await_count==3  # no long-lived account snapshot cache


@pytest.mark.asyncio
async def test_classic_shared_snapshot_still_blocks_cutoff_gap_fills(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000')
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    monkeypatch.setattr('scripts.reconcile_income_attribution.time.time',lambda:2.0)
    class Client:
        use_unified_account=False
        get_position=AsyncMock(return_value=[dict(symbol='AAAUSDT',positionSide='BOTH',positionAmt='1')])
        _request=AsyncMock(return_value=[{'id':1}])
    assert (await verified_position_at_cutoff(Client(),'AAAUSDT',1500))[1]=='post_cutoff_fill'


@pytest.mark.asyncio
async def test_missing_symbol_in_batch_needs_explicit_signed_position(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS','1000')
    monkeypatch.setenv('TRADE_ACCOUNT_ID','default')
    monkeypatch.setattr('scripts.reconcile_income_attribution.time.time',lambda:2.0)
    class Client:
        use_unified_account=False
        get_position=AsyncMock(side_effect=[[],[dict(symbol='AAAUSDT',positionSide='BOTH',positionAmt='0')]])
        _request=AsyncMock(return_value=[])
    client=Client()
    result=await verified_position_at_cutoff(client,'AAAUSDT',1500)
    assert result[0]==Decimal(0) and result[1] is None
    assert [call.args for call in client.get_position.await_args_list]==[(),('AAAUSDT',)]


def test_plan_builds_once_per_account_symbol_epoch_without_reordering(monkeypatch):
    from scripts import reconcile_income_attribution as m
    from unittest.mock import Mock
    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'main')
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', str(int(AT.timestamp()*1000)))
    before = AT - timedelta(seconds=1)
    inputs = [('main','ABCUSDT',before,'hrs'), ('main','ABCUSDT',AT,'new_coin'),
              ('main','DEFUSDT',AT,'hrs'), ('other','ABCUSDT',AT,'btc_eth')]
    incomes, fills, trades = [], [], []
    for index, (account, symbol, stamp, owner) in enumerate(inputs):
        scope = dict(account_id=account, symbol=symbol)
        incomes.append(dict(_income(), **scope, event_time_utc=stamp, tran_id=index+1))
        fills.append(dict(_fill(), **scope, trade_time_utc=stamp))
        trades.append(dict(_trade(), **scope, executed_at=stamp, strategy=owner, id=index+1))
    incomes.extend([dict(incomes[0], tran_id=5),dict(incomes[0], tran_id=6, income=Decimal('-10'))])
    spy = Mock(wraps=m._order_map)
    monkeypatch.setattr(m, '_order_map', spy)
    result = plan_reconciliation(incomes, fills, trades, [], [], [], [], {})
    assert [r['strategy'] for r in result['derived_rows']] == ['hrs','new_coin','hrs','btc_eth','hrs']
    assert [r['strategy'] for r in result['order_rows']] == ['hrs','hrs','btc_eth']
    assert result['examined'] == 6 and not result['conflicts']
    assert [r['reason'] for r in result['rejected']] == ['fill_income_amount_mismatch']
    assert spy.call_count == 4
    first, last = (result['derived_rows'][i]['evidence']['order_evidence'] for i in (0,4))
    first['source_ids'].clear()
    assert last['source_ids']
    trades[0]['strategy'] = 'changed'
    fresh = plan_reconciliation(incomes, fills, trades, [], [], [], [], {})
    assert spy.call_count == 8 and fresh['derived_rows'][0]['strategy'] == 'changed'
