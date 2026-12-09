"""Recover missing protective exits using signed exchange order identities."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal

import structlog

log = structlog.get_logger()


class NoEligibleProtectiveOrder(ValueError):
    """无保护单可归属：人工平仓 / owner 非空但无 actualOrderId 匹配。"""


class ProtectiveOrderPending(ValueError):
    """owners 为空且成交年龄 < 宽限期，怀疑保护单记录延迟写入。"""


class ExcludedStrategyOwner(ValueError):
    """命中 excluded_strategies，按口径跳过但仍需可见。"""


class AmbiguousProtectiveOrder(ValueError):
    """归属歧义 / ownership changed / 证据缺失。"""

GAPS = """
SELECT max(i.event_time_utc) AS event_time_utc, i.symbol, f.order_id, f.side
FROM trading.execution_fact_income i
LEFT JOIN trading.execution_fact_fill f USING (account_id,symbol,trade_id)
WHERE i.account_id=$1 AND i.income_type='REALIZED_PNL'
AND i.event_time_utc >= least(now()-interval '7 days',
    coalesce((SELECT to_timestamp(nullif(last_reconciled_ts,0)/1000.0)
              FROM {state_table} WHERE account_id=$2), now()),
    coalesce((SELECT to_timestamp(min(event_ms)/1000.0)
              FROM {state_table}_gaps WHERE account_id=$2), now()))
AND i.event_time_utc <@ $3::tstzrange
AND NOT EXISTS (SELECT 1 FROM trading.trade_records t WHERE t.account_id=i.account_id
                AND t.symbol=i.symbol AND t.order_id=f.order_id::text AND t.order_type<>'PNL_SUMMARY')
GROUP BY i.symbol, f.order_id, f.side
"""
OWNERS = """
SELECT strategy, algo_id, side FROM trading.trade_records
WHERE account_id=$1 AND symbol=$2 AND order_type='CONDITIONAL_ORDER' AND algo_id IS NOT NULL
AND executed_at <= (SELECT max(trade_time_utc) AT TIME ZONE 'Asia/Shanghai'
                    FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=$2 AND order_id=$3)
AND executed_at >= (SELECT min(trade_time_utc) AT TIME ZONE 'Asia/Shanghai' - interval '30 days'
                    FROM trading.execution_fact_fill WHERE account_id=$1 AND symbol=$2 AND order_id=$3)
ORDER BY executed_at DESC
"""
FILLS = """
SELECT f.*, ARRAY(SELECT i.income FROM trading.execution_fact_income i
 WHERE i.account_id=f.account_id AND i.symbol=f.symbol AND i.trade_id=f.trade_id
 AND i.asset='USDT' AND i.income_type='REALIZED_PNL') AS incomes
