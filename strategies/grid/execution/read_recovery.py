"""Bounded, durable recovery of unavailable reads, never of unknown writes."""

from decimal import Decimal
from functools import wraps
import hashlib
import json
import logging
import math
import time
from typing import Mapping, Optional

READ_PAUSE = "temporary exchange read unavailable"
READ_EXPIRED = "exchange reads unavailable beyond protected window"
READ_UNPROTECTED = "exchange reads unavailable without verified protection"
EVIDENCE_KEY = "grid_read_verified"
HOLD_KEY = "grid_read_hold"
EVENTS_KEY = "grid_read_events"
MAX_HOLD_MS = 180_000
MAX_EVIDENCE_AGE_MS = 90_000
# 数据流断开宽限默认毫秒；环境变量 GRID_READ_STREAM_GRACE_SECONDS 可覆写
DEFAULT_READ_STREAM_GRACE_MS = 15_000
LOG = logging.getLogger(__name__)


def read_stream_grace_ms(env: Mapping[str, str]) -> int:
    """解析数据流断开宽限毫秒。仿 paused_pairs.pause_pair_interval：
    从环境变量 GRID_READ_STREAM_GRACE_SECONDS 读取；必须为有限正数，否则抛 ValueError。"""
    value = float(env.get("GRID_READ_STREAM_GRACE_SECONDS",
                          str(DEFAULT_READ_STREAM_GRACE_MS // 1000)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("GRID_READ_STREAM_GRACE_SECONDS 必须为有限正数")
    return int(value * 1000)


class ExchangeReadUnavailable(RuntimeError):
    """Only the GET transport boundary may mint this non-secret category."""

    status_code = None  # Only an observed server response may supply HTTP status.

    def __init__(self, kind, *, api_code=None, endpoint=None, http_status=None):
        self.kind, self.api_code = kind, api_code
        self.http_status = self.status_code = http_status
        self.endpoint = endpoint.split("?", 1)[0] if endpoint else None
        super().__init__("exchange GET temporarily unavailable: " + kind)


class QuotaDeferred(ExchangeReadUnavailable):
    """A known internal scheduling decision, never a server rejection."""
    def __init__(self, kind, *, endpoint=None, method='GET', before_transport=True):
        super().__init__(kind, endpoint=endpoint)
        self.method, self.before_transport = method.upper(), before_transport
        self.args = ('grid internal quota scheduling deferred: ' + kind,)


def _now_ms():
    return int(time.time() * 1000)


class ProtectedReadRecovery:
    def __init__(self, engine, stream_grace_ms: int = DEFAULT_READ_STREAM_GRACE_MS):
        self.engine, self.store = engine, engine.store
        self._first = None
        self.stream_grace_ms = stream_grace_ms

    def get(self, key):
        row = self.store.conn.execute(
            "SELECT value FROM schema_meta WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key, value):
        self.store.conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)",
            (key, json.dumps(value, sort_keys=True)),
        )

    def position(self):
        return sum(
            (
                Decimal(f["quantity"]) * (1 if f["side"] == "BUY" else -1)
                for f in self.store.all_fills()
            ),
            Decimal(0),
        )

    def record_verified(self, stop, observed_ms):
        epoch = self.store.active_epoch_id()
        identity = self.store.conn.execute(
            "SELECT value FROM schema_meta WHERE key='account_identity'"
        ).fetchone()
        self.put(
            EVIDENCE_KEY,
            dict(
                epoch=epoch,
                identity=identity[0] if identity else None,
                position=str(self.position()),
                stop=stop,
                observed_ms=observed_ms,
            ),
        )

    def active(self):
        row = self.get(HOLD_KEY)
        state = self.store.engine_state()
        return (
            row
            if (
                row
                and state["state"] in ("ACTIVE", "PAUSED")
                and row["epoch"] == self.store.active_epoch_id()
            )
            else None
        )

    def _covered(self, evidence):
        epoch = self.store.active_epoch_id()
        identity = self.store.conn.execute(
            "SELECT value FROM schema_meta WHERE key='account_identity'"
        ).fetchone()
        if (
            not evidence
            or epoch is None
            or evidence["epoch"] != epoch
            or not identity
            or evidence.get("identity") != identity[0]
        ):
            return False
        # Reconciliation can discover cumulative execution before its trade
        # backfill succeeds. Such an incomplete journal cannot prove coverage.
        totals = {}
        for fill in self.store.all_fills():
            key = fill["client_order_id"]
            totals[key] = totals.get(key, Decimal(0)) + Decimal(fill["quantity"])
        if any(
            Decimal(o["executed_qty"]) != totals.get(o["client_order_id"], Decimal(0))
            for o in self.store.all_orders()
        ):
            return False
        if any(
            o["status"] not in ("NEW", "PARTIALLY_FILLED")
            and not (
                o["status"] == "PREPARED"
                and not o["exchange_order_id"]
                and self.store.unsubmitted_move_draft(o["client_order_id"])
            )
            for o in self.store.active_orders()
        ):
            return False
        position = self.position()
        if position == 0:
            return (
                not self.store.active_orders()
                and not self.store.active_protections()
                and Decimal(evidence["position"]) == 0
            )
        if Decimal(evidence["position"]) * position <= 0:
            return False
        stop = evidence.get("stop") or {}
        local = self.store.conn.execute(
            "SELECT * FROM protection WHERE client_algo_id=?",
            (stop.get("clientAlgoId"),),
        ).fetchone()
        context = self.store.epoch(epoch)
        side = "SELL" if position > 0 else "BUY"
        bound = context["stop_loss_low"] if position > 0 else context["stop_loss_high"]
        try:
            return bool(
                local
                and local["epoch_id"] == epoch
                and local["status"] == "NEW"
                and local["exchange_algo_id"]
                and str(stop.get("algoId")) == local["exchange_algo_id"]
                and stop.get("symbol") == "ETHUSDT"
                and stop.get("side") == local["side"] == side
                and stop.get("algoStatus") == "NEW"
                and stop.get("closePosition") is True
                and stop.get("workingType") == "MARK_PRICE"
                and stop.get("positionSide") == "BOTH"
                and stop.get("orderType", stop.get("type")) == "STOP_MARKET"
                and Decimal(str(stop.get("triggerPrice")))
                == Decimal(local["trigger_price"])
                == Decimal(bound)
            )
        except (ValueError, TypeError, ArithmeticError):
            return False

    def collect_event(self, event):
        if event.get('e') != 'ORDER_TRADE_UPDATE':
            return
        events = self.get(EVENTS_KEY) or {}
        key = self._event_key(event)
        if key not in events and len(events) >= 256:
            self.engine._lock('read recovery event backlog exceeded')
            raise RuntimeError('read event backlog exceeded')
        events[key] = event
        self.put(EVENTS_KEY, events)

    def events(self):
        return list((self.get(EVENTS_KEY) or {}).values())

    def _event_key(self, event):
        return hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()

    def ack_event(self, event):
        events = self.get(EVENTS_KEY) or {}
        events.pop(self._event_key(event), None)
        self.put(EVENTS_KEY, events)

    # ------------------------------------------------------------------
    # 私有 helper：避免 LOCK/PAUSE 判定与日志在 defer 与 visibility_lost 中重复
    # ------------------------------------------------------------------
    def _risk_recent(self, current: int):
        """判断风险基线是否已新鲜验证（90 秒内有 baseline_verified 记录）。"""
        from .risk import beijing_day

        checkpoint = self.store.latest_equity_checkpoint(beijing_day(current))
        return (
            checkpoint
            and checkpoint["baseline_verified"]
            and 0 <= current - checkpoint["created_at_ms"] <= MAX_EVIDENCE_AGE_MS
        )

    def _risk_checkpoint(self, current: int):
        """返回当前日最新 equity_checkpoint 字典（含 created_at_ms）或 None，
        用于日志里计算 risk_age_ms。"""
        from .risk import beijing_day

        return self.store.latest_equity_checkpoint(beijing_day(current))

    def _log_ages(self, current, stream_down_since_ms):
        """一次性计算日志需要的三项老化数据，避免 _log_lock / _log_pause 重复：
        (evidence_age_ms, risk_age_ms, elapsed_ms)。"""
        evidence = self.get(EVIDENCE_KEY)
        checkpoint = self._risk_checkpoint(current)
        evidence_age_ms = (current - evidence["observed_ms"]) if evidence else None
        risk_age_ms = (current - checkpoint["created_at_ms"]) if checkpoint else None
        elapsed = 0 if stream_down_since_ms is None else current - stream_down_since_ms
        return evidence_age_ms, risk_age_ms, elapsed

    def _lock_predicate(self, *, current, stream_ready, stream_down_since_ms,
                        hold, covered, evidence_fresh, risk_recent) -> Optional[str]:
        """纯判定：返回命中的 LOCK 原因谓词（英文）或 None（表示不该锁）。
        目的：把锁/不锁的业务判断集中，避免 _defer 与 visibility_lost 各写一份。"""
        if not covered:
            return "protection_not_verified"
        if not stream_ready:
            # 以下 evidence_fresh / risk_recent / grace 三项收紧为 LOCK 是有意的
            # fail-safe：用户已确认，数据流断开时若保护证据/风险基线超 90s 或宽限
            # 过期则直接平仓锁仓，不放宽。
            if not evidence_fresh:
                return "evidence_stale"
            if not risk_recent:
                return "risk_baseline_stale"
            elapsed = 0 if stream_down_since_ms is None else current - stream_down_since_ms
            if elapsed > self.stream_grace_ms:
                return "stream_down_beyond_grace"
            return None
        # stream_ready=True：仅在首次 hold 前校验证据/风险新鲜度；已有 hold 保持不锁
        if not hold and (not evidence_fresh or not risk_recent):
            return "evidence_stale" if not evidence_fresh else "risk_baseline_stale"
        return None

    def _log_lock(self, predicate, *, error, stream_ready, stream_down_since_ms, current):
        """记录 LOCK 级单行中文日志并返回 self.engine._lock(READ_UNPROTECTED)。"""
        evidence_age_ms, risk_age_ms, elapsed = self._log_ages(current, stream_down_since_ms)
        LOG.error(
            "网格读保护降级为 LOCK（READ_UNPROTECTED）predicate=%s kind=%s api_code=%s endpoint=%s "
            "http_status=%s stream_ready=%s collecting=%s python断流时长_ms=%s "
            "active_orders=%s position=%s evidence_age_ms=%s risk_age_ms=%s",
            predicate,
            getattr(error, "kind", None),
            getattr(error, "api_code", None),
            getattr(error, "endpoint", None),
            getattr(error, "http_status", None),
            stream_ready,
            getattr(getattr(self, "stream", None), "collecting", None),
            elapsed,
            len(self.store.active_orders()),
            self.position(),
            evidence_age_ms,
            risk_age_ms,
        )
        return self.engine._lock(READ_UNPROTECTED)

    def _log_pause(self, *, error, stream_ready, stream_down_since_ms, current):
        """记录 PAUSE 降级 INFO 日志（与 _log_lock 对照）。"""
        evidence_age_ms, risk_age_ms, elapsed = self._log_ages(current, stream_down_since_ms)
        LOG.info(
            "网格读保护降级为暂停（PAUSE）reason=断流宽限内·保护已验证·未超宽限 "
            "stream_ready=%s kind=%s api_code=%s endpoint=%s python断流时长_ms=%s "
            "active_orders=%s position=%s evidence_age_ms=%s risk_age_ms=%s grace_ms=%s",
            stream_ready,
            getattr(error, "kind", None),
            getattr(error, "api_code", None),
            getattr(error, "endpoint", None),
            elapsed,
            len(self.store.active_orders()),
            self.position(),
            evidence_age_ms,
            risk_age_ms,
            self.stream_grace_ms,
        )

    def visibility_lost(self, *, stream_down_since_ms=None, now_ms=None) -> bool:
        """数据流断开（或从未 ready 时）调用：评估是否应进入 READ_UNPROTECTED 锁。
        规则（新）：
          - 若处于 PAUSE hold：按证据新鲜度 + 风险新鲜度 + 宽限判定 LOCK/PAUSE。
          - 否则返回 False（引擎尚未在 PAUSE 态，由 defer 处理首次不可用）。"""
        if not self.active():
            return False
        current = now_ms if now_ms is not None else _now_ms()
        evidence = self.get(EVIDENCE_KEY)
        covered = self._covered(evidence)
        evidence_fresh = (
            evidence is not None
            and 0 <= current - evidence["observed_ms"] <= MAX_EVIDENCE_AGE_MS
        )
        risk_recent = self._risk_recent(current)
        predicate = self._lock_predicate(
            current=current, stream_ready=False,
            stream_down_since_ms=stream_down_since_ms,
            hold=True, covered=covered,
            evidence_fresh=evidence_fresh, risk_recent=risk_recent,
        )
        if predicate:
            self._log_lock(predicate, error=None, stream_ready=False,
                           stream_down_since_ms=stream_down_since_ms, current=current)
            return True
        # 断流宽限内走 PAUSE：按 HOLD_KEY 上的 last_pause_log_ms 做 30s 节流，
        # 避免 _tick 每轮刷屏（仅首次或距上次≥30s 才写 INFO）。
        hold = self.get(HOLD_KEY) or {}
        log_now = current - hold.get("last_pause_log_ms", 0) >= 30000
        if log_now:
            hold["last_pause_log_ms"] = current
            self.put(HOLD_KEY, hold)
            self._log_pause(error=None, stream_ready=False,
                            stream_down_since_ms=stream_down_since_ms, current=current)
        return False

    def defer(self, error, *, event=None, now_ms=None, stream_ready=True, stream_down_since_ms=None):
        self.store.conn.execute("SAVEPOINT defer_protected_read")
        try:
            result = self._defer(
                error, event=event, now_ms=now_ms, stream_ready=stream_ready,
                stream_down_since_ms=stream_down_since_ms,
            )
            self.store.conn.execute("RELEASE defer_protected_read")
            return result
        except BaseException:
            self.store.conn.execute("ROLLBACK TO defer_protected_read")
            self.store.conn.execute("RELEASE defer_protected_read")
            raise

    def _defer(self, error, *, event=None, now_ms=None, stream_ready=True, stream_down_since_ms=None):
        current = now_ms if now_ms is not None else _now_ms()
        self._first = None  # Only consecutive successful checks may resume.
        if event is not None:
            events = self.get(EVENTS_KEY) or {}
            key = self._event_key(event)
            if key not in events and len(events) >= 256:
                self.store.record_event_failure(
                    event, RuntimeError("read event backlog exceeded")
                )
                self.engine._lock("read recovery event backlog exceeded")
                return False
            events[key] = event
            self.put(EVENTS_KEY, events)
        state = self.store.engine_state()
        if state["state"] in ("LOCKED", "EXITING"):
            return False  # A proven hazard or an exit intent always wins.
        epoch = self.store.active_epoch_id()
        if epoch is None:
            self.put(
                "grid_flat_read_deferred",
                dict(at_ms=current, kind=error.kind, api_code=error.api_code),
            )
            return (
                False  # No epoch/write can start without a subsequent successful read.
            )
        hold = self.active()
        # hold 过期：无论 stream 状态都触发 READ_EXPIRED（原有行为保持）
        if hold and (current < hold["started_ms"] or current >= hold["deadline_ms"]):
            self.engine._lock(READ_EXPIRED)
            return False
        evidence = self.get(EVIDENCE_KEY)
        covered = self._covered(evidence)
        evidence_fresh = (
            evidence is not None
            and 0 <= current - evidence["observed_ms"] <= MAX_EVIDENCE_AGE_MS
        )
        risk_recent = self._risk_recent(current)
        predicate = self._lock_predicate(
            current=current, stream_ready=stream_ready,
            stream_down_since_ms=stream_down_since_ms,
            hold=bool(hold), covered=covered,
            evidence_fresh=evidence_fresh, risk_recent=risk_recent,
        )
        if predicate:
            self._log_lock(predicate, error=error, stream_ready=stream_ready,
                           stream_down_since_ms=stream_down_since_ms, current=current)
            return False
        first = not hold
        if first:
            hold = dict(
                epoch=epoch,
                started_ms=current,
                deadline_ms=current + MAX_HOLD_MS,
                prior_state=state["state"],
                prior_reason=state["lock_reason"],
            )
            self._first = None
        hold.update(kind=error.kind, api_code=error.api_code, endpoint=error.endpoint)
        log_now = first or current - hold.get("last_log_ms", 0) >= 30000
        if log_now:
            hold["last_log_ms"] = current
        self.put(HOLD_KEY, hold)
        if first:
            self.put("grid_read_pause:" + str(hold["started_ms"]), hold)
        self.store.set_engine_state("PAUSED", READ_PAUSE)
        if log_now:
            # 首次 PAUSE（或 30s 节流触发）时再写一条 INFO 级降级日志，便于与 LOCK 对照
            if not stream_ready:
                self._log_pause(error=error, stream_ready=stream_ready,
                                stream_down_since_ms=stream_down_since_ms, current=current)
            LOG.info(
                "网格读保护暂停：epoch=%s kind=%s api_code=%s endpoint=%s deadline_ms=%s",
                epoch, error.kind, error.api_code, error.endpoint, hold["deadline_ms"],
            )
        return True

    def expire(self, current):
        hold = self.active()
        if hold and (current < hold["started_ms"] or current >= hold["deadline_ms"]):
            self.engine._lock(READ_EXPIRED)
            return True
        return False

    def confirm_recovery(self, *, now_ms):
        hold = self.active()
        evidence = self.get(EVIDENCE_KEY)
        if not hold or self.expire(now_ms) or not self._covered(evidence):
            self._first = None
            return False
        if (
            not hold["started_ms"] <= evidence["observed_ms"] <= now_ms
            or now_ms - evidence["observed_ms"] > MAX_EVIDENCE_AGE_MS
            or self.events()
        ):
            return False
        digest = self.store.recovery_journal_digest()
        fingerprint = (hold["started_ms"], hold["epoch"], digest)
        if self._first is None or self._first[0] != fingerprint:
            self._first = (fingerprint, now_ms)
            return False
        if now_ms - self._first[1] < 5000:
            return False
        # The service execution guard serializes facts, policy and this CAS.
        self.store.conn.execute("SAVEPOINT finish_read_hold")
        try:
            if self.active() != hold:
                raise RuntimeError("read hold changed during recovery")
            self.put(
                "grid_read_recovery:" + str(hold["started_ms"]),
                dict(hold, recovered_ms=now_ms),
            )
            self.store.set_engine_state(hold["prior_state"], hold["prior_reason"])
            self.store.conn.execute("DELETE FROM schema_meta WHERE key=?", (HOLD_KEY,))
            self.store.conn.execute("RELEASE finish_read_hold")
        except BaseException:
            self.store.conn.execute("ROLLBACK TO finish_read_hold")
            self.store.conn.execute("RELEASE finish_read_hold")
            raise
        self._first = None
        LOG.info(
            "grid protected read recovered: epoch=%s original_state=%s",
            hold["epoch"],
            hold["prior_state"],
        )
        return True


def protected_read_boundary(kind):
    def decorate(method):
        @wraps(method)
        async def guarded(self, *args, **kwargs):
            from .request_budget import request_priority
            from .quota_wait import QuotaWait
            priority={'event':'protection','disconnect':'protection','reconnect':'safety','idle':'safety'}.get(kind,'normal')
            try:
                with request_priority(priority):
                    result = await method(self, *args, **kwargs)
                if kind == 'event' and result is not False:
                    recovery = getattr(self, 'read_recovery', None)
                    if recovery:recovery.ack_event(args[0])
                return result
            except QuotaDeferred as exc:
                async with self.guard:
                    q=getattr(self.engine,'quota_wait',None)
                    if q is None:q=self.engine.quota_wait=QuotaWait(self.engine)
                    if getattr(exc,'uncertain_write',False):
                        self.engine._lock('write result unknown during quota scheduling')
                    elif getattr(exc,'hard_backoff',False):
                        self.engine.read_recovery.defer(exc,event=args[0] if kind=='event' else None,
                            stream_ready=self.stream.ready or getattr(self.stream,'collecting',False) is True,
                            stream_down_since_ms=getattr(self.stream,'down_since_ms',None))
                    else:
                        q.defer(exc,visible=self.stream.ready or getattr(self.stream,'collecting',False) is True)
                    self._idle_receipt = None
                    previous = getattr(getattr(self, '_risk_result', None), 'status', None)
                    self._soft_risk_wait = bool(
                        not getattr(exc, 'uncertain_write', False) and not getattr(exc, 'hard_backoff', False)
                        and (getattr(previous, 'value', None) == 'ALLOW'
                             or getattr(self, '_soft_risk_wait', False)))
                    self._account_checked_at=None
                    self._risk_result=None
                    self._write_heartbeat(_now_ms())
                if kind=='reconnect':raise
                return False
            except ExchangeReadUnavailable as exc:
                async with self.guard:
                    recovery = getattr(self, "read_recovery", None)
                    if recovery is None:
                        recovery = self.read_recovery = ProtectedReadRecovery(self.engine)
                    recovery.defer(exc,event=args[0] if kind == "event" else None,
                        stream_ready=(self.stream.ready or getattr(self.stream, "collecting", False) is True),
                        stream_down_since_ms=getattr(self.stream,'down_since_ms',None))
                    self._idle_receipt = None
                    self._soft_risk_wait = False
                    self._account_checked_at = None
                    self._risk_result = None
                    self._write_heartbeat(_now_ms())
                if kind == "reconnect":raise
                return False

        return guarded

    return decorate
