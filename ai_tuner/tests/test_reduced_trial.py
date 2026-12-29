"""Trial review never treats missing exchange evidence as permission to add risk."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import asyncio
import pytest

from shared.accounting.published_report import REPORT_VERSION

from ai_tuner.monitor.reduced_trial import (
    assess_snapshot, daily_window, weekly_window, inspect_exchange,
    collect_snapshot,
    NotificationState,
    ReducedTrialEvaluator,
    register_reduced_trial_jobs,
)


UTC = timezone.utc
NOW = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)


def snapshot():
    return {
        "strategy_id": "hrs", "account_id": "default",
        "policy": {"account_id": "default", "strategy_id": "hrs",
                   "revision": 3, "mode": "reduced", "multiplier": Decimal("0.5"),
                   "allow_add": False, "entry_ceiling": Decimal("26.18"),
                   "ratio_cap": Decimal("0.15"),
                   "effective_at": NOW - timedelta(days=3),
                   "freeze_allocation": True,
                   "expires_at": NOW + timedelta(days=3)},
        "reservations": {"count": 0, "margin": Decimal("0")},
        "cohort_ceiling": Decimal("26.18"),
        "exchange": {"verified": True, "owned_positions": [], "unprotected_symbols": []},
        "signals": {"real_signals": 0, "shadow_signals": 0,
                    "executed_signals": 0, "unresolved_signals": 0},
        "income": {"account_coverage_complete": True,
                   "strategy_attribution_complete": True,
                   "by_strategy": {"hrs": {"net_usdt": "-1.25"}},
                   "report_id": "test-report", "coverage_gaps": []},
    }


def test_windows_are_fixed_beijing_calendar_periods():
    assert daily_window(NOW) == (
        datetime(2026, 11, 8, 16, tzinfo=UTC),
        datetime(2026, 11, 9, 16, tzinfo=UTC),
    )
    assert weekly_window(NOW) == (
        datetime(2026, 11, 1, 16, tzinfo=UTC),
        datetime(2026, 11, 8, 16, tzinfo=UTC),
    )


def test_expired_policy_requires_safety_review():
    evidence = snapshot()
    evidence["policy"]["expires_at"] = NOW
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "policy_expired" in result["reasons"]


def test_future_or_unfrozen_policy_requires_safety_review():
    evidence = snapshot()
    evidence["policy"]["effective_at"] = NOW + timedelta(hours=1)
    evidence["policy"]["freeze_allocation"] = False
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "policy_not_effective" in result["reasons"]
    assert "allocation_not_frozen" in result["reasons"]


def test_policy_ceiling_widened_above_frozen_cohort_requires_review():
    evidence = snapshot()
    evidence["policy"]["entry_ceiling"] = Decimal("30")
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "ceiling_widened" in result["reasons"]


def test_unprotected_owned_position_requires_safety_review():
    evidence = snapshot()
    evidence["exchange"]["owned_positions"] = ["ONUSDT"]
    evidence["exchange"]["unprotected_symbols"] = ["ONUSDT"]
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "unprotected_position:ONUSDT" in result["reasons"]


def test_missing_exchange_evidence_blocks_data_not_healthy():
    evidence = snapshot()
    evidence["exchange"] = {"verified": False}
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "exchange_unverified" in result["reasons"]


def test_incomplete_income_blocks_net_and_relaxation():
    evidence = snapshot()
    evidence["income"]["strategy_attribution_complete"] = False
    result = assess_snapshot(evidence, now=NOW, weekly=True)
    assert result["status"] == "BLOCKED_DATA"
    assert result["net_usdt"] is None


def test_weekly_exposes_frozen_criteria_even_when_monthly_evidence_is_missing():
    result = assess_snapshot(snapshot(), now=NOW, weekly=True)
    assert result["status"] == "BLOCKED_DATA"
    assert "drawdown_unavailable" in result["reasons"]
    assert "two_holdout_months_unverified" in result["reasons"]
    assert result["review_criteria"]["min_independent_closed_lots_per_month"] == 20
    assert result["net_usdt"] == "-1.25"


def test_budget_exceeded_counts_unreleased_reservation():
    evidence = snapshot()
    evidence["reservations"]["margin"] = Decimal("26.19")
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "reservation_exceeds_ceiling" in result["reasons"]


def test_unpriced_pending_pressure_risk_blocks_trial_review():
    evidence = snapshot()
    evidence["reservations"] = {"count": 1, "margin": Decimal("1"),
                                "pressure_missing": 1, "pressure_risk": None}
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "pressure_risk_unverified" in result["reasons"]


def test_open_position_without_verified_margin_blocks_budget_conclusion():
    evidence = snapshot()
    evidence["exchange"]["owned_positions"] = ["ONUSDT"]
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "holdings_margin_unverified" in result["reasons"]


def test_estimated_holdings_and_existing_reservation_do_not_prove_ceiling_breach():
    evidence = snapshot()
    evidence["exchange"]["owned_positions"] = ["ONUSDT"]
    evidence["exchange"]["owned_margin"] = Decimal("20")
    evidence["reservations"]["margin"] = Decimal("7")
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "holdings_margin_unverified" in result["reasons"]
    assert "exposure_exceeds_ceiling" not in result["reasons"]


def test_missing_policy_is_safety_review():
    evidence = snapshot()
    evidence["policy"] = None
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "policy_missing" in result["reasons"]


def test_missing_signal_ledger_blocks_coverage_conclusion():
    evidence = snapshot()
    evidence["signals"] = None
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "signals_unverified" in result["reasons"]


def test_real_signal_without_order_funnel_evidence_blocks_health_claim():
    evidence = snapshot()
    evidence["signals"]["real_signals"] = 1
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "BLOCKED_DATA"
    assert "execution_funnel_unverified" in result["reasons"]


def test_all_aggressive_signals_infeasible_requires_safety_review():
    evidence = snapshot()
    evidence["strategy_id"] = "btc_eth_aggressive"
    evidence["signals"]["real_signals"] = 2
    evidence["signals"]["infeasible_entry_signals"] = 2
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result["status"] == "SAFETY_REVIEW"
    assert "all_signals_entry_infeasible" in result["reasons"]


def test_executed_aggressive_signal_without_order_identity_blocks_funnel():
    evidence = snapshot()
    evidence["strategy_id"] = "btc_eth_aggressive"
    evidence["signals"]["real_signals"] = 1
    evidence["signals"]["executed_signals"] = 1
    evidence["signals"]["executed_without_order_id"] = 1
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert "executed_signal_order_identity_missing" in result["reasons"]


def test_executed_hrs_signal_without_reservation_identity_blocks_funnel():
    evidence = snapshot()
    evidence["strategy_id"] = "hrs"
    evidence["signals"]["real_signals"] = 1
    evidence["signals"]["executed_signals"] = 1
    evidence["signals"]["executed_without_reservation"] = 1
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert "executed_signal_reservation_identity_missing" in result["reasons"]


def test_claimed_position_needs_full_adverse_stop():
    positions = [{"symbol": "ONUSDT", "positionAmt": "3", "positionSide": "BOTH",
                  "entryPrice": "1", "markPrice": "1"}]
    no_stop = inspect_exchange(positions, [], [], {"ONUSDT"})
    assert no_stop["verified"] is True
    assert no_stop["unprotected_symbols"] == ["ONUSDT"]
    stop = {"symbol": "ONUSDT", "side": "SELL", "positionSide": "BOTH",
            "orderType": "STOP_MARKET", "triggerPrice": "0.8", "closePosition": "true",
            "algoId": 123}
    protected = inspect_exchange(positions, [], [stop], {"ONUSDT"})
    assert protected["unprotected_symbols"] == []


def test_partial_stop_does_not_count_as_full_protection():
    positions = [{"symbol": "ONUSDT", "positionAmt": "3", "positionSide": "BOTH",
                  "entryPrice": "1", "markPrice": "1"}]
    stop = {"symbol": "ONUSDT", "side": "SELL", "positionSide": "BOTH",
            "type": "STOP", "stopPrice": "0.8", "reduceOnly": "true",
            "origQty": "2", "executedQty": "0", "orderId": 124}
    result = inspect_exchange(positions, [stop], [], {"ONUSDT"})
    assert result["unprotected_symbols"] == ["ONUSDT"]


def test_exchange_position_notional_over_leverage_is_diagnostic_not_pm_margin():
    position = {"symbol": "ONUSDT", "positionAmt": "3", "positionSide": "BOTH",
                "entryPrice": "1", "markPrice": "2", "leverage": "3", "contractSize": "1"}
    stop = {"symbol": "ONUSDT", "side": "SELL", "positionSide": "BOTH",
            "type": "STOP", "stopPrice": "1", "closePosition": "true", "orderId": 125}
    result = inspect_exchange([position], [stop], [], {"ONUSDT"})
    assert result["owned_margin"] is None
    assert result["estimated_notional_over_leverage"] == Decimal("2")
    del position["contractSize"]
    assert inspect_exchange([position], [stop], [], {"ONUSDT"})["owned_margin"] is None


def test_reservation_and_live_position_are_not_added_as_independent_margin():
    evidence = snapshot()
    evidence["policy"]["entry_ceiling"] = Decimal("21")
    evidence["cohort_ceiling"] = Decimal("21")
    evidence["reservations"] = {"count": 1, "margin": Decimal("20"),
                                "pressure_missing": 0, "pressure_risk": Decimal("1")}
    evidence["exchange"] = {"verified": True, "owned_positions": ["ONUSDT"],
                            "unprotected_symbols": [], "ownership_complete": True,
                            "owned_margin": Decimal("2")}
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert "exposure_exceeds_ceiling" not in result["reasons"]
    assert "holdings_margin_unverified" in result["reasons"]


def test_exchange_inventory_missing_never_reports_verified():
    assert inspect_exchange(None, [], [], set())["verified"] is False


def test_missing_mark_price_cannot_certify_stop_protection():
    positions = [{"symbol": "ONUSDT", "positionAmt": "1", "entryPrice": "1"}]
    assert inspect_exchange(positions, [], [], {"ONUSDT"})["verified"] is False


def test_collector_uses_policy_claims_and_exchange_income_reader_without_writes():
    class DB:
        async def fetch_one(self, query, *args):
            if "strategy_risk_policy" in query:
                return snapshot()["policy"]
            if "hrs.hrs_signals" in query:
                assert "resolution='executed'" in query
                assert args[-1] == "default"
                return {"real_signals": 1, "shadow_signals": 2,
                        "executed_signals": 0, "unresolved_signals": 1,
                        "executed_without_reservation": 0}
            if "entry_risk_reservation" in query:
                return {"count": 0, "margin": Decimal("0")}
            if "income_ingestion_attempt" in query:
                return {"unresolved": 0}
            raise AssertionError(query)

        async def fetch_all(self, query, *args):
            if "position_claims" in query:
                return [{"symbol": "ONUSDT", "strategy": "hrs"}]
            raise AssertionError(query)

    class Exchange:
        async def get_position(self):
            return [{"symbol": "ONUSDT", "positionAmt": "1", "positionSide": "BOTH",
                     "entryPrice": "1", "markPrice": "1"}]

        async def get_open_orders(self):
            return []

        async def get_open_algo_orders(self):
            return [{"symbol": "ONUSDT", "side": "SELL", "positionSide": "BOTH",
                     "orderType": "STOP_MARKET", "triggerPrice": "0.8",
                     "closePosition": "true", "algoId": 123}]

    async def income_reader(db, account, start_ms, end_ms, **kwargs):
        assert db.__class__ is DB
        assert account == "default"
        assert kwargs == {"include_reviewed_overrides": True}
        assert start_ms < end_ms
        return {**snapshot()["income"], "account_id": account,
                "start_ms": start_ms, "end_ms": end_ms,
                "report_version": "exchange-income-v1"}

    start, end = daily_window(NOW)
    evidence = asyncio.run(collect_snapshot(
        DB(), Exchange(), "default", "hrs", start, end,
        income_reader=income_reader,
    ))
    assert evidence["signals"]["real_signals"] == 1
    assert evidence["signals"]["shadow_signals"] == 2
    assert evidence["exchange"]["unprotected_symbols"] == []
    assert assess_snapshot(evidence, now=NOW, weekly=False)["status"] == "BLOCKED_DATA"


def test_collector_rejects_income_report_for_wrong_account():
    class DB:
        async def fetch_one(self, query, *args):
            if "strategy_risk_policy" in query:
                return snapshot()["policy"]
            if "SELECT count(*) AS count" in query:
                return {"count": 0, "margin": Decimal(0)}
            return {"real_signals": 0, "shadow_signals": 0,
                    "executed_signals": 0, "unresolved_signals": 0}

    async def wrong_reader(db, account, start_ms, end_ms, **kwargs):
        return {**snapshot()["income"], "account_id": "other",
                "start_ms": start_ms, "end_ms": end_ms,
                "report_version": "exchange-income-v1"}

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "hrs", *daily_window(NOW),
        income_reader=wrong_reader,
    ))
    assert evidence["income"] is None
    assert "income:ValueError" in evidence["source_errors"]


def test_collector_missing_exchange_stays_unknown():
    class DB:
        async def fetch_one(self, query, *args):
            if "strategy_risk_policy" in query:
                return snapshot()["policy"]
            if "entry_risk_reservation" in query:
                return {"count": 0, "margin": Decimal("0")}
            if "income_ingestion_attempt" in query:
                return {"unresolved": 0}
            return {"real_signals": 0, "shadow_signals": 0,
                    "executed_signals": 0, "unresolved_signals": 0}

        async def fetch_all(self, query, *args):
            return []

    async def income_reader(*args, **kwargs):
        return snapshot()["income"]

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "hrs", *daily_window(NOW),
        income_reader=income_reader,
    ))
    assert evidence["exchange"]["verified"] is False
    assert assess_snapshot(evidence, now=NOW, weekly=False)["status"] == "BLOCKED_DATA"


def test_trial_report_carries_verified_entry_activity_identity_without_claiming_full_funnel():
    start, end = daily_window(NOW)
    calls = []

    class DB:
        async def fetch_one(self, query, *args):
            if "strategy_risk_policy" in query:
                return snapshot()["policy"]
            if "SELECT count(*) AS count" in query:
                return {"count": 0, "margin": Decimal(0)}
            return {"real_signals": 1, "shadow_signals": 0,
                    "executed_signals": 1, "unresolved_signals": 0}

    async def income_reader(*args, **kwargs):
        return snapshot()["income"]

    async def activity_reader(db, account, start_ms, end_ms, strategies):
        calls.append((account, start_ms, end_ms, strategies))
        return {"hrs": {"account_id": "default", "start_ms": start_ms,
                        "end_ms": end_ms, "owned_entry_fills": 1,
                        "coverage_complete": True,
                        "source_id": "entry-activity:sha256:test", "reasons": []}}

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "hrs", start, end,
        income_reader=income_reader, activity_reader=activity_reader,
    ))
    assert calls == [("default", int(start.timestamp() * 1000),
                      int(end.timestamp() * 1000), ("hrs",))]
    assert evidence["entry_activity"]["owned_entry_fills"] == 1
    assert "execution_funnel_unverified" in assess_snapshot(
        evidence, now=NOW, weekly=False)["reasons"]


def test_trial_activity_wrong_window_is_not_accepted():
    start, end = daily_window(NOW)

    class DB:
        async def fetch_one(self, query, *args):
            return None

    async def wrong_activity(db, account, start_ms, end_ms, strategies):
        return {"hrs": {"account_id": account, "start_ms": start_ms - 1,
                        "end_ms": end_ms, "owned_entry_fills": 0,
                        "coverage_complete": True, "source_id": "wrong", "reasons": []}}

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "hrs", start, end,
        income_reader=lambda *a, **k: None, activity_reader=wrong_activity,
    ))
    assert evidence["entry_activity"] is None
    assert "entry_activity:ValueError" in evidence["source_errors"]


def test_income_reader_uses_one_read_only_repeatable_snapshot(monkeypatch):
    from contextlib import asynccontextmanager

    class Connection:
        def __init__(self):
            self.transaction_args = None
            self.lock_calls = []

        async def execute(self, query, *args):
            self.lock_calls.append((query, args))

        async def fetchval(self, query, *args):
            return 0

        @asynccontextmanager
        async def transaction(self, **kwargs):
            self.transaction_args = kwargs
            yield self

    class Pool:
        def __init__(self, conn):
            self.conn = conn

        @asynccontextmanager
        async def acquire(self):
            yield self.conn

    class DB:
        def __init__(self, conn):
            self.pool = Pool(conn)

        async def fetch_one(self, query, *args):
            return None

    async def reader(snapshot_db, account, start_ms, end_ms, **kwargs):
        assert snapshot_db.connection is conn
        assert kwargs["include_derived_attribution"] is True
        return {"report_id": "same-snapshot", "account_id": account,
                "start_ms": start_ms, "end_ms": end_ms,
                "report_version": REPORT_VERSION + "-derived-v1"}

    monkeypatch.setattr("ai_tuner.monitor.reduced_trial.read_monthly_economic_report", reader)
    conn = Connection()
    evidence = asyncio.run(collect_snapshot(DB(conn), None, "default", "hrs", *daily_window(NOW)))
    assert evidence["source_errors"] == []
    assert evidence["income"]["report_id"] == "same-snapshot"
    assert conn.transaction_args == {"isolation": "repeatable_read", "readonly": True}
    assert len(conn.lock_calls) == 2


def test_trial_window_starts_at_frozen_cohort_time_across_policy_revisions():
    start, end = daily_window(NOW)
    effective = start + timedelta(hours=12)

    class DB:
        async def fetch_one(self, query, *args):
            if "strategy_risk_policy" in query:
                return {**snapshot()["policy"],
                        "effective_at": effective + timedelta(hours=2)}
            if "entry_risk_reservation" in query:
                return {"count": 0, "margin": Decimal(0)}
            return {"real_signals": 0, "shadow_signals": 0,
                    "executed_signals": 0, "unresolved_signals": 0}

    async def income_reader(db, account, start_ms, end_ms, **kwargs):
        assert start_ms == int(effective.timestamp() * 1000)
        return snapshot()["income"]

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "hrs", start, end,
        trial_start=effective, income_reader=income_reader,
    ))
    assert evidence["window_start"] == effective.isoformat()


def test_aggressive_signal_window_uses_database_utc_naive_created_at():
    """created_at is a PostgreSQL default timestamp, with production DB in UTC."""
    start, end = daily_window(NOW)

    class DB:
        async def fetch_one(self, query, *args):
            if "btc_eth_aggressive.trade_signals" in query:
                assert args == (start.replace(tzinfo=None), end.replace(tzinfo=None), "default")
                assert "trading.execution_fact_fill" in query and "t.account_id=$3" in query
                return {"real_signals": 0, "shadow_signals": 0,
                        "executed_signals": 0, "unresolved_signals": 0}
            return None

    evidence = asyncio.run(collect_snapshot(
        DB(), None, "default", "btc_eth_aggressive", start, end,
        income_reader=lambda *a, **k: None,
    ))
    assert evidence["signals"]["real_signals"] == 0


def test_notification_state_deduplicates_daily_and_weekly_after_restart(tmp_path):
    path = tmp_path / "trial" / "daily-hrs.json"
    state = NotificationState(path)
    assert state.changed("expiry:revision3") is True
    state.mark_delivered("expiry:revision3", NOW)
    assert NotificationState(path).changed("expiry:revision3") is False
    assert NotificationState(path).changed("recovered:revision4") is True


def test_notification_state_rejects_corrupt_file(tmp_path):
    path = tmp_path / "trial" / "weekly-hrs.json"
    path.parent.mkdir()
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        NotificationState(path).changed("2026-11-09")


def test_daily_job_persists_report_and_only_sends_on_change(tmp_path, monkeypatch):
    async def fake_collect(*args, **kwargs):
        result = snapshot()
        result["strategy_id"] = args[3]
        result["policy"]["strategy_id"] = args[3]
        result["window_start"], result["window_end"] = args[4].isoformat(), args[5].isoformat()
        result["income"] = {**result["income"], "by_strategy": {args[3]: {"net_usdt": "0"}}}
        return result

    class Messenger:
        def __init__(self):
            self.sent = []

        async def send_alert(self, title, content, level="warning"):
            self.sent.append((title, content, level))
            return True

    monkeypatch.setattr("ai_tuner.monitor.reduced_trial.collect_snapshot", fake_collect)
    messenger = Messenger()
    job = ReducedTrialEvaluator(object(), object(), messenger, tmp_path)
    first = asyncio.run(job.run_daily(now=NOW))
    second = asyncio.run(job.run_daily(now=NOW))
    assert len(first) == len(second) == 2
    assert messenger.sent == []  # first healthy observation is quiet
    assert len(list((tmp_path / "reports").rglob("*.json"))) == 2


def test_weekly_job_sends_once_per_completed_window(tmp_path, monkeypatch):
    async def fake_collect(*args, **kwargs):
        result = snapshot()
        result["strategy_id"] = args[3]
        result["policy"]["strategy_id"] = args[3]
        result["window_start"], result["window_end"] = args[4].isoformat(), args[5].isoformat()
        result["income"] = {**result["income"], "by_strategy": {args[3]: {"net_usdt": "0"}}}
        return result

    class Messenger:
        def __init__(self):
            self.sent = []

        async def send_alert(self, title, content, level="warning"):
            self.sent.append((title, content, level))
            return True

    monkeypatch.setattr("ai_tuner.monitor.reduced_trial.collect_snapshot", fake_collect)
    messenger = Messenger()
    job = ReducedTrialEvaluator(object(), object(), messenger, tmp_path)
    first = asyncio.run(job.run_weekly(now=NOW))
    second = asyncio.run(job.run_weekly(now=NOW))
    assert len(first) == len(second) == 2
    assert all(row["status"] == "BLOCKED_DATA" for row in first)
    assert len(messenger.sent) == 2
    assert all("不可自动放宽" in content for _, content, _ in messenger.sent)


def test_scheduler_registers_beijing_daily_and_monday_weekly_jobs():
    class Scheduler:
        def __init__(self):
            self.jobs = []

        def add_job(self, callback, trigger, **kwargs):
            self.jobs.append((callback, trigger, kwargs))

    class Job:
        async def run_daily(self):
            pass

        async def run_weekly(self):
            pass

    scheduler = Scheduler()
    register_reduced_trial_jobs(scheduler, Job(), {
        "enabled": True, "timezone": "Asia/Shanghai",
        "daily_cron": "15 10 * * *", "weekly_cron": "15 11 * * mon",
    })
    assert [item[2]["id"] for item in scheduler.jobs] == [
        "reduced_trial_daily", "reduced_trial_weekly",
    ]
    next_weekly = scheduler.jobs[1][1].get_next_fire_time(
        None, datetime(2026, 11, 8, 16, tzinfo=UTC)
    )
    assert next_weekly.astimezone(timezone(timedelta(hours=8))) == datetime(
        2026, 11, 9, 11, 15, tzinfo=timezone(timedelta(hours=8))
    )


def test_scheduler_failure_sends_error_alert_without_forging_report(tmp_path, monkeypatch):
    class Messenger:
        def __init__(self):
            self.alerts = []

        async def send_alert(self, title, content, level="warning"):
            self.alerts.append((title, content, level))
            return True

    async def broken(*args, **kwargs):
        raise ValueError("secret-details-should-not-leak")

    messenger = Messenger()
    job = ReducedTrialEvaluator(object(), object(), messenger, tmp_path)
    monkeypatch.setattr(job, "_run", broken)
    with pytest.raises(ValueError):
        asyncio.run(job.run_daily(now=NOW))
    assert len(messenger.alerts) == 1
    assert "ValueError" in messenger.alerts[0][1]
    assert "secret-details" not in messenger.alerts[0][1]
    assert not (tmp_path / "reports").exists()


@pytest.mark.asyncio
async def test_aggressive_signed_fill_proves_signal_despite_closed_placeholder():
    import os

    import asyncpg
    from ai_tuner.monitor.reduced_trial import _AGGRESSIVE_SIGNALS_SQL

    dsn = os.environ.get("ENTRY_ACTIVITY_TEST_DSN")
    if not dsn:
        pytest.skip("ENTRY_ACTIVITY_TEST_DSN is required for this PostgreSQL test")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("""
            CREATE TEMP TABLE signals (symbol text, direction text, status text,
                                       created_at timestamp, metadata jsonb);
            CREATE TEMP TABLE records (account_id text, strategy text, symbol text,
                order_id text, side text, order_type text, status text, price numeric, quantity numeric);
            CREATE TEMP TABLE fills (account_id text, symbol text, order_id bigint, side text,
                                     qty numeric, trade_time_utc timestamptz);
            CREATE TEMP TABLE reservations (account_id text, strategy_id text, client_order_id text,
                                            symbol text, created_at timestamptz);
            CREATE TEMP TABLE observations (id bigint, account_id text, symbol text, client_order_id text,
                order_id text, side text, status text, outcome text, source text,
                executed_qty numeric, raw_payload jsonb);
            INSERT INTO signals VALUES ('BTCUSDT','LONG','executed','2026-11-17 06:10:19',
                '{"entry_order_id":"111","_risk_client_id":"abc"}');
            INSERT INTO records VALUES ('default','btc_eth_aggressive','BTCUSDT',
                '111','BUY','LIMIT','CLOSED',0,0);
            INSERT INTO reservations VALUES ('default','btc_eth_aggressive','abc','BTCUSDT',
                                             '2026-11-17 06:10:03+00');
            INSERT INTO observations VALUES (1,'default','BTCUSDT','abc','111','BUY','FILLED',
                'ok','signed_pm_get_order_v1',0.001,'{"reduceOnly":false,"positionSide":"BOTH"}');
            INSERT INTO fills VALUES ('default','BTCUSDT',111,'BUY',0.001,'2026-11-17 06:10:17+00');
        """)
        tables = {
            "btc_eth_aggressive.trade_signals": "signals",
            "trading.trade_records": "records",
            "trading.execution_fact_fill": "fills",
            "trading.entry_risk_reservation": "reservations",
            "trading.entry_order_observation": "observations",
        }
        sql = _AGGRESSIVE_SIGNALS_SQL
        for qualified, name in tables.items():
            sql = sql.replace(qualified, f"pg_temp.{name}")
        args = (datetime(2026, 11, 17), datetime(2026, 11, 18), "default")

        result = await conn.fetchrow(sql, *args)
        assert result["executed_signals"] == 1
        assert result["executed_without_order_id"] == 0

        # Historical signals may predate writing entry_order_id into metadata.
        await conn.execute("UPDATE signals SET metadata = metadata - 'entry_order_id'")
        assert (await conn.fetchrow(sql, *args))["executed_without_order_id"] == 0

        gaps = (
            """UPDATE signals SET metadata = metadata || '{"entry_order_id":"222"}'""",
            "UPDATE observations SET raw_payload = raw_payload || '{\"reduceOnly\":true}'",
            "UPDATE reservations SET strategy_id='hrs'",
            "UPDATE fills SET qty=0.0005",
            "UPDATE fills SET trade_time_utc='2026-11-17 05:00:00+00'",
        )
        for change in gaps:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(change)
                assert (await conn.fetchrow(sql, *args))["executed_without_order_id"] == 1
            finally:
                await tx.rollback()
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_lot_query_retries_only_when_the_same_snapshot_cursor_is_lagging(monkeypatch):
    from unittest.mock import AsyncMock

    import ai_tuner.monitor.reduced_trial as trial

    pending = [{'symbol': 'AAAUSDT', 'cursor_complete': False, 'fill_qty': Decimal(1)}]
    complete = [dict(pending[0], cursor_complete=True)]
    db = type('DB', (), {'fetch_all': AsyncMock(side_effect=[pending, complete, []])})()
    sleep = AsyncMock()
    monkeypatch.setattr(trial.asyncio, 'sleep', sleep)

    assert await trial._read_lot_candidates(db, 'default', 'hrs', ['AAAUSDT'], 123) == complete
    assert db.fetch_all.await_args_list[0] == db.fetch_all.await_args_list[1]
    sleep.assert_awaited_once()

    assert await trial._read_lot_candidates(db, 'default', 'hrs', ['AAAUSDT'], 456) == []
    assert sleep.await_count == 1


def classic_snapshot():
    evidence = snapshot()
    evidence['account_mode'] = 'classic'
    evidence['account_risk'] = dict(account_id='default', account_mode='classic',
        status='VERIFIED_WITH_ACCEPTED_HISTORY', financial_evidence_verified=True,
        known_breach=None)
    evidence['exchange']['owned_positions'] = ['ETHUSDT']
    evidence['exchange']['um_margin'] = dict(status='VERIFIED', source='signed:/fapi/v2/account',
        owned_position_initial_margin_by_symbol_usdt={'ETHUSDT':'5.39344000'},
        owned_position_initial_margin_usdt='5.39344000')
    return evidence


def test_classic_verified_risk_and_signed_margin_do_not_create_pm_false_blocks():
    result = assess_snapshot(classic_snapshot(), now=NOW, weekly=False)
    assert result['status'] == 'KEEP_REDUCED'
    assert result['reasons'] == []


@pytest.mark.parametrize('fault', ['pm_source', 'unknown_source', 'missing_symbol', 'risk_wrong_mode',
                                   'risk_unverified', 'financial_unverified', 'known_breach'])
def test_classic_compatibility_never_accepts_conflicting_or_unverified_evidence(fault):
    evidence = classic_snapshot()
    if fault == 'pm_source': evidence['exchange']['um_margin']['source'] = 'signed:/papi/v1/um/account'
    elif fault == 'unknown_source': evidence['exchange']['um_margin']['source'] = 'unsigned:/fapi/v2/account'
    elif fault == 'missing_symbol': evidence['exchange']['um_margin']['owned_position_initial_margin_by_symbol_usdt'] = {}
    elif fault == 'risk_wrong_mode': evidence['account_risk']['account_mode'] = 'pm'
    elif fault == 'risk_unverified': evidence['account_risk']['status'] = 'BLOCKED_DATA'
    elif fault == 'financial_unverified': evidence['account_risk']['financial_evidence_verified'] = False
    elif fault == 'known_breach': evidence['account_risk']['known_breach'] = {'source':'confirmed'}
    assert assess_snapshot(evidence, now=NOW, weekly=False)['status'] != 'KEEP_REDUCED'


def test_classic_compatibility_retains_actual_entry_protocol_gap():
    evidence = classic_snapshot()
    evidence.update(entry_activity_required=True,entry_activity=dict(
        coverage_complete=False,owned_entry_fills=1,verified_filled_entry_orders=1,
        reasons=['missing_protocol_cutover']))
    result = assess_snapshot(evidence, now=NOW, weekly=False)
    assert result['status'] == 'BLOCKED_DATA'
    assert result['reasons'] == ['entry_activity_unverified']
    assert result['entry_activity_reasons'] == ['missing_protocol_cutover']


@pytest.mark.asyncio
@pytest.mark.parametrize('pressure', [True,False])
async def test_daily_cursor_stream_never_truncates_or_falls_back(monkeypatch, pressure):
    from ai_tuner.monitor import reduced_trial as trial, history_process
    from shared.accounting import report_reader as reader
    seen=[]
    class Conn:
        async def fetch(self, query,*args):
            assert 'execution_fact_cursor' not in query
            return []
        async def cursor(self,query,*args,prefetch):
            assert query==reader._CURSOR_SQL and prefetch<=512
            for i in range(1050):
                seen.append(i)
                yield dict(account_id='default',source='fapi/income',
                           window_start_ms=i,covered_until_ms=i+1,
                           income_type='COMMISSION',symbol=None,
                           request_status='ok',page_complete=i!=400)
    monkeypatch.setattr(history_process,'_pressure',lambda *a:pressure and len(seen)>500)
    db=trial._DailySnapshotDB(Conn())
    if pressure:
        with pytest.raises(trial.TrialMemoryPressure):
            await reader.read_monthly_economic_report(db,'default',1,1050)
        assert len(seen)<1050
    else:
        rows=await db.fetch_report_cursors(reader._CURSOR_SQL,'default',1,1050)
        for _ in range(2):
            assert [r['window_start_ms'] for r in rows]==list(range(1050))
            assert rows[400].get('page_complete') is False


@pytest.mark.asyncio
async def test_income_pressure_stops_further_trial_readers():
    from ai_tuner.monitor import reduced_trial as trial
    from unittest.mock import AsyncMock
    later=AsyncMock()
    income=AsyncMock(side_effect=trial.TrialMemoryPressure('income_cursors'))
    with pytest.raises(trial.TrialMemoryPressure):
        await collect_snapshot(AsyncMock(), None, 'default','btc_eth_aggressive',
                               *daily_window(NOW), income_reader=income,
                               protective_exit_reader=later,activity_reader=later)
    later.assert_not_awaited()