FROM trading.execution_fact_fill f WHERE account_id=$1 AND symbol=$2 AND order_id=$3
"""
REASONS = {'STOP': 'STOP_LOSS', 'STOP_MARKET': 'STOP_LOSS',
           'TAKE_PROFIT': 'TAKE_PROFIT', 'TAKE_PROFIT_MARKET': 'TAKE_PROFIT'}


def verify_fill(order, rows, symbol, side, order_id):
    if not rows or (order.get('symbol'), str(order.get('orderId')), order.get('side'),
                    order.get('status')) != (symbol, str(order_id), side, 'FILLED'):
        raise ValueError('ordinary order is not a confirmed fill')
    for row in rows:
        pnl = row['realized_pnl']
        if (row['side'] != side or row['qty'] <= 0 or row['price'] <= 0
                or row['commission_asset'] != 'USDT' or row['commission'] is None
                or pnl is None or (row['incomes'] != [pnl] and not (pnl == 0 and not row['incomes']))):
            raise ValueError('incomplete fill or income evidence')
    qty = sum(row['qty'] for row in rows)
    if qty != Decimal(order['executedQty']):
        raise ValueError('partial order fill history')
    return (qty, sum(row['qty'] * row['price'] for row in rows) / qty,
            -sum(row['commission'] for row in rows), sum(row['realized_pnl'] for row in rows),
            max(row['trade_time_utc'] for row in rows))


async def _load_owners(rec, symbol, oid):
    """执行 OWNERS 查询，返回 algo_id→{(strategy, side), ...} 的映射。"""
    owners = defaultdict(set)
    for row in await rec.db.fetch_all(OWNERS, rec.account_id, symbol, oid):
        owners[str(row['algo_id'])].add((row['strategy'], row['side']))
    return owners


def _missing_owner_exception(rec, gap):
    """owners 为空时，根据成交年龄返回合适的异常实例。

    - event_time_utc 缺失 → AmbiguousProtectiveOrder（证据不全）
    - 年龄 < rec.no_owner_grace_minutes → ProtectiveOrderPending（保护单可能延迟写入）
    - 否则 → NoEligibleProtectiveOrder（人工平仓）
    """
    event_time = gap.get('event_time_utc')
    symbol, oid = gap['symbol'], gap['order_id']
    if event_time is None:
        return AmbiguousProtectiveOrder('missing event_time_utc in gap row')
    now = datetime.now(timezone.utc)
    age_minutes = (now - event_time).total_seconds() / 60.0
    grace_minutes = rec.no_owner_grace_minutes
    if age_minutes < grace_minutes:
        return ProtectiveOrderPending(
            f'owners 为空，成交年龄 {age_minutes:.1f} 分钟 < 宽限期 {grace_minutes} 分钟，'
            f'怀疑保护单记录延迟写入'
        )
    return NoEligibleProtectiveOrder(
        f'成交 {symbol} order_id={oid} 无保护单归属（人工平仓），'
        f'年龄 {age_minutes:.1f} 分钟 >= 宽限期 {grace_minutes} 分钟'
    )


async def _match_owner(rec, owners, symbol, oid, side):
    """遍历 owners 并校验 algo_order，返回唯一匹配的 (strategy, reason, aid)。

    异常语义：
    - 同一 algo_id 下 claims 不唯一 / algoOrder 字段不合规 → AmbiguousProtectiveOrder
    - 没有任何 algo_order 的 actualOrderId 匹配 → NoEligibleProtectiveOrder
    - 唯一匹配但策略在 excluded_strategies 中 → ExcludedStrategyOwner
    """
    for aid, claims in owners.items():
        if not any(s == side for _, s in claims):
            continue
        algo = await rec.binance.get_algo_order(int(aid))
        if str(algo.get('actualOrderId')) != str(oid):
            continue
        if (len(claims) != 1 or algo.get('symbol') != symbol or algo.get('side') != side
                or algo.get('algoStatus') != 'FINISHED' or algo.get('orderType') not in REASONS):
            raise AmbiguousProtectiveOrder('ambiguous protective order')
        strategy = next(iter(claims))[0]
        reason = REASONS[algo['orderType']]
        # Binance identifies the triggering parent uniquely by the child order ID.
        if strategy in rec.excluded_strategies:
            raise ExcludedStrategyOwner(
                f'{symbol} order_id={oid} 归属策略 "{strategy}" 在 excluded_strategies 中，跳过'
            )
        return strategy, reason, aid
    # owners 非空但没有任何 algo_order 的 actualOrderId 匹配
    raise NoEligibleProtectiveOrder(
        f'owners 非空但所有 actualOrderId 均不匹配 {symbol} order_id={oid}'
    )


async def _insert_repair(rec, symbol, oid, side, aid, strategy, reason, args):
    """事务块：lock → ownership changed 检查 → 重复检查 → verify_fill → INSERT。

    返回是否写入了新记录（False 表示已存在）。
    """
    order = await rec.binance.get_order(symbol, oid)
    async with rec.db.pool.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='2s'")
        await conn.execute('LOCK TABLE trading.trade_records IN SHARE ROW EXCLUSIVE MODE')
        current = await conn.fetch("SELECT DISTINCT strategy,side FROM trading.trade_records "
                                   "WHERE account_id=$1 AND symbol=$2 AND algo_id=$3 "
                                   "AND order_type='CONDITIONAL_ORDER'", rec.account_id, symbol, aid)
        if {(r['strategy'], r['side']) for r in current} != {(strategy, side)}:
            raise AmbiguousProtectiveOrder('protective order ownership changed')
        if await conn.fetchval("""SELECT count(*) FROM trading.trade_records WHERE symbol=$1
                AND order_id=$2 AND (account_id=$3 OR account_id IS NULL)""",
                               symbol, str(oid), rec.account_id):
            return False
        values = verify_fill(order, await conn.fetch(FILLS, *args), symbol, side, oid)
        await conn.execute("""INSERT INTO trading.trade_records
            (account_id,strategy,symbol,order_id,side,order_type,status,close_reason,
             quantity,price,commission,realized_pnl,executed_at,pnl_source)
            VALUES ($1,$2,$3,$4,$5,'EXCHANGE_FILL','FILLED',$6,$7,$8,$9,$10,
                    $11::timestamptz AT TIME ZONE 'Asia/Shanghai','exchange_fill')""",
                           rec.account_id, strategy, symbol, str(oid), side, reason, *values)
    return True


async def repair_order(rec, gap):
    symbol, oid, side = gap['symbol'], gap['order_id'], gap['side']
    if not oid:
        raise AmbiguousProtectiveOrder('missing execution fact')
    args = (rec.account_id, symbol, oid)
    owners = await _load_owners(rec, symbol, oid)
    if not owners:
        raise _missing_owner_exception(rec, gap)
    strategy, reason, aid = await _match_owner(rec, owners, symbol, oid, side)
    return await _insert_repair(rec, symbol, oid, side, aid, strategy, reason, args)


async def nightly_exit_repair(rec):
    inserted = unresolved = 0
    await rec._ensure_state_table()
    query = GAPS.format(state_table=f"{rec.state_schema}.{rec.state_table}")
    for gap in await rec.db.fetch_all(query, rec.account_id, rec.progress_id, rec.fact_epoch):
        try:
            inserted += await repair_order(rec, gap)
        except NoEligibleProtectiveOrder as exc:
            # 人工平仓 / 结构性不可归属——info 级别保留可观测，不计入 unresolved
            log.info(
                '成交无保护单归属，按人工平仓处理',
                symbol=gap['symbol'], order_id=gap['order_id'],
                error=str(exc)
            )
        except ProtectiveOrderPending as exc:
            # 保护单可能延迟写入——warning 提示但不计入 unresolved（下次再扫）
            log.warning(
                '保护单归属待定（可能延迟写入），下次采样重试',
                symbol=gap['symbol'], order_id=gap['order_id'],
                error=str(exc)
            )
        except Exception as exc:
            # 歧义 / ownership changed / ExcludedStrategyOwner / 其他异常——warning 并计入 unresolved
            unresolved += 1
            log.warning(
                '条件单成交待核实',
                symbol=gap['symbol'], order_id=gap['order_id'],
                error=str(exc)
            )
    log.info('凌晨成交补录完成', inserted=inserted, unresolved=unresolved)
