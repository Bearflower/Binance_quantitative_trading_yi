"""Bounded, durable recovery of unavailable reads, never of unknown writes."""

from decimal import Decimal
from functools import wraps
import hashlib
import json
import logging
import time

READ_PAUSE = "temporary exchange read unavailable"
READ_EXPIRED = "exchange reads unavailable beyond protected window"
READ_UNPROTECTED = "exchange reads unavailable without verified protection"
EVIDENCE_KEY = "grid_read_verified"
HOLD_KEY = "grid_read_hold"
EVENTS_KEY = "grid_read_events"
MAX_HOLD_MS = 180_000
MAX_EVIDENCE_AGE_MS = 90_000
LOG = logging.getLogger(__name__)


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
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self._first = None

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

    def safe_without_stream(self):
        # Ordinary grid limits are not reduce-only. Even a sign-preserving
        # book can reopen exposure after the native stop closes and expires.
        return not self.store.active_orders() and self._covered(self.get(EVIDENCE_KEY))

    def visibility_lost(self):
        if self.active() and not self.safe_without_stream():
            self.engine._lock(READ_UNPROTECTED)
            return True
        return False

    def defer(self, error, *, event=None, now_ms=None, stream_ready=True):
        self.store.conn.execute("SAVEPOINT defer_protected_read")
        try:
            result = self._defer(
                error, event=event, now_ms=now_ms, stream_ready=stream_ready
            )
            self.store.conn.execute("RELEASE defer_protected_read")
            return result
        except BaseException:
            self.store.conn.execute("ROLLBACK TO defer_protected_read")
            self.store.conn.execute("RELEASE defer_protected_read")
            raise

    def _defer(self, error, *, event=None, now_ms=None, stream_ready=True):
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
        evidence = self.get(EVIDENCE_KEY)
        if hold and (current < hold["started_ms"] or current >= hold["deadline_ms"]):
            self.engine._lock(READ_EXPIRED)
            return False
        from .risk import beijing_day

        checkpoint = self.store.latest_equity_checkpoint(beijing_day(current))
        risk_recent = (
            checkpoint
            and checkpoint["baseline_verified"]
            and 0 <= current - checkpoint["created_at_ms"] <= MAX_EVIDENCE_AGE_MS
        )
        if (
            (not stream_ready and not self.safe_without_stream())
            or not self._covered(evidence)
            or (
                not hold
                and (
                    not risk_recent
                    or not 0 <= current - evidence["observed_ms"] <= MAX_EVIDENCE_AGE_MS
                )
            )
        ):
            self.engine._lock(READ_UNPROTECTED)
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
            LOG.warning(
                "grid protected read pause: epoch=%s kind=%s api_code=%s endpoint=%s deadline_ms=%s",
                epoch,
                error.kind,
                error.api_code,
                error.endpoint,
                hold["deadline_ms"],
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
                            stream_ready=self.stream.ready or getattr(self.stream,'collecting',False) is True)
                    else:
                        q.defer(exc,visible=self.stream.ready or getattr(self.stream,'collecting',False) is True)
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
                        stream_ready=(self.stream.ready or getattr(self.stream, "collecting", False) is True))
                    self._account_checked_at = None
                    self._risk_result = None
                    self._write_heartbeat(_now_ms())
                if kind == "reconnect":raise
                return False

        return guarded

    return decorate
