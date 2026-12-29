"""提前预警期间仅保留由交易所强制只减仓的配对委托。"""
import json
import math
import logging
from decimal import Decimal

from .exchange import MakerOrderRejected, ReduceOnlyOrderRejected, UnknownOrderResultError
from .fills import FillCoordinator
from .policy import PAUSE_EXPOSURE_STATES
from .read_recovery import QuotaDeferred
from .request_budget import admit_work

logger = logging.getLogger(__name__)


def pause_pair_interval(env):
    value = float(env.get('GRID_PAUSED_PAIR_INTERVAL_SECONDS', '60'))
    if not math.isfinite(value) or value <= 0:
        raise ValueError('GRID_PAUSED_PAIR_INTERVAL_SECONDS 必须为有限正数')
    return value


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
        """只保留身份核验通过且剩余数量不超过当前净仓的减仓单。"""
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
        self.budget_deferred = False
        if not self.enabled(epoch) or filters is None:
            return True
        allowed = getattr(self.engine, 'submission_allowed', None)
        if ((allowed is not None and not allowed()) or self.engine.read_recovery.active()
                or self.engine.quota_wait.active()):
            return True
        if not admit_work(self.exchange, 300, 'pause_pair'):
            self.budget_deferred = True
            return True
        if not await self.engine.reconcile() or not self.enabled(epoch):
            return False
        keep, amount, capacity = await self.retained(epoch)
        # 非减仓或未核实委托必须先完成撤单，再恢复保护性配对。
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
                return True  # 保留原配对义务，不强制以市价成交。
            except UnknownOrderResultError:
                # 保留未知写入意图供查询对账，禁止重复提交或令定时任务崩溃。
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
            logger.info('网格暂停减仓配对单已提交: epoch=%s source=%s client_order_id=%s price=%s quantity=%s',
                        epoch, client_id, pair.client_order_id, pair.price, pair.quantity)
            return True  # 每次任务只写一单，下次重新核验净仓容量。
        return True
