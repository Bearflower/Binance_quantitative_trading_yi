"""Separate, opt-in ETHUSDT order-grid process.

The Compose profile and GRID_EXECUTION_MODE both default to disabled. A
configured process still requires a migrated journal and complete risk facts.
"""

import asyncio
import json
import logging
from .read_recovery import (
    QuotaDeferred, ExchangeReadUnavailable, ProtectedReadRecovery,
    protected_read_boundary, READ_PAUSE, read_stream_grace_ms,
)
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Optional

from shared.notification_time import beijing_time

from .contracts import ExecutionSettings, decode_feasibility, decode_grid_params
from .engine import GridEngine
from .exchange import GridExchange
from .request_budget import GridBinanceClient, request_priority
from .quota_wait import QuotaWait
from .exposure import projected_exposure, validate_exposure
from .fills import FillCoordinator, TradeUpdate
from .planner import HardLimits, PlanLimitExceeded, build_plan
from .policy import EXIT_STATES, TRADABLE_STATES, grid_signal_usable, grid_candles_current
from .position_recovery import PositionLockRecovery, RecoveryEvidenceError, UnownedRecoveryActivity
from .risk import RiskAssessment, RiskLimits, RiskStatus
from .risk_tracker import RiskTracker
from .store import DecisionStore, ExecutionLock
from .signal_receipt import SignalReceiptWriter
from .stream import UserStream
from .stream_recovery import HANDOFF_PAUSE, RECOVERABLE_PAUSES, STREAM_PAUSE, StreamRecovery
from strategies.grid.realtime.delivery import WebhookSingleSender


logger = logging.getLogger(__name__)
LOCK_ALERT_REPEAT_SECONDS = 24 * 60 * 60
QUIET_ACCOUNT_CHECK_SECONDS = 30
# 风险周期自动解锁失败后的内存节流秒数，避免每 5 秒重复调用 trade_history/order_history。
UNLOCK_RETRY_SECONDS = 30


