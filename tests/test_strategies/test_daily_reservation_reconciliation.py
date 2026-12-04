import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from strategies.btc_eth_aggressive import reservation_reconciliation as module


def test_flat_reservations_reconciled_without_new_entry_and_throttled(monkeypatch):
    store = SimpleNamespace(account='default', reconcile=AsyncMock())
    pool = SimpleNamespace(fetchval=AsyncMock(return_value=1))
    store.pool = pool
    strategy = SimpleNamespace(db_manager=SimpleNamespace(pool=pool), strategy_name='btc_eth_aggressive', binance=object())
    monkeypatch.setattr(module, 'RiskPolicyStore', lambda db: store)
    async def run():
        await module.reconcile_reservations_if_due(strategy, now=10)
        await module.reconcile_reservations_if_due(strategy, now=11)
        store.reconcile.assert_awaited_once_with('btc_eth_aggressive', strategy.binance)
        pool.fetchval.return_value = None
        await module.reconcile_reservations_if_due(strategy, now=311)
        assert store.reconcile.await_count == 1
    asyncio.run(run())


def test_unknown_proof_failure_preserves_protection_loop(monkeypatch):
    store = SimpleNamespace(account='default', reconcile=AsyncMock(side_effect=ValueError('unproven')))
    strategy = SimpleNamespace(db_manager=SimpleNamespace(pool=SimpleNamespace(fetchval=AsyncMock(return_value=1))),
                               strategy_name='btc_eth_aggressive', binance=object())
    store.pool = strategy.db_manager.pool
    monkeypatch.setattr(module, 'RiskPolicyStore', lambda db: store)
    asyncio.run(module.reconcile_reservations_if_due(strategy, now=10))
    assert strategy._reservation_reconcile_after == 310
