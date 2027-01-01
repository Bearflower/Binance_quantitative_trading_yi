"""Evidence-only assessments for the two temporary reduced-risk live trials.

This module must never activate policy revisions, submit exchange writes, or
translate missing evidence into a zero-valued performance observation.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
from typing import Any, Mapping

from apscheduler.triggers.cron import CronTrigger
from ai_tuner.allocation.activity_evidence import read_activity_evidence
from ai_tuner.monitor.signal_execution_evidence import read_signal_execution
from ai_tuner.allocation.capital_evidence import read_capital_evidence
from ai_tuner.monitor.live_position_ownership import resolve_unclaimed_positions
from ai_tuner.monitor.ordinary_execution_evidence import read_ordinary_executions
from ai_tuner.monitor.protective_exit_evidence import read_protective_exits
from ai_tuner.monitor.um_margin_evidence import SOURCE as UM_MARGIN_SOURCE, blocked_margin, read_um_margin
from ai_tuner.monitor.trial_risk_evidence import covered_reservation_budget, mark_shock, marked_unrealized_snapshot, review_criteria
from shared.accounting.income_integrity import income_account_lock, require_income_integrity
from shared.accounting.published_report import REPORT_VERSIONS
from shared.accounting.report_reader import read_monthly_economic_report


BEIJING = timezone(timedelta(hours=8))
TRIAL_STRATEGIES = ("btc_eth_aggressive", "hrs")


class NotificationState:
    """Per-job durable delivery fingerprint on the existing AI Tuner logs mount."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> dict:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("unsafe notification state path")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("notification state unreadable") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("signature"), str):
            raise ValueError("notification state malformed")
        return payload

    def changed(self, signature: str) -> bool:
        return self._read().get("signature") != signature

    def mark_delivered(self, signature: str, now: datetime) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("unsafe notification state path")
        temporary = self.path.with_name(self.path.name + "." + str(os.getpid()) + ".tmp")
        payload = json.dumps({"signature": signature, "delivered_at": _utc(now).isoformat()},
                             sort_keys=True, separators=(",", ":"))
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("aware datetime required")
    return value.astimezone(timezone.utc)


def daily_window(now: datetime) -> tuple[datetime, datetime]:
    """Previous completed Beijing calendar day, as UTC timestamps."""
    local = _utc(now).astimezone(BEIJING)
    end = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return (end - timedelta(days=1)).astimezone(timezone.utc), end.astimezone(timezone.utc)


def weekly_window(now: datetime) -> tuple[datetime, datetime]:
    """Previous completed Monday-to-Monday Beijing week, as UTC timestamps."""
    local = _utc(now).astimezone(BEIJING)
    end = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (end - timedelta(days=7)).astimezone(timezone.utc), end.astimezone(timezone.utc)