class ExecutorService:
    def __init__(self, settings: ExecutionSettings, store: DecisionStore,
                 exchange: GridExchange, env: Mapping[str, str]):
        self.settings = settings
        self.store = store
        self.exchange = exchange
        self.env = env
        from .paused_pairs import pause_pair_interval
        pause_pair_interval(env)
        self.engine = GridEngine(store, exchange, HardLimits(
            settings.max_margin_usdt, settings.max_notional_usdt,
            settings.max_open_orders, settings.expected_leverage),
            stream_grace_ms=read_stream_grace_ms(env))
        enabled = env.get('GRID_TRAILING_ENABLED', 'false').strip().lower()
        if enabled not in ('true', 'false'):
            raise ValueError('GRID_TRAILING_ENABLED must be true or false')
        if enabled == 'true':
            from .trailing import TrailingController
            self.engine.trailing = TrailingController(self.engine)
        self.trailing = self.engine.trailing
        # 纯回撤风险周期自动解锁开关：默认 true（部署即生效），保留 false kill switch。
        auto_unlock = env.get('GRID_AUTO_UNLOCK_RISK_CYCLE', 'true').strip().lower()
        if auto_unlock not in ('true', 'false'):
            raise ValueError('GRID_AUTO_UNLOCK_RISK_CYCLE must be true or false')
        self.auto_unlock_risk_cycle = (auto_unlock == 'true')
        self._unlock_throttle_until = 0.0
        self.position_recovery = PositionLockRecovery(store, exchange)
        self.read_recovery = self.engine.read_recovery
        self.stream_recovery = StreamRecovery(self.trailing) if self.trailing else None
        self.risk_tracker = RiskTracker(store, exchange, RiskLimits(
            settings.max_daily_loss_usdt, settings.max_drawdown_usdt))
        self.guard = asyncio.Lock()
        self.filters = None
        self.heartbeat = Path(env.get("GRID_EXECUTION_HEARTBEAT",
                                      "/app/data/grid_execution_heartbeat.json"))
        self.stream = UserStream(
            exchange, settings.mode, self._on_event, self._on_reconnect,
            self._on_disconnect, self._on_idle,
            testnet_base=env.get("GRID_TESTNET_WS_BASE"), pm=settings.use_unified_account,
            on_collect=self.read_recovery.collect_event)
        # 把真实数据流引用挂到读恢复对象上，供日志取证读取 collecting 等字段
        self.read_recovery.stream = self.stream
        self.engine.startup_snapshot_allowed = lambda: (
            self.stream.ready and getattr(self.stream,'collecting',False) is True)
        self.engine.submission_allowed = lambda: self._submission_allowed()
        if self.trailing is not None:
            self.trailing.submission_allowed = lambda: self._submission_allowed()
        self._risk_result = None
        self._last_risk_ms = 0
        self._account_checked_at = None
        self._account_epoch = None
        self._account_position = None
        self.alert_sender = WebhookSingleSender()
        self._last_alert_token = None
        self._last_alert_at = 0.0
        self._next_alert_attempt = 0.0
        self.signal_receipts = SignalReceiptWriter()

    def _submission_allowed(self):
        if not self.stream.ready or self.engine.quota_wait.active():return False
        client=getattr(self.exchange,'client',None)
        return not isinstance(client,GridBinanceClient) or client.request_budget.has_capacity(160,priority='normal')

    def _require_read_batch(self, weight):
        client = getattr(getattr(self,'exchange',self.engine.exchange), 'client', None)
        if isinstance(client, GridBinanceClient) and not client.request_budget.has_capacity(weight,priority='safety'):
            if client.request_budget.clock() < client.request_budget.hard_cooldown_until:
                raise ExchangeReadUnavailable('server_backoff', http_status=client.request_budget.last_http_status)
            exc=QuotaDeferred('recovery_batch_budget')
            exc.budget_details=client.request_budget.diagnostics(weight,'safety')
            raise exc

    @protected_read_boundary('reconnect')
    async def _on_reconnect(self):
        self._stream_generation = getattr(self, '_stream_generation', 0) + 1
        self._idle_receipt = None
        async with self.guard:
            self._account_checked_at = None
            self._require_read_batch(250)
            self.filters = await self.exchange.verify_account(
                self.settings.expected_leverage)
            self.account_identity = ("pm" if self.settings.use_unified_account else
                                     await self.exchange.journal_identity())
            self.store.bind_account(self.account_identity)
            epoch = self.store.active_epoch_id()
            self._risk_result = None  # Refresh account risk after reconnect.
            if epoch is None and self.store.engine_state()["state"] == "LOCKED":
                # The stream may collect facts, while the recovery checks still
                # fence any strategy action behind the persisted lock.
                self.position_recovery.reset()
                return
            if self.engine.trailing is not None and epoch is not None:
                self.engine.trailing.ensure_epoch(epoch, self.filters)
            if not await self.engine.reconcile():
                epoch = self.store.active_epoch_id()
                if epoch is not None:
                    await self.engine.exit_all(epoch)
                raise RuntimeError("exchange reconciliation failed on reconnect")
            # All persisted bootstrap messages must be applied before trading
            # readiness. Reads may retry; submission_allowed still fences opens.
            for _ in range(3):
                if not self.read_recovery.events():
                    break
                if not await self._replay_read_events(epoch):
                    raise RuntimeError("startup event replay failed")
                if not await self.engine.reconcile():
                    raise RuntimeError("startup event reconciliation failed")
            if self.read_recovery.events():
                raise ExchangeReadUnavailable('bootstrap_event_backlog')

    @protected_read_boundary('disconnect')
    async def _on_disconnect(self):
        self._stream_generation = getattr(self, '_stream_generation', 0) + 1
        self._idle_receipt = None
        async with self.guard:
            self._account_checked_at = None
            recovery = getattr(self, 'read_recovery', None)
            if recovery and recovery.visibility_lost(
                    stream_down_since_ms=getattr(self.stream, 'down_since_ms', None)):
                epoch = self.store.active_epoch_id()
                if epoch is not None:
                    await self.engine.exit_all(epoch, trigger='read_pause_visibility_lost')
                return
            epoch = self.store.active_epoch_id()
            if epoch is not None and self.store.engine_state()["state"] == "ACTIVE":
                context = self.store.epoch(epoch)
                if context["stop_loss_low"] and context["stop_loss_high"]:
                    logger.info("grid stream pause requested: epoch=%s stage=%s",
                                epoch, self.stream.disconnect_stage)
                    if self.stream_recovery:
                        self.stream_recovery.capture(epoch)
                    await self.engine.pause(
                        epoch, stop_loss_low=Decimal(context["stop_loss_low"]),
                        stop_loss_high=Decimal(context["stop_loss_high"]),
                        reason=STREAM_PAUSE if self.stream_recovery else None, trigger=STREAM_PAUSE)
                else:
                    self.engine._lock("user stream disconnected without stop context")
                    await self.engine.exit_all(epoch)

    @protected_read_boundary('idle')
    async def _on_idle(self):
        self._idle_receipt = None
        async with self.guard:
            if self.read_recovery.active():
                return
            epoch=self.store.active_epoch_id()
            if epoch is not None and self._fresh_account_audit(epoch):
                return
            self._account_checked_at = None
            if self.store.engine_state()["state"] == "LOCKED" and self.store.active_epoch_id() is None:
                return
            # A full recovery audit just ran. Do not spend the next audit's
            # headroom on idle polling between two independent confirmations.
            quota = getattr(self.engine, 'quota_wait', None)
            if (isinstance(quota, QuotaWait) and quota.recent_confirmation(int(time.time()*1000))
                    and epoch is not None and getattr(self, 'trailing', None)
                    and self._quiet_account_window(epoch)
                    and getattr(self, '_confirmation_generation', None) == getattr(self, '_stream_generation', 0)):
                return
            started = time.monotonic()
            before = self._idle_signature(epoch)
            if not await self.engine.reconcile():
                epoch = self.store.active_epoch_id()
                if epoch is not None:
                    await self.engine.exit_all(epoch)
                raise RuntimeError("user stream idle reconciliation failed")

            if before is not None and before == self._idle_signature(epoch):
                self._idle_receipt = (started, before)

    def _idle_signature(self, epoch):
        if (epoch is None or not getattr(self, 'trailing', None)
                or not self._quiet_account_window(epoch) or self.read_recovery.active()
                or self.read_recovery.events() or self.engine.quota_wait.active()):
            return None
        return epoch, getattr(self, '_stream_generation', 0), self.store.recovery_journal_digest()

    @protected_read_boundary('event')
    async def _on_event(self, event: dict):
        from shared.evidence_tap import activity
        activity(getattr(self,'exchange',None),event)
        self._stream_generation = getattr(self, '_stream_generation', 0) + 1
        self._idle_receipt = None
        if event.get("e") in ("ACCOUNT_UPDATE", "ACCOUNT_CONFIG_UPDATE"):
            async with self.guard:
                self._account_checked_at = None
                self._risk_result = None
            return
        if event.get("e") != "ORDER_TRADE_UPDATE":
            return
        async with self.guard:
            try:
                update = TradeUpdate.parse(event)
                source = self.store.get_order(update.client_order_id)
                quiet_ack = (source and source['role'] in ('ENTRY', 'REVERSE')
                             and source['status'] == 'NEW' and Decimal(source['executed_qty']) == 0
                             and source['exchange_order_id'] == update.exchange_order_id
                             and update.execution_type == update.order_status == 'NEW'
                             and update.quantity == update.cumulative_quantity == 0)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                quiet_ack = False
            if not quiet_ack:
                # Fills/terminal events retain the engine's immediate full reconciliation.
                # Their later heartbeat must not reuse the previous quiet snapshot.
                self._account_checked_at = None
            epoch = self.store.active_epoch_id()
            if epoch is None:
                # Exit trades may arrive after FLAT. Retain the exact fact in
                # the journal; any unknown client ID is a safety violation.
                try:
                    event = await self.engine.normalize_order_event(event)
                    FillCoordinator(self.store).record(event)
                except ExchangeReadUnavailable:
                    raise
                except Exception as exc:
                    self.store.record_event_failure(event, exc)
                    logger.exception("grid late order event reconciliation failed")
                    owned = self.store.get_order(str((event.get("o") or {}).get("c")))
                    self.engine._lock("known order event reconciliation failed"
                                      if owned else "unowned order event")
                return
            context = self.store.epoch(epoch)
            if (context and context["stop_loss_low"] and context["stop_loss_high"]
                    and self._signal_stale(int(time.time() * 1000))
                    and self.store.engine_state()["state"] == "ACTIVE"):
                await self.engine.pause(epoch, stop_loss_low=Decimal(context["stop_loss_low"]),
                                        stop_loss_high=Decimal(context["stop_loss_high"]), trigger="latest_signal_unusable")
            if (not context or not context["levels_json"] or
                    not context["stop_loss_low"] or not context["stop_loss_high"] or
                    (self.filters is None and not (
                        not self.stream.ready and getattr(self.stream,'collecting',False) is True))):
                self.engine._lock("missing active grid context")
                await self.engine.exit_all(epoch)
                return
            levels = tuple(Decimal(value) for value in json.loads(context["levels_json"]))
            return await self.engine.on_order_update(
                event, epoch_id=epoch, levels=levels, filters=self.filters,
                stop_loss_low=Decimal(context["stop_loss_low"]),
                stop_loss_high=Decimal(context["stop_loss_high"]))

    def _signal_stale(self, now_ms):
        latest = self.store.conn.execute(
            "SELECT payload_json FROM decisions ORDER BY rowid DESC LIMIT 1").fetchone()
        if latest is None:
            return True
        decision = json.loads(latest["payload_json"])
        return (not decision.get("executable") or
                not 0 <= now_ms - decision["calculated_at_ms"] <= 90 * 60_000)

    async def _recovery_risk(self, now_ms):
        # Full recovery still requires 200. When only the risk reads fit,
        # collect a due checkpoint without permitting replay or clearing a hold.
        try:
            self._require_read_batch(200)
        except QuotaDeferred:
            from .exchange import ClassicGridExchange
            if (type(getattr(self,'exchange',None)) is ClassicGridExchange
                    and now_ms - getattr(self,'_last_risk_ms',0) >= 30000
                    and self.exchange.client.request_budget.has_capacity(40,priority='safety')):
                self._risk_result = None
                current = await self._risk(now_ms)
                if current.status != RiskStatus.ALLOW:
                    return current
            raise
        self._risk_result = None
        return await self._risk(now_ms)

    async def _risk(self, now_ms: int):
        if self._risk_result is None or now_ms - self._last_risk_ms >= 30_000:
            with request_priority('safety'):
                self._risk_result = await self.risk_tracker.assess(now_ms)
            self._last_risk_ms = now_ms
            self._soft_risk_wait = False
        return self._risk_result

    async def _plan(self, decision: dict):
        self._plan_receipt = None
        params = decode_grid_params(decision["grid_params"])
        feasibility = decode_feasibility(decision["feasibility"])
        from .exchange import ClassicGridExchange
        combined = (type(self.exchange) is ClassicGridExchange and getattr(self,'store',None) is not None
                    and self.store.active_epoch_id() is None and decision['grid_params']['grid_count'] == 12)
        if combined:
            self.filters, price, account = await self.exchange.verify_start(
                self.settings.expected_leverage, planning=True)
        else:
            self.filters = await self.exchange.verify_account(self.settings.expected_leverage)
            price = await self.exchange.ticker_price()
        limits = HardLimits(self.settings.max_margin_usdt,
                            self.settings.max_notional_usdt,
                            self.settings.max_open_orders,
                            self.settings.expected_leverage)
        signal_margin = Decimal(str(decision["margin_used"]))
        if not combined:
            account = await self.exchange.account_info()
        available = Decimal(str(account["totalAvailableBalance"]))
        if not signal_margin.is_finite() or signal_margin <= 0 or not available.is_finite():
            raise ValueError("invalid execution margin evidence")
        budget = min(self.settings.max_margin_usdt, available, signal_margin)
        self._plan_receipt = dict(decision_id=decision.get('decision_id'),
            checked_at_ms=int(time.time() * 1000),
            budget=str(budget), leverage=self.settings.expected_leverage,
            max_margin=str(self.settings.max_margin_usdt),
            min_notional=str(self.filters.min_notional), status='CHECKING')
        try:
            if decision.get('sizing_version') == 2:
                if not feasibility.feasible:
                    raise PlanLimitExceeded('structural or profit constraints failed')
                from .sizing import size_grid
                plan = size_grid(params, price, self.filters, limits,
                    advisory_margin=signal_margin, available_margin=available,
                    min_grid_count=decision['execution_constraints']['min_grid_count'])
                self._plan_receipt.update(plan.sizing)
            else:
                plan = build_plan(params, feasibility, price, self.filters, limits,
                                  margin_budget_usdt=budget)
        except ValueError as exc:
            self._plan_receipt.update(status='REJECTED', reason=str(exc))
            self._plan_receipt.update(getattr(exc, 'evidence', {}))
            raise
        self._plan_receipt.update(status='PASSED', quantity=str(plan.orders[0].quantity),
                                  order_count=len(plan.orders))
        logger.info("grid execution sized: margin_budget=%s leverage=%s quantity=%s",
                    self._plan_receipt['budget'], self.settings.expected_leverage, plan.orders[0].quantity)
        return plan

    def _write_heartbeat(self, now_ms: int):
        self.heartbeat.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_at_ms": now_ms, "account_identity": getattr(self, "account_identity", None),
                   "state": self.store.engine_state()["state"],
                   "stream_ready": self.stream.ready,
                   "read_deferred": bool(getattr(self, 'read_recovery', None) and self.read_recovery.active()),
                   "risk_status": (self._risk_result.status.value
                                   if self._risk_result else "UNKNOWN")}
        client = getattr(getattr(self,'exchange',None),'client',None)
        if isinstance(client, GridBinanceClient):
            payload['request_budget'] = client.request_metrics()
        wait = getattr(self.engine, 'quota_wait', None) and self.engine.quota_wait.active()
        payload['planning_deferred'] = bool(getattr(self,'_planning_wait',None))
        payload['quota_deferred'] = bool(wait) or payload['planning_deferred']
        if os.getenv('TRADING_AUX_QUEUE'):
            try:
                from shared.work_priority import publish
                publish('grid',payload['quota_deferred'] or getattr(self,'_pair_deferred',False))
            except Exception:
                logger.warning('grid scheduling hint unavailable')
        if isinstance(wait, dict) and wait:
            payload['quota_since_ms'] = wait.get('started_ms')
            payload['quota_reason'] = wait.get('reason')
            verified = payload['risk_status'] == 'ALLOW'
            if verified:
                payload['risk_status'] = 'UNKNOWN'
            if ((verified or (self._risk_result is None and getattr(self, '_soft_risk_wait', False)))
                    and payload['stream_ready'] and not payload['read_deferred']
                    and payload['state'] not in ('LOCKED', 'EXITING')
                    and now_ms < wait.get('deadline_ms', 0)):
                payload.update(risk_status='DEFERRED', risk_reason='awaiting_confirmation' if verified else wait.get('reason'),
                               last_risk_check_ms=self._last_risk_ms)
        payload['stream_collecting'] = getattr(self.stream,'collecting',False) is True
        temporary = self.heartbeat.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(str(temporary), str(self.heartbeat))

    async def _drain_backlog(self, pending: list[dict], epoch: Optional[int]) -> bool:
        """Honor an exit before newer signals; never open from superseded ones."""
        if len(pending) < 2:
            return True
        exit_items = [row for row in pending if row["state"] in EXIT_STATES]
        if exit_items:
            target = exit_items[-1]
            if epoch is not None and not await self.engine.exit_all(epoch, trigger=f"backlog_exit:{target['state']}"):
                return False
        else:
            trailing = getattr(self, 'trailing', None)
            now_ms = int(time.time() * 1000)
            if (epoch is not None and trailing is not None
                    and all(row.get('executable') and trailing.keep_active(row, epoch)
                            and (row.get('feasibility') or {}).get('feasible')
                            and 0 <= now_ms - row['calculated_at_ms'] <= 90 * 60_000
                            for row in pending)):
                self.store.acknowledge_through(pending[-2]['decision_id'])
                return True
            if epoch is not None:
                context = self.store.epoch(epoch)
                if not context or not context["stop_loss_low"] or not context["stop_loss_high"]:
                    self.engine._lock("backlog has no stop context")
                    return False
                if not await self.engine.pause(
                        epoch, stop_loss_low=Decimal(context["stop_loss_low"]),
                        stop_loss_high=Decimal(context["stop_loss_high"]), trigger="signal_backlog"):
                    return False
            target = pending[-2]
        if self.store.stopped_epoch(epoch):
            return False  # Reload the epoch and post-stop decisions on the next tick.
        self.store.acknowledge_through(target["decision_id"])
        return True

    async def _read_notice_if_needed(self):
        recovery = getattr(self, 'read_recovery', None)
        state = self.store.engine_state()
        if recovery is None or state['state'] in ('LOCKED','EXITING'):
            return False
        hold = recovery.active()
        if hold:
            token = str(hold['started_ms'])+':pause'
            message = (f"【ETHUSDT 实盘网格】数据读取暂停 · 第 {hold['epoch']} 轮\n"
                       f"时间（北京时间） {beijing_time()}\n"
                       f"读取暂不可用，已禁止新增与补单；保留净仓及原生止损。\n"
                       f"核验截止 {beijing_time(hold['deadline_ms'])}；期间原有委托仍可能成交。")
        else:
            row = self.store.conn.execute("SELECT value FROM schema_meta WHERE key LIKE 'grid_read_recovery:%' ORDER BY rowid DESC LIMIT 1").fetchone()
            if row is None:
                return False
            restored = json.loads(row[0])
            token = str(restored['started_ms'])+':resume'
            message = (f"【ETHUSDT 实盘网格】数据读取恢复 · 第 {restored['epoch']} 轮\n"
                       f"核验时间（北京时间） {beijing_time(restored['recovered_ms'])}\n"
                       f"两次独立核验通过，保留原轮次及配对价；当前状态 {state['state']}。")
        key = 'grid_read_notice:'+token
        if recovery.get(key) is not None:
            return bool(hold)
        clock = time.monotonic()
        if token == getattr(self, '_read_notice_attempt', None) and clock < getattr(self, '_read_notice_after', 0):
            return bool(hold)
        self._read_notice_attempt, self._read_notice_after = token, clock+30
        try:
            if await self.alert_sender(message) is True:
                recovery.put(key, {'sent_at_ms': int(time.time()*1000)})
        except Exception as exc:
            logger.warning('grid read notice deferred: type=%s', type(exc).__name__)
        return bool(hold)

    async def _alert_if_needed(self):
        from .maintenance_notices import maintenance_notice
        if await maintenance_notice(self):
            return
        if await self._read_notice_if_needed():
            return
        state = self.store.engine_state()
        if state["state"] != "LOCKED":
            self._last_alert_token = None
            return
        token = state.get("lock_reason") or "unknown reason"
        now = time.monotonic()
        if (token == self._last_alert_token
                and now - self._last_alert_at < LOCK_ALERT_REPEAT_SECONDS):
            return
        if token == getattr(self, "_attempt_alert_token", None) and now < getattr(self, "_next_alert_attempt", 0):
            return
        self._attempt_alert_token = token
        self._next_alert_attempt = now + 30
        logger.error("grid executor locked: %s", token)
        try:
            delivered = await self.alert_sender(f"⚠️ 【ETHUSDT 实盘网格】已锁定，禁止新开仓\n"
                                                f"告警时间（北京时间） {beijing_time()}\n"
                                                f"锁定原因 {token}\n请核查子账号净仓、未成交委托和止损保护单。")
            if delivered is True:
                self._last_alert_token = token
                self._last_alert_at = now
        except Exception:
            logger.exception("grid executor alert delivery failed")

    def _fresh_account_audit(self,epoch):
        checked=getattr(self,'_account_checked_at',None)
        return (checked is not None and self._quiet_account_window(epoch)
                and not self.read_recovery.events() and not self.engine.quota_wait.active()
                and not self.read_recovery.active() and self._account_epoch==epoch
                and self._account_position is not None
                and getattr(self,'_account_digest',None)==self.store.recovery_journal_digest()
                and 0<=time.monotonic()-checked<QUIET_ACCOUNT_CHECK_SECONDS)

    def _quiet_account_window(self, epoch):
        if (not self.stream.ready or self.store.engine_state()['state'] != 'ACTIVE'
                or self.store.active_epoch_id() != epoch or self.filters is None
                or self.store.pending_decisions() or self.trailing.pending(epoch)):
            return False
        context = self.store.epoch(epoch)
        if not context or not context['levels_json']:
            return False
        return True  # Pending unchanged obligations do not invalidate account facts.

    def _journal_position(self):
        return sum((Decimal(fill['quantity']) * (1 if fill['side'] == 'BUY' else -1)
                    for fill in self.store.all_fills()), Decimal(0))

    async def _enforce_active_limits(self, epoch):
        with request_priority('safety'):
            return await self._enforce_active_limits_safety(epoch)

    async def _enforce_active_limits_safety(self, epoch):
        # Only initialized trailing executors use bounded idle polling.
        if not hasattr(self, '_account_checked_at') or getattr(self, 'trailing', None) is None:
            return await self.engine.enforce_limits(epoch)
        quiet = self._quiet_account_window(epoch)
        checked_at = self._account_checked_at
        fresh = self._fresh_account_audit(epoch)
        if fresh:
            try:
                mark = await self.exchange.mark_price()
                # The previous successful reconciliation proved this net quantity.
                # Retain both that snapshot and any newer durable fills, plus every
                # remaining order, when applying the current mark to the envelope.
                snapshot = [{'positionSide': 'BOTH', 'positionAmt': self._account_position}]
                exposure = projected_exposure(snapshot, self.store.active_orders(), mark,
                                              self._journal_position())
                validate_exposure(exposure, self.engine.limits)
                return True
            except PlanLimitExceeded:
                self._account_checked_at = None
                # Use the existing fresh REST pause/exit policy on an exceeded budget.
                return await self.engine.enforce_limits(epoch)
            except ExchangeReadUnavailable:
                raise
            except Exception:
                self._account_checked_at = None
                self.engine._lock('local exposure evidence unavailable')
                await self.engine.exit_all(epoch)
                return False
        self._account_checked_at = None
        if self.store.engine_state()['state'] != 'ACTIVE':
            return await self.engine.enforce_limits(epoch)
        # Consume once, never for a submission, recovery proof or a risk assessment.
        receipt = getattr(self, '_idle_receipt', None)
        self._idle_receipt = None
        same = (receipt is not None and 0 <= time.monotonic()-receipt[0] <= 1
                and receipt[1] == self._idle_signature(epoch))
        if not same and not await self.engine.reconcile():
            await self.engine.exit_all(epoch)
            return False
        if not await self.engine.enforce_limits(epoch):
            return False
        if self._quiet_account_window(epoch):
            self._account_position = self._journal_position()
            self._account_epoch = epoch
            self._account_checked_at = receipt[0] if same else time.monotonic()
            self._account_digest = self.store.recovery_journal_digest()
        return True

    async def _manage_trailing(self, epoch, *, move):
        try:
            self.trailing.ensure_epoch(epoch, self.filters)
            if not move:
                with request_priority("safety"):
                    return await self.trailing.guard(epoch)
            if hasattr(self, '_account_checked_at'):
                moved = await self.trailing.tick(epoch, self.filters, reconcile_idle=False)
            else:
                moved = await self.trailing.tick(epoch, self.filters)
            state = self.store.engine_state()
            if moved and state['state'] == 'ACTIVE' and state['lock_reason'] in RECOVERABLE_PAUSES:
                await self.stream_recovery.restore(epoch, self.filters)
            return moved
        except ExchangeReadUnavailable:
            raise
        except Exception:
            logger.exception('grid movement handling failed')
            self.engine._lock('grid movement handling failed')
            if self.store.active_epoch_id() is not None:
                await self.engine.exit_all(epoch)
            return False

    async def _maintain_paused_pairs(self, epoch):
        from .paused_pairs import PausedPairs, pause_pair_interval
        worker = PausedPairs(self.engine)
        after = time.monotonic() + pause_pair_interval(getattr(self, "env", {}))
        self._paused_pairs_after = after
        await worker.maintain(epoch, self.filters)
        self._pair_deferred=getattr(worker, 'budget_deferred', False)
        if self._pair_deferred and self._paused_pairs_after == after:
            self._paused_pairs_after = 0

    async def _maintain_active_grid(self, epoch):
        from .engine import pair_maintenance
        with pair_maintenance(self.engine, epoch):
            return await self._maintain_active_once(epoch)

    async def _maintain_active_once(self, epoch):
        context = self.store.epoch(epoch)
        if context and context['levels_json'] and self.filters is not None:
            levels = tuple(Decimal(v) for v in json.loads(context['levels_json']))
            if self.engine.pending_obligations(epoch, levels, self.filters):
                outcome = await self.engine.recover_obligations(epoch, self.filters)
                if outcome != 'IDLE':
                    return  # Pair first; do not force a non-passive pair or starve entries.
        if getattr(self, "trailing", None) is not None:
            await self._manage_trailing(epoch, move=True)
        if self.store.active_epoch_id() == epoch:
            await self.engine.recover_obligations(epoch, self.filters)

    async def _grid_is_flat(self):
        positions = await self.exchange.position()
        return (len(positions) == 1 and positions[0].get("positionSide") == "BOTH"
                and Decimal(positions[0]["positionAmt"]) == 0)

    async def _advance_grid_handoff(self, epoch, decision, context):
        """Keep servicing the original epoch until a confirmed refresh can retire it flat."""
        if self.trailing.pending(epoch) or not await self._grid_is_flat():
            await self._maintain_active_grid(epoch)
            return

        fills_before = len(self.store.all_fills())
        if not await self.engine.reconcile():
            return
        if (self.store.engine_state()["state"] != "ACTIVE" or self.store.stopped_epoch(epoch)
                or not self.stream.ready or not self.trailing.refresh_confirmed(decision, epoch)):
            return
        if len(self.store.all_fills()) != fills_before or not await self._grid_is_flat():
            await self._maintain_active_grid(epoch)
            return

        proposed = decode_grid_params(decision["grid_params"])
        price = await self.exchange.ticker_price()
        if not proposed.lower_boundary < price < proposed.upper_boundary:
            await self._maintain_active_grid(epoch)
            return
        if not self.stream.ready or not self.trailing.refresh_confirmed(decision, epoch):
            return

        # Reuse the durable pause journal. If a cancel races with a fill or
        # the process stops here, recovery can restore the original prices.
        self.stream_recovery.capture(epoch, reason=HANDOFF_PAUSE)
        if not await self.engine.pause(
                epoch, stop_loss_low=Decimal(context["stop_loss_low"]),
                stop_loss_high=Decimal(context["stop_loss_high"]), reason=HANDOFF_PAUSE):
            return
        if self.store.stopped_epoch(epoch) or self.store.engine_state()["state"] != "PAUSED":
            return
        try:
            ready = (
                len(self.store.all_fills()) == fills_before and await self._grid_is_flat()
                and not await self.exchange.open_orders() and not await self.exchange.open_stops()
                and not self.store.active_orders() and not self.store.active_protections()
            )
            if ready and self.stream.ready and self.trailing.refresh_confirmed(decision, epoch):
                # Check sizing against the balance released by confirmed
                # cancellations. The normal opening path will size it again.
                await self._plan(decision)
                if self.stream.ready and self.trailing.refresh_confirmed(decision, epoch):
                    self.store.retire_flat_handoff(epoch, HANDOFF_PAUSE)
                    logger.info("grid handoff retired flat epoch: epoch=%s decision=%s", epoch, decision["decision_id"])
                    return  # New grid starts only through the normal signal path.
        except ValueError as exc:
            logger.info("grid handoff deferred: epoch=%s reason=%s", epoch, exc)
        logger.info("grid handoff interrupted; retaining original epoch: epoch=%s", epoch)
        self.store.acknowledge_after_action(decision["decision_id"], epoch)

    @protected_read_boundary('tick')
    async def tick(self):
        try:
            await self._tick()
        finally:
            budget = getattr(getattr(getattr(self,'exchange',None),'client',None),'request_budget',None)
            if getattr(budget,'risk_tick',None) and budget.risk_tick[0] is asyncio.current_task():
                budget.risk_tick = None
            writer = getattr(self, 'signal_receipts', None)
            if writer is not None:
                try:
                    await asyncio.wait_for(writer.capture(self), timeout=8)
                except Exception as exc:
                    logger.warning('grid signal receipt unavailable: %s', type(exc).__name__)

    async def _replay_read_events(self, epoch):
        with request_priority("protection"):
            return await self._replay_read_events_protected(epoch)

    async def _replay_read_events_protected(self, epoch):
        for event in self.read_recovery.events():
            if epoch is None:
                normalized = await self.engine.normalize_order_event(event)
                FillCoordinator(self.store).record(normalized)
            else:
                context = self.store.epoch(epoch)
                if not context or not context['levels_json'] or self.filters is None:
                    self.engine._lock('read event recovery has no grid context')
                    return False
                if not await self.engine.on_order_update(
                        event, epoch_id=epoch,
                        levels=tuple(Decimal(v) for v in json.loads(context['levels_json'])),
                        filters=self.filters, stop_loss_low=Decimal(context['stop_loss_low']),
                        stop_loss_high=Decimal(context['stop_loss_high'])):
                    return False
            self.read_recovery.ack_event(event)
        return True

    async def _tick(self):
        self._planning_wait = None
        self._pair_deferred = False
        now_ms = int(time.time() * 1000)
        trailing = getattr(self, 'trailing', None)
        async with self.guard:
            epoch = self.store.active_epoch_id()
            state = self.store.engine_state()
            recovery = getattr(self, 'read_recovery', None)
            quota=getattr(self.engine,'quota_wait',None)
            if isinstance(quota,QuotaWait) and quota.active() and quota.expire(now_ms):
                if epoch is not None:await self.engine.exit_all(epoch,trigger='quota_wait_deadline')
                self._write_heartbeat(now_ms);return
            if recovery and recovery.active():
                if not (self.stream.ready or getattr(self.stream, "collecting", False) is True) and recovery.visibility_lost(
                        stream_down_since_ms=getattr(self.stream, 'down_since_ms', None)):
                    await self.engine.exit_all(epoch, trigger='read_pause_visibility_lost')
                    self._write_heartbeat(int(time.time()*1000))
                    return
                if not recovery.expire(now_ms):
                    # Act on confirmed exit signals before waiting for any API.
                    pending_exits = self.store.pending_decisions()
                    exit_decision = next((d for d in reversed(pending_exits)
                        if d['state'] in EXIT_STATES and (len(pending_exits)>1 or
                            (d.get('executable') and 0<=now_ms-d['calculated_at_ms']<=90*60_000))), None)
                    if exit_decision:
                        await self.engine.exit_all(epoch, trigger='signal_exit:'+exit_decision['state'])
                        self._write_heartbeat(int(time.time()*1000))
                        return
                    if not self.stream.ready:
                        self._write_heartbeat(now_ms)
                        return  # Bootstrap owns REST retries while collection continues.
                    with request_priority('safety'):
                        risk = await self._recovery_risk(now_ms)
                        if risk.status != RiskStatus.ALLOW:
                            self.engine._lock('risk: '+','.join(risk.reasons))
                            await self.engine.exit_all(epoch)
                        elif self.stream.ready:
                            if trailing and not await trailing.guard(epoch):
                                self._write_heartbeat(int(time.time()*1000))
                                return
                            if await self._replay_read_events(epoch) and await self.engine.reconcile():
                                recovery.confirm_recovery(now_ms=int(time.time()*1000))
                    self._write_heartbeat(int(time.time()*1000))
                    return
                state = self.store.engine_state()
            if recovery and recovery.events() and epoch is None and state['state']=='FLAT':
                if not await self._replay_read_events(None):
                    self._write_heartbeat(int(time.time()*1000))
                    return
            if epoch is None and state["state"] == "LOCKED":
                recoverable = self.position_recovery.can_recover(state)
                if recoverable and self.stream.ready and self.position_recovery.due(now_ms):
                    self._risk_result = None
                risk = await self._risk(now_ms)
                if recoverable:
                    if risk.status == RiskStatus.EXIT_LOCKED or "account_transfer" in risk.reasons:
                        self.engine._lock("risk: " + ",".join(risk.reasons))
                    else:
                        await self.position_recovery.check(state, risk, self.stream, int(time.time() * 1000))
                elif self._is_auto_unlock_lock(state):
                    # 纯回撤锁：走新风险周期自动解锁，而非技术锁恢复路径。
                    await self._maybe_auto_unlock_risk_cycle(state, risk, now_ms)
                self._write_heartbeat(int(time.time() * 1000))
                return
            # Established exit intents reduce exposure and must not depend on
            # account/income reads becoming available first.
            cleanup_wait = (state["state"] == "LOCKED" or
                            (state["state"] == "EXITING" and state["lock_reason"] ==
                             "awaiting stop terminal confirmation"))
            if (epoch is not None and cleanup_wait
                    and time.monotonic() < getattr(self, "_cleanup_after", 0)):
                self._write_heartbeat(now_ms)
                return
            if epoch is not None and state['state'] in ('LOCKED','EXITING'):
                if cleanup_wait:
                    self._cleanup_after = time.monotonic()+60
                await self.engine.exit_all(epoch)
                self._write_heartbeat(int(time.time()*1000))
                return
            quota=getattr(self.engine,'quota_wait',None)
            if isinstance(quota,QuotaWait) and quota.active():
                if quota.expire(now_ms):
                    if epoch is not None:await self.engine.exit_all(epoch,trigger='quota_wait_deadline')
                    self._write_heartbeat(now_ms);return
                pending=self.store.pending_decisions()
                exit_signal=next((d for d in reversed(pending) if d['state'] in EXIT_STATES and d.get('executable')
                    and 0<=now_ms-d['calculated_at_ms']<=90*60_000),None)
                if exit_signal:
                    await self.engine.exit_all(epoch,trigger='signal_exit:'+exit_signal['state'])
                    self._write_heartbeat(now_ms);return
                if not self.stream.ready:
                    self._write_heartbeat(now_ms);return
                with request_priority('safety'):
                    risk=await self._recovery_risk(now_ms)
                    if risk.status!=RiskStatus.ALLOW:
                        self.engine._lock('risk: '+','.join(risk.reasons))
                        if epoch is not None:await self.engine.exit_all(epoch)
                    elif epoch is not None and trailing and not await trailing.guard(epoch):
                        self._write_heartbeat(int(time.time()*1000));return
                    elif await self._replay_read_events(epoch) and await self.engine.reconcile():
                        quota.confirm(now_ms=int(time.time()*1000))
                        self._confirmation_generation = getattr(self, '_stream_generation', 0)
                self._write_heartbeat(int(time.time()*1000));return
            if (getattr(getattr(self,'stream',None),'collecting',False) is True
                    and not self.stream.ready):
                self._write_heartbeat(now_ms)
                return
            # Only the actual, fresh risk read in this flat tick can displace
            # an optional receipt. Never discount cached or unrelated traffic.
            budget = None
            if epoch is None and os.getenv('GRID_DEFER_OPTIONAL_READS') == '1':
                from .exchange import ClassicGridExchange
                if type(getattr(self,'exchange',None)) is ClassicGridExchange:
                    budget = getattr(self.exchange.client, 'request_budget', None)
            if budget is not None:
                budget.risk_tick = None
                baseline = tuple(budget.used)
                last_risk = getattr(self,"_last_risk_ms",None)
            risk = await self._risk(now_ms)
            if budget is not None and risk.status == RiskStatus.ALLOW and last_risk != getattr(self,"_last_risk_ms",None):
                tickets = tuple(budget.used)
                extra = tickets[len(baseline):]
                if tickets[:len(baseline)] == baseline and sum(w for _,w in extra) == 40:
                    budget.risk_tick = (asyncio.current_task(), extra)
            if risk.status != RiskStatus.ALLOW:
                self.engine._lock("risk: " + ",".join(risk.reasons))
                if epoch is not None:
                    await self.engine.exit_all(epoch)
                self._write_heartbeat(now_ms)
                return
            if epoch is not None and not await self._enforce_active_limits(epoch):
                self._write_heartbeat(now_ms)
                return
            if (epoch is not None and trailing is not None
                    and self.store.engine_state()['state'] in ('ACTIVE', 'PAUSED')):
                if not await self._manage_trailing(epoch, move=False):
                    self._write_heartbeat(now_ms)
                    return
            if epoch is not None and self._signal_stale(int(time.time() * 1000)):
                context = self.store.epoch(epoch)
                if self.store.engine_state()["state"] == "ACTIVE":
                    await self.engine.pause(epoch, stop_loss_low=Decimal(context["stop_loss_low"]),
                                            stop_loss_high=Decimal(context["stop_loss_high"]), trigger="latest_signal_unusable")
            pending = self.store.pending_decisions()
            state = self.store.engine_state()
            if (epoch is not None and trailing and state['state'] == 'PAUSED'
                    and state['lock_reason'] in RECOVERABLE_PAUSES
                    and self.stream_recovery.signals_allow_resume(epoch, pending)):
                if not self.stream.ready or not await self.stream_recovery.resume(epoch, self.filters):
                    self._write_heartbeat(now_ms)
                    return
            if not await self._drain_backlog(pending, epoch):
                self._write_heartbeat(now_ms)
                return
            decision = self.store.next_decision()
            if decision is None:
                if (epoch is not None and self.store.engine_state()["state"] == "PAUSED"
                        and self.stream.ready and time.monotonic() >= getattr(self, "_paused_pairs_after", 0)):
                    await self._maintain_paused_pairs(epoch)
                if (epoch is not None and self.store.engine_state()["state"] == "ACTIVE"
                        and not self._signal_stale(now_ms) and self.stream.ready):
                    await self._maintain_active_grid(epoch)
                self._write_heartbeat(now_ms)
                return
            tradable = (decision["state"] in TRADABLE_STATES and
                        (decision.get("feasibility") or {}).get("feasible"))
            if tradable and not self.stream.ready:
                self._write_heartbeat(now_ms)
                return
            context = self.store.epoch(epoch) if epoch is not None else None
            try:
                holding = (tradable and epoch is not None and trailing is not None
                           and trailing.keep_active(decision, epoch))
                params = context if holding else (decision.get("grid_params") or {})
                stop_low = Decimal(str(params.get("stop_loss_low") or
                                       (context or {}).get("stop_loss_low") or "1"))
                stop_high = Decimal(str(params.get("stop_loss_high") or
                                        (context or {}).get("stop_loss_high") or "2"))
                if (holding and self.store.engine_state()["lock_reason"] is None
                        and trailing.refresh_confirmed(decision, epoch)):
                    await self._advance_grid_handoff(epoch, decision, context)
                    self._write_heartbeat(int(time.time() * 1000))
                    return
                if holding:
                    self.filters = await self.exchange.verify_account(self.settings.expected_leverage)
                    trailing.ensure_epoch(epoch, self.filters)
                if (tradable and not holding and epoch is None
                        and isinstance(getattr(self, "exchange", None), GridExchange)
                        and not self.exchange.can_start_batch(min(
                            int(params['grid_count']) + 1, self.settings.max_open_orders),
                            fast_start=getattr(self.engine,'startup_snapshot_allowed',lambda:False)() is True)):
                    self._planning_wait = decision['decision_id']
                    # Do not consume the decision or create a partial grid while
                    # waiting for request headroom. The next tick refreshes risk.
                    self._write_heartbeat(int(time.time() * 1000))
                    return
                plan = await self._plan(decision) if tradable and not holding else None
                self.engine.batch_deferred = False
                await self.engine.apply_decision(
                    decision, plan, risk,
                    leverage=self.settings.expected_leverage, now_ms=int(time.time() * 1000),
                    stop_loss_low=stop_low, stop_loss_high=stop_high)
                if self.engine.batch_deferred is True:
                    self._planning_wait = decision['decision_id']
                current = self.store.active_epoch_id()
                if current is not None and self.store.engine_state()["state"] == "PAUSED":
                    await self._maintain_paused_pairs(current)
                    from .risk_evidence import record_safely
                    record_safely(self.store,decision,'after')
                if (trailing is not None and current is not None
                        and self.store.engine_state()['state'] == 'ACTIVE'
                        and self.stream.ready and not self._signal_stale(now_ms)):
                    await self._manage_trailing(current, move=True)
            except PlanLimitExceeded as exc:
                logger.info("grid plan skipped: %s", exc)
                if epoch is None or await self.engine.pause(
                        epoch, stop_loss_low=stop_low,
                        stop_loss_high=stop_high, trigger="plan_budget"):
                    self.store.acknowledge_after_action(decision["decision_id"], epoch)
            except ExchangeReadUnavailable:
                raise
            except Exception as exc:
                logger.exception("grid decision failed: %s", type(exc).__name__)
                self.engine._lock("decision handling failed")
                epoch = self.store.active_epoch_id()
                if epoch is not None:
                    await self.engine.exit_all(epoch)
            self._write_heartbeat(now_ms)

    def _is_auto_unlock_lock(self, state) -> bool:
        """判断当前锁是否满足"纯 drawdown_usdt 回撤锁"自动解锁的前置条件。

        flag 开启 && state.state == LOCKED && lock_reason 精确为 "risk: drawdown_usdt"
        && schema_meta.grid_lock_origin.reason 也为 "risk: drawdown_usdt"（缺失 origin 则 fail-closed）。
        """
        # 用 getattr 兼容测试/异常构造的 ExecutorService 对象缺少该属性的情况。
        if not getattr(self, 'auto_unlock_risk_cycle', False):
            return False
        if state["state"] != "LOCKED" or state["lock_reason"] != "risk: drawdown_usdt":
            return False
        # store 为测试 SimpleNamespace 且无 risk_lock_origin 时安全 fail-closed，
        # 避免破坏现有 LOCKED 测试。
        origin_getter = getattr(self.store, 'risk_lock_origin', None)
        if origin_getter is None:
            return False
        origin = origin_getter()
        if not origin or origin.get("reason") != "risk: drawdown_usdt":
            return False
        return True

    def _waiting_for_operator(self):
        state = self.store.engine_state()
        # 纯回撤自动解锁锁不进入外层等待循环，否则 stream_task 永不启动、
        # stream.ready 永不成立，导致无法解锁。其他风险锁（daily_usdt、
        # account_transfer、UNKNOWN_LOCKED、混合原因、operator、技术锁）保持原等待行为。
        return (state["state"] == "LOCKED" and self.store.active_epoch_id() is None
                and not self.position_recovery.can_recover(state)
                and not self._is_auto_unlock_lock(state))

    def _finalize_unlock_gate(self, trigger_id: str, trigger_calc: int,
                              lock_at_ms: int, lock_reason: str,
                              fresh_now_ms: int) -> Optional[str]:
        """提交前最终复核：返回 None 表示全部通过，否则返回首个失败原因（不节流）。

        逐项重新核验易变状态，闭合"对账 IO 期间"的并发窗口。所有判定均为本地
        只读/内存检查，不触发新的交易所 IO。任一失败只记录原因并由调用方 return，
        不写库、不 ack、不改 cutoff/cursor，也不设置 _unlock_throttle_until。
        """
        # 1. 最新决策必须仍是触发决策且计算时间未变。
        latest = self.store.latest_decision()
        if latest is None or latest["decision_id"] != trigger_id:
            return "latest_decision_changed"
        if latest["calculated_at_ms"] != trigger_calc:
            return "trigger_calculated_at_ms_changed"
        # 2. 用 fresh_now_ms 重新校验信号新鲜可用与周期 K 线有效。
        if not grid_signal_usable(latest, fresh_now_ms):
            return "signal_not_usable_at_commit"
        if not grid_candles_current(latest, fresh_now_ms):
            return "klines_not_current_at_commit"
        # 3. 用户流仍就绪；读恢复无在途任务与残留事件。
        if not self.stream.ready:
            return "stream_not_ready_at_commit"
        if self.read_recovery.active():
            return "read_recovery_active_at_commit"
        if self.read_recovery.events():
            return "read_recovery_events_at_commit"
        # 4. 引擎状态仍 LOCKED、原因一致、updated_at_ms == lock_at_ms、无 active epoch。
        state_now = self.store.engine_state()
        if state_now["state"] != "LOCKED":
            return "engine_not_locked_at_commit"
        if state_now["lock_reason"] != lock_reason:
            return "lock_reason_changed_at_commit"
        if state_now["updated_at_ms"] != lock_at_ms:
            return "engine_updated_at_changed_at_commit"
        if self.store.active_epoch_id() is not None:
            return "active_epoch_appeared_at_commit"
        # 5. 风险锁来源仍为 risk: drawdown_usdt。
        origin = self.store.risk_lock_origin()
        if not origin or origin.get("reason") != "risk: drawdown_usdt":
            return "risk_lock_origin_changed_at_commit"
        return None

    async def _maybe_auto_unlock_risk_cycle(self, state, risk, now_ms: int):
        """纯 drawdown_usdt 锁：出现锁后新鲜可执行开仓信号时自动解锁并新建风险周期。

        严格短路：任何前置条件不满足一律保持 LOCKED，不 ack 信号、不改 cursor。
        """
        # 内存节流，避免每 5 秒重复调用 trade_history/order_history。
        now = time.monotonic()
        if now < getattr(self, "_unlock_throttle_until", 0.0):
            return
        try:
            # 1. flag 开启 && _is_auto_unlock_lock 已由调用方保证；再次核验。
            if not self._is_auto_unlock_lock(state):
                return
            # 2. state active_epoch None 等已由调用方保证；再次核验。
            if self.store.active_epoch_id() is not None:
                return
            # 3. 用户流就绪；读恢复仍在进行中则直接等待。
            if not self.stream.ready:
                return
            if self.read_recovery.active():
                return
            # P1-2：锁定期若有读恢复事件落盘，LOCKED 分支提前 return 导致 events()
            # 永不 drain，自动解锁会永远卡在 not events()。这里用 epoch=None 的既有
            # 安全路径（只 normalize + 记录成交 + ack，不下单不交易）drain 一次。
            if self.read_recovery.events():
                try:
                    drained = await self._replay_read_events(None)
                except Exception as exc:
                    logger.warning("grid risk cycle unlock drain read events failed: %s", exc)
                    self._unlock_throttle_until = now + UNLOCK_RETRY_SECONDS
                    return
                if not drained or self.read_recovery.events():
                    self._unlock_throttle_until = now + UNLOCK_RETRY_SECONDS
                    return
            # 4. risk 判定：EXIT_LOCKED 且 reasons 仅 drawdown_usdt，日亏未达上限，权益/峰值有效。
            if not isinstance(risk, RiskAssessment):
                return
            if risk.status != RiskStatus.EXIT_LOCKED:
                return
            if tuple(risk.reasons) != ("drawdown_usdt",):
                return
            if (risk.daily_loss_usdt is None
                    or risk.daily_loss_usdt >= self.risk_tracker.limits.max_daily_loss_usdt):
                return
            if risk.equity_usdt is None or risk.peak_equity_usdt is None:
                return
            if risk.equity_usdt <= 0 or risk.peak_equity_usdt <= 0:
                return
            # 5. 取最新决策，必须新鲜可执行、可用于开仓。
            decision = self.store.latest_decision()
            if decision is None:
                return
            lock_at_ms = state["updated_at_ms"]
            if decision["calculated_at_ms"] <= lock_at_ms:
                return
            if decision["calculated_at_ms"] <= self.store.signal_cutoff_ms():
                return
            if not grid_signal_usable(decision, now_ms):
                return
            if not grid_candles_current(decision, now_ms):
                return
            # 6. 旧轮次必须存在且已关闭（空仓且从未开过网格则 fail-closed）。
            epoch = self.store.latest_epoch()
            if epoch is None or epoch["status"] != "CLOSED":
                return
            # 7. 复用 _verify_flat 做空仓 + 逐笔对账核验；证据异常 → warning 并保持 LOCKED。
            try:
                await self.position_recovery._verify_flat(epoch, now_ms)
            except (RecoveryEvidenceError, UnownedRecoveryActivity) as exc:
                logger.warning("grid risk cycle unlock deferred: %s", exc)
                self._unlock_throttle_until = now + UNLOCK_RETRY_SECONDS
                return
            # 8. 账户身份一致（复用 PositionLockRecovery.verify_identity，避免重复对账逻辑）。
            try:
                origin_identity = await self.position_recovery.verify_identity()
            except UnownedRecoveryActivity as exc:
                logger.warning("grid risk cycle unlock aborted: %s", exc)
                self._unlock_throttle_until = now + UNLOCK_RETRY_SECONDS
                return
            # 9. 提交前最终复核（P0-1 并发屏障）：步骤 7-8 的 _verify_flat 与
            # verify_identity 是 await 交易所 IO，期间可能发生新退出信号落库、
            # 用户流断开、15m 行情过期、账户/风险/账本变化。这里用 fresh_now_ms
            # 重新拉取所有易变状态并逐项闭合，任一不满足直接 return，不写库、不 ack
            # 信号、不改 cutoff/cursor，也不设 30s 节流（条件不满足下一 tick 即可重试）。
            # 边界：本复核不重做昂贵的 trade_history IO（_verify_flat 的对账），
            # 改用 stream.ready + read_recovery.events + journal_digest + store 原子
            # 校验闭合该窗口——账本若在对账期间被污染，digest 会变化触发 store 校验 4 失败。
            trigger_id = decision["decision_id"]
            trigger_calc = decision["calculated_at_ms"]
            fresh_now_ms = int(time.time() * 1000)
            recheck = self._finalize_unlock_gate(
                trigger_id, trigger_calc, lock_at_ms, state["lock_reason"],
                fresh_now_ms)
            if recheck is not None:
                logger.warning(
                    "grid risk cycle unlock aborted before commit: %s "
                    "(trigger=%s fresh_now_ms=%d)", recheck, trigger_id, fresh_now_ms)
                return
            # 9b. 账本逐笔对账摘要（提交前重算，确保与事务内校验 4 一致）。
            digest = self.store.recovery_journal_digest()
            # 10. 调用原子解锁原语。
            # P0-1：新周期 initial_peak 取 max(当前权益, 当日基线)，确保 peak >= baseline，
            # 避免下次 assess_risk 返回 UNKNOWN_LOCKED("peak_below_baseline") 永久死锁。
            baseline = risk.baseline_equity_usdt if risk.baseline_equity_usdt is not None else risk.equity_usdt
            new_peak = max(risk.equity_usdt, baseline)
            origin = self.store.risk_lock_origin()
            origin_at_ms = origin.get("at_ms") if origin else lock_at_ms
            audit_summary = json.dumps(dict(
                trigger_decision_id=decision["decision_id"],
                trigger_calculated_at_ms=decision["calculated_at_ms"],
                trigger_state=decision.get("state"),
                trigger_executable=decision.get("executable"),
                account_identity=origin_identity,
                lock_reason=state["lock_reason"],
                lock_at_ms=origin_at_ms,
            ), sort_keys=True)
            recovered_at_ms = int(time.time() * 1000)
            cycle_id = self.store.unlock_risk_cycle(
                lock_at_ms=lock_at_ms,
                lock_reason=state["lock_reason"],
                new_peak_equity=new_peak,
                prev_peak_equity=risk.peak_equity_usdt,
                prev_drawdown_usdt=risk.drawdown_usdt,
                daily_loss_usdt=risk.daily_loss_usdt,
                trigger_decision_id=decision["decision_id"],
                trigger_calculated_at_ms=decision["calculated_at_ms"],
                audit_summary=audit_summary,
                recovered_at_ms=recovered_at_ms,
                now_ms=fresh_now_ms,
                expected_journal_digest=digest,
            )
            # 11. 成功：记录日志，清空 risk 缓存，下一 tick 按新周期重算 ALLOW 并走正常开仓。
            cutoff = self.store.signal_cutoff_ms()
            logger.info(
                "grid risk cycle unlocked: cycle_id=%s prev_peak=%s drawdown=%s trigger=%s",
                cycle_id, risk.peak_equity_usdt, risk.drawdown_usdt, decision["decision_id"])
            # P1-9：解锁成功后发飞书通知；通知失败不影响已提交的解锁。
            try:
                await self.alert_sender(
                    f"✅ 【ETHUSDT 网格】风险周期自动解锁\n"
                    f"新周期ID: {cycle_id}\n"
                    f"旧峰值: {risk.peak_equity_usdt}\n"
                    f"回撤: {risk.drawdown_usdt} USDT\n"
                    f"日亏: {risk.daily_loss_usdt} USDT\n"
                    f"触发信号: {decision['decision_id']}\n"
                    f"信号时间: {decision['calculated_at_ms']}\n"
                    f"cutoff屏障: {cutoff}")
            except Exception as notify_exc:
                logger.warning("grid risk cycle unlock notify failed: %s", notify_exc)
            self._risk_result = None
            self._last_risk_ms = 0
        except ExchangeReadUnavailable:
            # 读不可用：按现有语义向上抛，由 tick/protected boundary 处理。
            raise
        except Exception as exc:
            # 任何意外都保持 LOCKED，不产生部分写入。
            logger.warning("grid risk cycle unlock failed: %s: %s", type(exc).__name__, exc)
            self._unlock_throttle_until = now + UNLOCK_RETRY_SECONDS

    async def run_forever(self):
        while True:
            while self._waiting_for_operator():
                await self.tick()
                await self._alert_if_needed()
                await asyncio.sleep(5)
            stream_task = asyncio.create_task(self.stream.run_forever())
            try:
                # Collection precedes REST reconciliation. Independently bound
                # the first attempt even if listen-key/handshake never returns.
                try:
                    await asyncio.wait_for(self.stream.startup_done.wait(), timeout=30)
                except asyncio.TimeoutError:
                    await self._on_disconnect()
                while not self._waiting_for_operator():
                    if stream_task.done():
                        await stream_task
                        raise RuntimeError("user stream task stopped")
                    await self.tick()
                    await self._alert_if_needed()
                    await asyncio.sleep(5)
            finally:
                stream_task.cancel()
                try:
                    await stream_task
                except asyncio.CancelledError:
                    pass


