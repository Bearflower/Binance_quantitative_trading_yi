"""Keep only exchange-enforced reducing obligations during strategy warnings."""
import json
import logging
from decimal import Decimal

from .exchange import MakerOrderRejected, ReduceOnlyOrderRejected, UnknownOrderResultError
from .fills import FillCoordinator
from .policy import PAUSE_EXPOSURE_STATES
from .read_recovery import QuotaDeferred
from .request_budget import admit_work

logger = logging.getLogger(__name__)


class PausedPairs:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.exchange = engine.exchange

    def set_mode(self, epoch, trigger):
        enabled = trigger in {'signal_pause:' + state for state in PAUSE_EXPOSURE_STATES}
        self.store.conn.execute('INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)',
                                ('grid_pause_pairs:' + str(epoch), trigger if enabled else 'all'))

    def enabled(self, epoch):
        row = self.store.conn.execute('SELECT value FROM schema_meta WHERE key=?',
                                      ('grid_pause_pairs:' + str(epoch),)).fetchone()
        return self.store.engine_state()['state'] == 'PAUSED' and row is not None and row[0] in {'signal_pause:' + state for state in PAUSE_EXPOSURE_STATES}

    async def retained(self, epoch):
        """Only verified owned reducing orders within the current net position."""
        positions = await self.exchange.position()
        if len(positions) != 1 or positions[0].get('positionSide') != 'BOTH':
            raise ValueError('paused pair position unavailable')
        amount = Decimal(str(positions[0]['positionAmt']))
        if not amount.is_finite():
            raise ValueError('invalid pause position')
        capacity = abs(amount)
        side = 'SELL' if amount > 0 else 'BUY'
        rows = await self.exchange.open_orders()
        keep = set()
        for row in rows:
            intent = self.store.get_order(row.get('clientOrderId', ''))
            if (not intent or intent['epoch_id'] != epoch or intent['role'] != 'REVERSE'
                    or str(row.get('orderId')) != intent['exchange_order_id']
                    or row.get('symbol') != 'ETHUSDT' or row.get('positionSide') != 'BOTH'
                    or row.get('side') != side or row.get('reduceOnly') not in (True, 'true')
                    or row.get('status') not in ('NEW', 'PARTIALLY_FILLED')):
                continue
            if not self.store.conn.execute('SELECT 1 FROM schema_meta WHERE key=?',
                    ('grid_paused_pair:' + intent['client_order_id'],)).fetchone():
                continue
            if (Decimal(str(row['origQty'])) != Decimal(intent['quantity'])
                    or Decimal(str(row['price'])) != Decimal(intent['price'])
                    or Decimal(str(row['executedQty'])) != Decimal(intent['executed_qty'])):
                continue
            remaining = Decimal(intent['quantity']) - Decimal(intent['executed_qty'])
            if 0 < remaining <= capacity:
                keep.add(intent['client_order_id'])
                capacity -= remaining
        return keep, amount, capacity

    async def maintain(self, epoch, filters):
        if not self.enabled(epoch) or filters is None:
            return True
        allowed = getattr(self.engine, 'submission_allowed', None)
        if ((allowed is not None and not allowed()) or self.engine.read_recovery.active()
                or self.engine.quota_wait.active() or not admit_work(self.exchange, 300, 'pause_pair')):
            return True
        if not await self.engine.reconcile() or not self.enabled(epoch):
            return False
        keep, amount, capacity = await self.retained(epoch)
        # Any non-reducing/unconfirmed live intent must finish its cancel sweep
        # before new protective pairs can be admitted.
        if any(o['client_order_id'] not in keep for o in self.store.active_orders()):
            context = self.store.epoch(epoch)
            trigger = self.store.conn.execute('SELECT value FROM schema_meta WHERE key=?',
                ('grid_pause_pairs:' + str(epoch),)).fetchone()[0]
            return await self.engine.pause(epoch, stop_loss_low=Decimal(context['stop_loss_low']),
                stop_loss_high=Decimal(context['stop_loss_high']), trigger=trigger)
        if not amount or capacity < filters.min_qty:
            return True
        context = self.store.epoch(epoch)
        if not context or not context['levels_json']:
            return True
        levels = tuple(map(Decimal, json.loads(context['levels_json'])))
        mark = await self.exchange.mark_price()
        candidates = []
        for client_id in self.engine.pending_obligations(epoch, levels, filters):
            source = self.store.get_order(client_id)
            if source['side'] != ('BUY' if amount > 0 else 'SELL'):
                continue
            _, price = self.store.adjacent_level(source, levels)
            if (price > mark if amount > 0 else price < mark):
                candidates.append((abs(price - mark), client_id))
        for _, client_id in sorted(candidates):
            pair = FillCoordinator(self.store).prepare_reverse(
                client_id, levels, filters.step_size, filters.min_qty, filters.min_notional,
                max_quantity=capacity, reduce_only=True)
            if pair.status != 'READY':
                continue
            try:
                result = await self.exchange.place_limit(pair.side, pair.quantity, pair.price,
                                                         pair.client_order_id, reduce_only=True)
            except (MakerOrderRejected, ReduceOnlyOrderRejected):
                self.store.discard_prepared_reverse(pair.client_order_id)
                return True  # Keep the original obligation, never force a taker.
            except UnknownOrderResultError:
                # Preserve the durable intent for query/reconciliation; never
                # resubmit or let the periodic worker crash on an unknown write.
                return self.engine._lock("pause pair submission uncertain")
            except QuotaDeferred as exc:
                if exc.before_transport and exc.method == 'POST':
                    self.store.discard_prepared_reverse(pair.client_order_id)
                raise
            if (result.get('clientOrderId') != pair.client_order_id
                    or result.get('reduceOnly') not in (True, 'true')
                    or result.get('status') not in ('NEW', 'PARTIALLY_FILLED', 'FILLED')):
                return self.engine._lock('pause pair submission uncertain')
            self.store.record_order(pair.client_order_id, str(result['orderId']), result['status'],
                                    Decimal(str(result['executedQty'])))
            logger.info('grid pause reducing pair placed: epoch=%s source=%s client_order_id=%s price=%s quantity=%s',
                        epoch, client_id, pair.client_order_id, pair.price, pair.quantity)
            return True  # One write per job; the next job refreshes net capacity.
        return True