def _amount(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _yes(value: Any) -> bool:
    return value is True or value == "true"


def inspect_exchange(positions: Any, orders: Any, algos: Any,
                     owned_symbols: set[str]) -> dict:
    """Check a strategy's claimed live positions against full adverse STOP size."""
    empty = {"verified": False, "owned_positions": [], "unprotected_symbols": [],
             "owned_margin": None, "estimated_notional_over_leverage": None}
    if not all(isinstance(rows, list) for rows in (positions, orders, algos)):
        return empty
    owned: list[str] = []
    unprotected: list[str] = []
    estimated_margin: Decimal | None = Decimal(0)
    for position in positions:
        if not isinstance(position, Mapping):
            return empty
        amount = _amount(position.get("positionAmt"))
        if amount is None:
            return empty
        symbol = position.get("symbol")
        if not amount or symbol not in owned_symbols:
            continue
        mark = _amount(position.get("markPrice"))
        if mark is None or mark <= 0:
            return empty
        owned.append(symbol)
        leverage = _amount(position.get("leverage"))
        contract_size = _amount(position.get("contractSize"))
        if leverage is None or leverage <= 0 or contract_size is None or contract_size <= 0:
            estimated_margin = None
        elif estimated_margin is not None:
            estimated_margin += abs(amount) * mark * contract_size / leverage
        covered = Decimal(0)
        close_all = False
        seen: set[str] = set()
        for order in orders + algos:
            if not isinstance(order, Mapping):
                return empty
            if (order.get("symbol") != symbol
                    or order.get("side") != ("SELL" if amount > 0 else "BUY")
                    or order.get("positionSide", "BOTH") != position.get("positionSide", "BOTH")
                    or order.get("type", order.get("orderType")) not in ("STOP", "STOP_MARKET")):
                continue
            stop = _amount(order.get("stopPrice", order.get("triggerPrice")))
            if stop is None or stop <= 0:
                return empty
            if (amount > 0 and stop >= mark) or (amount < 0 and stop <= mark):
                continue
            identity = str(order.get("orderId", order.get("algoId", "")))
            if not identity or identity in seen:
                return empty
            seen.add(identity)
            if _yes(order.get("closePosition")):
                close_all = True
            elif _yes(order.get("reduceOnly")):
                qty = _amount(order.get("origQty", order.get("quantity")))
                filled = _amount(order.get("executedQty", "0"))
                if qty is None or filled is None or qty < filled or filled < 0:
                    return empty
                covered += qty - filled
        if not close_all and covered < abs(amount):
            unprotected.append(symbol)
    return {"verified": True, "owned_positions": sorted(owned),
            "unprotected_symbols": sorted(unprotected), "owned_margin": None,
            "estimated_notional_over_leverage": estimated_margin}


_POLICY_SQL = """SELECT p.* FROM trading.strategy_risk_policy p
JOIN trading.strategy_risk_active a USING(account_id,strategy_id,revision)
WHERE p.account_id=$1 AND p.strategy_id=$2"""
_RESERVATION_SQL = """SELECT count(*) AS count, COALESCE(sum(margin),0) AS margin,
COALESCE(sum(margin) FILTER (WHERE state='reserved'),0) AS not_submitted_margin,
COALESCE(sum(margin) FILTER (WHERE state='submitting'),0) AS submitted_intent_margin,
count(*) FILTER (WHERE pressure_risk IS NULL) AS pressure_missing,
sum(pressure_risk) AS pressure_risk
FROM trading.entry_risk_reservation
WHERE account_id=$1 AND strategy_id=$2 AND state<>'released'"""
_CLAIMS_SQL = """SELECT symbol,strategy FROM trading.position_claims
WHERE claim_state IN ('PENDING','ACTIVE') AND expires_at > now()"""
_COVERED_RESERVATIONS_SQL = """
SELECT r.symbol, r.margin, r.quantity, o.orig_qty, o.side, o.executed_qty,
       CASE WHEN bool_and(COALESCE(f.order_id>0 AND f.qty>0 AND
                   ((f.order_id::text=o.order_id AND f.side=o.side)
                    OR (f.order_id::text<>o.order_id AND f.side IN ('BUY','SELL') AND f.side<>o.side)),
                   false))
                 AND (count(*) FILTER (WHERE f.order_id::text<>o.order_id)=0 OR
                      max(f.trade_time_utc) FILTER (WHERE f.order_id::text=o.order_id) <
                      min(f.trade_time_utc) FILTER (WHERE f.order_id::text<>o.order_id))
            THEN sum(f.qty) FILTER (WHERE f.order_id::text=o.order_id) END AS fill_qty,
       COALESCE(sum(f.qty) FILTER (WHERE f.order_id::text<>o.order_id),0) AS exit_qty,
       COALESCE((
           SELECT range_agg(int8range(c.window_start_ms,c.covered_until_ms,'[)')) @>
                  int8range(floor(extract(epoch FROM r.created_at)*1000)::bigint,$4,'[)')
           FROM trading.execution_fact_cursor c
           WHERE c.account_id=r.account_id AND c.symbol=r.symbol AND c.source=CASE WHEN o.source='signed_classic_get_order_v1'
                               THEN 'fapi/userTrades' ELSE 'userTrades' END
             AND c.page_complete AND c.request_status='ok'
             AND c.covered_until_ms > c.window_start_ms
             AND c.window_start_ms < $4
             AND c.covered_until_ms > floor(extract(epoch FROM r.created_at)*1000)
       ),false) AS cursor_complete
FROM trading.entry_risk_reservation r
JOIN LATERAL (
    SELECT * FROM trading.entry_order_observation a
    WHERE a.account_id=r.account_id AND a.symbol=r.symbol AND a.client_order_id=r.client_order_id
    ORDER BY a.observed_at DESC,a.id DESC LIMIT 1
) o ON o.outcome='ok' AND o.source IN ('signed_pm_get_order_v1', 'signed_classic_get_order_v1') AND o.status='FILLED'
   AND o.raw_payload->>'positionSide'='BOTH'
   AND o.raw_payload->'reduceOnly'='false'::jsonb
   AND COALESCE(o.raw_payload->'closePosition','false'::jsonb)='false'::jsonb
JOIN trading.execution_fact_fill f ON f.account_id=r.account_id AND f.symbol=r.symbol
   AND f.trade_time_utc >= r.created_at
   AND f.trade_time_utc < to_timestamp($4::bigint / 1000.0)
WHERE r.account_id=$1 AND r.strategy_id=$2 AND r.symbol=ANY($3::text[])
  AND r.state='submitting'
  AND NOT EXISTS (
      SELECT 1 FROM trading.entry_order_observation bad
      WHERE bad.account_id=r.account_id AND bad.client_order_id=r.client_order_id
        AND bad.outcome='order_identity_conflict'
  )
GROUP BY r.account_id,r.symbol,r.margin,r.quantity,r.created_at,r.client_order_id,
         o.orig_qty,o.side,o.executed_qty,o.order_id,o.source
"""


async def _read_lot_candidates(db, account, strategy, symbols, cutoff_ms):
    args = (_COVERED_RESERVATIONS_SQL, account, strategy, symbols, cutoff_ms)
    rows = await db.fetch_all(*args)
    if (len(rows) == len(symbols) and {row["symbol"] for row in rows} == set(symbols)
            and all(row["fill_qty"] is not None for row in rows)
            and any(row["cursor_complete"] is False for row in rows)):
        # The independent minute collector may trail the signed position
        # response. Retry the fixed cutoff without reading a newer position.
        await asyncio.sleep(55)
        rows = await db.fetch_all(*args)
    return rows


# Closed legacy records can leave a zero-quantity placeholder. In that case
# the exact reservation, signed order and its full fills can prove the identity.
_AGGRESSIVE_SIGNALS_SQL = """SELECT count(*) AS real_signals,
count(*) FILTER (WHERE status='executed') AS executed_signals,
count(*) FILTER (WHERE status='cancelled') AS unresolved_signals,
count(*) FILTER (WHERE status='executed' AND
  NOT EXISTS (
    SELECT 1 FROM trading.trade_records t
    JOIN trading.execution_fact_fill f ON f.account_id=t.account_id AND f.symbol=t.symbol
      AND f.order_id::text=t.order_id AND f.side=t.side AND f.qty>0
    WHERE s.metadata->>'entry_order_id' ~ '^[1-9][0-9]*$'
      AND t.account_id=$3 AND t.strategy='btc_eth_aggressive' AND t.symbol=s.symbol
      AND t.side=CASE UPPER(s.direction) WHEN 'LONG' THEN 'BUY' WHEN 'SHORT' THEN 'SELL' END
      AND f.trade_time_utc < ($2::timestamp AT TIME ZONE 'UTC')
      AND t.order_id=s.metadata->>'entry_order_id' AND t.order_type IN ('MARKET','LIMIT')
      AND t.status='FILLED' AND t.price>0 AND t.quantity>0
  ) AND NOT EXISTS (
    SELECT 1 FROM trading.entry_risk_reservation r
    JOIN trading.entry_order_observation o ON o.account_id=r.account_id
      AND o.symbol=r.symbol AND o.client_order_id=r.client_order_id
    JOIN trading.execution_fact_fill f ON f.account_id=o.account_id AND f.symbol=o.symbol
      AND f.order_id::text=o.order_id AND f.side=o.side AND f.qty>0
    WHERE r.account_id=$3 AND r.strategy_id='btc_eth_aggressive' AND r.symbol=s.symbol
      AND r.client_order_id=s.metadata->>'_risk_client_id'
      AND (s.metadata->>'entry_order_id' IS NULL OR o.order_id=s.metadata->>'entry_order_id')
      AND o.side=CASE UPPER(s.direction) WHEN 'LONG' THEN 'BUY' WHEN 'SHORT' THEN 'SELL' END
      AND o.outcome='ok' AND o.source IN ('signed_pm_get_order_v1', 'signed_classic_get_order_v1') AND o.status='FILLED'
      AND o.raw_payload->>'positionSide'='BOTH' AND o.raw_payload->'reduceOnly'='false'::jsonb
      AND COALESCE(o.raw_payload->'closePosition','false'::jsonb)='false'::jsonb
      AND f.trade_time_utc >= r.created_at AND f.trade_time_utc < ($2::timestamp AT TIME ZONE 'UTC')
    GROUP BY o.id, o.executed_qty
    HAVING SUM(f.qty)=o.executed_qty
  )) AS executed_without_order_id,
count(*) FILTER (WHERE status='cancelled' AND
  (metadata->>'skip_reason' ILIKE '%take profit or remainder infeasible%'
   OR metadata->>'reject_reason' ILIKE '%take profit or remainder infeasible%'))
  AS infeasible_entry_signals,
0::bigint AS shadow_signals
FROM btc_eth_aggressive.trade_signals s WHERE created_at >= $1 AND created_at < $2"""
_HRS_SIGNALS_SQL = """SELECT
count(*) FILTER (WHERE resolution='executed' OR (signal_origin IS DISTINCT FROM 'shadow_scoring' AND
  (entry_mode='standard' OR
   (entry_mode='lv_rm' AND signal_origin='nonempty_pool')))) AS real_signals,
count(*) FILTER (WHERE resolution IS DISTINCT FROM 'executed' AND (resolution='shadow' OR signal_origin='shadow_scoring' OR
  entry_mode IN ('emm','semi_emm') OR
  (entry_mode='lv_rm' AND signal_origin IS DISTINCT FROM 'nonempty_pool'))) AS shadow_signals,
count(*) FILTER (WHERE resolution='executed') AS executed_signals,
count(*) FILTER (WHERE resolution='executed' AND signal_origin='shadow_scoring') AS executed_from_shadow_source,
count(*) FILTER (WHERE resolution='executed' AND NOT EXISTS (
  SELECT 1 FROM trading.entry_risk_reservation r
  WHERE r.account_id=$3 AND r.strategy_id='hrs'
    AND r.symbol=hrs.hrs_signals.symbol
    AND r.geometry->>'signal_id'=hrs.hrs_signals.id::text
)) AS executed_without_reservation,
count(*) FILTER (WHERE resolution IS NULL AND entry_mode='standard') AS unresolved_signals
FROM hrs.hrs_signals WHERE triggered_at >= $1 AND triggered_at < $2"""


class _SnapshotDB:
    def __init__(self, connection: Any):
        self.connection = connection

    async def fetch_all(self, query: str, *args: Any) -> list:
        return await self.connection.fetch(query, *args)


class TrialMemoryPressure(RuntimeError):
    """Never construct a report from an incomplete cursor stream."""


def _trial_headroom(stage):
    from ai_tuner.monitor.history_process import _pressure
    if _pressure(None, {'reserve_mib': 128}):
        raise TrialMemoryPressure(stage)


class _DailySnapshotDB(_SnapshotDB):
    """Use the existing transaction. Keep every coverage row, including failures."""

    async def fetch_report_cursors(self, query, *args):
        from ai_tuner.allocation.activity_evidence import _CoverageRow, _share_text
        rows, pool = [], {}
        _trial_headroom('income_cursors')
        async for record in self.connection.cursor(query, *args, prefetch=256):
            if len(rows) >= 650000:
                raise TrialMemoryPressure('income_cursor_limit')
            row = dict(record)
            if set(row) != set(_CoverageRow.__slots__):
                raise ValueError('income cursor columns changed')
            rows.append(_CoverageRow({k: _share_text(pool, v) for k, v in row.items()}))
            if len(rows) % 512 == 0:
                _trial_headroom('income_cursors')
                await asyncio.sleep(0)
        _trial_headroom('income_coverage')
        return rows


async def read_trial_income(db: Any, account: str, start_ms: int, end_ms: int,
                            *, include_reviewed_overrides: bool = True, compact_daily=False) -> dict:
    """Read canonical exchange-income facts under one immutable DB snapshot."""
    async with db.pool.acquire() as connection:
        async with income_account_lock(connection, account):
            async with connection.transaction(isolation="repeatable_read", readonly=True):
                await require_income_integrity(connection, account)
                return await read_monthly_economic_report(
                    (_DailySnapshotDB if compact_daily else _SnapshotDB)(connection), account, start_ms, end_ms,
                    include_reviewed_overrides=include_reviewed_overrides,
                    include_derived_attribution=True,
                )


async def collect_snapshot(db: Any, exchange: Any, account: str, strategy: str,
                           start: datetime, end: datetime,
                           *, trial_start: datetime | None = None,
                           income_reader=read_trial_income,
                           activity_reader=None, protective_exit_reader=None, ordinary_execution_reader=None,
                           signal_execution_reader=None) -> dict:
    """Collect one fixed trial window. All database statements are SELECTs."""
    if strategy not in TRIAL_STRATEGIES or not account or _utc(start) >= _utc(end):
        raise ValueError("invalid trial identity or window")
    evidence: dict[str, Any] = {
        "account_id": account, "strategy_id": strategy,
        "account_mode": "classic" if getattr(exchange, 'use_unified_account', True) is False else "pm",
        "window_start": _utc(start).isoformat(), "window_end": _utc(end).isoformat(),
        "policy": None, "reservations": None, "exchange": {"verified": False},
        "income": None, "signals": None, "entry_activity": None, "protective_exits": None,
        "ordinary_executions": None, "entry_activity_required": activity_reader is not None,
        "source_errors": [],
    }
    try:
        evidence["policy"] = await db.fetch_one(_POLICY_SQL, account, strategy)
    except Exception as exc:
        evidence["source_errors"].append("policy:" + type(exc).__name__)
    if trial_start is not None and _utc(trial_start) > _utc(start):
        start = _utc(trial_start)
        evidence["window_start"] = start.isoformat()
    has_window = _utc(start) < _utc(end)
    if not has_window:
        evidence["source_errors"].append("trial_window_precedes_policy")
    try:
        evidence["reservations"] = await db.fetch_one(_RESERVATION_SQL, account, strategy)
    except Exception as exc:
        evidence["source_errors"].append("reservations:" + type(exc).__name__)
    if has_window:
        try:
            if strategy == "hrs":
                evidence["signals"] = await db.fetch_one(
                    _HRS_SIGNALS_SQL, _utc(start), _utc(end), account)
            else:
                # The MTPCS signal table uses a PostgreSQL DEFAULT CURRENT_TIMESTAMP
                # on a timestamp-without-time-zone column. Production PostgreSQL runs
                # in UTC; only executed_at is written as Beijing-naive by the app.
                left = _utc(start).replace(tzinfo=None)
                right = _utc(end).replace(tzinfo=None)
                evidence["signals"] = await db.fetch_one(_AGGRESSIVE_SIGNALS_SQL, left, right, account)
        except Exception as exc:
            evidence["source_errors"].append("signals:" + type(exc).__name__)
    if has_window and signal_execution_reader is not None and evidence["signals"] is not None:
        try:
            execution = await signal_execution_reader(db, exchange, account, strategy, _utc(start), _utc(end))
            evidence["signal_execution"] = execution
            evidence["execution_funnel_verified"] = (
                execution["verified"] is True
                and len(execution["signals"]) == evidence["signals"]["real_signals"]
                and sum(row["outcome"] == "filled" for row in execution["signals"])
                    == evidence["signals"]["executed_signals"]
            )
        except Exception as exc:
            evidence["source_errors"].append("signal_execution:" + type(exc).__name__)
    if exchange is not None:
        try:
            claims = await db.fetch_all(_CLAIMS_SQL)
            if account != "default":
                raise ValueError("position_claims has no account identity")
            positions = await exchange.get_position()
            position_as_of_ms = int(datetime.now(timezone.utc).timestamp() * 1000) + 1
            orders = await exchange.get_open_orders()
            algos = await exchange.get_open_algo_orders()
            all_claimed = {row["symbol"] for row in claims}
            proofs, gaps = await resolve_unclaimed_positions(
                db, exchange, account, positions, all_claimed
            )
            owned = {row["symbol"] for row in claims if row["strategy"] == strategy}
            owned.update(symbol for symbol, proof in proofs.items() if proof["strategy"] == strategy)
            result = inspect_exchange(positions, orders, algos, owned)
            if result["verified"]:
                result["position_ownership_proofs"] = proofs
                result["position_ownership_gaps"] = gaps
                result["ownership_complete"] = len(claims) == len(all_claimed) and not gaps
                result["mark_shock_5pct_usdt"] = (
                    mark_shock(positions, owned) if result["ownership_complete"] else None
                )
            evidence["exchange"] = result
        except Exception as exc:
            evidence["source_errors"].append("exchange:" + type(exc).__name__)
        else:
            result["intact_lot_reserved_budget_usdt"] = None
            result["remaining_lot_allocated_reserve_usdt"] = None
            result["um_margin"] = blocked_margin("position_ownership_incomplete")
            if result.get("ownership_complete") is True:
                result["unrealized_position_evidence"] = marked_unrealized_snapshot(
                    positions, result["owned_positions"], position_as_of_ms,
                    unified=getattr(exchange, "use_unified_account", True),
                )
                result["um_margin"] = await read_um_margin(
                    exchange, positions, result["owned_positions"], position_as_of_ms
                )
                try:
                    symbols = sorted(set(result["owned_positions"]))
                    candidates = await _read_lot_candidates(
                        db, account, strategy, symbols, position_as_of_ms
                    ) if symbols else []
                    budget = covered_reservation_budget(positions, owned, candidates)
                    result["intact_lot_reserved_budget_usdt"] = budget
                    result["remaining_lot_allocated_reserve_usdt"] = covered_reservation_budget(
                        positions, owned, candidates, allow_exits=True)
                    result["intact_lot_budget_as_of_ms"] = position_as_of_ms
                except Exception as exc:
                    evidence["source_errors"].append("reserved_lot_budget:" + type(exc).__name__)
    if has_window:
        try:
            start_ms, end_ms = int(_utc(start).timestamp() * 1000), int(_utc(end).timestamp() * 1000)
            report = await income_reader(
                db, account, start_ms, end_ms, include_reviewed_overrides=True
            )
            if (not isinstance(report, Mapping)
                    or report.get("account_id") != account
                    or report.get("start_ms") != start_ms
                    or report.get("end_ms") != end_ms
                    or report.get("report_version") not in REPORT_VERSIONS
                    or not isinstance(report.get("report_id"), str)
                    or not report["report_id"]):
                raise ValueError("exchange income report identity mismatch")
            evidence["income"] = report
        except TrialMemoryPressure:
            # Let run_daily emit its existing failure alert. Never continue a
            # memory-starved review with more evidence readers.
            raise
        except Exception as exc:
            evidence["source_errors"].append("income:" + type(exc).__name__)
        activity_inputs = {}
        if protective_exit_reader is not None:
            try:
                report, reductions = await protective_exit_reader(db, exchange, account, start_ms, end_ms)
                evidence["protective_exits"] = report
                activity_inputs["verified_reductions"] = reductions
                activity_inputs["verified_openings"] = {
                    (account, link["strategy"], link["symbol"], trade_id, link["entry_order_id"], stamp)
                    for link in report["links"] if link.get("closed_lot")
                    for trade_id, stamp in link["closed_lot"]["entry_trade_times_ms"].items()
                    if start_ms <= stamp < end_ms
                }
            except Exception as exc:
                evidence["source_errors"].append("protective_exits:" + type(exc).__name__)
        if ordinary_execution_reader is not None:
            try:
                report, reductions, owners = await ordinary_execution_reader(
                    db, exchange, account, start_ms, end_ms
                )
                evidence["ordinary_executions"] = report
                activity_inputs["verified_reductions"] = set(
                    activity_inputs.get("verified_reductions", ())
                ) | reductions
                activity_inputs["verified_execution_owners"] = owners
            except Exception as exc:
                evidence["source_errors"].append("ordinary_executions:" + type(exc).__name__)
        if activity_reader is not None:
            try:
                rows = await activity_reader(db, account, start_ms, end_ms, (strategy,), **activity_inputs)
                activity = rows.get(strategy) if isinstance(rows, Mapping) else None
                if (not isinstance(activity, Mapping)
                        or activity.get("account_id") != account
                        or activity.get("start_ms") != start_ms
                        or activity.get("end_ms") != end_ms
                        or not isinstance(activity.get("source_id"), str)
                        or not activity["source_id"].startswith("entry-activity:")
                        or activity.get("coverage_complete") not in (True, False)
                        or (activity["coverage_complete"] is True and
                            not activity["source_id"].startswith("entry-activity:sha256:"))
                        or (activity.get("owned_entry_fills") is not None and
                            (type(activity["owned_entry_fills"]) is not int or
                             activity["owned_entry_fills"] < 0))):
                    raise ValueError("entry activity evidence identity mismatch")
                evidence["entry_activity"] = dict(activity)
            except Exception as exc:
                evidence["source_errors"].append("entry_activity:" + type(exc).__name__)
    return evidence


def assess_snapshot(evidence: Mapping[str, Any], *, now: datetime, weekly: bool) -> dict:
    """Classify observed safety failures before incomplete data.

    `REVIEW_CANDIDATE` is intentionally unreachable until versioned live
    drawdown, pressure-loss and threshold evidence is supplied by a later
    reviewed data contract. This job is an observer, not a risk authority.
    """
    now = _utc(now)
    safety: list[str] = []
    missing: list[str] = []
    policy = evidence.get("policy")
    if not isinstance(policy, Mapping):
        safety.append("policy_missing")
    else:
        if (policy.get("account_id", evidence.get("account_id")) != evidence.get("account_id")
                or policy.get("strategy_id", evidence.get("strategy_id")) != evidence.get("strategy_id")):
            safety.append("policy_identity_mismatch")
        effective = policy.get("effective_at")
        try:
            effective = _utc(effective)
        except ValueError:
            missing.append("policy_effective_unverified")
        else:
            if effective > now:
                safety.append("policy_not_effective")
        expiry = policy.get("expires_at")
        try:
            expiry = _utc(expiry)
        except ValueError:
            missing.append("policy_expiry_unverified")
        else:
            if expiry <= now:
                safety.append("policy_expired")
            elif expiry - now <= timedelta(hours=48):
                safety.append("policy_expiring_48h")
        multiplier = _amount(policy.get("multiplier"))
        ratio_cap = _amount(policy.get("ratio_cap"))
        ceiling = _amount(policy.get("entry_ceiling"))
        if (policy.get("mode") != "reduced" or policy.get("allow_add") is not False
                or multiplier is None or multiplier > Decimal("0.5") or multiplier < 0
                or ratio_cap is None or ratio_cap > Decimal("0.15") or ratio_cap < 0):
            safety.append("policy_not_reduced")
        if policy.get("freeze_allocation") is not True:
            safety.append("allocation_not_frozen")
        if ceiling is None or ceiling < 0:
            missing.append("policy_ceiling_unverified")
        cohort_ceiling = _amount(evidence.get("cohort_ceiling"))
        if cohort_ceiling is None or cohort_ceiling <= 0:
            missing.append("cohort_ceiling_unverified")
        elif ceiling is not None and ceiling > cohort_ceiling:
            safety.append("ceiling_widened")

    reservations = evidence.get("reservations")
    if not isinstance(reservations, Mapping):
        missing.append("reservations_unverified")
    else:
        margin = _amount(reservations.get("margin"))
        pending_count = reservations.get("count")
        if not isinstance(pending_count, int) or pending_count < 0:
            missing.append("reservation_count_unverified")
        elif pending_count and (not isinstance(reservations.get("pressure_missing"), int)
                                or reservations["pressure_missing"] > 0
                                or _amount(reservations.get("pressure_risk")) is None):
            missing.append("pressure_risk_unverified")
        if margin is None or margin < 0:
            missing.append("reservation_margin_unverified")
        elif isinstance(policy, Mapping):
            ceiling = _amount(policy.get("entry_ceiling"))
            if ceiling is not None and margin > ceiling:
                safety.append("reservation_exceeds_ceiling")

    exchange = evidence.get("exchange")
    if not isinstance(exchange, Mapping) or exchange.get("verified") is not True:
        missing.append("exchange_unverified")
    else:
        unprotected = exchange.get("unprotected_symbols")
        if not isinstance(unprotected, list):
            missing.append("protection_unverified")
        else:
            safety.extend("unprotected_position:" + str(symbol) for symbol in unprotected)
        if exchange.get("ownership_complete") is False:
            missing.append("position_ownership_incomplete")
        owned_positions = exchange.get("owned_positions")
        if not isinstance(owned_positions, list):
            missing.append("owned_positions_unverified")
        elif owned_positions:
            evidence_margin = exchange.get("um_margin")
            verified_margin = (
                isinstance(evidence_margin, Mapping)
                and evidence_margin.get("status") == "VERIFIED"
                and evidence_margin.get("source") == (
                    'signed:/fapi/v2/account' if evidence.get('account_mode') == 'classic' else UM_MARGIN_SOURCE)
                and isinstance(evidence_margin.get("owned_position_initial_margin_by_symbol_usdt"), Mapping)
                and set(evidence_margin["owned_position_initial_margin_by_symbol_usdt"]) == set(owned_positions)
                and (_amount(evidence_margin.get("owned_position_initial_margin_usdt")) or 0) > 0
            )
            if not verified_margin:
                missing.append("holdings_margin_unverified")

    signals = evidence.get("signals")
    if evidence.get("entry_activity_required") is True:
        activity = evidence.get("entry_activity")
        if not isinstance(activity, Mapping) or activity.get("coverage_complete") is not True:
            missing.append("entry_activity_unverified")
    if not isinstance(signals, Mapping) or any(
        not isinstance(signals.get(key), int) or signals[key] < 0
        for key in ("real_signals", "shadow_signals", "executed_signals", "unresolved_signals")
    ):
        missing.append("signals_unverified")
    elif (signals["real_signals"] > 0 or signals["executed_signals"] > 0) and evidence.get("execution_funnel_verified") is not True:
        missing.append("execution_funnel_unverified")
    if (isinstance(signals, Mapping) and evidence.get('strategy_id') == 'btc_eth_aggressive'
            and isinstance(signals.get('real_signals'), int)
            and isinstance(signals.get('infeasible_entry_signals'), int)
            and signals['real_signals'] > 0
            and signals['infeasible_entry_signals'] >= signals['real_signals']):
        safety.append('all_signals_entry_infeasible')
    if (isinstance(signals, Mapping) and evidence.get('strategy_id') == 'btc_eth_aggressive'
            and isinstance(signals.get('executed_without_order_id'), int)
            and signals['executed_without_order_id'] > 0):
        missing.append('executed_signal_order_identity_missing')
    if (isinstance(signals, Mapping) and evidence.get('strategy_id') == 'hrs'
            and isinstance(signals.get('executed_without_reservation'), int)
            and signals['executed_without_reservation'] > 0):
        missing.append('executed_signal_reservation_identity_missing')

    income = evidence.get("income")
    net = None
    if (not isinstance(income, Mapping)
            or income.get("account_coverage_complete") is not True
            or income.get("strategy_attribution_complete") is not True):
        missing.append("income_unverified")
    else:
        bucket = income.get("by_strategy", {}).get(evidence.get("strategy_id"), {})
        value = bucket.get("net_usdt", "0")
        parsed = _amount(value)
        if parsed is None:
            missing.append("strategy_net_unverified")
        else:
            net = str(parsed)

    account_risk = evidence.get("account_risk")
    if account_risk is not None:
        if (not isinstance(account_risk, Mapping)
                or account_risk.get("account_id") != evidence.get("account_id")):
            missing.append("account_risk_identity_unverified")
        elif account_risk.get("status") == "SAFETY_REVIEW" or account_risk.get('known_breach'):
            safety.append("account_drawdown_budget_breached")
        elif not (account_risk.get("status") == "VERIFIED" and evidence.get('account_mode', 'pm') == 'pm'
                  or account_risk.get("status") == "VERIFIED_WITH_ACCEPTED_HISTORY"
                  and evidence.get('account_mode') == account_risk.get('account_mode') == 'classic'
                  and account_risk.get('financial_evidence_verified') is True):
            missing.append("account_drawdown_unverified")

    if weekly:
        # The criteria are frozen. Neither a snapshot mark shock nor a policy
        # reservation is a substitute for the audited monthly loss series.
        missing.extend(("drawdown_unavailable", "pressure_loss_unavailable",
                        "two_holdout_months_unverified"))

    reasons = sorted(set(safety + missing))
    status = "SAFETY_REVIEW" if safety else ("BLOCKED_DATA" if missing else "KEEP_REDUCED")
    return {
        "account_id": evidence.get("account_id"),
        "strategy_id": evidence.get("strategy_id"),
        "policy_revision": policy.get("revision") if isinstance(policy, Mapping) else None,
        "status": status,
        "reasons": reasons,
        "entry_activity_reasons": list((evidence.get('entry_activity') or {}).get('reasons', [])),
        "net_usdt": net,
        "report_id": income.get("report_id") if isinstance(income, Mapping) else None,
        "signals": dict(signals) if isinstance(signals, Mapping) else None,
        "as_of": now.isoformat(),
        "review_criteria": review_criteria() if weekly else None,
    }


class ReducedTrialEvaluator:
    """Run evidence-only calendar reviews from the AI Tuner process."""

    def __init__(self, db: Any, exchange: Any, messenger: Any, state_dir: Path,
                 *, account: str = "default",
                 trial_starts: Mapping[str, datetime] | None = None,
                 cohort_ceilings: Mapping[str, Decimal] | None = None,
                 account_risk_provider=None, strategies=TRIAL_STRATEGIES) -> None:
        self.strategies = tuple(strategies)
        if self.strategies not in (TRIAL_STRATEGIES, ('btc_eth_aggressive',)):
            raise ValueError('invalid live trial scope')
        self.db = db
        self.exchange = exchange
        self.messenger = messenger
        self.state_dir = Path(state_dir)
        self.account = account
        self.trial_starts = dict(trial_starts or {})
        self.cohort_ceilings = dict(cohort_ceilings or {})
        self.account_risk_provider = account_risk_provider

    def _write_report(self, period: str, strategy: str, end: datetime,
                      assessment: dict, evidence: dict) -> None:
        folder = self.state_dir / "reports" / (period + "-" + _utc(end).strftime("%Y%m%dT%H%M%SZ"))
        folder.mkdir(parents=True, exist_ok=True)
        if folder.is_symlink():
            raise ValueError("unsafe trial report directory")
        path = folder / (strategy + ".json")
        temporary = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
        policy = evidence.get("policy") or {}
        income = evidence.get("income") or {}
        report = {
            **assessment,
            "account_mode": evidence.get('account_mode'),
            "window_start": evidence.get("window_start"),
            "window_end": evidence.get("window_end"),
            "policy_expires_at": str(policy.get("expires_at")) if policy else None,
            "policy_mode": policy.get("mode"),
            "reservations": evidence.get("reservations"),
            "exchange": evidence.get("exchange"),
            "income_account_complete": income.get("account_coverage_complete"),
            "income_attribution_complete": income.get("strategy_attribution_complete"),
            "income_gaps": income.get("coverage_gaps"),
            "unattributed_count": income.get("unattributed_count"),
            "source_errors": evidence.get("source_errors", []),
            "account_risk": evidence.get("account_risk"),
            "entry_activity": evidence.get("entry_activity"),
            "signal_execution": evidence.get("signal_execution"),
            "protective_exits": evidence.get("protective_exits"),
            "ordinary_executions": evidence.get("ordinary_executions"),
            "allocated_capital_evidence": evidence.get("allocated_capital_evidence"),
            "decision_scope": "evidence_only_no_policy_write",
        }
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(report, handle, ensure_ascii=False, sort_keys=True, default=str)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    async def _run(self, period: str, *, now: datetime | None = None) -> list[dict]:
        now = _utc(now or datetime.now(timezone.utc))
        start, end = daily_window(now) if period == "daily" else weekly_window(now)
        results = []
        from functools import partial
        from shared.live_portfolio import four_live
        for strategy in self.strategies:
            projected = (period == 'daily' and four_live() and self.account == 'default'
                         and strategy == 'btc_eth_aggressive'
                         and getattr(self.exchange, 'use_unified_account', True) is False)
            reader = (partial(read_activity_evidence, daily_fill_projection=True)
                      if projected else read_activity_evidence)
            if projected:
                _trial_headroom('daily_start')
            evidence = await collect_snapshot(self.db, self.exchange, self.account,
                                              strategy, start, end,
                                              trial_start=self.trial_starts.get(strategy),
                                              income_reader=(partial(read_trial_income, compact_daily=True)
                                                             if projected else read_trial_income),
                                              activity_reader=reader,
                                              protective_exit_reader=read_protective_exits,
                                              ordinary_execution_reader=read_ordinary_executions,
                                              signal_execution_reader=read_signal_execution)
            if projected:
                _trial_headroom('daily_projection')
            if projected and evidence.get("entry_activity") is not None:
                evidence["entry_activity"] = dict(evidence["entry_activity"], cursor_projection="fills-v1")
            evidence["cohort_ceiling"] = self.cohort_ceilings.get(
                strategy, evidence.get("cohort_ceiling")
            )
            if self.account_risk_provider is not None:
                import inspect
                risk = self.account_risk_provider()
                evidence["account_risk"] = await risk if inspect.isawaitable(risk) else risk
            left = datetime.fromisoformat(evidence["window_start"])
            right = datetime.fromisoformat(evidence["window_end"])
            capital = await read_capital_evidence(
                self.db, self.account, int(left.timestamp() * 1000),
                int(right.timestamp() * 1000), (strategy,),
            )
            evidence["allocated_capital_evidence"] = capital[strategy]
            assessment = assess_snapshot(evidence, now=now, weekly=period == "weekly")
            self._write_report(period, strategy, end, assessment, evidence)
            results.append(assessment)
            state = NotificationState(self.state_dir / "state" / (period + "-" + strategy + ".json"))
            if period == "daily":
                signature = json.dumps([assessment["status"], assessment["policy_revision"],
                                        assessment["reasons"], assessment['entry_activity_reasons']], sort_keys=True)
                previous = state._read()
                if not state.changed(signature):
                    continue
                if assessment["status"] == "KEEP_REDUCED" and not previous:
                    state.mark_delivered(signature, now)
                    continue
            else:
                signature = end.isoformat()
                if not state.changed(signature):
                    continue
            net = assessment["net_usdt"] if assessment["net_usdt"] is not None else "UNKNOWN"
            signals = assessment.get("signals") or {}
            activity = evidence.get("entry_activity") or {}
            reservations = evidence.get("reservations") or {}
            exchange = evidence.get("exchange") or {}
            um_margin = exchange.get("um_margin") or {}
            exits = evidence.get("protective_exits") or {}
            links = [row for row in exits.get("links", []) if row["strategy"] == strategy]
            exit_summary = (f"{len(links)} 单；已绑定入场批次 "
                            f"{sum(row['entry_order_id'] is not None for row in links)} 单"
                            if exits.get("scope") and not exits.get("issues") else "UNKNOWN")
            content = (f"策略: {strategy}\n政策 revision: {assessment['policy_revision']}\n"
                       f"窗口: {evidence['window_start']} 至 {evidence['window_end']}\n"
                       f"结论: {assessment['status']}\n交易所净收入: {net} USDT\n"
                       f"实盘/影子信号: {signals.get('real_signals', 'UNKNOWN')}/"
                       f"{signals.get('shadow_signals', 'UNKNOWN')}；记录为已执行: "
                       f"{signals.get('executed_signals', 'UNKNOWN')}\n"
                       f"已核入场逐笔成交: {activity.get('owned_entry_fills', 'UNKNOWN')}；"
                       f"已核有成交入场单: {activity.get('verified_filled_entry_orders', 'UNKNOWN')}；"
                       f"入场事实覆盖完整: {activity.get('coverage_complete', 'UNKNOWN')}\n"
                       f"入场覆盖问题: {', '.join(assessment['entry_activity_reasons']) or '无'}\n"
                       f"未释放预留: {reservations.get('count', 'UNKNOWN')}；"
                       f"预留金额: {reservations.get('margin', 'UNKNOWN')} USDT；"
                       f"压力风险: {reservations.get('pressure_risk', 'UNKNOWN')}\n"
                       f"交易所已归属持仓: {exchange.get('owned_positions', 'UNKNOWN')}；"
                       f"无全量止损: {exchange.get('unprotected_symbols', 'UNKNOWN')}\n"
                       f"策略持仓实际 UM 初始保证金: "
                       f"{um_margin.get('owned_position_initial_margin_usdt') or 'UNKNOWN'} USDT\n"
                       f"已核策略条件单退出（已知订单范围）: {exit_summary}\n"
                       f"报告 ID: {assessment['report_id'] or 'UNKNOWN'}\n"
                       f"证据/问题: {', '.join(assessment['reasons']) or '无'}\n"
                       f"主账户回撤考核: {(evidence.get('account_risk') or {}).get('status', 'UNKNOWN')}；"
                       f"最大采样回撤: {(evidence.get('account_risk') or {}).get('max_drawdown_ratio', 'UNKNOWN')}；"
                       "预算 5%，网格另评。\n"
                       "仅供复审，不可自动放宽、续期或下单。")
            title = "【AI Tuner 缩量试跑" + ("周评估" if period == "weekly" else "日巡检") + "】"
            level = "error" if assessment["status"] == "SAFETY_REVIEW" else "warning"
            delivered = await self.messenger.send_alert(title, content, level=level)
            if delivered:
                state.mark_delivered(signature, now)
        return results

    async def run_daily(self, *, now: datetime | None = None) -> list[dict]:
        try:
            return await self._run("daily", now=now)
        except Exception as exc:
            try:
                await self.messenger.send_alert(
                    "【AI Tuner 缩量试跑日巡检失败】",
                    "评估未完成；错误类型: " + type(exc).__name__ + "。请检查服务日志。",
                    level="error",
                )
            except Exception:
                pass
            raise

    async def run_weekly(self, *, now: datetime | None = None) -> list[dict]:
        try:
            return await self._run("weekly", now=now)
        except Exception as exc:
            try:
                await self.messenger.send_alert(
                    "【AI Tuner 缩量试跑周评估失败】",
                    "评估未完成；错误类型: " + type(exc).__name__ + "。请检查服务日志。",
                    level="error",
                )
            except Exception:
                pass
            raise


def register_reduced_trial_jobs(scheduler: Any, evaluator: ReducedTrialEvaluator,
                                config: Mapping[str, Any]) -> None:
    """Register bounded calendar jobs; these callbacks cannot mutate policy."""
    if config.get("enabled") is not True:
        return
    from shared.live_portfolio import four_live
    zone = config.get("timezone", "Asia/Shanghai")
    daily = evaluator.run_daily
    if (four_live() and getattr(evaluator, "strategies", ()) == ("btc_eth_aggressive",)
            and evaluator.account == "default" and zone == "Asia/Shanghai"
            and config.get("daily_cron", "15 10 * * *") == "15 10 * * *"):
        from ai_tuner.monitor.daily_recovery import evaluate

        async def daily():
            return await evaluate(evaluator)

        async def recover():
            return await evaluate(evaluator, resume=True)

        scheduler.add_job(recover, trigger=CronTrigger.from_crontab("3-58/5 10-11 * * *", timezone=zone),
                          id="reduced_trial_resume", replace_existing=True, coalesce=True,
                          max_instances=1, misfire_grace_time=60)

    for cadence, method, default in (
        ("daily", daily, "15 10 * * *"),
        ("weekly", evaluator.run_weekly, "15 11 * * mon"),
    ):
        trigger = CronTrigger.from_crontab(config.get(cadence + "_cron", default), timezone=zone)
        scheduler.add_job(
            method, trigger=trigger, id="reduced_trial_" + cadence,
            name="缩量试跑" + ("日巡检" if cadence == "daily" else "周评估"),
            replace_existing=True, max_instances=1, coalesce=True,
            misfire_grace_time=3600,
        )