async def run_main(env: Mapping[str, str]) -> int:
    settings = ExecutionSettings.from_env(env)
    if settings.mode == "off":
        logger.info("grid executor is off")
        return 0
    if settings.mode == "testnet" and not env.get("GRID_TESTNET_WS_BASE"):
        raise ValueError("GRID_TESTNET_WS_BASE required for testnet")
    db_path = Path(env.get("GRID_EXECUTION_DB", "/app/data/grid_execution.sqlite3"))
    lock_path = Path(env.get("GRID_EXECUTION_LOCK", "/app/data/grid_execution.lock"))
    with ExecutionLock(lock_path):
        store = DecisionStore(db_path)
        exchange = GridExchange.from_settings(settings)
        try:
            await ExecutorService(settings, store, exchange, env).run_forever()
        finally:
            await exchange.close()
            store.close()
    return 0


def healthcheck(env: Mapping[str, str]) -> int:
    path = Path(env.get("GRID_EXECUTION_HEARTBEAT",
                        "/app/data/grid_execution_heartbeat.json"))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age_ms = int(time.time() * 1000) - int(data["updated_at_ms"])
        return 0 if (0 <= age_ms <= 120_000 and data["state"] != "LOCKED"
                     and data["risk_status"] == "ALLOW" and data["stream_ready"]
                     and not data.get("quota_deferred", False) and not data.get("read_deferred", False)) else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    if "--healthcheck" in sys.argv:
        raise SystemExit(healthcheck(os.environ))
    raise SystemExit(asyncio.run(run_main(os.environ)))
