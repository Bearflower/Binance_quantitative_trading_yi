from unittest.mock import AsyncMock, patch
import pytest
from ai_tuner.cleanup.orphan_cleanup import OrphanCleanupJob

@pytest.mark.asyncio
@pytest.mark.parametrize('verified', [True, False])
async def test_finished_algo_requires_child_fill_evidence(verified):
    db, client = AsyncMock(), AsyncMock()
    job = OrphanCleanupJob(db, client, AsyncMock())
    job._get_exchange_positions = AsyncMock(return_value=set())
    row = dict(id=7, account_id=job.account_id, strategy_name='btc_eth_aggressive', symbol='BTCUSDT', algo_id=2000001765510141)
    client.get_algo_order.return_value = dict(algoId=row['algo_id'], symbol='BTCUSDT', side='BUY', algoStatus='FINISHED', actualOrderId='1212178709929')
    client.get_order.return_value = dict(status='FILLED')
    db.execute.return_value = 'UPDATE 1'
    with patch('shared.binance_api.symbol_has_zero_position', AsyncMock(return_value=True)), patch('shared.condition_orders.strategy_owned_algos', AsyncMock(return_value=[row])), patch('shared.entry_fill_evidence.verified_fill', side_effect=None if verified else ValueError('incomplete fills')) as evidence:
        ok, _ = await job._cancel_order(row)
    assert ok is verified
    client.cancel_algo_order.assert_not_awaited()
    assert db.execute.await_count == int(verified)
    if verified:
        evidence.assert_called_once()
        assert db.execute.call_args.args[1] == 'EXECUTED'

@pytest.mark.asyncio
@pytest.mark.parametrize('child_status,filled_qty,child_symbol,expected', [
    ('FILLED', '0.001', 'BTCUSDT', True),
    ('PARTIALLY_FILLED', '0.0005', 'BTCUSDT', False),
    ('FILLED', '0.0005', 'BTCUSDT', False),
    ('FILLED', '0.001', 'ETHUSDT', False),
])
async def test_real_child_evidence(child_status, filled_qty, child_symbol, expected):
    db, client = AsyncMock(), AsyncMock()
    job = OrphanCleanupJob(db, client, AsyncMock())
    job._get_exchange_positions = AsyncMock(return_value=set())
    row = dict(id=7, account_id=job.account_id, strategy_name='btc_eth_aggressive', symbol='BTCUSDT', algo_id=123)
    client.get_algo_order.return_value = dict(algoId=123, symbol='BTCUSDT', side='BUY', algoStatus='FINISHED', actualOrderId='456')
    client.get_order.return_value = dict(orderId=456, symbol=child_symbol, side='BUY', status=child_status, executedQty='0.001', origQty='0.001')
    client.get_user_trades.return_value = [dict(id=1, orderId=456, symbol='BTCUSDT', side='BUY', qty=filled_qty, price='61666')]
    db.execute.return_value = 'UPDATE 1'
    with patch('shared.binance_api.symbol_has_zero_position', AsyncMock(return_value=True)), patch('shared.condition_orders.strategy_owned_algos', AsyncMock(return_value=[row])):
        ok, _ = await job._cancel_order(row)
    assert ok is expected
    assert db.execute.await_count == int(expected)
    client.cancel_algo_order.assert_not_awaited()
