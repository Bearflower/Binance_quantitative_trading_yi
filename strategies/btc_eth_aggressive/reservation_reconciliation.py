"""Periodic reconciliation of occupied entry slots using the existing strict proof."""
import logging
import time

from shared.entry_risk_policy import RiskPolicyStore

logger = logging.getLogger(__name__)


async def reconcile_reservations_if_due(strategy, *, now=None):
    # This runs after protection recovery, including when new entries are blocked.
    tick = time.monotonic() if now is None else now
    if tick < getattr(strategy, '_reservation_reconcile_after', float('-inf')):
        return
    strategy._reservation_reconcile_after = tick + 300
    try:
        store = RiskPolicyStore(strategy.db_manager)
        occupied = await store.pool.fetchval('''SELECT 1 FROM trading.entry_risk_reservation
            WHERE account_id=$1 AND strategy_id=$2 AND state<>'released' LIMIT 1''',
            store.account, strategy.strategy_name)
        if occupied:
            await store.reconcile(strategy.strategy_name, strategy.binance)
    except Exception:
        # Transport ambiguity stays occupied. Never interrupt position protection.
        logger.exception('Periodic entry reservation reconciliation unavailable; proof required')
